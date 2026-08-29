"""Phase 1 exit criteria, verified by running rather than asserted in prose.

  1. A snapshot round-trips 1 -> 2 -> 3 with a correct `previous_hash` and
     correct change detection.
  2. The same holds across a real process restart -- a separate interpreter,
     same database file.
  3. `UNIQUE(source_id, sha256)` is in the migration and is enforced.
  4. The old silent-failure shape is gone: a stage handed empty content raises
     instead of reporting success.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from agents.agent_1_ingestion import tools as ingest_tools
from agents.agent_1_ingestion.agent import IngestionAgent
from agents.agent_2_auth import tools as auth_tools
from agents.agent_2_auth.agent import AuthenticityAgent
from agents.agent_3_diff.agent import DiffAgent
from seraphs.db import Store, SnapshotRow, parse_sources_yaml
from seraphs.models import Severity, Snapshot, SourceSpec

REPO = Path(__file__).resolve().parents[1]

SPEC = SourceSpec(id="probe", name="Probe Source", url="https://example.test/doc", type="html")

PAGE_V1 = "<html><body><p>Banks shall maintain a capital ratio of 9 percent.</p></body></html>"
PAGE_V2 = (
    "<html><body><p>Banks shall maintain a capital ratio of 11 percent.</p>"
    "<p>Banks must report quarterly to the supervisor.</p></body></html>"
)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(str(tmp_path / "seraphs.db"), blob_dir=tmp_path / "blobs")
    s.seed_sources([SPEC])
    yield s
    s.close()


@pytest.fixture
def offline(monkeypatch):
    """Replace only the network calls. Hashing, diffing, Merkle and every
    contract boundary stay real."""
    holder = {"page": PAGE_V1}

    def fetch(url, headers=None, timeout=30):
        return ingest_tools.FetchResult(
            url=url, status_code=200, content=holder["page"].encode("utf-8"),
            headers={}, content_type="text/html", encoding="utf-8", fetch_time=0.0,
        )

    monkeypatch.setattr(ingest_tools, "fetch_html", fetch)
    monkeypatch.setattr(auth_tools, "tls_proof",
                        lambda url, h: {"verified": True, "cipher_suite": "TLS_AES_256_GCM_SHA384",
                                        "server_cert_fingerprint": "aa:bb", "signature": "sig"})
    monkeypatch.setattr(auth_tools, "cert_chain_verify", lambda url: {"valid": True, "issuer": "Test CA"})
    monkeypatch.setattr(auth_tools, "multi_fetch_consensus",
                        lambda url, n=2, known_text=None: {
                            "consensus_score": 1.0, "sources_checked": n, "hashes": [],
                            "majority_hash": "x", "conclusive": True})
    monkeypatch.setattr(auth_tools, "dns_verification", lambda d: {"resolved": True, "records": []})
    monkeypatch.setattr(auth_tools, "domain_authenticity_check",
                        lambda d: {"is_legitimate": True, "risk_score": 0.0})
    return holder


# =============================================================================
# 1. Round trip 1 -> 2 -> 3
# =============================================================================

def test_snapshot_round_trips_agent_1_2_3(store: Store, offline):
    """One typed object flows through all three stages.

    Before Phase 1 this could not run at all: Agent 1 returned a nested
    `EventEnvelope`, and Agent 3 read `snapshot.get("sha256", "")`, so the
    two empty strings compared equal and the stage reported "no change".
    """
    agent1 = IngestionAgent(store, sources=[SPEC])
    agent2 = AuthenticityAgent()
    agent3 = DiffAgent(store)

    # --- first fetch ---
    snap1 = agent1.fetch_source(SPEC)
    assert isinstance(snap1, Snapshot)
    assert snap1.sha256 == sha(PAGE_V1)
    assert snap1.previous_hash is None
    assert snap1.is_first_fetch is True
    assert snap1.changed is True

    proof1 = agent2.verify_snapshot(snap1)
    assert proof1.snapshot_id == snap1.snapshot_id
    assert proof1.sha256 == snap1.sha256
    assert proof1.verified is True

    diff1 = agent3.analyze_changes(snap1)
    assert diff1.is_first_fetch is True
    assert diff1.change_detected is False
    assert diff1.severity is Severity.NONE

    # --- refetch, content unchanged ---
    snap2 = agent1.fetch_source(SPEC)
    assert snap2.previous_hash == sha(PAGE_V1), "previous_hash must be the PRIOR hash"
    assert snap2.sha256 == sha(PAGE_V1)
    assert snap2.changed is False
    assert snap2.is_first_fetch is False

    diff2 = agent3.analyze_changes(snap2)
    assert diff2.change_detected is False
    assert diff2.previous_hash == sha(PAGE_V1)

    # --- content changes ---
    offline["page"] = PAGE_V2
    snap3 = agent1.fetch_source(SPEC)
    assert snap3.sha256 == sha(PAGE_V2)
    assert snap3.previous_hash == sha(PAGE_V1)
    assert snap3.changed is True

    proof3 = agent2.verify_snapshot(snap3)
    assert proof3.sha256 == sha(PAGE_V2)

    diff3 = agent3.analyze_changes(snap3)
    assert diff3.change_detected is True
    assert diff3.previous_snapshot_id == snap1.snapshot_id
    assert diff3.previous_hash == sha(PAGE_V1)
    assert diff3.severity is not Severity.NONE
    assert diff3.added_lines > 0 or diff3.removed_lines > 0

    batch = agent2.verify_batch([snap1, snap3])
    assert batch.merkle_root is not None
    assert len(batch.proofs) == 2


def test_previous_hash_is_never_the_current_hash(store: Store, offline):
    """The exact bug: `last_hashes[source_id]` was overwritten with the current
    hash and then read back as `previous_hash`."""
    agent1 = IngestionAgent(store, sources=[SPEC])
    agent1.fetch_source(SPEC)
    offline["page"] = PAGE_V2
    snap = agent1.fetch_source(SPEC)
    assert snap.previous_hash != snap.sha256
    assert snap.changed is True


# =============================================================================
# 2. Across a real process restart
# =============================================================================

def _probe(db_path: Path, blob_dir: Path, content: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "tests.restart_probe", str(db_path), str(blob_dir), content],
        cwd=REPO, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    line = next(l for l in proc.stdout.splitlines() if l.startswith("RESULT "))
    return json.loads(line[len("RESULT "):])


def test_change_detection_survives_process_restart(tmp_path: Path):
    """Three separate interpreters against one database file.

    `last_hashes` used to be an in-memory dict, so every restart re-reported
    every source as new. If any of these came from memory, run 2 would report
    a first fetch.
    """
    db, blobs = tmp_path / "seraphs.db", tmp_path / "blobs"

    r1 = _probe(db, blobs, PAGE_V1)
    assert r1["previous_hash"] is None
    assert r1["is_first_fetch"] is True
    assert r1["changed"] is True

    r2 = _probe(db, blobs, PAGE_V1)          # new process, same content
    assert r2["is_first_fetch"] is False, "state did not come from the database"
    assert r2["previous_hash"] == sha(PAGE_V1)
    assert r2["changed"] is False

    r3 = _probe(db, blobs, PAGE_V2)          # new process, changed content
    assert r3["previous_hash"] == sha(PAGE_V1)
    assert r3["sha256"] == sha(PAGE_V2)
    assert r3["changed"] is True


# =============================================================================
# 3. UNIQUE(source_id, sha256)
# =============================================================================

def test_unique_source_sha256_is_enforced(store: Store):
    """Idempotency is a schema property, not application code."""
    snap = Snapshot(
        snapshot_id="snap-a", source_id="probe", source="Probe Source",
        url="https://example.test/doc", type="html", sha256=sha(PAGE_V1),
        text="content", content_type="text/html", size_bytes=7,
    )
    assert store.save_snapshot(snap) is True

    # Raw duplicate insert: the database must refuse it.
    with pytest.raises(IntegrityError) as exc:
        with store.session() as s:
            s.add(SnapshotRow(
                snapshot_id="snap-b", source_id="probe", source_name="Probe Source",
                url="https://example.test/doc", type="html", sha256=sha(PAGE_V1),
                text="content", content_type="text/html", size_bytes=7,
            ))
    assert "uq_snapshots_source_sha256" in str(exc.value) or "UNIQUE" in str(exc.value)

    # And the store's own path degrades to insert-or-ignore rather than raising.
    assert store.save_snapshot(snap.model_copy(update={"snapshot_id": "snap-c"})) is False


def test_unique_constraint_is_in_the_migration():
    versions = list((REPO / "migrations" / "versions").glob("*.py"))
    assert versions, "no alembic revision found"
    body = "\n".join(p.read_text(encoding="utf-8") for p in versions)
    assert "uq_snapshots_source_sha256" in body
    assert "UniqueConstraint('source_id', 'sha256'" in body


def test_migration_builds_the_same_schema(tmp_path: Path):
    """`alembic upgrade head` must produce what the models describe."""
    db = tmp_path / "migrated.db"
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO, capture_output=True, text=True,
        env={**__import__("os").environ, "SERAPHS_DB": str(db)},
    )
    assert proc.returncode == 0, proc.stderr

    import sqlite3
    con = sqlite3.connect(db)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    ddl = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='snapshots'"
    ).fetchone()[0]
    con.close()

    assert {"work_items", "runs", "sources", "snapshots",
            "obligations", "llm_cache", "dead_letters"} <= tables
    assert "uq_snapshots_source_sha256" in ddl


# =============================================================================
# 4. Silent failure is gone
# =============================================================================

def test_empty_content_raises_instead_of_reporting_success():
    """The pattern Phase 1 exists to remove: agents 2/3 used `.get(k, "")`, so
    a schema mismatch produced empty strings, the empty strings compared equal,
    and the stage reported success on no input."""
    with pytest.raises(ValidationError):
        Snapshot(
            snapshot_id="snap-x", source_id="probe", source="Probe Source",
            url="https://example.test/doc", type="html", sha256=sha(""),
            text="", content_type="text/html", size_bytes=0,
        )


def test_diff_refuses_to_compare_across_sources(store: Store):
    a = Snapshot(snapshot_id="a", source_id="probe", source="A", url="https://a.test",
                 type="html", sha256=sha("a"), text="a", content_type="text/html", size_bytes=1)
    b = Snapshot(snapshot_id="b", source_id="other", source="B", url="https://b.test",
                 type="html", sha256=sha("b"), text="b", content_type="text/html", size_bytes=1)
    with pytest.raises(ValueError, match="cannot diff across sources"):
        DiffAgent().analyze_changes(a, b)


# =============================================================================
# Store plumbing
# =============================================================================

def test_llm_cache_is_a_mutable_mapping(store: Store):
    """`LLMClient.cache` takes any MutableMapping[str, str]; llm.py is untouched."""
    from seraphs.llm import LLMClient

    cache = store.llm_cache()
    client = LLMClient(providers=[], cache=cache)
    assert client.cache is cache

    key = "a" * 64
    assert key not in cache
    cache[key] = '{"ok": true}'
    assert key in cache
    assert cache[key] == '{"ok": true}'
    assert len(cache) == 1

    # Survives a new Store over the same file -- it is a table, not a dict.
    other = Store(store.db_path, blob_dir=store.blob_dir)
    assert other.llm_cache()[key] == '{"ok": true}'
    other.close()

    del cache[key]
    assert key not in cache


def test_seeding_from_sources_yaml(store: Store):
    """18 entries in config/sources.yaml; the malformed ones are reported, not
    silently dropped."""
    report = store.seed_sources_from_yaml(str(REPO / "config" / "sources.yaml"))
    specs, rejected = parse_sources_yaml(str(REPO / "config" / "sources.yaml"))

    raw_entries = len(
        __import__("yaml").safe_load(
            (REPO / "config" / "sources.yaml").read_text(encoding="utf-8")
        )["sources"]
    )
    assert raw_entries == 18
    assert len(specs) + len(rejected) == raw_entries
    assert len(store.sources()) >= len(specs)
    assert report.rejected == rejected


def test_blob_round_trip_and_hash_check(store: Store):
    raw = PAGE_V1.encode("utf-8")
    store.write_blob(sha(PAGE_V1), raw)
    assert store.read_blob(sha(PAGE_V1)) == raw
    with pytest.raises(ValueError, match="does not match"):
        store.write_blob(sha("something else"), raw)


def test_datetimes_come_back_timezone_aware(store: Store):
    """Naive datetimes out of SQLite raise TypeError the moment the ledger
    compares them to `now_utc()`."""
    from seraphs.models import now_utc, Stage

    store.start_run("run-1")
    store.enqueue(Stage.INGEST, run_id="run-1", source_id="probe")
    with store.session() as s:
        from seraphs.db import WorkItem
        item = s.scalars(__import__("sqlalchemy").select(WorkItem)).first()
        assert item.created_at.tzinfo is not None
        assert item.next_attempt_at <= now_utc()
