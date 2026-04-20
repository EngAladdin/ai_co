"""
pipeline.py — Discovery ML pipeline for dynamic-labyrinth.

Steps
-----
1. Load NO_RULE / unmatched events from Cerebrum DB (or events.jsonl).
2. Feature engineering per session.
3. IsolationForest anomaly detection (trained on "normal" sessions).
4. HDBSCAN clustering of detected anomalies.
5. Human-readable cluster summaries + candidate rule suggestions.
6. Output to CSV + JSON (suggestions.jsonl).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CEREBRUM_DB: str = os.environ.get("CEREBRUM_DB_PATH", "/data/cerebrum.db")
OUTPUT_DIR: str = os.environ.get("DISCOVERY_OUTPUT_DIR", "/data/discovery")
CONTAMINATION: float = float(os.environ.get("IF_CONTAMINATION", "0.05"))
N_ESTIMATORS: int = int(os.environ.get("IF_N_ESTIMATORS", "100"))
RANDOM_SEED: int = int(os.environ.get("RANDOM_SEED", "42"))
MIN_CLUSTER_SIZE: int = int(os.environ.get("HDBSCAN_MIN_CLUSTER_SIZE", "3"))
MIN_SAMPLES: int = int(os.environ.get("HDBSCAN_MIN_SAMPLES", "2"))


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def load_sessions_from_db() -> pd.DataFrame:
    """Load all session events from Cerebrum SQLite and aggregate per session."""
    conn = sqlite3.connect(CEREBRUM_DB)
    conn.row_factory = sqlite3.Row
    try:
        sessions_df = pd.read_sql_query(
            "SELECT session_id, source_ip, skill_score, current_level, event_count, "
            "first_seen, last_seen FROM sessions",
            conn,
        )
        events_df = pd.read_sql_query(
            "SELECT session_id, event_type, protocol, destination_port, indicators FROM events",
            conn,
        )
        rule_matches_df = pd.read_sql_query(
            "SELECT session_id, COUNT(*) as rule_match_count FROM rule_matches GROUP BY session_id",
            conn,
        )
    finally:
        conn.close()

    if sessions_df.empty:
        logger.warning("No sessions found in DB — returning empty DataFrame")
        return pd.DataFrame()

    return _build_feature_matrix(sessions_df, events_df, rule_matches_df)


def load_events_from_jsonl(path: str) -> pd.DataFrame:
    """Alternative loader: read events.jsonl and build feature matrix."""
    records: List[Dict] = []
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        records.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    except OSError as exc:
        logger.error("Cannot open %s: %s", path, exc)
        return pd.DataFrame()

    if not records:
        return pd.DataFrame()

    df = pd.DataFrame(records)
    return _aggregate_events(df)


# ---------------------------------------------------------------------------
# Feature engineering
# ---------------------------------------------------------------------------

def _aggregate_events(events_df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate a raw events DataFrame by session_id into feature rows."""
    if events_df.empty or "session_id" not in events_df.columns:
        return pd.DataFrame()

    grp = events_df.groupby("session_id")

    agg = pd.DataFrame()
    agg["event_count"] = grp.size()
    agg["unique_event_types"] = grp["event_type"].nunique() if "event_type" in events_df else 0
    agg["unique_protocols"] = grp["protocol"].nunique() if "protocol" in events_df else 0

    for et in ["authentication_failed", "authentication_success", "command_executed",
               "http_exploit_attempt", "http_scan", "port_scan", "data_exfiltration"]:
        col = f"et_{et}"
        if "event_type" in events_df.columns:
            agg[col] = grp.apply(lambda x, _et=et: (x["event_type"] == _et).sum())
        else:
            agg[col] = 0

    agg = agg.reset_index()
    return agg


