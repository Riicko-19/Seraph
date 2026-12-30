"""One test per failure found by attacking the system. Each failed before its fix.

    python -m pytest tests/test_regressions.py -q
"""

from __future__ import annotations

import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import select

from agents.agent_1_ingestion import tools as ingest_tools
from agents.agent_2_auth import tools as auth_tools
from agents.agent_3_diff.agent import DiffAgent
from seraphs import resilience
from seraphs.db import ObligationRow, SnapshotRow, Store, WorkItem
from seraphs.llm import Completion, GeminiProvider, LLMBudgetExceeded, LLMClient
from seraphs.models import SourceSpec, Stage
from seraphs.pipeline import _chunks, run_pipeline
from utils.scheduler import ComplianceScheduler

A = "All scheduled commercial banks shall submit the revised return within thirty days"
B = "Every insurer shall hold the minimum capital prescribed under this regulation"


class Model:
    """Quotes every line containing "shall" from the text it is shown."""
    name, model = "stub", "stub-1"

    def __init__(self, tokens_in=10):
        self.calls, self.tokens_in = 0, tokens_in

    def complete(self, system, user, max_tokens, temperature):
        self.calls += 1
        if "REMOVED:" in user:
            body = {"significant": True, "severity": "high", "rationale": "r", "confidence": 0.9}
        else:
            lines = user.split("TEXT:\n", 1)[-1].splitlines()
            body = {"obligations": [{"text": l, "summary": "s", "type": "KYC", "confidence": 0.9}
                                    for l in lines if "shall" in l]}
        return Completion(json.dumps(body), self.model, self.tokens_in, 10)


