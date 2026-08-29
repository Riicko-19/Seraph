"""Phase 3 exit criteria, verified by running.

Nothing here touches a real regulator. Criterion 2 runs a `http.server` on
loopback that returns 503 on demand; criterion 1 kills a real child process
with the platform's un-catchable kill; criterion 3 poisons a source with
content that parses on no attempt.

    python -m pytest tests/test_resilience.py -q
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests
from sqlalchemy import select

from agents.agent_1_ingestion import tools as ingest_tools
from agents.agent_2_auth import tools as auth_tools
from seraphs import resilience
from seraphs.db import DeadLetter, ObligationRow, Store, WorkItem
from seraphs.llm import Completion, CostBudget, LLMClient
from seraphs.models import BreakerState, Stage, SourceSpec, WorkState, now_utc
from seraphs.pipeline import run_pipeline
from seraphs.resilience import (
    Abandoned,
    ChallengePage,
    ContentTooLarge,
    Deadline,
    Fault,
    breaker_after,
    breaker_gate,
    classify,
    retry,
)

REPO = Path(__file__).resolve().parents[1]


# =============================================================================
# Local server -- criterion 2 without hammering a real regulator
# =============================================================================

QUOTE = ("All scheduled commercial banks shall submit the revised return "
         "within thirty days of this circular")
GOOD_PAGE = f"<html><body><p>{QUOTE}.</p></body></html>".encode()
CHALLENGE = b"<html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>"


class Handler(BaseHTTPRequestHandler):
    behaviour: dict[str, str] = {}

    def do_GET(self):  # noqa: N802
        path = self.path.rstrip("/") or "/"
        mode = self.behaviour.get(path, "ok")
        if mode == "503":
            self.send_error(503, "Service Unavailable")
            return
        if mode == "404":
            self.send_error(404, "Not Found")
            return
        body = {"ok": GOOD_PAGE, "challenge": CHALLENGE, "empty": b"<html><body></body></html>"}[mode]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # silence
        pass


@pytest.fixture
def server():
    Handler.behaviour = {}
    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", Handler.behaviour
    httpd.shutdown()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(str(tmp_path / "seraphs.db"), blob_dir=tmp_path / "blobs")
    yield s
    s.close()


class Stub:
    name, model = "stub", "stub-1"

    def complete(self, system, user, max_tokens, temperature) -> Completion:
        if "REMOVED:" in user:
            body = json.dumps({"significant": True, "severity": "high",
                               "rationale": "r", "confidence": 0.9})
        else:
            body = json.dumps({"obligations": [{
                "text": QUOTE, "summary": "s", "type": "reporting",
                "affected_entities": [], "deadline": "not specified", "confidence": 0.9}]})
        return Completion(text=body, model=self.model, tokens_in=10, tokens_out=10)


@pytest.fixture
def offline_auth(monkeypatch):
    """Only agent 2's network calls are replaced -- the fetch under test is real."""
    monkeypatch.setattr(auth_tools, "tls_proof", lambda url, h: {"verified": True})
    monkeypatch.setattr(auth_tools, "cert_chain_verify", lambda url: {"valid": True})
    monkeypatch.setattr(auth_tools, "multi_fetch_consensus",
                        lambda url, n=2, known_text=None: {
                            "consensus_score": 1.0, "sources_checked": n, "hashes": [],
                            "majority_hash": "x", "conclusive": True})
    monkeypatch.setattr(auth_tools, "dns_verification", lambda d: {"valid": True})
    monkeypatch.setattr(auth_tools, "domain_authenticity_check",
                        lambda d: {"is_legitimate": True, "risk_score": 0.0})


@pytest.fixture
def no_backoff(monkeypatch):
    """Retries still happen; the waiting does not. The delay curve is asserted
    directly in `test_backoff_is_full_jitter_and_bounded`."""
    monkeypatch.setattr("seraphs.pipeline._sleep_within", lambda deadline: lambda s: None)


