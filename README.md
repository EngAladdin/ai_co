# dynamic-labyrinth

A production-ready adaptive honeypot system that dynamically routes attackers to progressively deeper deception environments based on AI-assessed skill scores.

```
Attacker → nginx (cookie routing) → Honeytrap L1/L2/L3
                                           ↓
                              Ingestion (normalize events)
                                           ↓
                              Cerebrum (rules + KG + skill score)
                                           ↓
                              Orchestrator (assign container, reload nginx)
                                           ↓
                              Dashboard (React UI — monitor everything)
                                           ↓
                              Discovery (ML anomaly detection → new rules)
```

---

## Quick Start

```bash
git clone https://github.com/your-org/dynamic-labyrinth
cd dynamic-labyrinth

# 1. Configure secrets
cp .env.example .env
# Edit .env — change HMAC_SECRET, DASHBOARD_PASS at minimum

# 2. Start everything
docker-compose up --build

# 3. Open dashboard
open http://localhost:3000
# Login: admin / (your DASHBOARD_PASS)
```

All services start with health checks. The system is ready when:
```bash
docker-compose ps   # all services should show "healthy"
```

---

## Service Ports

| Service | Port | Description |
|---|---|---|
| Dashboard (UI) | 3000 | React frontend |
| Dashboard API | 8003 | BFF backend |
| Cerebrum | 8001 | Decision engine |
| Orchestrator | 8000 | Container pool manager |
| Ingestion | 8002 | Event normalization |
| Discovery | 8004 | ML anomaly pipeline |

---

## Architecture

### 1. Ingestion (`ingestion/`)
Receives raw Honeytrap events via:
- **File tailing**: tails JSONL log files written by Honeytrap's file pusher.
- **HTTP webhook**: `POST /ingest/honeytrap` for HTTP pusher.
- **Bulk API**: `POST /ingest/bulk` (HMAC-authenticated).

Normalizes to canonical schema → queues → delivers to Cerebrum with HMAC and exponential-backoff retry.

### 2. Cerebrum (`cerebrum/`)
The decision engine:
- **Rule engine**: 15 built-in rules (JSON). Pattern matching (eq, contains, in, regex) + time-windowed aggregation.
- **Skill score**: per-session integer score incremented on each rule match.
- **Knowledge Graph**: SQLite-backed nodes/edges recording session↔event↔rule relationships.
- **Decisions**: POSTs HMAC-signed escalation decisions to Orchestrator.

### 3. Orchestrator (`orchestrator/`)
Container pool manager:
- Maintains pools of 5×L1, 3×L2, 1×L3 Honeytrap containers.
- On escalation: assigns idle container, writes nginx cookie→upstream map, reloads nginx.
- TTL-based session expiry (default 4h).

### 4. Discovery (`discovery/`)
ML anomaly pipeline:
- **IsolationForest** detects outlier sessions (unusual event patterns).
- **HDBSCAN** clusters anomalies into novel attack groups.
- Outputs `suggestions.jsonl` — candidate rules for human review.
- Trigger via `POST /run`; results available via `GET /suggestions`.

### 5. Dashboard (`dashboard/`)
- **React + Recharts** frontend: Sessions list, Session detail (timeline + KG graph + explanation), Rules CRUD, Metrics.
- **FastAPI BFF**: proxies Cerebrum and Orchestrator; provides auth (Bearer token), CSV/JSON export.

---

## Simulated Attack Walkthrough

### Step 1 — Send SSH brute-force events to Ingestion

```bash
HMAC_SECRET="change-me-in-production"
CEREBRUM="http://localhost:8002"

send_event() {
  BODY=$(echo -n "$1")
  TS=$(date +%s)
  BODY_HASH=$(echo -n "$BODY" | sha256sum | cut -d' ' -f1)
  SIGNING="POST\n/ingest/honeytrap\n${TS}\n${BODY_HASH}"
  SIG=$(printf "$SIGNING" | openssl dgst -sha256 -hmac "$HMAC_SECRET" | awk '{print $2}')
  curl -s -X POST "${CEREBRUM}/ingest/honeytrap" \
    -H "Content-Type: application/json" \
    -d "$BODY"
}

# 6 SSH authentication failures
for i in $(seq 1 6); do
  send_event '{"event_type":"authentication_failed","source_ip":"1.2.3.4","protocol":"ssh","destination_port":22,"timestamp":"2025-10-16T19:00:0'"$i"'Z","data":{"username":"root","password":"pass'"$i"'"}}'
  sleep 0.1
done
```

### Step 2 — Check Cerebrum for the session

```bash
# Replace src_XXXXXXXX with the session_id from ingestion logs
curl http://localhost:8001/explain/src_a3f2c1b4
```

