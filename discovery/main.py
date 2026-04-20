"""
main.py — Discovery service API (FastAPI).

Endpoints
---------
POST /run          Trigger the ML pipeline (async)
GET  /suggestions  Return latest candidate rule suggestions
GET  /status       Last pipeline run status
GET  /results      Latest anomaly CSV as JSON
GET  /healthz      Liveness probe
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("discovery")

OUTPUT_DIR: str = os.environ.get("DISCOVERY_OUTPUT_DIR", "/data/discovery")
SUGGESTIONS_PATH: str = os.path.join(OUTPUT_DIR, "suggestions.jsonl")

_last_run: Dict[str, Any] = {}
_running: bool = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    Path(OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
    logger.info("Discovery service ready")
    yield


app = FastAPI(
    title="dynamic-labyrinth Discovery",
    version="1.0.0",
    description="ML anomaly detection and rule suggestion pipeline.",
    lifespan=lifespan,
)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


class RunRequest(BaseModel):
    source: str = "db"   # 'db' or path to events.jsonl


def _run_sync(source: str) -> None:
    global _last_run, _running
    _running = True
    try:
        from pipeline import run_pipeline
        result = run_pipeline(source=source)
        _last_run = result
    except Exception as exc:
        logger.exception("Pipeline error: %s", exc)
        _last_run = {"ok": False, "error": str(exc)}
    finally:
        _running = False


@app.post("/run")
async def run_pipeline_endpoint(body: RunRequest, background_tasks: BackgroundTasks) -> Dict[str, Any]:
    global _running
    if _running:
        return {"ok": False, "message": "Pipeline already running"}
    background_tasks.add_task(_run_sync, body.source)
    return {"ok": True, "message": "Pipeline started in background", "source": body.source}


@app.get("/suggestions")
async def get_suggestions() -> Dict[str, Any]:
    suggestions: List[Dict] = []
    try:
        with open(SUGGESTIONS_PATH) as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        suggestions.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    except FileNotFoundError:
        pass
    return {"suggestions": suggestions, "total": len(suggestions)}


@app.get("/status")
async def status() -> Dict[str, Any]:
    return {
        "running": _running,
        "last_run": _last_run,
    }


@app.get("/results/latest/csv")
async def latest_csv() -> FileResponse:
    files = sorted(Path(OUTPUT_DIR).glob("anomalies_*.csv"), reverse=True)
    if not files:
        raise HTTPException(status_code=404, detail="No results yet — run the pipeline first")
    return FileResponse(str(files[0]), media_type="text/csv", filename=files[0].name)


@app.get("/results/latest/summaries")
async def latest_summaries() -> Dict[str, Any]:
    files = sorted(Path(OUTPUT_DIR).glob("cluster_summaries_*.json"), reverse=True)
    if not files:
        raise HTTPException(status_code=404, detail="No results yet")
    with open(files[0]) as fh:
        data = json.load(fh)
    return {"summaries": data, "source_file": files[0].name}


@app.get("/healthz")
async def health() -> Dict[str, Any]:
    return {"status": "ok", "running": _running}


@app.get("/")
async def root():
    return {"service": "dynamic-labyrinth discovery", "version": "1.0.0"}