def rows(store: Store, model):
    with store.session_factory() as s:
        return list(s.scalars(select(model)))


def client() -> LLMClient:
    c = LLMClient(providers=[Stub()], budget=CostBudget(daily_limit_usd=100.0))
    c.sleep = lambda _s: None
    return c


# =============================================================================
# L3: classification
# =============================================================================

def test_classification_does_not_blanket_retry():
    def http(status: int) -> requests.HTTPError:
        response = requests.Response()
        response.status_code = status
        return requests.HTTPError(f"{status}", response=response)

    assert classify(requests.Timeout("timed out")) is Fault.TRANSIENT
    assert classify(requests.ConnectionError("reset by peer")) is Fault.TRANSIENT
    for status in (502, 503, 504):
        assert classify(http(status)) is Fault.TRANSIENT
    assert classify(http(429)) is Fault.THROTTLE
    for status in (404, 401, 403):
        assert classify(http(status)) is Fault.TERMINAL, f"{status} must not be retried"
    assert classify(ContentTooLarge("25 MB")) is Fault.TERMINAL
    assert classify(ChallengePage("waf")) is Fault.TERMINAL

    # A parse failure is retried once -- a truncated download does happen --
    # and quarantined the second time it produces the IDENTICAL error.
    malformed = ValueError("Response is not a valid PDF")
    assert classify(malformed) is Fault.TRANSIENT
    assert classify(malformed, prior_error="ValueError: Response is not a valid PDF") is Fault.POISON

    # Two identical timeouts are two timeouts, not poison.
    timeout = requests.Timeout("timed out")
    assert classify(timeout, prior_error="ConnectTimeout: timed out") is Fault.TRANSIENT


def test_retry_after_is_honoured_and_has_a_floor():
    response = requests.Response()
    response.status_code = 429
    response.headers["Retry-After"] = "120"
    exc = requests.HTTPError("429", response=response)

    assert resilience.retry_after_of(exc) == 120.0
    assert resilience.backoff(0, fault=Fault.THROTTLE, retry_after=120.0) == 120.0
    # Even without a header a throttle waits longer than a plain transient.
    assert resilience.backoff(0, fault=Fault.THROTTLE) >= resilience.THROTTLE_FLOOR


def test_backoff_is_full_jitter_and_bounded():
    """Full jitter: the delay is uniform over [0, cap], not a fixed curve. Without
    it every source that failed in one outage retries in lockstep."""
    delays = [resilience.backoff(3) for _ in range(200)]
    ceiling = min(resilience.BACKOFF_BASE * 2**3, resilience.BACKOFF_CAP)
    assert all(0 <= d <= ceiling for d in delays)
    assert len(set(delays)) > 100, "no jitter -- retries will thunder"
    assert min(delays) < ceiling / 4, "distribution is not spread over the whole range"
    assert resilience.backoff(50) <= resilience.BACKOFF_CAP


def test_retry_spends_attempts_only_on_retryable_faults():
    calls = {"n": 0}

    def terminal():
        calls["n"] += 1
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError("404", response=response)

    with pytest.raises(Abandoned) as caught:
        retry(terminal, attempts=5, sleep=lambda _s: None)
    assert caught.value.fault is Fault.TERMINAL
    assert calls["n"] == 1, "a 404 was retried; those four requests cannot succeed"

    calls["n"] = 0

    def transient():
        calls["n"] += 1
        raise requests.Timeout("timed out")

    with pytest.raises(Abandoned):
        retry(transient, attempts=3, sleep=lambda _s: None)
    assert calls["n"] == 3


# =============================================================================
# L4: breaker policy
# =============================================================================

