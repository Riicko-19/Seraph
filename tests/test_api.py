"""
Behaviour tests for main.py.

The API is the surface where this project told its biggest lie: every value
`api_backend.py` served was a constant, so the dashboard looked alive against
an empty system. These tests assert the opposite property -- that the numbers
are empty until real work produces them, and that anything the pipeline could
not do says so instead of reporting a quiet zero.

    python -m pytest tests/test_api.py -q
"""

import http.server
import json
import os
import socketserver
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from seraphs.db import Store
from seraphs.llm import Completion, LLMClient
from seraphs.models import SourceSpec
from seraphs.pipeline import run_pipeline

PAGE = b"""<html><body>
<h1>Reserve Bank of India - Notifications</h1>
<p>All scheduled commercial banks shall implement enhanced due diligence
procedures for high-risk customers by 31 March 2026.</p>
<p>Banks must report quarterly on compliance status.</p>
</body></html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *a):
        pass


@pytest.fixture
def source_server():
    srv = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d/" % srv.server_address[1]
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def api(tmp_path, monkeypatch):
    """A migrated, empty database and a client bound to it."""
    monkeypatch.setenv("SERAPHS_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "false")
    store = Store(create=True)
    import main

    with TestClient(main.app) as client:
        yield client, store


class _Stub:
    """Answers only from the prompt it is handed, so a quote that survives
    verify_evidence proves the fetched page actually reached the model."""

    name, model = "stub", "stub-1"

    def complete(self, system, user, max_tokens, temperature):
        return Completion(
            text=json.dumps(
                {
                    "obligations": [
                        {
                            "text": "All scheduled commercial banks shall implement enhanced due diligence",
                            "summary": "Enhanced due diligence for high-risk customers",
                            "type": "KYC",
                            "affected_entities": ["Commercial Banks"],
                            "deadline": "2026-03-31",
                            "confidence": 0.9,
                        }
                    ]
                }
            ),
            model="stub-1",
            tokens_in=100,
            tokens_out=50,
        )


# ------------------------------------------------------------ the core claim ---

def test_dashboard_values_are_empty_until_a_run_produces_them(api, source_server):
    client, store = api
    store.seed_sources(
        [SourceSpec(id="local", name="Local Mirror", url=source_server,
                    type="html", priority="critical")]
    )

    before = client.get("/api/metrics").json()
    assert before["snapshots"] == 0
    assert before["obligations_extracted"] == 0
    assert client.get("/api/runs").json()["runs"] == []

    run_pipeline(["local"], run_id="run-test", store=store,
                 client=LLMClient(providers=[_Stub()], cache=store.llm_cache()))

    after = client.get("/api/metrics").json()
    assert after["snapshots"] == 1
    assert after["obligations_extracted"] == 1
    assert len(client.get("/api/runs").json()["runs"]) == 1


def test_obligation_carries_its_provenance(api, source_server):
    client, store = api
    store.seed_sources(
        [SourceSpec(id="local", name="Local Mirror", url=source_server,
                    type="html", priority="critical")]
    )
    run_pipeline(["local"], run_id="run-prov", store=store,
                 client=LLMClient(providers=[_Stub()], cache=store.llm_cache()))

    obligation = client.get("/api/obligations").json()["obligations"][0]
    # A model-extracted obligation, a cached one, and one the pipeline failed
    # to extract must not render identically.
    assert obligation["produced_by"] == "stub:stub-1"
    assert obligation["degraded"] is False


def test_empty_database_returns_zeros_not_invented_constants(api):
    client, _ = api
    metrics = client.get("/api/metrics").json()
    assert metrics["snapshots"] == 0
    assert metrics["obligations_extracted"] == 0
    assert client.get("/api/sources").json()["total"] == 0
    assert client.get("/api/obligations").json()["obligations"] == []


# ------------------------------------------------------- liveness vs readiness ---

def test_health_and_ready_are_not_the_same_question(tmp_path, monkeypatch):
    """A process can be alive while its database is unusable. Conflating the
    two makes a load balancer restart-loop through a migration."""
    db = tmp_path / "unmigrated.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE decoy (x INTEGER)")
    conn.commit()
    conn.close()
    monkeypatch.setenv("SERAPHS_DB", str(db))
    monkeypatch.setenv("ENABLE_SCHEDULER", "false")

    import main

    with TestClient(main.app, raise_server_exceptions=False) as client:
        assert client.get("/health").status_code == 200
        ready = client.get("/ready")
        assert ready.status_code == 503
        # The reason must tell an operator what to do about it.
        assert "alembic upgrade head" in ready.json()["reason"]


# --------------------------------------------------------------- honest gaps ---

@pytest.mark.parametrize(
    "path,agent",
    [("/api/debates", "agent_5"),
     ("/api/blockchain/latest", "agent_9"),
     ("/api/orchestrator", "agent_12")],
)
def test_deleted_agents_report_gone_rather_than_quiet_zeros(api, path, agent):
    client, _ = api
    resp = client.get(path)
    assert resp.status_code == 410
    body = resp.json()
    assert body["status"] == "removed"
    assert body["agent"] == agent
    assert body["detail"]