def _build_feature_matrix(
    sessions: pd.DataFrame,
    events: pd.DataFrame,
    rule_matches: pd.DataFrame,
) -> pd.DataFrame:
    """Combine session metadata + event aggregations + rule match counts."""

    # --- Time-based features ---
    sessions = sessions.copy()
    sessions["first_seen"] = pd.to_datetime(sessions["first_seen"], utc=True, errors="coerce")
    sessions["last_seen"] = pd.to_datetime(sessions["last_seen"], utc=True, errors="coerce")
    sessions["session_duration_s"] = (
        (sessions["last_seen"] - sessions["first_seen"]).dt.total_seconds().fillna(0)
    )

    # --- Event-type counts ---
    et_counts: Dict[str, pd.Series] = {}
    if not events.empty and "session_id" in events.columns:
        for et in [
            "authentication_failed", "authentication_success", "command_executed",
            "http_exploit_attempt", "http_scan", "port_scan", "data_exfiltration",
            "session_opened", "connection_attempt",
        ]:
            mask = events["event_type"] == et
            grp = events[mask].groupby("session_id").size()
            et_counts[f"cnt_{et}"] = grp

        # Protocol diversity
        proto_grp = events.groupby("session_id")["protocol"].nunique()
        et_counts["unique_protocols"] = proto_grp

        # Unique destination ports
        if "destination_port" in events.columns:
            port_grp = events.groupby("session_id")["destination_port"].nunique()
            et_counts["unique_ports"] = port_grp

        # Indicator richness (count non-null indicators)
        if "indicators" in events.columns:
            def _indicator_count(x):
                total = 0
                for v in x:
                    if isinstance(v, str):
                        try:
                            total += len(json.loads(v))
                        except Exception:
                            total += 1
                    elif isinstance(v, list):
                        total += len(v)
                return total

            ind_grp = events.groupby("session_id")["indicators"].apply(_indicator_count)
            et_counts["indicator_count"] = ind_grp

        # Auth failure / success ratio
        af = et_counts.get("cnt_authentication_failed", pd.Series(dtype=float))
        as_ = et_counts.get("cnt_authentication_success", pd.Series(dtype=float))
        ratio = (af / (as_ + 1)).fillna(0)
        et_counts["auth_fail_ratio"] = ratio

    # --- Merge everything ---
    feat = sessions[["session_id", "source_ip", "skill_score", "current_level",
                      "event_count", "session_duration_s"]].copy()

    for col_name, series in et_counts.items():
        feat = feat.merge(
            series.rename(col_name).reset_index(),
            on="session_id",
            how="left",
        )

    feat = feat.merge(rule_matches, on="session_id", how="left")
    feat = feat.fillna(0)

    return feat


# ---------------------------------------------------------------------------
# IsolationForest anomaly detection
# ---------------------------------------------------------------------------

FEATURE_COLS = [
    "skill_score", "current_level", "event_count", "session_duration_s",
    "cnt_authentication_failed", "cnt_authentication_success", "cnt_command_executed",
    "cnt_http_exploit_attempt", "cnt_http_scan", "cnt_port_scan", "cnt_data_exfiltration",
    "cnt_session_opened", "cnt_connection_attempt",
    "unique_protocols", "unique_ports", "indicator_count",
    "auth_fail_ratio", "rule_match_count",
]


def _get_available_features(df: pd.DataFrame) -> List[str]:
    return [c for c in FEATURE_COLS if c in df.columns]


def fit_isolation_forest(df: pd.DataFrame) -> Tuple[IsolationForest, StandardScaler, np.ndarray]:
    """
    Fit IsolationForest on the feature matrix.
    Returns (model, scaler, anomaly_scores) where lower score = more anomalous.
    """
    feat_cols = _get_available_features(df)
    if not feat_cols:
        raise ValueError("No feature columns available in DataFrame")

    X = df[feat_cols].values.astype(float)

    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    model = IsolationForest(
        n_estimators=N_ESTIMATORS,
        contamination=CONTAMINATION,
        random_state=RANDOM_SEED,
        n_jobs=-1,
    )
    model.fit(X_scaled)

    scores = model.decision_function(X_scaled)   # lower = more anomalous
    predictions = model.predict(X_scaled)         # -1 = anomaly, 1 = normal

    n_anomalies = (predictions == -1).sum()
    logger.info("IsolationForest: %d anomalies detected out of %d sessions", n_anomalies, len(df))

    return model, scaler, scores


# ---------------------------------------------------------------------------
# HDBSCAN clustering
# ---------------------------------------------------------------------------

