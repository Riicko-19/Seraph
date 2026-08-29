"""Phase 2 exit criteria, verified by running.

No API key is required: the model is a stub provider injected into
`LLMClient(providers=[...])`. The stub is deliberately dumb -- it lifts one
real sentence out of the prompt it is given and invents a second one -- because
what is under test is the plumbing around the model, not the model:

  1. the extractor is handed the REAL page text (a stub that could only see a
     stat sentence could not return a quote that verifies),
  2. a quote that IS in the page is kept and persisted with provenance,
  3. a quote that is NOT is rejected, counted, and never written as an
     obligation,
  4. with no provider at all the run finishes, items are DEGRADED, and zero
     obligations exist,
  5. one source failing does not fail the run,
  6. re-running the same run_id resumes instead of re-fetching and re-paying.

    python -m pytest tests/test_pipeline.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from agents.agent_1_ingestion import tools as ingest_tools
from agents.agent_2_auth import tools as auth_tools
from seraphs.agents import _normalize
from seraphs.db import DeadLetter, ObligationRow, Run, Store, WorkItem
from seraphs.llm import Completion, CostBudget, LLMClient
from seraphs.models import SourceSpec, Stage, WorkState
from seraphs.pipeline import run_pipeline

SPEC = SourceSpec(id="probe", name="Probe Regulator", url="https://example.test/circular", type="html")
OTHER = SourceSpec(id="broken", name="Broken Regulator", url="https://example.test/gone", type="html")

REAL_QUOTE = (
    "All scheduled commercial banks shall implement enhanced due diligence "
    "procedures for high-risk customers by 31 March 2026"
)
FABRICATED = "Banks must immediately cease all lending operations nationwide until further notice"

PAGE = (
    "<html><head><style>.x{color:red}</style></head><body>"
    "<nav>Home About Contact</nav>"
    f"<p>{REAL_QUOTE}.</p>"
    "<p>Banks must also report quarterly on compliance status.</p>"
    "<script>var tracking = 1;</script>"
    "</body></html>"
)


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(str(tmp_path / "seraphs.db"), blob_dir=tmp_path / "blobs")
    s.seed_sources([SPEC, OTHER])
    yield s
    s.close()


@pytest.fixture
def offline(monkeypatch):
    """Only the network is replaced. Fetching a page the test controls, hashing,
    diffing, evidence verification and every DB write stay real."""
    def fetch(url, headers=None, timeout=30):
        if url.endswith("/gone"):
            raise ConnectionError("503 Service Unavailable")
        return ingest_tools.FetchResult(
            url=url, status_code=200, content=PAGE.encode("utf-8"), headers={},
            content_type="text/html", encoding="utf-8", fetch_time=0.0,
        )

    monkeypatch.setattr(ingest_tools, "fetch_html", fetch)
    monkeypatch.setattr(auth_tools, "tls_proof", lambda url, h: {
        "verified": True, "cipher_suite": "TLS_AES_256_GCM_SHA384",
        "server_cert_fingerprint": "aa:bb", "signature": "sig"})
    monkeypatch.setattr(auth_tools, "cert_chain_verify", lambda url: {"valid": True, "issuer": "Test CA"})
    monkeypatch.setattr(auth_tools, "multi_fetch_consensus", lambda url, n=2, known_text=None: {
        "consensus_score": 1.0, "sources_checked": n, "hashes": [], "majority_hash": "x",
        "conclusive": True})
    monkeypatch.setattr(auth_tools, "dns_verification", lambda d: {"resolved": True, "records": []})
    monkeypatch.setattr(auth_tools, "domain_authenticity_check",
                        lambda d: {"is_legitimate": True, "risk_score": 0.0})


class StubProvider:
    """Stands in for a real model. Reads the prompt it is actually given.

    It answers an extraction prompt with one quote copied verbatim out of that
    prompt plus one invented sentence. That is the point: if the pipeline fed
    it a generated summary instead of the page (the `agent_4_legal` bug), the
    copied quote would not be in the page either and NOTHING would verify.
    """

    name = "stub"
    model = "stub-1"

    def __init__(self):
        self.calls: list[str] = []

    def complete(self, system, user, max_tokens, temperature) -> Completion:
        self.calls.append(user)
        if "REMOVED:" in user:
            body = json.dumps({"significant": True, "severity": "high",
                               "rationale": "New due-diligence deadline.", "confidence": 0.9})
        else:
            body = json.dumps({"obligations": [
                {"text": self._lift(user), "summary": "Enhanced due diligence",
                 "type": "KYC", "affected_entities": ["Commercial Banks"],
                 "deadline": "2026-03-31", "confidence": 0.9},
                {"text": FABRICATED, "summary": "Invented", "type": "other",
                 "affected_entities": [], "deadline": "not specified", "confidence": 0.9},
            ]})
        return Completion(text=body, model=self.model, tokens_in=100, tokens_out=50)

    @staticmethod
    def _lift(user: str) -> str:
        """Copy a sentence out of the TEXT: block of the prompt."""
        body = user.split("TEXT:\n", 1)[-1]
        return next(l for l in body.splitlines() if "shall" in l).rstrip(".")


def client(*providers) -> LLMClient:
    c = LLMClient(providers=list(providers), budget=CostBudget(daily_limit_usd=100.0))
    c.sleep = lambda _s: None
    return c


def rows(store: Store, model):
    # No commit: `Store.session()` commits, which expires every attribute and
    # leaves the instances detached and unreadable.
    with store.session_factory() as s:
        return list(s.scalars(select(model)))


# =============================================================================
# 1. Real text reaches the model; verified quotes are persisted with provenance
# =============================================================================

def test_extraction_sees_the_page_and_quotes_verify_against_it(store, offline):
    provider = StubProvider()
    result = run_pipeline(["probe"], run_id="run-1", store=store, client=client(provider))

    snapshot = store.last_snapshot("probe")
    assert snapshot is not None

    # The prompt carried the page, not a stat sentence like "Detected 12 added lines".
    extract_prompt = next(c for c in provider.calls if "TEXT:" in c and "REMOVED:" not in c)
    assert REAL_QUOTE in extract_prompt

    # Markup never reaches the model: normalize_text(html) used to leave it in.
    assert "<script>" not in snapshot.text and "var tracking" not in snapshot.text

    obligations = rows(store, ObligationRow)
    assert len(obligations) == 1
    kept = obligations[0]
    assert _normalize(kept.text) in _normalize(snapshot.text), "quote is not in the fetched page"
    assert kept.evidence_ref == kept.text
    assert kept.produced_by == "stub:stub-1"
    assert kept.degraded is False
    assert result.kept == 1


def test_fabricated_quote_is_rejected_counted_and_never_persisted(store, offline):
    result = run_pipeline(["probe"], run_id="run-1", store=store, client=client(StubProvider()))

    assert result.rejected == 1
    assert result.fabrication_rate == 0.5
    assert FABRICATED not in [o.text for o in rows(store, ObligationRow)]

    # Rejections are kept whole, not silently dropped.
    letters = [d.error for d in rows(store, DeadLetter) if "rejected citation" in d.error]
    assert len(letters) == 1 and FABRICATED in letters[0]

    run = next(r for r in rows(store, Run) if r.run_id == "run-1")
    assert run.fabrication_rate == 0.5


# =============================================================================
# 2. No provider: degrade, never fabricate
# =============================================================================

def test_no_provider_degrades_and_writes_zero_obligations(store, offline):
    result = run_pipeline(["probe"], run_id="run-1", store=store, client=client())

    assert rows(store, ObligationRow) == []
    assert result.kept == 0
    assert result.fabrication_rate is None

    states = {(w.stage, w.state) for w in rows(store, WorkItem)}
    assert (Stage.INGEST.value, WorkState.DONE.value) in states, "the fetch still ran"
    assert (Stage.EXTRACT.value, WorkState.DEGRADED.value) in states
    assert result.degraded and result.degraded[0].source_id == "probe"

    # The provider chain that was tried is on the record.
    assert any("no LLM provider configured" in d.error for d in rows(store, DeadLetter))


# =============================================================================
# 3. Partial success is the normal outcome
# =============================================================================

def test_one_failing_source_does_not_fail_the_run(store, offline):
    result = run_pipeline(["broken", "probe"], run_id="run-1", store=store,
                          client=client(StubProvider()))

    assert [o.state for o in result.outcomes] == [WorkState.FAILED, WorkState.DONE]
    assert result.kept == 1, "the healthy source still produced obligations"
    assert any(d.stage == Stage.INGEST.value for d in rows(store, DeadLetter))


def test_unknown_source_id_is_recorded_not_raised(store, offline):
    result = run_pipeline(["nope"], run_id="run-1", store=store, client=client(StubProvider()))
    assert result.outcomes[0].state is WorkState.FAILED
    assert result.outcomes[0].error == "unknown source id"


# =============================================================================
# 4. Resume: the ledger is the checkpoint
# =============================================================================

def test_rerunning_the_same_run_id_resumes_instead_of_refetching(store, offline, monkeypatch):
    provider = StubProvider()
    run_pipeline(["probe"], run_id="run-1", store=store, client=client(provider))
    calls_after_first = len(provider.calls)

    def refuse(*a, **kw):
        raise AssertionError("re-fetched a source whose ingest stage was already DONE")

    monkeypatch.setattr(ingest_tools, "fetch_html", refuse)
    run_pipeline(["probe"], run_id="run-1", store=store, client=client(provider))

    assert len(provider.calls) == calls_after_first, "re-paid for an extraction already done"
    assert len(rows(store, ObligationRow)) == 1, "resume duplicated obligations"
