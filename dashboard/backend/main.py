"""
main.py — Dashboard backend (FastAPI).

Acts as a BFF (Backend for Frontend): proxies reads from Cerebrum and
Orchestrator, provides auth-protected REST endpoints for the React UI,
and supports CSV/JSON export.

Endpoints
---------
POST /auth/login                    Get a session token
GET  /api/sessions                  List sessions
GET  /api/sessions/{id}             Session details
GET  /api/sessions/{id}/events      Session events timeline
GET  /api/sessions/{id}/explain     Explanation from Cerebrum
GET  /api/sessions/{id}/kg          KG triples for session
GET  /api/decisions                 Recent decisions
GET  /api/rules                     List rules (proxy to Cerebrum)
POST /api/rules                     Create rule
PUT  /api/rules/{id}                Update rule
DELETE /api/rules/{id}              Disable rule
GET  /api/metrics                   Aggregated metrics
GET  /api/export/sessions.csv       Export sessions as CSV
GET  /api/export/decisions.json     Export decisions as JSON
GET  /healthz                       Liveness
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import secrets
import time
from typing import Any, Dict, List, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("dashboard.backend")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

CEREBRUM_URL: str = os.environ.get("CEREBRUM_URL", "http://cerebrum:8001")
ORCHESTRATOR_URL: str = os.environ.get("ORCHESTRATOR_URL", "http://orchestrator:8000")
DISCOVERY_URL: str = os.environ.get("DISCOVERY_URL", "http://discovery:8004")
DASHBOARD_SECRET: str = os.environ.get("DASHBOARD_SECRET", "dashboard-secret-change-me")
TOKEN_TTL: int = int(os.environ.get("TOKEN_TTL_SECONDS", str(3600 * 8)))

# ---------------------------------------------------------------------------
# Simple in-memory token store
# ---------------------------------------------------------------------------

_active_tokens: Dict[str, float] = {}  # token → expiry timestamp


def _issue_token() -> str:
    token = secrets.token_urlsafe(32)
    _active_tokens[token] = time.time() + TOKEN_TTL
    return token


def _validate_token(token: str) -> bool:
    expiry = _active_tokens.get(token)
    if expiry is None:
        return False
    if time.time() > expiry:
        del _active_tokens[token]
        return False
    return True


# ---------------------------------------------------------------------------
# Auth dependency
# ---------------------------------------------------------------------------

bearer = HTTPBearer(auto_error=False)


def require_auth(credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> None:
    if credentials is None or not _validate_token(credentials.credentials):
        raise HTTPException(status_code=401, detail="Invalid or expired token")


# ---------------------------------------------------------------------------
# HTTP proxy helper
# ---------------------------------------------------------------------------

async def _proxy_get(url: str, params: dict = None) -> Any:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=exc.response.status_code, detail=str(exc))
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail=f"Upstream unreachable: {exc}")


async def _proxy_post(url: str, body: dict) -> Any:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=body)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=exc.response.status_code, detail=str(exc))
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail=f"Upstream unreachable: {exc}")


async def _proxy_put(url: str, body: dict) -> Any:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.put(url, json=body)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=exc.response.status_code, detail=str(exc))
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail=f"Upstream unreachable: {exc}")


async def _proxy_delete(url: str) -> Any:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.delete(url)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=exc.response.status_code, detail=str(exc))
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail=f"Upstream unreachable: {exc}")


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="dynamic-labyrinth Dashboard API",
    version="1.0.0",
    description="BFF for the React dashboard.",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    token: str
    expires_in: int


@app.post("/auth/login", response_model=LoginResponse)
async def login(body: LoginRequest) -> LoginResponse:
    if body.username != os.environ.get("DASHBOARD_USER", "admin") or \
       body.password != os.environ.get("DASHBOARD_PASS", "admin"):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = _issue_token()
    logger.info("Login: user=%s", body.username)
    return LoginResponse(token=token, expires_in=TOKEN_TTL)


@app.post("/auth/logout")
async def logout(credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> Dict:
    if credentials and credentials.credentials in _active_tokens:
        del _active_tokens[credentials.credentials]
    return {"ok": True}


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

@app.get("/api/sessions", dependencies=[Depends(require_auth)])
async def list_sessions(
    limit: int = Query(50, le=500),
    offset: int = Query(0, ge=0),
    min_score: int = Query(0, ge=0),
    level: Optional[int] = Query(None),
) -> Any:
    params = {"limit": limit, "offset": offset, "min_score": min_score}
    if level is not None:
        params["level"] = level
    return await _proxy_get(f"{CEREBRUM_URL}/sessions", params=params)


@app.get("/api/sessions/{session_id}", dependencies=[Depends(require_auth)])
async def get_session(session_id: str) -> Any:
    return await _proxy_get(f"{CEREBRUM_URL}/sessions/{session_id}")


@app.get("/api/sessions/{session_id}/events", dependencies=[Depends(require_auth)])
async def get_session_events(
    session_id: str,
    limit: int = Query(200, le=1000),
) -> Any:
    # Read directly from Cerebrum DB via a custom endpoint we need to add, or
    # fall back to the explain endpoint which includes event context.
    # Here we proxy decisions + explain endpoint data.
    explain = await _proxy_get(f"{CEREBRUM_URL}/explain/{session_id}")
    return {
        "session_id": session_id,
        "events": explain.get("rule_matches", []),
        "timeline_source": "rule_matches",
    }


@app.get("/api/sessions/{session_id}/explain", dependencies=[Depends(require_auth)])
async def get_explain(session_id: str) -> Any:
    return await _proxy_get(f"{CEREBRUM_URL}/explain/{session_id}")


@app.get("/api/sessions/{session_id}/kg", dependencies=[Depends(require_auth)])
async def get_session_kg(session_id: str) -> Any:
    return await _proxy_get(f"{CEREBRUM_URL}/kg/{session_id}")


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------

@app.get("/api/decisions", dependencies=[Depends(require_auth)])
async def list_decisions(
    limit: int = Query(50, le=500),
    session_id: Optional[str] = Query(None),
) -> Any:
    params: Dict[str, Any] = {"limit": limit}
    if session_id:
        params["session_id"] = session_id
    return await _proxy_get(f"{CEREBRUM_URL}/decisions", params=params)


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

@app.get("/api/rules", dependencies=[Depends(require_auth)])
async def list_rules(enabled_only: bool = Query(False)) -> Any:
    return await _proxy_get(f"{CEREBRUM_URL}/rules", params={"enabled_only": str(enabled_only).lower()})


@app.post("/api/rules", dependencies=[Depends(require_auth)])
async def create_rule(body: Dict[str, Any]) -> Any:
    return await _proxy_post(f"{CEREBRUM_URL}/rules", body)


@app.put("/api/rules/{rule_id}", dependencies=[Depends(require_auth)])
async def update_rule(rule_id: str, body: Dict[str, Any]) -> Any:
    return await _proxy_put(f"{CEREBRUM_URL}/rules/{rule_id}", body)


@app.delete("/api/rules/{rule_id}", dependencies=[Depends(require_auth)])
async def delete_rule(rule_id: str) -> Any:
    return await _proxy_delete(f"{CEREBRUM_URL}/rules/{rule_id}")


# ---------------------------------------------------------------------------
# Metrics (aggregated)
# ---------------------------------------------------------------------------

@app.get("/api/metrics", dependencies=[Depends(require_auth)])
async def metrics() -> Dict[str, Any]:
    try:
        cerebrum_health = await _proxy_get(f"{CEREBRUM_URL}/healthz")
    except Exception:
        cerebrum_health = {}
    try:
        orchestrator_health = await _proxy_get(f"{ORCHESTRATOR_URL}/healthz")
    except Exception:
        orchestrator_health = {}
    try:
        pools = await _proxy_get(f"{ORCHESTRATOR_URL}/pools")
    except Exception:
        pools = {}
    try:
        decisions = await _proxy_get(f"{CEREBRUM_URL}/decisions", params={"limit": 500})
    except Exception:
        decisions = {}
    try:
        sessions_data = await _proxy_get(f"{CEREBRUM_URL}/sessions", params={"limit": 500})
    except Exception:
        sessions_data = {}

    sessions = sessions_data.get("sessions", [])
    decision_list = decisions.get("decisions", [])

    # Action breakdown
    action_counts: Dict[str, int] = {}
    for d in decision_list:
        a = d.get("action", "unknown")
        action_counts[a] = action_counts.get(a, 0) + 1

    # Avg skill score
    avg_score = (
        sum(s.get("skill_score", 0) for s in sessions) / len(sessions)
        if sessions else 0
    )

    return {
        "cerebrum": cerebrum_health,
        "orchestrator": orchestrator_health,
        "pools": pools,
        "sessions": {
            "total": sessions_data.get("total", 0),
            "avg_skill_score": round(avg_score, 2),
            "by_level": {
                str(lv): sum(1 for s in sessions if s.get("current_level") == lv)
                for lv in [1, 2, 3]
            },
        },
        "decisions": {
            "total": len(decision_list),
            "by_action": action_counts,
        },
    }


# ---------------------------------------------------------------------------
# Pools (proxy)
# ---------------------------------------------------------------------------

@app.get("/api/pools", dependencies=[Depends(require_auth)])
async def get_pools() -> Any:
    return await _proxy_get(f"{ORCHESTRATOR_URL}/pools")


# ---------------------------------------------------------------------------
# Suggestions from Discovery
# ---------------------------------------------------------------------------

@app.get("/api/suggestions", dependencies=[Depends(require_auth)])
async def get_suggestions() -> Any:
    return await _proxy_get(f"{DISCOVERY_URL}/suggestions")


# ---------------------------------------------------------------------------
# Export endpoints
# ---------------------------------------------------------------------------

@app.get("/api/export/sessions.csv", dependencies=[Depends(require_auth)])
async def export_sessions_csv() -> StreamingResponse:
    data = await _proxy_get(f"{CEREBRUM_URL}/sessions", params={"limit": 10000})
    sessions = data.get("sessions", [])

    if not sessions:
        raise HTTPException(status_code=404, detail="No sessions to export")

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=sessions[0].keys(), extrasaction="ignore")
    writer.writeheader()
    writer.writerows(sessions)

    output.seek(0)
    return StreamingResponse(
        iter([output.read()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sessions.csv"},
    )


@app.get("/api/export/decisions.json", dependencies=[Depends(require_auth)])
async def export_decisions_json() -> StreamingResponse:
    data = await _proxy_get(f"{CEREBRUM_URL}/decisions", params={"limit": 10000})
    content = json.dumps(data, indent=2, default=str)
    return StreamingResponse(
        iter([content]),
        media_type="application/json",
        headers={"Content-Disposition": "attachment; filename=decisions.json"},
    )


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/healthz")
async def health() -> Dict[str, Any]:
    return {"status": "ok", "service": "dashboard-backend"}


@app.get("/")
async def root():
    return {"service": "dynamic-labyrinth dashboard-backend", "version": "1.0.0"}