def html(*paragraphs, token=""):
    return (f"<html><body><input type=hidden name=__VIEWSTATE value='{token}'>"
            + "".join(f"<p>{p}</p>" for p in paragraphs) + "</body></html>")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A store with one source, and a page the test can rewrite."""
    page = {"body": html(A)}
    monkeypatch.setattr(ingest_tools, "fetch_html", lambda url, headers=None, timeout=30:
                        ingest_tools.FetchResult(
                            url=url, status_code=200, content=page["body"].encode(), headers={},
                            content_type="text/html", encoding="utf-8", fetch_time=0.0))
    monkeypatch.setattr(auth_tools, "tls_proof", lambda url, h: {"verified": True})
    monkeypatch.setattr(auth_tools, "cert_chain_verify", lambda url: {"valid": True})
    monkeypatch.setattr(auth_tools, "multi_fetch_consensus", lambda url, n=2, known_text=None: {
        "consensus_score": 1.0, "conclusive": True})
    monkeypatch.setattr(auth_tools, "dns_verification", lambda d: {})
    store = Store(str(tmp_path / "s.db"))
    store.seed_sources([SourceSpec(id="p", name="P", url="https://example.test/a")])

    def run(run_id, *providers):
        result = run_pipeline(["p"], run_id=run_id, store=store, client=LLMClient(
            providers=list(providers), cache=store.llm_cache(), budget=store.llm_budget()))
        return result.outcomes[0]

    yield SimpleNamespace(store=store, page=page, run=run)
    store.close()


def rows(store, model):
    with store.session_factory() as s:
        return list(s.scalars(select(model)))


# ------------------------------------------------------ losing obligations ---

def test_obligations_survive_a_model_outage_on_the_run_that_fetched_them(world):
    world.run("r1")  # no provider: degraded
    assert world.store.metrics()["dead_letters_open"] > 0
    world.run("r2", Model())  # page has not changed since r1
    assert [o.text for o in rows(world.store, ObligationRow)] == [A]
    assert world.store.metrics()["dead_letters_open"] == 0, "recovered work still reads as broken"


def test_long_documents_are_read_to_the_end(world):
    filler = [f"Paragraph {i} describes background and creates no duty." for i in range(900)]
    world.page["body"] = html(*filler, A)
    world.run("r1", Model())
    assert [o.text for o in rows(world.store, ObligationRow)] == [A]


@pytest.mark.parametrize("text", [
    "x" * 1000, "line of text\n" * 90, "One sentence here. " * 60, "short"])
def test_chunks_cover_everything_with_overlap(text):
    chunks = list(_chunks(text, size=100, overlap=20))
    assert all(len(c) <= 100 for c in chunks)
    rebuilt = chunks[0] + "".join(c[20:] for c in chunks[1:])
    assert rebuilt == text


# ------------------------------------------------- paying for nothing twice ---

def test_markup_only_changes_are_not_changes(world):
    world.page["body"] = html(A, token="1")
    world.run("r1", Model())
    world.page["body"] = html(A, token="2")
    model = Model()
    assert world.run("r2", model).changed is False
    assert model.calls == 0
    assert len(rows(world.store, SnapshotRow)) == 1


def test_a_new_clause_does_not_duplicate_the_old_ones(world):
    world.run("r1", Model())
    world.page["body"] = html(A, B)
    assert world.run("r2", Model()).obligations == 1
    assert sorted(o.text for o in rows(world.store, ObligationRow)) == sorted([A, B])


def test_a_reverted_page_settles(world):
    world.run("r1", Model())
    world.page["body"] = html(A, B)
    world.run("r2", Model())
    world.page["body"] = html(A)
    assert world.run("r3", Model()).changed is True
    assert world.run("r4", Model()).changed is False
    known = {s.snapshot_id for s in rows(world.store, SnapshotRow)}
    assert {o.snapshot_id for o in rows(world.store, ObligationRow)} <= known


def test_daily_budget_spans_runs(world):
    # Unknown model: $1 per 1M input tokens, against the $5 default ceiling.
    world.run("r1", Model(tokens_in=6_000_000))
    with pytest.raises(LLMBudgetExceeded):
        world.store.llm_budget().check()
    world.page["body"] = html(A, B)
    model = Model()
    world.run("r2", model)
    assert model.calls == 0


def test_cached_answers_keep_their_provenance(world):
    world.run("r1", Model())
    with world.store.session() as s:  # as if the crash came before the ledger write
        s.query(ObligationRow).delete()
        s.query(WorkItem).delete()
    model = Model()
    world.run("r2", model)
    assert model.calls == 0
    assert [o.produced_by for o in rows(world.store, ObligationRow)] == ["stub:stub-1"]


# -------------------------------------------------------- operator controls ---

def test_failure_is_blamed_on_the_stage_that_failed(world, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug in diff")
    monkeypatch.setattr(DiffAgent, "analyze_changes", boom)
    world.run("r1", Model())
    states = {w.stage: w.state for w in rows(world.store, WorkItem)}
    assert states == {"ingest": "done", "auth": "done", "diff": "dead"}
    assert world.store.dead_letter_rows()[0]["stage"] == Stage.DIFF.value


def test_a_replay_is_actually_run(world, monkeypatch):
    world.run("r1")
    letter = next(d for d in world.store.dead_letter_rows() if d["stage"] == "extract")
    item = world.store.replay_dead_letter(letter["id"])
    assert world.store.pending_replays() == ["p"]

    monkeypatch.setattr("utils.scheduler.run_pipeline", lambda ids, run_id, store: run_pipeline(
        ids, run_id=run_id, store=store,
        client=LLMClient(providers=[Model()], cache=store.llm_cache())))
    ComplianceScheduler(world.store.db_path).run_replays()

    assert world.store.pending_replays() == []
    assert next(w for w in rows(world.store, WorkItem) if w.id == item).state == "done"
    assert [o.text for o in rows(world.store, ObligationRow)] == [A]


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("SERAPHS_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "false")
    monkeypatch.delenv("SERAPHS_ADMIN_TOKEN", raising=False)
    Store().close()
    import main
    with TestClient(main.app, raise_server_exceptions=False) as client:
        yield client


def test_admin_is_closed_without_the_token(api, monkeypatch):
    calls = [("GET", "/admin/dead-letters"), ("POST", "/admin/replay/1")]
    for method, path in calls:
        assert api.request(method, path).status_code == 503  # no token configured
    monkeypatch.setenv("SERAPHS_ADMIN_TOKEN", "right")
    for method, path in calls:
        assert api.request(method, path).status_code == 401
        bad = {"Authorization": "Bearer wrong"}
        assert api.request(method, path, headers=bad).status_code == 401
    good = {"Authorization": "Bearer right"}
    assert api.get("/admin/dead-letters", headers=good).status_code == 200
    assert api.post("/admin/replay/1", headers=good).status_code == 404


@pytest.mark.parametrize("limit", ["-1", "0", "501", "1" + "0" * 20])
def test_limits_are_bounded(api, limit):
    assert api.get(f"/api/obligations?limit={limit}").status_code == 422
    assert api.get(f"/api/runs?limit={limit}").status_code == 422


def test_scheduler_runs_inside_the_api_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("SERAPHS_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "true")
    Store().close()
    seen = {}
    real = ComplianceScheduler.start

    def start(self):
        real(self)
        seen["scheduler"] = self.scheduler
        seen["jobs"] = {j.id for j in self.scheduler.get_jobs()}

    monkeypatch.setattr(ComplianceScheduler, "start", start)
    import main
    with TestClient(main.app) as client:
        assert client.get("/ready").status_code == 200
        assert seen["scheduler"].running
    assert {"fetch_critical", "replays", "nightly_backup"} <= seen["jobs"]
    assert not seen["scheduler"].running


def test_backups_sit_beside_the_database_and_are_pruned(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    assert store.blob_dir == tmp_path / "blobs"
    (tmp_path / "backups").mkdir()
    for day in range(10, 20):
        (tmp_path / "backups" / f"seraphs-202001{day}T000000Z.db").touch()
    newest = store.vacuum_into()
    kept = sorted((tmp_path / "backups").iterdir())
    assert len(kept) == 7 and kept[-1] == newest
    store.close()


# ------------------------------------------------------------------ fetching ---

@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            if self.path == "/gzip":
                body = gzip.compress(b"<p>" + b"compressed " * 20_000 + b"</p>")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/short":
                self.send_header("Content-Length", "1000")
                self.end_headers()
                self.wfile.write(b"cut off")
            else:
                self.end_headers()
                try:
                    for _ in range(100):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.1)
                except OSError:
                    pass

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_a_dribbling_server_cannot_hold_the_worker(server, monkeypatch):
    monkeypatch.setattr(resilience, "TOTAL_TIMEOUT", 0.5)
    started = time.monotonic()
    with pytest.raises(requests.Timeout) as exc:
        resilience.fetch_bytes(server + "/drip")
    assert time.monotonic() - started < 5
    assert resilience.classify(exc.value) is resilience.Fault.TRANSIENT


def test_download_guard_still_decodes_and_detects_truncation(server):
    assert resilience.fetch_bytes(server + "/gzip")[1].count(b"compressed") == 20_000
    with pytest.raises(requests.ConnectionError):
        resilience.fetch_bytes(server + "/short")


@pytest.mark.parametrize("body,header,expected", [
    ("<meta charset=utf-8>₹500 – bank’s".encode(), "text/html", "utf-8"),
    ("₹500".encode(), "text/html", "utf-8"),
    ("é".encode("latin-1"), "text/html; charset=ISO-8859-1", "iso8859-1"),
    ("₹500".encode(), "text/html; charset=nonsense", "utf-8"),
])
def test_encoding_detection(body, header, expected):
    assert ingest_tools.detect_encoding(body, header) == expected


# -------------------------------------------------------------- authenticity ---

def test_plain_http_is_never_tls_verified(monkeypatch):
    monkeypatch.setattr(auth_tools, "_tls_probe", lambda url: 200)
    assert auth_tools.tls_proof("http://example.test", "x")["verified"] is False
    assert auth_tools.cert_chain_verify("http://example.test")["valid"] is False
    assert auth_tools.tls_proof("https://example.test", "x")["verified"] is True


@pytest.mark.parametrize("domain,legitimate", [
    ("www.rbi.org.in", True), ("rbi.org.in", True), ("www.ecb.europa.eu", True),
    ("evilrbi.org.in", False), ("rbi.org.in.evil.com", False)])
def test_domain_check_handles_subdomains(domain, legitimate):
    assert auth_tools.domain_authenticity_check(domain)["is_legitimate"] is legitimate


# ------------------------------------------------------------ configuration ---

def test_every_configured_source_is_valid_and_distinct():
    from seraphs.db import parse_sources_yaml
    specs, rejected = parse_sources_yaml()
    assert rejected == []
    assert len({s.url for s in specs}) == len(specs)


def test_gemini_provider_counts_thinking_tokens_as_output(monkeypatch):
    provider = GeminiProvider(api_key="not-a-real-key")
    seen = {}

    def generate_content(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(text="{}", usage_metadata=SimpleNamespace(
            prompt_token_count=10, candidates_token_count=20, thoughts_token_count=30))

    monkeypatch.setattr(provider._client.models, "generate_content", generate_content)
    done = provider.complete("sys", "user", 100, 0.1)
    assert (done.tokens_in, done.tokens_out) == (10, 50)
    assert seen["config"]["system_instruction"] == "sys"