def test_breaker_opens_after_five_and_probes_once_after_the_cooldown():
    state, failures = BreakerState.CLOSED.value, 0
    for _ in range(4):
        new_state, failures = breaker_after(False, state, failures)
        state = new_state.value
    assert state == BreakerState.CLOSED.value, "opened before the fifth failure"

    new_state, failures = breaker_after(False, state, failures)
    assert (new_state, failures) == (BreakerState.OPEN, 5)

    now = now_utc()
    assert breaker_gate(BreakerState.OPEN.value, 5, now, now)[1] is False
    state_after, allowed = breaker_gate(
        BreakerState.OPEN.value, 5, now - resilience.BREAKER_COOLDOWN - timedelta(seconds=1), now
    )
    assert (state_after, allowed) == (BreakerState.HALF_OPEN, True)

    # A failed probe re-opens immediately; it does not need another five.
    assert breaker_after(False, BreakerState.HALF_OPEN.value, 5)[0] is BreakerState.OPEN
    assert breaker_after(True, BreakerState.HALF_OPEN.value, 5) == (BreakerState.CLOSED, 0)


# =============================================================================
# L1: leases
# =============================================================================

def test_sweep_reclaims_only_genuinely_expired_leases(store: Store):
    store.seed_sources([
        SourceSpec(id="live", name="Live", url="https://example.test/a"),
        SourceSpec(id="dead", name="Dead", url="https://example.test/b"),
    ])
    store.start_run("run-1")

    store.claim(Stage.INGEST, run_id="run-1", source_id="live", lease_seconds=300)
    dead_id, _ = store.claim(Stage.INGEST, run_id="run-1", source_id="dead", lease_seconds=300)

    # Force one lease into the past -- the shape a hard-killed worker leaves.
    with store.session() as s:
        s.get(WorkItem, dead_id).lease_expires_at = now_utc() - timedelta(seconds=1)

    assert store.reclaim_expired_leases() == 1, "swept the wrong number of rows"

    by_source = {w.source_id: w for w in rows(store, WorkItem)}
    assert by_source["live"].state == WorkState.LEASED.value, \
        "reclaimed a lease that had not expired -- a slow stage is not a dead one"
    assert by_source["dead"].state == WorkState.PENDING.value
    assert by_source["dead"].next_attempt_at is not None
    assert store.reclaim_expired_leases() == 0, "sweep is not idempotent"


def test_heartbeat_extends_a_live_lease_but_not_a_reclaimed_one(store: Store):
    store.seed_sources([SourceSpec(id="s", name="S", url="https://example.test/a")])
    store.start_run("run-1")
    item_id, _ = store.claim(Stage.INGEST, run_id="run-1", source_id="s", lease_seconds=10)

    before = rows(store, WorkItem)[0].lease_expires_at
    time.sleep(0.01)
    store.heartbeat(item_id, lease_seconds=600)
    assert rows(store, WorkItem)[0].lease_expires_at > before

    # Once a sweep has taken the row back, a late heartbeat must not steal it.
    with store.session() as s:
        row = s.get(WorkItem, item_id)
        row.state, row.lease_expires_at = WorkState.PENDING.value, None
    store.heartbeat(item_id, lease_seconds=600)
    assert rows(store, WorkItem)[0].lease_expires_at is None


# =============================================================================
# Criterion 1: hard kill mid-run, then restart
# =============================================================================

def _open_after_kill(db: Path, blobs: Path, attempts: int = 10) -> Store:
    """Windows releases a killed process's file handles asynchronously, so the
    first open after `TerminateProcess` can still see the lock."""
    for _ in range(attempts - 1):
        try:
            return Store(str(db), blob_dir=blobs)
        except Exception:
            time.sleep(0.3)
    return Store(str(db), blob_dir=blobs)


