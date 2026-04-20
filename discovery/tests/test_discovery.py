"""tests/test_discovery.py — Unit tests for the Discovery ML pipeline."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

os.environ["DISCOVERY_OUTPUT_DIR"] = tempfile.mkdtemp()


def _make_sessions_df(n: int = 30) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    rows = []
    for i in range(n):
        rows.append({
            "session_id": f"src_{i:04d}",
            "source_ip": f"10.0.{i // 256}.{i % 256}",
            "skill_score": int(rng.integers(0, 15)),
            "current_level": int(rng.integers(1, 4)),
            "event_count": int(rng.integers(1, 200)),
            "session_duration_s": float(rng.uniform(1, 3600)),
            "cnt_authentication_failed": int(rng.integers(0, 20)),
            "cnt_authentication_success": int(rng.integers(0, 3)),
            "cnt_command_executed": int(rng.integers(0, 10)),
            "cnt_http_exploit_attempt": int(rng.integers(0, 5)),
            "cnt_http_scan": int(rng.integers(0, 30)),
            "cnt_port_scan": int(rng.integers(0, 5)),
            "cnt_data_exfiltration": int(rng.integers(0, 2)),
            "cnt_session_opened": int(rng.integers(0, 5)),
            "cnt_connection_attempt": int(rng.integers(0, 10)),
            "unique_protocols": int(rng.integers(1, 4)),
            "unique_ports": int(rng.integers(1, 10)),
            "indicator_count": int(rng.integers(0, 50)),
            "auth_fail_ratio": float(rng.uniform(0, 20)),
            "rule_match_count": int(rng.integers(0, 10)),
        })
    return pd.DataFrame(rows)


class TestIsolationForest:

    def test_returns_scores_array(self):
        from pipeline import fit_isolation_forest
        df = _make_sessions_df(30)
        model, scaler, scores = fit_isolation_forest(df)
        assert len(scores) == len(df)
        assert scores.dtype == float

    def test_detects_anomalies(self):
        from pipeline import fit_isolation_forest
        df = _make_sessions_df(50)
        # Inject 3 extreme outliers
        for i in range(3):
            df.loc[len(df)] = {c: 9999 if c not in ("session_id", "source_ip") else f"outlier_{i}"
                               for c in df.columns}
        _, _, scores = fit_isolation_forest(df)
        # Outliers should have lower (more negative) scores
        outlier_scores = scores[-3:]
        normal_scores = scores[:-3]
        assert outlier_scores.mean() < normal_scores.mean()

    def test_no_feature_columns_raises(self):
        from pipeline import fit_isolation_forest
        df = pd.DataFrame({"session_id": ["a", "b"], "source_ip": ["1.2.3.4", "5.6.7.8"]})
        with pytest.raises(ValueError, match="No feature columns"):
            fit_isolation_forest(df)


class TestClustering:

    def test_cluster_anomalies_returns_labels(self):
        from pipeline import cluster_anomalies, fit_isolation_forest
        df = _make_sessions_df(40)
        _, _, scores = fit_isolation_forest(df)
        labels = cluster_anomalies(df, scores)
        assert len(labels) == len(df)
        assert labels.dtype in (int, np.int64, np.int32)

    def test_fallback_cluster(self):
        from pipeline import _fallback_cluster
        scores = np.array([-0.5, -0.4, 0.1, 0.2, 0.3, 0.4, -0.6, 0.5])
        labels = _fallback_cluster(scores)
        assert len(labels) == len(scores)
        assert -1 in labels or 0 in labels


class TestSummarisation:

    def test_summaries_produced(self):
        from pipeline import cluster_anomalies, fit_isolation_forest, summarise_clusters
        df = _make_sessions_df(30)
        _, _, scores = fit_isolation_forest(df)
        labels = cluster_anomalies(df, scores)
        summaries = summarise_clusters(df, labels, scores)
        assert isinstance(summaries, list)

    def test_candidate_rule_structure(self):
        from pipeline import _suggest_rule
        means = {
            "cnt_authentication_failed": 8.0,
            "cnt_http_exploit_attempt": 0.0,
            "cnt_command_executed": 0.0,
            "unique_protocols": 1.0,
        }
        rule = _suggest_rule(0, means, pd.DataFrame())
        assert "id" in rule
        assert "action" in rule
        assert rule["enabled"] is False   # must require manual review
        assert "patterns" in rule

    def test_rule_suggests_escalation_for_brute_force(self):
        from pipeline import _suggest_rule
        means = {"cnt_authentication_failed": 15.0, "cnt_http_exploit_attempt": 0.0,
                 "cnt_command_executed": 0.0, "unique_protocols": 1.0}
        rule = _suggest_rule(1, means, pd.DataFrame())
        assert rule["action"] in ("escalate_to_level_2", "escalate_to_level_3")


class TestOutputWriters:

    def test_write_outputs_creates_files(self, tmp_path):
        from pipeline import write_outputs, fit_isolation_forest, cluster_anomalies, summarise_clusters
        import pipeline as pl
        pl.OUTPUT_DIR = str(tmp_path)

        df = _make_sessions_df(20)
        _, _, scores = fit_isolation_forest(df)
        labels = cluster_anomalies(df, scores)
        summaries = summarise_clusters(df, labels, scores)
        paths = write_outputs(df, labels, scores, summaries)

        assert Path(paths["csv"]).exists()
        assert Path(paths["summaries"]).exists()
        assert Path(paths["suggestions"]).exists()

    def test_suggestions_jsonl_parseable(self, tmp_path):
        from pipeline import write_outputs, fit_isolation_forest, cluster_anomalies, summarise_clusters
        import pipeline as pl
        pl.OUTPUT_DIR = str(tmp_path)

        df = _make_sessions_df(20)
        _, _, scores = fit_isolation_forest(df)
        labels = cluster_anomalies(df, scores)
        summaries = summarise_clusters(df, labels, scores)
        paths = write_outputs(df, labels, scores, summaries)

        with open(paths["suggestions"]) as fh:
            for line in fh:
                if line.strip():
                    obj = json.loads(line)
                    assert "id" in obj
                    assert "action" in obj


class TestJSONLLoader:

    def test_load_events_from_jsonl(self, tmp_path):
        from pipeline import load_events_from_jsonl
        events = [
            {"session_id": "src_a", "event_type": "authentication_failed", "protocol": "ssh",
             "source_ip": "1.2.3.4", "destination_port": 22, "indicators": ["user:root"]},
            {"session_id": "src_a", "event_type": "authentication_failed", "protocol": "ssh",
             "source_ip": "1.2.3.4", "destination_port": 22, "indicators": []},
            {"session_id": "src_b", "event_type": "http_scan", "protocol": "http",
             "source_ip": "5.6.7.8", "destination_port": 80, "indicators": []},
        ]
        p = tmp_path / "events.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in events))
        df = load_events_from_jsonl(str(p))
        assert not df.empty
        assert len(df) == 2  # 2 unique sessions

    def test_empty_jsonl(self, tmp_path):
        from pipeline import load_events_from_jsonl
        p = tmp_path / "empty.jsonl"
        p.write_text("")
        df = load_events_from_jsonl(str(p))
        assert df.empty

    def test_malformed_jsonl_skipped(self, tmp_path):
        from pipeline import load_events_from_jsonl
        p = tmp_path / "bad.jsonl"
        p.write_text('{"session_id":"a","event_type":"http_scan","protocol":"http","source_ip":"1.2.3.4"}\nnot json\n')
        df = load_events_from_jsonl(str(p))  # must not raise


class TestHTTPEndpoints:

    @pytest.fixture
    def client(self):
        from main import app
        from fastapi.testclient import TestClient
        with TestClient(app) as c:
            yield c

    def test_healthz(self, client):
        r = client.get("/healthz")
        assert r.status_code == 200

    def test_suggestions_empty(self, client):
        r = client.get("/suggestions")
        assert r.status_code == 200
        assert "suggestions" in r.json()

    def test_status(self, client):
        r = client.get("/status")
        assert r.status_code == 200
        assert "running" in r.json()

    def test_run_trigger(self, client):
        r = client.post("/run", json={"source": "db"})
        assert r.status_code == 200
        assert r.json()["ok"] in (True, False)