def cluster_anomalies(df: pd.DataFrame, scores: np.ndarray) -> np.ndarray:
    """
    Cluster anomalous sessions using HDBSCAN.
    Returns cluster labels array (-1 = noise).
    """
    try:
        import hdbscan  # type: ignore
    except ImportError:
        logger.warning("hdbscan not installed; falling back to simple threshold clustering")
        return _fallback_cluster(scores)

    feat_cols = _get_available_features(df)
    anomaly_mask = scores < np.percentile(scores, CONTAMINATION * 100)

    if anomaly_mask.sum() < MIN_CLUSTER_SIZE:
        logger.warning("Too few anomalies (%d) to cluster", anomaly_mask.sum())
        labels = np.full(len(df), -1, dtype=int)
        return labels

    X_anom = df.loc[anomaly_mask, feat_cols].values.astype(float)

    clusterer = hdbscan.HDBSCAN(
        min_cluster_size=MIN_CLUSTER_SIZE,
        min_samples=MIN_SAMPLES,
        metric="euclidean",
    )
    cluster_labels_anom = clusterer.fit_predict(X_anom)

    labels = np.full(len(df), -1, dtype=int)
    anom_indices = np.where(anomaly_mask)[0]
    for i, idx in enumerate(anom_indices):
        labels[idx] = cluster_labels_anom[i]

    n_clusters = len(set(cluster_labels_anom)) - (1 if -1 in cluster_labels_anom else 0)
    logger.info("HDBSCAN: found %d clusters among %d anomalies", n_clusters, anomaly_mask.sum())
    return labels


def _fallback_cluster(scores: np.ndarray) -> np.ndarray:
    """Simple percentile-based 'cluster' when HDBSCAN is unavailable."""
    labels = np.full(len(scores), -1, dtype=int)
    threshold = np.percentile(scores, CONTAMINATION * 100)
    labels[scores < threshold] = 0   # single cluster
    return labels


# ---------------------------------------------------------------------------
# Cluster summarisation + rule suggestion
# ---------------------------------------------------------------------------

def summarise_clusters(
    df: pd.DataFrame,
    labels: np.ndarray,
    scores: np.ndarray,
) -> List[Dict[str, Any]]:
    """
    For each cluster, compute statistics and produce a human-readable summary
    and a candidate rule suggestion.
    """
    df = df.copy()
    df["_cluster"] = labels
    df["_score"] = scores

    summaries: List[Dict[str, Any]] = []
    unique_clusters = sorted(set(labels))

    for cluster_id in unique_clusters:
        if cluster_id == -1:
            continue  # noise

        cluster_df = df[df["_cluster"] == cluster_id]
        feat_cols = _get_available_features(cluster_df)

        means = cluster_df[feat_cols].mean().to_dict()
        top_session = cluster_df.nsmallest(3, "_score")[["session_id", "source_ip", "_score"]].to_dict("records")

        # Identify distinguishing features (highest mean values)
        sorted_feats = sorted(means.items(), key=lambda x: x[1], reverse=True)
        top_feats = [(k, v) for k, v in sorted_feats if v > 0][:5]

        # Human-readable description
        desc_parts = []
        for feat, val in top_feats:
            readable = feat.replace("cnt_", "").replace("_", " ")
            desc_parts.append(f"{readable}: {val:.1f} avg")
        description = ", ".join(desc_parts) if desc_parts else "unusual activity pattern"

        # Candidate rule suggestion
        candidate_rule = _suggest_rule(cluster_id, means, cluster_df)

        summaries.append({
            "cluster_id": cluster_id,
            "size": len(cluster_df),
            "description": f"cluster {cluster_id}: {description}",
            "top_sessions": top_session,
            "feature_means": {k: round(v, 2) for k, v in means.items()},
            "candidate_rule": candidate_rule,
        })

    return summaries


