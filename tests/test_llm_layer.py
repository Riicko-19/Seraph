"""
Behaviour tests for the LLM layer.

No network and no API keys: providers are injected fakes, so these run
anywhere and actually exercise the failure paths, which is where the design
decisions live.

    python -m pytest tests/test_llm_layer.py -q
"""

import pytest
from pydantic import BaseModel

from seraphs.agents import Obligation, verify_evidence
from seraphs.llm import (
    CostBudget,
    LLMBudgetExceeded,
    LLMClient,
    LLMOutputInvalid,
    LLMUnavailable,
    extract_json,
)


class Answer(BaseModel):
    value: int


class FakeProvider:
    """Replays scripted responses; a response may be an Exception to raise."""

    def __init__(self, name, responses, model="fake-1"):
        self.name = name
        self.model = model
        self._responses = list(responses)
        self.calls = []

    def complete(self, system, user, max_tokens, temperature):
        self.calls.append(user)
        item = self._responses.pop(0) if self._responses else self._responses_exhausted()
        if isinstance(item, Exception):
            raise item
        from seraphs.llm import Completion

        return Completion(text=item, model=self.model, tokens_in=10, tokens_out=5)

    def _responses_exhausted(self):
        raise AssertionError(f"{self.name}: called more times than scripted")


def client(*providers, **kw):
    kw.setdefault("budget", CostBudget(daily_limit_usd=100.0))
    c = LLMClient(providers=list(providers), **kw)
    c.sleep = lambda _s: None  # no real backoff delay in tests
    return c


# ---------------------------------------------------------------- parsing ---

def test_extract_json_handles_fences_and_preamble():
    assert extract_json('```json\n{"value": 1}\n```') == '{"value": 1}'
    assert extract_json('Sure! Here it is:\n{"value": 2}\nHope that helps.') == '{"value": 2}'
    with pytest.raises(ValueError):
        extract_json("no object here")


def test_valid_response_parses_into_schema():
    c = client(FakeProvider("p1", ['{"value": 7}']))
    answer, meta = c.complete_json(system="s", user="u", schema=Answer)
    assert answer.value == 7
    assert meta.provider == "p1" and meta.cache_hit is False and meta.repaired is False


# ------------------------------------------------------------- resilience ---

def test_transient_error_retries_same_provider():
    p = FakeProvider("p1", [RuntimeError("503 service unavailable"), '{"value": 3}'])
    answer, meta = client(p).complete_json(system="s", user="u", schema=Answer)
    assert answer.value == 3
    assert meta.attempts == 2


def test_falls_through_to_next_provider():
    dead = FakeProvider("dead", [RuntimeError("connection refused")])
    alive = FakeProvider("alive", ['{"value": 9}'])
    answer, meta = client(dead, alive).complete_json(system="s", user="u", schema=Answer)
    assert answer.value == 9
    assert meta.provider == "alive"


def test_invalid_output_triggers_one_repair_pass():
    p = FakeProvider("p1", ["not json at all", '{"value": 5}'])
    answer, meta = client(p).complete_json(system="s", user="u", schema=Answer)
    assert answer.value == 5
    assert meta.repaired is True
    # the repair prompt must tell the model what actually broke
    assert "could not be parsed" in p.calls[1]


def test_schema_violation_is_rejected_not_coerced():
    # wrong type for `value` -- must not silently become an int
    p = FakeProvider("p1", ['{"value": "banana"}', '{"value": "still banana"}'])
    with pytest.raises(LLMOutputInvalid):
        client(p).complete_json(system="s", user="u", schema=Answer)


# ------------------------------------------------------- never fabricates ---

def test_all_providers_failing_raises_rather_than_inventing():
    """The core guarantee. utils/llm_client.py returned a fabricated response
    here that the caller could not distinguish from a real answer."""
    a = FakeProvider("a", [RuntimeError("timeout")])
    b = FakeProvider("b", [RuntimeError("timeout")])
    with pytest.raises(LLMUnavailable):
        client(a, b).complete_json(system="s", user="u", schema=Answer)


def test_no_providers_configured_raises_clearly():
    with pytest.raises(LLMUnavailable, match="no LLM provider configured"):
        client().complete_json(system="s", user="u", schema=Answer)


def test_budget_ceiling_blocks_spending():
    c = client(FakeProvider("p1", ['{"value": 1}']), budget=CostBudget(daily_limit_usd=0.0))
    with pytest.raises(LLMBudgetExceeded):
        c.complete_json(system="s", user="u", schema=Answer)
    # budget exhaustion must degrade like any other unavailability
    assert issubclass(LLMBudgetExceeded, LLMUnavailable)


# ------------------------------------------------------------------ cache ---

def test_identical_prompt_is_not_paid_for_twice():
    p = FakeProvider("p1", ['{"value": 4}'])  # scripted once; a second call would assert
    c = client(p)
    first, m1 = c.complete_json(system="s", user="u", schema=Answer)
    second, m2 = c.complete_json(system="s", user="u", schema=Answer)
    assert first == second
    assert m1.cache_hit is False and m2.cache_hit is True
    assert len(p.calls) == 1


# --------------------------------------------------------------- evidence ---

SOURCE = """
Reserve Bank of India notification. All scheduled commercial banks shall
implement enhanced due diligence procedures for high-risk customers by
31 March 2026. Banks must also report quarterly on compliance status.
"""


def _obl(text, summary="s"):
    return Obligation(text=text, summary=summary, type="KYC", confidence=0.9)


def test_verify_evidence_keeps_genuine_quote():
    o = _obl("All scheduled commercial banks shall implement enhanced due diligence")
    report = verify_evidence([o], SOURCE)
    assert report.kept == [o] and report.rejected == []


def test_verify_evidence_survives_whitespace_and_case_differences():
    # PDF and HTML extraction mangle spacing; a genuine quote must still pass
    o = _obl("all   scheduled COMMERCIAL banks\n shall implement enhanced due diligence")
    assert len(verify_evidence([o], SOURCE).kept) == 1


def test_verify_evidence_rejects_fabricated_quote():
    o = _obl("Banks must maintain a capital adequacy ratio of 15 percent at all times")
    report = verify_evidence([o], SOURCE)
    assert report.kept == []
    assert "fabricated citation" in report.rejected[0][1]


def test_verify_evidence_rejects_quote_too_short_to_identify_anything():
    o = _obl("must")
    report = verify_evidence([o], SOURCE)
    assert report.kept == [] and "too short" in report.rejected[0][1]


def test_fabrication_rate_reported():
    good = _obl("Banks must also report quarterly on compliance status")
    bad = _obl("Banks shall immediately cease all lending operations nationwide")
    assert verify_evidence([good, bad], SOURCE).fabrication_rate == 0.5
