"""
tests/test_integration.py — End-to-end integration test.

Simulates the full attack pipeline without Docker:
  Ingestion (normalize) → Cerebrum (evaluate) → Orchestrator (assign)

Attack scenarios
----------------
1. SSH brute force (6 auth failures → escalate_to_level_2)
2. SSH successful auth (→ escalate_to_level_3)
3. HTTP exploit repeated (5 attempts → escalate_to_level_3)
4. Low-volume scan (below threshold → no escalation)
5. Multi-protocol attacker (→ escalate_to_level_2)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ── Bootstrap service paths ──────────────────────────────────────────────────
BASE = os.path.dirname(os.path.dirname(__file__))
for svc in ["ingestion", "cerebrum", "orchestrator"]:
    sys.path.insert(0, os.path.join(BASE, svc))

# Use temp DBs
_tmp_cerebrum = tempfile.NamedTemporaryFile(suffix="_cerebrum.db", delete=False)
_tmp_orch = tempfile.NamedTemporaryFile(suffix="_orch.db", delete=False)
os.environ["CEREBRUM_DB_PATH"] = _tmp_cerebrum.name
os.environ["ORCHESTRATOR_DB_PATH"] = _tmp_orch.name
os.environ["HMAC_SECRET"] = "integration-test-secret"
os.environ["ORCHESTRATOR_URL"] = "http://mock-orchestrator:8000"

# ── Import after env vars set ────────────────────────────────────────────────
from normalize import normalize
from schemas import IncomingEvent

import cerebrum.database as cdb
import cerebrum.rule_engine as re_mod
import cerebrum.knowledge_graph as kg_mod

import orchestrator.pool_manager as pm_mod


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module", autouse=True)
def setup_all():
    """Initialise both DBs and seed rules + pool once for all tests."""
    cdb.init_db()
    re_mod.seed_default_rules(os.path.join(BASE, "cerebrum", "default_rules.json"))
    re_mod.load_rules_from_db()

    pm_mod.init_db()
    pm_mod.seed_pool()
    yield


def _make_raw(
    event_type: str,
    protocol: str,
    source_ip: str,
    username: str = "root",
    url: str = "",
    timestamp: str = None,
) -> Dict[str, Any]:
    return {
        "type": event_type,
        "src-ip": source_ip,
        "protocol": protocol,
        "start_time": timestamp or datetime.now(timezone.utc).isoformat(),
        "username": username,
        "url": url,
    }


def _ingest_and_evaluate(raw_events: List[Dict], session_id_override: str = None) -> List:
    """Normalize events and run cerebrum evaluation. Returns all decisions."""
    all_decisions = []
    for raw in raw_events:
        event = normalize(raw, source="file")
        assert event is not None, f"Normalization failed for {raw}"

        if session_id_override:
            # patch session_id for deterministic testing
            event = IncomingEvent(**{**event.model_dump(), "session_id": session_id_override})

        # Store in cerebrum DB
        re_mod._store_event_direct(event)
        re_mod.get_or_create_session(event)
        re_mod.increment_event_count(event.session_id, event.timestamp.isoformat())

        # KG
        kg_mod.record_event(event)

        # Evaluate
        decisions = re_mod.evaluate(event.session_id, event)
        all_decisions.extend(decisions)

    return all_decisions


# ---------------------------------------------------------------------------
# Scenario 1: SSH Brute Force
# ---------------------------------------------------------------------------

class TestSSHBruteForce:

    def test_five_failures_triggers_escalation(self):
        sid = "int_src_bf01"
        raw_events = [
            _make_raw("authentication_failed", "ssh", "10.1.1.1")
            for _ in range(6)
        ]
        decisions = _ingest_and_evaluate(raw_events, session_id_override=sid)

        escalations = [d for d in decisions if "escalate" in d.action]
        assert len(escalations) >= 1, "Expected at least one escalation for 6 SSH auth failures"

        actions = {d.action for d in escalations}
        assert "escalate_to_level_2" in actions or "escalate_to_level_3" in actions

    def test_four_failures_no_escalation(self):
        """4 failures below threshold — no escalation expected."""
        sid = "int_src_bf02"
        raw_events = [
            _make_raw("authentication_failed", "ssh", "10.1.1.2")
            for _ in range(4)
        ]
        decisions = _ingest_and_evaluate(raw_events, session_id_override=sid)
        escalations = [d for d in decisions if d.action in ("escalate_to_level_2", "escalate_to_level_3")
                       and d.rule_id == "ssh_brute_force"]
        assert len(escalations) == 0

    def test_skill_score_increases(self):
        sid = "int_src_bf03"
        raw_events = [
            _make_raw("authentication_failed", "ssh", "10.1.1.3")
            for _ in range(6)
        ]
        _ingest_and_evaluate(raw_events, session_id_override=sid)

        from cerebrum.database import db_cursor
        with db_cursor() as cur:
            cur.execute("SELECT skill_score FROM sessions WHERE session_id = ?", (sid,))
            row = cur.fetchone()
        assert row is not None
        assert row["skill_score"] > 0


# ---------------------------------------------------------------------------
# Scenario 2: SSH Successful Auth
# ---------------------------------------------------------------------------

class TestSSHSuccessfulAuth:

    def test_successful_auth_escalates_to_level3(self):
        sid = "int_src_auth01"
        raw = _make_raw("authentication_success", "ssh", "10.1.2.1")
        decisions = _ingest_and_evaluate([raw], session_id_override=sid)
        actions = [d.action for d in decisions]
        assert "escalate_to_level_3" in actions, f"Expected level 3 escalation; got {actions}"

    def test_explanation_recorded(self):
        sid = "int_src_auth02"
        raw = _make_raw("authentication_success", "ssh", "10.1.2.2")
        decisions = _ingest_and_evaluate([raw], session_id_override=sid)
        for d in decisions:
            assert d.explanation, "Explanation must not be empty"
            assert d.rule_id, "Rule ID must be set"


# ---------------------------------------------------------------------------
# Scenario 3: HTTP Exploit Repeated
# ---------------------------------------------------------------------------

class TestHTTPExploit:

    def test_single_exploit_flags(self):
        sid = "int_src_http01"
        raw = _make_raw("http_exploit_attempt", "http", "10.1.3.1", url="/admin?id=1' OR 1=1")
        decisions = _ingest_and_evaluate([raw], session_id_override=sid)
        assert any(d.rule_id == "http_exploit_attempt" for d in decisions)

    def test_five_exploits_escalates_to_level3(self):
        sid = "int_src_http02"
        raws = [
            _make_raw("http_exploit_attempt", "http", "10.1.3.2", url=f"/shell?cmd=ls{i}")
            for i in range(5)
        ]
        decisions = _ingest_and_evaluate(raws, session_id_override=sid)
        level3 = [d for d in decisions if d.action == "escalate_to_level_3"]
        assert len(level3) >= 1, "5 exploit attempts should trigger level 3"

    def test_http_scan_escalates_at_threshold(self):
        sid = "int_src_http03"
        raws = [_make_raw("http_scan", "http", "10.1.3.3") for _ in range(10)]
        decisions = _ingest_and_evaluate(raws, session_id_override=sid)
        actions = [d.action for d in decisions]
        assert "escalate_to_level_2" in actions or "escalate_to_level_3" in actions


# ---------------------------------------------------------------------------
# Scenario 4: Data Exfiltration (immediate level-3)
# ---------------------------------------------------------------------------

class TestDataExfiltration:

    def test_exfil_escalates_immediately(self):
        sid = "int_src_exfil01"
        raw = _make_raw("data_exfiltration", "http", "10.1.4.1")
        decisions = _ingest_and_evaluate([raw], session_id_override=sid)
        assert any(d.action == "escalate_to_level_3" for d in decisions)


# ---------------------------------------------------------------------------
# Scenario 5: Orchestrator container assignment
# ---------------------------------------------------------------------------

class TestOrchestratorAssignment:

    def test_level2_assignment_returns_container(self):
        container = pm_mod.assign("int_orch_sess_01", level=2)
        assert container is not None
        assert container["level"] == 2
        assert "host" in container

    def test_level3_assignment_returns_container(self):
        container = pm_mod.assign("int_orch_sess_02", level=3)
        assert container["level"] == 3

    def test_release_frees_slot(self):
        pm_mod.assign("int_orch_sess_03", level=1)
        before = pm_mod.get_pool_status()
        l1_before = next(p for p in before["pools"] if p["level"] == 1)
        pm_mod.release("int_orch_sess_03")
        after = pm_mod.get_pool_status()
        l1_after = next(p for p in after["pools"] if p["level"] == 1)
        assert l1_after.get("idle", 0) >= l1_before.get("idle", 0)

    def test_pool_has_all_levels(self):
        status = pm_mod.get_pool_status()
        levels = {p["level"] for p in status["pools"]}
        assert {1, 2, 3} == levels


# ---------------------------------------------------------------------------
# Scenario 6: Knowledge Graph population
# ---------------------------------------------------------------------------

class TestKnowledgeGraphIntegration:

    def test_kg_triples_created_after_events(self):
        sid = "int_kg_sess_01"
        raws = [_make_raw("authentication_failed", "ssh", "10.5.5.5") for _ in range(3)]
        _ingest_and_evaluate(raws, session_id_override=sid)

        triples = kg_mod.get_session_triples(sid)
        assert len(triples) > 0
        rels = {t.rel for t in triples}
        assert "has_event" in rels
        assert "originates_from" in rels

    def test_rule_match_creates_kg_edge(self):
        sid = "int_kg_sess_02"
        # Trigger ssh_successful_auth which fires without aggregation
        raw = _make_raw("authentication_success", "ssh", "10.5.5.6")
        decisions = _ingest_and_evaluate([raw], session_id_override=sid)

        rules = re_mod.get_rules()
        event = normalize(raw, source="file")
        for d in decisions:
            rule = rules.get(d.rule_id)
            if rule and event:
                kg_mod.record_rule_match(
                    IncomingEvent(**{**event.model_dump(), "session_id": sid}),
                    rule,
                )

        triples = kg_mod.get_session_triples(sid)
        rels = {t.rel for t in triples}
        assert "triggered_decision" in rels or "matches_rule" in rels


# ---------------------------------------------------------------------------
# Scenario 7: Full pipeline curl simulation
# ---------------------------------------------------------------------------

class TestCurlSimulation:
    """
    Simulates the curl commands from the runbook and verifies expected outputs.
    """

    def test_simulated_attack_flow_prints(self, capsys):
        """Run a complete attack sequence and verify decision explanations."""
        sid = "int_curl_sess_01"
        attack_events = (
            [_make_raw("authentication_failed", "ssh", "203.0.113.10") for _ in range(6)] +
            [_make_raw("authentication_success", "ssh", "203.0.113.10")] +
            [_make_raw("command_executed", "ssh", "203.0.113.10")]
        )

        all_decisions = _ingest_and_evaluate(attack_events, session_id_override=sid)

        print("\n=== ATTACK SIMULATION RESULTS ===")
        for d in all_decisions:
            print(f"  [{d.rule_id}] action={d.action} score={d.skill_score_after}")
            print(f"    → {d.explanation[:120]}")

        actions = {d.action for d in all_decisions}
        assert "escalate_to_level_3" in actions, "Complete attack should reach level 3"

        # Verify KG was populated
        triples = kg_mod.get_session_triples(sid)
        assert len(triples) >= 5, f"Expected rich KG, got {len(triples)} triples"

        captured = capsys.readouterr()
        assert "ATTACK SIMULATION RESULTS" in captured.out
