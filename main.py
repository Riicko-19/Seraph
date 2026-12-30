"""The API the Procfile has claimed since the first deploy. It serves rows.

`api_backend.py`, which this replaces, served fourteen endpoints of constants:
`{"sources": 10, "obligations": 7, "accuracy": 73}`, a `SOURCES` list with
hand-typed `last_fetch` timestamps from November, and `import random` that was
never called. It ran, and the dashboard looked alive, which is why nobody
noticed there was no backend.

Three rules shape what is below.

* **A route handler is a call and a return.** Every number comes from a `Store`
  read model (`seraphs/db.py`). Nothing is computed here, so nothing can be
  computed differently here than it is anywhere else.

* **Zero is a measurement; a constant is not.** No endpoint has a floor, a
  default, or an "if empty, show something nicer" branch. Against an empty
  database the dashboard reads zero, because that is what is true.

* **What no longer exists says so, in the status line.** Endpoints for deleted
  agents return `410 Gone`; endpoints for agents that were never wired to
  anything return `501 Not Implemented`. Both carry a JSON body explaining
  which and why. They are NOT 200s with zeroes: a zero from a working system
  and a zero from a system that is not there are different facts, and the whole
  point of this rescue is that the dashboard stopped being able to tell them
  apart.

Readiness is deliberately not liveness. `/health` answers "is this process
running", `/ready` answers "can it serve correct data" -- which needs the
database open AND the schema at head. A single endpoint that conflates them
fails during a migration, the platform restarts the process mid-migration, and
the restart loop is worse than the deploy.

    uvicorn main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import os
import secrets
from contextlib import asynccontextmanager
from typing import Annotated, Any, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from seraphs import metrics as prom
from seraphs.db import Store

load_dotenv()

# =============================================================================
# What actually exists
# =============================================================================
#
# The frontend has twelve agent pages. Four of those agents run; three were
# deleted in phase 0 for simulating their own output; five are on disk and
# wired to nothing. This map is the machine-readable version of that, served
# from /api/health so a client never has to guess.
#
#   operational      -- runs in seraphs/pipeline.py on every run
#   not_implemented  -- code exists, nothing calls it, no output is produced
#   removed          -- deleted; it returned fabricated results

AGENTS: dict[str, dict[str, str]] = {
    "agent_1": {"name": "Discovery & Ingestion", "status": "operational", "stage": "ingest"},
    "agent_2": {"name": "Authenticity Oracle", "status": "operational", "stage": "auth"},
    "agent_3": {"name": "Diff & Change Classifier", "status": "operational", "stage": "diff"},
    "agent_4": {"name": "Legal Intelligence LLM", "status": "operational", "stage": "extract"},
    "agent_5": {"name": "MAAD Adversarial Debate", "status": "removed",
                "note": "deleted: simulate_maad_llm() seeded random from an MD5 of the prompt"},
    "agent_6": {"name": "Knowledge Graph", "status": "not_implemented",
                "note": "on disk, not wired into the pipeline; produces no output"},
    "agent_7": {"name": "Oracle API", "status": "not_implemented",
                "note": "on disk, not wired into the pipeline; produces no output"},
    "agent_8": {"name": "Remediation Engine", "status": "not_implemented",
                "note": "on disk, not wired into the pipeline; produces no output"},
    "agent_9": {"name": "Blockchain Anchor", "status": "removed",
                "note": "deleted: returned an invented Cardano tx hash and a cardanoscan URL"},
    "agent_10": {"name": "Workflow UI", "status": "not_implemented",
                 "note": "its API was a second mock reading JSON files that do not exist"},
    "agent_11": {"name": "AgentOps Monitor", "status": "not_implemented",
                 "note": "on disk, not wired; real metrics are at /metrics"},
    "agent_12": {"name": "Orchestrator", "status": "removed",
                 "note": "deleted: every stage was `await asyncio.sleep(0.1); return success`. "
                         "seraphs/pipeline.py does the work"},
}

# Endpoints `api_backend.py` served for agents that are gone or were never
# wired. They are kept as explicit non-2xx answers rather than deleted: a 404
# is ambiguous (wrong path? not deployed yet?), while 410/501 with a body says
# exactly what happened to a caller that has this URL saved.
RETIRED: dict[str, str] = {
    "/api/debates": "agent_5",
    "/api/blockchain/latest": "agent_9",
    "/api/orchestrator": "agent_12",
    "/api/graph/query": "agent_6",
    "/api/enrichment": "agent_7",
    "/api/remediation": "agent_8",
    "/api/workflows": "agent_10",
    "/api/monitoring": "agent_11",
}

RETIRED_CODE = {"removed": 410, "not_implemented": 501}


def cors_origins() -> list[str]:
    """Allowed origins, from `SERAPHS_CORS_ORIGINS` (comma-separated).

    `api_backend.py` hardcoded `http://localhost:3000`, so the deployed
    frontend could not have reached the deployed backend even if one had
    existed. The default keeps local development working; a deployment sets the
    variable to its own origin. `*` is honoured but must be asked for -- with
    `allow_credentials=True` browsers reject it, so credentials are switched
    off in that case rather than shipping a config that silently fails.
    """
    raw = os.getenv("SERAPHS_CORS_ORIGINS", "http://localhost:3000,http://localhost:5173")
    return [o.strip() for o in raw.split(",") if o.strip()]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """One Store for the process.

    `create=False` on purpose: the API does not create its own schema.
    `alembic upgrade head` does, and /ready reports whether that has happened.
    An app that quietly `create_all()`s on boot can never fail readiness, which
    makes the check worthless -- and hides a half-migrated database instead of
    refusing traffic against one.
    """
    app.state.store = Store(create=False)
    scheduler = None
    if os.getenv("ENABLE_SCHEDULER", "").lower() == "true":
        # In this process because the database is SQLite on a disk only one
        # service can mount, so a separate worker could not reach it. Needs
        # exactly one web worker, or every job runs once per worker.
        from apscheduler.schedulers.background import BackgroundScheduler

        from utils.scheduler import JOB_DEFAULTS, ComplianceScheduler

        scheduler = ComplianceScheduler(scheduler=BackgroundScheduler(job_defaults=JOB_DEFAULTS))
        scheduler.start()
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.stop(wait=False)
        app.state.store.close()


app = FastAPI(title="Seraphs API", version="4.0", lifespan=lifespan)

_origins = cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials="*" not in _origins,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


def store() -> Store:
    return app.state.store


# SQLite reads LIMIT -1 as "no limit", and an int past 64 bits is a 500.
Limit = Annotated[int, Query(ge=1, le=500)]


def require_admin(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials],
                           Depends(HTTPBearer(auto_error=False))],
) -> None:
    """`Authorization: Bearer $SERAPHS_ADMIN_TOKEN`. Closed when none is set: a
    deployment that forgot the variable must not be an open one."""
    expected = os.getenv("SERAPHS_ADMIN_TOKEN", "")
    if not expected:
        raise HTTPException(503, "admin endpoints are disabled: SERAPHS_ADMIN_TOKEN is not set")
    supplied = credentials.credentials if credentials else ""
    if not secrets.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(401, "invalid admin token", headers={"WWW-Authenticate": "Bearer"})


# =============================================================================
# Liveness, readiness, metrics
# =============================================================================

@app.get("/health")
def health() -> dict[str, str]:
    """Liveness. The process is running and can answer. Nothing else is claimed
    -- a liveness probe that touches the database restarts the app when the
    database is the thing that is unwell."""
    return {"status": "ok"}


@app.get("/ready")
def ready() -> JSONResponse:
    """Readiness: the database opens and the schema is at head.

    Returns 503 otherwise, with the reason. A pod that is alive but not ready
    is left alone to finish migrating; a pod that is not alive is restarted.
    Conflating the two is how a slow migration becomes a restart loop.
    """
    try:
        applied, head = store().migration_state()
    except Exception as exc:
        return JSONResponse(
            {"status": "not_ready", "reason": "database unreachable",
             "error": f"{type(exc).__name__}: {exc}"},
            status_code=503,
        )

    if applied is None:
        return JSONResponse(
            {"status": "not_ready", "reason": "database has no schema; run `alembic upgrade head`",
             "applied": None, "head": head},
            status_code=503,
        )
    if head is not None and applied != head:
        return JSONResponse(
            {"status": "not_ready", "reason": "schema behind head; run `alembic upgrade head`",
             "applied": applied, "head": head},
            status_code=503,
        )
    return JSONResponse({"status": "ready", "applied": applied, "head": head})


@app.get("/metrics")
def prometheus_metrics() -> Response:
    """Prometheus exposition.

    `prometheus_client` counters live in the process that incremented them. With
    ENABLE_SCHEDULER=true the pipeline runs in this process and they are its
    totals since start; runs launched from the command line are not included.
    The ledger has every run, and /api/runs serves it. `work_items_by_state` is refreshed from the database
    on every scrape below, so at least that gauge is true wherever it is read.
    """
    store().work_item_counts()
    body, content_type = prom.render()
    return Response(content=body, media_type=content_type)


# =============================================================================
# Frontend endpoints
# =============================================================================

@app.get("/")
def root() -> dict[str, Any]:
    return {
        "service": "seraphs",
        "endpoints": [
            "/health", "/ready", "/metrics",
            "/api/health", "/api/metrics", "/api/sources", "/api/obligations", "/api/runs",
            "/admin/dead-letters", "/admin/replay/{id}",
        ],
    }


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    """Component health plus the honest agent inventory.

    `api_backend.py` returned `{f"agent_{i}": "operational" for i in range(1, 13)}`
    -- twelve operational agents, three of which had been deleted. The map here
    distinguishes operational / not_implemented / removed, and the count of each
    is on the response so a client cannot render twelve green dots by accident.
    """
    try:
        applied, head = store().migration_state()
        database = "ok" if applied is not None and (head is None or applied == head) else "schema_behind"
    except Exception as exc:
        database, applied, head = f"error: {type(exc).__name__}", None, None

    tally: dict[str, int] = {}
    for meta in AGENTS.values():
        tally[meta["status"]] = tally.get(meta["status"], 0) + 1

    return {
        "status": "healthy" if database == "ok" else "degraded",
        "database": database,
        "schema": {"applied": applied, "head": head},
        "agents": {k: v["status"] for k, v in AGENTS.items()},
        "agent_detail": AGENTS,
        "agent_counts": tally,
    }


@app.get("/api/metrics")
def api_metrics() -> dict[str, Any]:
    """Dashboard numbers, straight off the tables.

    `avg_confidence` is null until something has been extracted. Callers must
    render that as "no measurement", not as zero and not as a placeholder --
    the previous version of this endpoint returned `"accuracy": 73` forever.
    """
    return store().metrics()


@app.get("/api/sources")
def api_sources() -> dict[str, Any]:
    """Sources, each carrying its circuit breaker.

    The breaker fields are the answer to "why is this source being skipped":
    `breaker_state` open means the pipeline is not fetching it, and
    `consecutive_failures` / `last_error` say what it did before that.
    """
    rows = store().source_rows()
    return {
        "sources": rows,
        "total": len(rows),
        "critical": sum(1 for r in rows if r["priority"] == "critical"),
        "breakers_open": sum(1 for r in rows if r["breaker_state"] != "closed"),
    }


@app.get("/api/obligations")
def api_obligations(limit: Limit = 100) -> dict[str, Any]:
    """Obligations with provenance.

    `produced_by` names the model that wrote each one and `degraded` says
    whether it was produced without model judgement. Both are on every row
    because an obligation a model extracted and an obligation nothing extracted
    are not interchangeable, and the counts below let a client show that
    without walking the list.
    """
    rows = store().obligation_rows(limit=limit)
    m = store().metrics()
    return {
        "obligations": rows,
        "returned": len(rows),
        "total": m["obligations_extracted"],
        "degraded": m["obligations_degraded"],
        "by_producer": m["obligations_by_producer"],
        "avg_confidence": m["avg_confidence"],
        # Quotes the model produced that were NOT in the source document. A
        # measured quality signal, not noise: it is the extraction layer's
        # error rate, and it is why `runs.fabrication_rate` exists.
        "rejected_citations": m["rejected_citations"],
    }


# =============================================================================
# Operator endpoints
# =============================================================================

@app.get("/api/runs")
def runs(limit: Limit = 20) -> dict[str, Any]:
    """Recent runs with per-stage ledger outcome and fabrication rate."""
    return {"runs": store().recent_runs(limit=limit)}


@app.get("/admin/dead-letters", dependencies=[Depends(require_admin)])
def admin_dead_letters(limit: Limit = 100, unreplayed_only: bool = False) -> dict[str, Any]:
    rows = store().dead_letter_rows(limit=limit, unreplayed_only=unreplayed_only)
    return {"dead_letters": rows, "returned": len(rows)}


@app.post("/admin/replay/{dead_letter_id}", dependencies=[Depends(require_admin)])
def admin_replay(dead_letter_id: int) -> dict[str, Any]:
    """Re-enqueue the work a dead letter records. The scheduler picks it up
    within `REPLAY_MINUTES`; so does any other run that covers the source.

    404 when there is no such letter, 409 when it has no `source_id` and there
    is therefore nothing identifiable to replay -- the store raises for both,
    and neither is a server error.
    """
    try:
        work_item_id = store().replay_dead_letter(dead_letter_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"replayed": dead_letter_id, "work_item_id": work_item_id}


# =============================================================================
# Retired endpoints
# =============================================================================

def _retired(path: str, agent_key: str):
    meta = AGENTS[agent_key]
    code = RETIRED_CODE[meta["status"]]

    def handler() -> JSONResponse:
        return JSONResponse(
            {
                "status": meta["status"],
                "agent": agent_key,
                "name": meta["name"],
                "detail": meta.get("note", ""),
                # Named so a client showing this page has somewhere true to
                # point instead of the numbers that used to be here.
                "see": "/api/health",
            },
            status_code=code,
        )

    handler.__name__ = f"retired_{agent_key}_{path.strip('/').replace('/', '_')}"
    return handler


for _path, _agent in RETIRED.items():
    app.add_api_route(
        _path, _retired(_path, _agent), methods=["GET"],
        status_code=RETIRED_CODE[AGENTS[_agent]["status"]],
        summary=f"{AGENTS[_agent]['name']} -- {AGENTS[_agent]['status']}",
    )