def test_hard_kill_mid_run_resumes_without_duplicate_obligations(tmp_path: Path):
    db = tmp_path / "crash.db"
    blobs = tmp_path / "blobs"
    env_args = [sys.executable, "-m", "tests.crash_probe", str(db), str(blobs), "run-crash"]

    child = subprocess.Popen(
        env_args + ["--hang"], cwd=str(REPO), stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True,
    )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            line = child.stdout.readline()
            if not line:
                break
            if line.strip() == "READY_TO_KILL":
                break
        else:  # pragma: no cover
            pytest.fail("probe never reached the hang point")

        child.kill()   # SIGKILL / TerminateProcess: no cleanup runs
        child.wait(timeout=30)
    finally:
        if child.poll() is None:  # pragma: no cover
            child.kill()

    assert child.returncode != 0, "the probe exited normally; nothing was killed"

    # The first source finished before the kill; the second died holding a lease.
    killed = _open_after_kill(db, blobs)
    try:
        before = {w.source_id: w.state for w in rows(killed, WorkItem)
                  if w.stage == Stage.INGEST.value}
        assert before["second"] == WorkState.LEASED.value, \
            "the killed stage did not leave a lease behind"
        assert len(rows(killed, ObligationRow)) == 1
    finally:
        killed.close()

    time.sleep(2.5)  # let the 2-second lease genuinely expire

    restart = subprocess.run(
        env_args, cwd=str(REPO), capture_output=True, text=True, timeout=180
    )
    assert restart.returncode == 0, restart.stderr[-2000:]
    payload = json.loads(next(l for l in restart.stdout.splitlines()
                              if l.startswith("RESULT "))[len("RESULT "):])

    # One row per source, not two. A duplicate is two obligations for the SAME
    # snapshot -- what re-running an already-DONE extract stage would produce.
    assert payload["obligations_per_source"] == {"first": 1, "second": 1}, \
        f"resume duplicated obligations: {payload}"
    assert payload["kept_this_run"] == 1, \
        "the source that finished before the kill was extracted again"

    after = _open_after_kill(db, blobs)
    try:
        states = {w.source_id: w.state for w in rows(after, WorkItem)
                  if w.stage == Stage.INGEST.value}
        assert states == {"first": WorkState.DONE.value, "second": WorkState.DONE.value}
    finally:
        after.close()


# =============================================================================
# Criterion 2: a 503 source opens its breaker; the run still completes
# =============================================================================

def test_503_opens_the_breaker_and_the_run_completes_for_the_others(
    store: Store, server, offline_auth, no_backoff
):
    base, behaviour = server
    behaviour["/down"] = "503"
    store.seed_sources([
        SourceSpec(id="up", name="Up", url=f"{base}/up"),
        SourceSpec(id="down", name="Down", url=f"{base}/down"),
    ])

    # Two runs: three attempts each, and the breaker opens on the fifth
    # consecutive failure. That it opens on the SECOND run is the point --
    # the count came off disk, not out of a process that had been restarted.
    for n in (1, 2):
        result = run_pipeline(["down", "up"], run_id=f"run-{n}", store=store, client=client())
        healthy = next(o for o in result.outcomes if o.source_id == "up")
        assert healthy.state is WorkState.DONE, f"run {n}: the healthy source did not complete"

    assert store.breaker_status("down")[0] == BreakerState.OPEN.value, \
        f"breaker did not open: {store.breaker_status('down')}"
    assert store.last_snapshot("up") is not None
    assert len(rows(store, ObligationRow)) == 1, "the healthy source produced no obligations"

    # Third run: the open breaker skips the source outright -- no request at all.
    behaviour["/down"] = "ok"  # even though it recovered, the breaker is still open
    result = run_pipeline(["down", "up"], run_id="run-3", store=store, client=client())
    skipped = next(o for o in result.outcomes if o.source_id == "down")
    assert skipped.skipped is True and "breaker" in (skipped.error or "")
    assert store.last_snapshot("down") is None, "fetched a source whose breaker was open"
    assert next(o for o in result.outcomes if o.source_id == "up").state is WorkState.DONE

    # And the cooldown lets exactly one probe through, which closes it again.
    with store.session() as s:
        from seraphs.db import Source
        s.get(Source, "down").last_fetch_at = now_utc() - resilience.BREAKER_COOLDOWN - timedelta(minutes=1)

    result = run_pipeline(["down"], run_id="run-4", store=store, client=client())
    assert result.outcomes[0].state is WorkState.DONE
    assert store.breaker_status("down") == (BreakerState.CLOSED.value, 0)