def _suggest_rule(
    cluster_id: int,
    means: Dict[str, float],
    cluster_df: pd.DataFrame,
) -> Dict[str, Any]:
    """Generate a candidate rule JSON based on cluster characteristics."""
    patterns = []
    aggregation = None
    action = "flag"

    if means.get("cnt_authentication_failed", 0) > 3:
        patterns.append({"field": "event_type", "operator": "eq", "value": "authentication_failed"})
        aggregation = {
            "field": "event_type",
            "value": "authentication_failed",
            "count_threshold": max(2, int(means["cnt_authentication_failed"] * 0.6)),
            "window_seconds": 300,
        }
        action = "escalate_to_level_2"

    elif means.get("cnt_http_exploit_attempt", 0) > 1:
        patterns.append({"field": "event_type", "operator": "eq", "value": "http_exploit_attempt"})
        action = "escalate_to_level_2"

    elif means.get("cnt_command_executed", 0) > 0:
        patterns.append({"field": "event_type", "operator": "eq", "value": "command_executed"})
        action = "escalate_to_level_3"

    elif means.get("unique_protocols", 0) > 2:
        action = "flag"

    return {
        "id": f"discovery_cluster_{cluster_id}_{int(datetime.now().timestamp())}",
        "name": f"[DISCOVERY] Cluster {cluster_id} Pattern",
        "description": f"Auto-suggested rule from anomaly cluster {cluster_id} (manual review required)",
        "enabled": False,  # must be manually reviewed before enabling
        "protocols": [],
        "patterns": patterns,
        "aggregation": aggregation,
        "skill_delta": 2,
        "level_threshold": 0,
        "action": action,
    }


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------

def write_outputs(
    df: pd.DataFrame,
    labels: np.ndarray,
    scores: np.ndarray,
    summaries: List[Dict[str, Any]],
) -> Dict[str, str]:
    """Write CSV, anomalies JSON, and suggestions JSONL. Returns paths dict."""
    Path(OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    paths: Dict[str, str] = {}

    # Full feature matrix with cluster labels
    out_df = df.copy()
    out_df["cluster"] = labels
    out_df["anomaly_score"] = scores
    csv_path = os.path.join(OUTPUT_DIR, f"anomalies_{ts}.csv")
    out_df.to_csv(csv_path, index=False)
    paths["csv"] = csv_path
    logger.info("Wrote feature CSV: %s", csv_path)

    # Cluster summaries JSON
    summary_path = os.path.join(OUTPUT_DIR, f"cluster_summaries_{ts}.json")
    with open(summary_path, "w") as fh:
        json.dump(summaries, fh, indent=2, default=str)
    paths["summaries"] = summary_path
    logger.info("Wrote cluster summaries: %s", summary_path)

    # Candidate rules as JSONL (suggestions.jsonl — always overwrite latest)
    suggestions_path = os.path.join(OUTPUT_DIR, "suggestions.jsonl")
    with open(suggestions_path, "w") as fh:
        for s in summaries:
            rule = s.get("candidate_rule")
            if rule:
                fh.write(json.dumps(rule) + "\n")
    paths["suggestions"] = suggestions_path
    logger.info("Wrote %d rule suggestions: %s", len(summaries), suggestions_path)

    return paths


# ---------------------------------------------------------------------------
# Main pipeline entry point
# ---------------------------------------------------------------------------

def run_pipeline(source: str = "db") -> Dict[str, Any]:
    """
    Execute the full discovery pipeline.

    Args:
        source: 'db' (read from Cerebrum SQLite) or path to events.jsonl.

    Returns:
        Dict with paths to output files and summary statistics.
    """
    logger.info("Discovery pipeline starting (source=%s)", source)

    # 1. Load data
    if source == "db":
        df = load_sessions_from_db()
    else:
        df = load_events_from_jsonl(source)

    if df.empty or len(df) < 5:
        logger.warning("Insufficient data for discovery pipeline (%d rows)", len(df))
        return {"ok": False, "reason": "insufficient data", "rows": len(df)}

    logger.info("Loaded %d sessions for analysis", len(df))

    # 2. IsolationForest
    model, scaler, scores = fit_isolation_forest(df)

    # 3. Cluster anomalies
    labels = cluster_anomalies(df, scores)

    # 4. Summarise
    summaries = summarise_clusters(df, labels, scores)

    # 5. Write outputs
    paths = write_outputs(df, labels, scores, summaries)

    n_anomalies = int((scores < np.percentile(scores, CONTAMINATION * 100)).sum())
    n_clusters = len(summaries)

    result = {
        "ok": True,
        "sessions_analysed": len(df),
        "anomalies_detected": n_anomalies,
        "clusters_found": n_clusters,
        "suggestions": len(summaries),
        "output_paths": paths,
        "summaries": summaries,
    }
    logger.info("Discovery pipeline complete: %s", result)
    return result