Expected output:
```json
{
  "session_id": "src_a3f2c1b4",
  "skill_score": 6,
  "current_level": 2,
  "event_count": 6,
  "decisions_history": [
    {
      "action": "escalate_to_level_2",
      "rule_id": "ssh_brute_force",
      "explanation": "Matched ssh_brute_force: 6 authentication_failed events within 300s. Evidence: [evt-..., ...]"
    }
  ]
}
```

### Step 3 — Check Orchestrator pool

```bash
curl http://localhost:8000/pools
```

```json
{
  "pools": [
    {"level": 1, "idle": 4, "busy": 1, "total": 5},
    {"level": 2, "idle": 3, "busy": 0, "total": 3},
    {"level": 3, "idle": 1, "busy": 0, "total": 1}
  ]
}
```

### Step 4 — Send SSH successful auth (triggers level 3)

```bash
curl -s -X POST http://localhost:8002/ingest/honeytrap \
  -H "Content-Type: application/json" \
  -d '{"event_type":"authentication_success","source_ip":"1.2.3.4","protocol":"ssh","destination_port":22}'
```

### Step 5 — Trigger ML Discovery pipeline

```bash
curl -X POST http://localhost:8004/run -H "Content-Type: application/json" -d '{"source":"db"}'
# Wait a few seconds...
curl http://localhost:8004/suggestions
```

### Step 6 — Export session data

```bash
# Login first
TOKEN=$(curl -s -X POST http://localhost:8003/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"admin"}' | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])")

# Export sessions CSV
curl -H "Authorization: Bearer $TOKEN" http://localhost:8003/api/export/sessions.csv -o sessions.csv
```

---

## Running Tests

```bash
# Unit tests (each service)
cd ingestion && pytest tests/ -v
cd cerebrum  && pytest tests/ -v
cd orchestrator && pytest tests/ -v
cd discovery && pytest tests/ -v

# Integration tests (full attack flow)
pytest tests/test_integration.py -v
```

---

## Security Notes

- All inter-service communication uses **HMAC-SHA256** with replay protection (30s window).
- Secrets stored in environment variables (never hardcoded).
- All inputs validated with Pydantic.
- Dashboard protected by Bearer token authentication.
- nginx map file written atomically (write-to-tmp + rename).
- Dead-letter file for events that fail all delivery retries.

---

## Scaling Strategy

For production deployment:
1. **Replace SQLite with PostgreSQL** for Cerebrum and Orchestrator.
2. **Enable Redis** (`REDIS_URL` env var) for durable event queue.
3. **Run multiple Ingestion replicas** behind a load balancer.
4. **Use Kubernetes** — k8s manifests in `k8s/` directory.
5. **Add Prometheus + Grafana** — all services expose `/metrics` in Prometheus text format.
6. **Add rate limiting** to Ingestion webhook endpoint (nginx or FastAPI middleware).

---

## File Structure

```
dynamic-labyrinth/
├── orchestrator/          FastAPI container pool manager + nginx writer
│   ├── main.py
│   ├── pool_manager.py
│   ├── nginx_writer.py
│   ├── hmac_utils.py
│   ├── Dockerfile
│   ├── requirements.txt
│   └── tests/
├── cerebrum/              AI decision engine
│   ├── main.py
│   ├── rule_engine.py
│   ├── knowledge_graph.py
│   ├── database.py
│   ├── schemas.py
│   ├── hmac_utils.py
│   ├── default_rules.json
│   ├── Dockerfile
│   ├── requirements.txt
│   └── tests/
├── ingestion/             Event normalization + delivery
│   ├── main.py
│   ├── normalize.py
│   ├── schemas.py
│   ├── hmac_utils.py
│   ├── queue_manager.py
│   ├── file_ingest.py
│   ├── Dockerfile
│   ├── requirements.txt
│   └── tests/
├── dashboard/
│   ├── backend/           FastAPI BFF
│   │   ├── main.py
│   │   ├── Dockerfile
│   │   └── requirements.txt
│   └── frontend/          React + Recharts
│       ├── src/
│       │   ├── App.js
│       │   ├── api.js
│       │   └── pages/
│       ├── Dockerfile
│       ├── nginx.conf
│       └── package.json
├── discovery/             ML anomaly pipeline
│   ├── main.py
│   ├── pipeline.py
│   ├── Dockerfile
│   ├── requirements.txt
│   └── tests/
├── honeytrap/             Honeytrap config files
├── tests/                 Integration tests
│   └── test_integration.py
├── docker-compose.yml
├── .env.example
├── .github/workflows/ci.yml
└── README.md
```