# =============================================================================
# Criterion 3: poison quarantines, lands in dead_letters, and is replayable
# =============================================================================

def test_poisoned_source_quarantines_and_is_replayable(
    store: Store, server, offline_auth, no_backoff
):
    """The page returns HTTP 200 with a body that yields no text at all -- the
    shape of a WAF interstitial or a JS-only page. `Snapshot.text` refuses it,
    identically, every attempt: retrying cannot help."""
    base, behaviour = server
    behaviour["/poison"] = "empty"
    store.seed_sources([
        SourceSpec(id="poison", name="Poison", url=f"{base}/poison"),
        SourceSpec(id="up", name="Up", url=f"{base}/up"),
    ])

    result = run_pipeline(["poison", "up"], run_id="run-1", store=store, client=client())

    bad = next(o for o in result.outcomes if o.source_id == "poison")
    assert bad.state is WorkState.DEAD, f"not quarantined: {bad}"
    assert bad.fault == Fault.POISON.value, f"misclassified as {bad.fault}"
    assert next(o for o in result.outcomes if o.source_id == "up").state is WorkState.DONE, \
        "one poisoned source took the run down with it"

    # Two fetch attempts, then quarantine: the first parse failure is retried
    # (a truncated download really is transient), the identical second one is
    # not. Each failed attempt is recorded against the source.
    assert store.breaker_status("poison")[1] == 2, \
        f"quarantined after {store.breaker_status('poison')[1]} attempts, expected 2"

    item = next(w for w in rows(store, WorkItem)
                if w.source_id == "poison" and w.stage == Stage.INGEST.value)
    assert item.state == WorkState.DEAD.value
    assert item.next_attempt_at is None, "a quarantined item is still scheduled to come back"

    letters = [d for d in rows(store, DeadLetter) if d.source_id == "poison"]
    assert len(letters) == 1
    letter = letters[0]
    assert letter.fault == Fault.POISON.value
    assert letter.stage == Stage.INGEST.value
    assert letter.traceback and "Traceback" in letter.traceback
    assert letter.payload_ref == f"{base}/poison"

    # Replay: the operator fixed the source (or the parser) and re-runs it.
    behaviour["/poison"] = "ok"
    new_item_id = store.replay_dead_letter(letter.id)

    replayed = next(w for w in rows(store, WorkItem) if w.id == new_item_id)
    assert replayed.state == WorkState.PENDING.value
    assert replayed.source_id == "poison"
    assert replayed.run_id is None, "a replay must not re-open a finished run's ledger row"
    assert rows(store, DeadLetter)[0].replayed_at is not None, "replay was not recorded"

    result = run_pipeline(["poison"], run_id="run-replay", store=store, client=client())
    assert result.outcomes[0].state is WorkState.DONE, "replay did not succeed"
    assert store.last_snapshot("poison") is not None

    with pytest.raises(KeyError):
        store.replay_dead_letter(9999)


# =============================================================================
# L5/L6: fetch guards
# =============================================================================

def test_challenge_page_served_with_http_200_is_refused(store: Store, server, offline_auth,
                                                        no_backoff):
    base, behaviour = server
    behaviour["/waf"] = "challenge"
    store.seed_sources([SourceSpec(id="waf", name="WAF", url=f"{base}/waf")])

    result = run_pipeline(["waf"], run_id="run-1", store=store, client=client())

    assert result.outcomes[0].state is WorkState.DEAD
    assert result.outcomes[0].fault == Fault.TERMINAL.value
    assert store.last_snapshot("waf") is None, \
        "a WAF interstitial was stored as if it were the regulation"
    assert any("ChallengePage" in d.error for d in rows(store, DeadLetter))


def test_size_cap_aborts_mid_download():
    class Endless:
        headers = {"Content-Type": "application/pdf"}

        def iter_content(self, chunk_size):
            while True:
                yield b"\x00" * chunk_size

    with pytest.raises(ContentTooLarge):
        resilience._read_capped(Endless(), max_bytes=256 * 1024, url="https://example.test/big")


def test_pdf_page_cap_truncates_and_says_so():
    PyPDF2 = pytest.importorskip("PyPDF2")
    writer = PyPDF2.PdfWriter()
    for _ in range(5):
        writer.add_blank_page(width=72, height=72)
    import io
    buffer = io.BytesIO()
    writer.write(buffer)

    text = ingest_tools.extract_text_pdf(buffer.getvalue(), max_pages=2)
    assert "TRUNCATED: 3 of 5 pages" in text, "pages were dropped without saying so"


def test_timeouts_are_split_connect_and_read(monkeypatch):
    seen = {}

    def fake_get(url, headers=None, timeout=None, stream=None):
        seen["timeout"] = timeout
        raise requests.ConnectionError("no server")

    monkeypatch.setattr(requests, "get", fake_get)
    with pytest.raises(requests.ConnectionError):
        resilience.fetch_bytes("http://127.0.0.1:1/x")

    assert isinstance(seen["timeout"], tuple), \
        "a single timeout does not bound a server that accepts and then dribbles"
    assert seen["timeout"] == (resilience.CONNECT_TIMEOUT, resilience.READ_TIMEOUT)


def test_robots_disallow_is_terminal(monkeypatch):
    monkeypatch.setitem(resilience._robots, "https://blocked.test", (_parser("/"), 0.0))
    with pytest.raises(resilience.RobotsDisallowed):
        resilience.check_robots("https://blocked.test/anything")
    assert classify(resilience.RobotsDisallowed("no")) is Fault.TERMINAL


def _parser(disallow: str):
    from urllib.robotparser import RobotFileParser
    parser = RobotFileParser()
    parser.parse(["User-agent: *", f"Disallow: {disallow}"])
    return parser


def test_politeness_serialises_requests_to_one_host(monkeypatch):
    """One in flight per host, with a gap. Government sites ban IPs."""
    monkeypatch.setattr(resilience, "crawl_delay", lambda url: 0.2)
    monkeypatch.setattr(resilience, "is_loopback", lambda url: False)
    started: list[float] = []

    def hit():
        with resilience._HostSlot("https://one.test/x"):
            started.append(time.monotonic())

    threads = [threading.Thread(target=hit) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    started.sort()
    gaps = [b - a for a, b in zip(started, started[1:])]
    assert all(g >= 0.15 for g in gaps), f"requests to one host were not spaced: {gaps}"


# =============================================================================
# L5: run deadline
# =============================================================================

def test_run_deadline_skips_the_rest_instead_of_overlapping_the_next_run(
    store: Store, server, offline_auth, no_backoff
):
    base, _ = server
    store.seed_sources([
        SourceSpec(id="a", name="A", url=f"{base}/a"),
        SourceSpec(id="b", name="B", url=f"{base}/b"),
    ])

    expired = Deadline(seconds=0.0)
    result = run_pipeline(["a", "b"], run_id="run-1", store=store, client=client(),
                          deadline=expired)

    assert [o.skipped for o in result.outcomes] == [True, True]
    assert all("deadline" in (o.error or "") for o in result.outcomes)
    assert store.last_snapshot("a") is None


# =============================================================================
# L8/L9/L11: replay guard, metrics, backup
# =============================================================================

def test_dead_letter_without_a_source_cannot_be_replayed(store: Store):
    letter_id = store.dead_letter(Stage.INGEST, "unknown source id: 'nope'", run_id="run-1")
    with pytest.raises(ValueError, match="nothing to replay"):
        store.replay_dead_letter(letter_id)


def test_metrics_are_incremented_by_a_real_run(store: Store, server, offline_auth, no_backoff):
    from seraphs import metrics

    base, _ = server
    store.seed_sources([SourceSpec(id="m", name="M", url=f"{base}/m")])

    before = metrics.fetch_total.labels(source="m", outcome="ok")._value.get()
    run_pipeline(["m"], run_id="run-1", store=store, client=client())

    assert metrics.fetch_total.labels(source="m", outcome="ok")._value.get() == before + 1
    assert metrics.llm_calls_total.labels(provider="stub", outcome="ok")._value.get() >= 1
    assert metrics.llm_cost_usd_total._value.get() > 0
    assert metrics.breaker_state.labels(source="m")._value.get() == 0

    body, content_type = metrics.render()
    assert b"stage_duration_seconds" in body and b"work_items_by_state" in body
    assert "text/plain" in content_type


def test_vacuum_into_writes_a_usable_backup(store: Store, tmp_path: Path):
    store.seed_sources([SourceSpec(id="s", name="S", url="https://example.test/a")])
    backup = store.vacuum_into(tmp_path / "backups")

    assert backup.exists() and backup.stat().st_size > 0
    restored = Store(str(backup), blob_dir=tmp_path / "blobs", create=False)
    try:
        assert [s.id for s in restored.sources()] == ["s"]
    finally:
        restored.close()


# =============================================================================
# L6: consensus
# =============================================================================

def test_consensus_compares_text_not_bytes(monkeypatch):
    """Phase 2 measured 0.33 on every live RBI fetch because three reads of an
    ASP.NET page never return identical BYTES. The regulation did not change;
    the ViewState did."""
    bodies = iter([
        b"<html><body><input name='__VIEWSTATE' value='AAA'><p>Banks shall report.</p></body></html>",
        b"<html><body><input name='__VIEWSTATE' value='ZZZ'><p>Banks shall report.</p></body></html>",
    ])

    class Response:
        headers = {"Content-Type": "text/html"}

    monkeypatch.setattr(auth_tools, "fetch_bytes", lambda url, **kw: (Response(), next(bodies)))
    monkeypatch.setattr(auth_tools.time, "sleep", lambda s: None)

    result = auth_tools.multi_fetch_consensus("https://example.test/x", n=2)
    assert result["consensus_score"] == 1.0, "identical text scored as disagreement"
    assert result["all_match"] is True and result["conclusive"] is True


def test_consensus_reuses_the_fetched_snapshot_and_reports_inconclusive(monkeypatch):
    calls = {"n": 0}

    def failing(url, **kw):
        calls["n"] += 1
        raise requests.Timeout("timed out")

    monkeypatch.setattr(auth_tools, "fetch_bytes", failing)
    monkeypatch.setattr(auth_tools.time, "sleep", lambda s: None)

    result = auth_tools.multi_fetch_consensus("https://example.test/x", n=1,
                                              known_text="Banks shall report.")
    assert calls["n"] == 1, "consensus issued more than one extra request"
    assert result["conclusive"] is False, \
        "one sample cannot corroborate itself; reporting 1.0 would claim it did"
    assert result["failed_fetches"] == 1


def test_consensus_failure_no_longer_pins_a_source_to_hitl():
    from agents.agent_2_auth.agent import AuthenticityAgent

    agent = AuthenticityAgent()
    disagreeing = {"consensus_score": 0.33, "conclusive": True}
    assert agent._should_escalate_to_hitl(
        disagreeing, {"verified": True}, {"risk_score": 0.0}
    ) is False, "a dynamic page would sit in the HITL queue forever"

    # TLS failure still escalates -- that one has a single correct answer.
    assert agent._should_escalate_to_hitl(
        {"consensus_score": 1.0, "conclusive": True}, {"verified": False}, {"risk_score": 0.0}
    ) is True
