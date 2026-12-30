"""
The pipeline's model-backed stages.

Three call sites, and that is deliberate. Fetching, hashing, TLS verification
and diffing are deterministic procedures -- an LLM there would add latency,
cost and a hallucination surface to code that already has one correct answer.
Only these three stages need judgement:

    assess_change()       is this diff legally significant, or a menu edit?
    extract_obligations() legal prose -> structured obligations
    draft_remediation()   obligation -> action plan

None of them is an agent: text in, validated JSON out, nothing to decide about
what to do next. That keeps every stage reproducible, which is what lets the
work ledger promise that resuming a crashed run equals continuing it.

The one control that matters most is `verify_evidence()`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from seraphs.llm import CallMeta, LLMClient

# =============================================================================
# Output schemas
# =============================================================================

ObligationType = Literal[
    "disclosure", "KYC", "capital", "reporting",
    "conduct", "licensing", "sanctions", "other",
]


class Obligation(BaseModel):
    text: str = Field(description="Verbatim quote from the source proving this obligation")
    summary: str
    type: ObligationType = "other"
    affected_entities: list[str] = Field(default_factory=list)
    deadline: str = "not specified"
    confidence: float = Field(ge=0.0, le=1.0)


class ObligationSet(BaseModel):
    obligations: list[Obligation] = Field(default_factory=list)


class ChangeAssessment(BaseModel):
    significant: bool
    severity: Literal["critical", "high", "medium", "low", "none"]
    rationale: str
    confidence: float = Field(ge=0.0, le=1.0)


class RemediationPlan(BaseModel):
    action_items: list[str] = Field(default_factory=list)
    departments: list[str] = Field(default_factory=list)
    estimated_effort_hours: int = 0
    rationale: str = ""


# =============================================================================
# Evidence verification -- the anti-hallucination control
# =============================================================================

# A quote shorter than this cannot identify a passage: "must comply" appears in
# every regulation ever written and would verify against anything.
MIN_QUOTE_CHARS = 20

_WS = re.compile(r"\s+")


def _normalize(text: str) -> str:
    """Collapse whitespace and case. Regulatory HTML and PDF extraction produce
    erratic spacing, so an exact match would reject genuine quotes."""
    return _WS.sub(" ", text).strip().casefold()


@dataclass
class EvidenceReport:
    kept: list[Obligation]
    rejected: list[tuple[Obligation, str]]

    @property
    def fabrication_rate(self) -> float:
        total = len(self.kept) + len(self.rejected)
        return len(self.rejected) / total if total else 0.0


def verify_evidence(obligations: list[Obligation], source_text: str) -> EvidenceReport:
    """Drop any obligation whose quote is not actually in the source.

    This is the cheap deterministic answer to the problem the MAAD adversarial
    debate was built to solve. Fabricated citations are the dominant failure
    mode in extraction; a substring check catches them outright, costs nothing,
    and cannot itself hallucinate. Debate costs roughly 3x the tokens per
    obligation and still cannot guarantee this property.

    `schemas/events.py` already declared `evidence_ref` as "Must cite source
    section". The contract was designed for this and never enforced.
    """
    haystack = _normalize(source_text)
    kept: list[Obligation] = []
    rejected: list[tuple[Obligation, str]] = []

    for obligation in obligations:
        quote = _normalize(obligation.text)
        if len(quote) < MIN_QUOTE_CHARS:
            rejected.append((obligation, f"quote too short to verify ({len(quote)} chars)"))
        elif quote not in haystack:
            rejected.append((obligation, "quote absent from source -- fabricated citation"))
        else:
            kept.append(obligation)

    return EvidenceReport(kept=kept, rejected=rejected)


# =============================================================================
# Prompts
# =============================================================================
# EXTRACT_SYSTEM is derived from agents/agent_4_legal/prompts.py, which was
# already well written and already asked for exact quotes. Strengthened here so
# the quote requirement is a hard contract rather than a preference, because
# verify_evidence() now enforces it.

EXTRACT_SYSTEM = """You are a regulatory compliance analyst working on banking and financial regulation.

Extract every explicit obligation, requirement or mandate from the text you are given.

HARD REQUIREMENTS
- `text` MUST be a verbatim, character-for-character quote from the input. It is
  checked against the source automatically; a quote that is not present is
  discarded and counts as a failure.
- Never paraphrase, summarise or reconstruct in the `text` field. Put your own
  words in `summary` instead.
- Quote enough to identify the passage -- at least 20 characters, normally a full sentence.
- Only extract explicit obligations (must, shall, required, mandatory, obligated).
- Set confidence below 0.7 whenever any field is uncertain.
- Return an empty array if the text contains no obligations. An empty result is a
  correct answer; an invented one is not.

Return ONLY JSON matching this shape:
{"obligations": [{"text": "...", "summary": "...", "type": "disclosure|KYC|capital|reporting|conduct|licensing|sanctions|other", "affected_entities": ["..."], "deadline": "YYYY-MM-DD or 'not specified' or 'ongoing'", "confidence": 0.0}]}"""

ASSESS_SYSTEM = """You are a regulatory compliance analyst judging whether a change to a regulator's page matters.

You are given the text removed and the text added. Decide whether this is a
substantive regulatory change or incidental (navigation, styling, dates,
contact details, pagination, boilerplate).

Weigh what a compliance officer would need to act on. A new capital requirement
is critical; a reworded menu item is none.

Return ONLY JSON:
{"significant": true, "severity": "critical|high|medium|low|none", "rationale": "one or two sentences", "confidence": 0.0}"""

REMEDIATE_SYSTEM = """You are a compliance officer drafting an action plan for a single regulatory obligation.

Produce concrete, assignable steps -- not restatements of the obligation. Map to
the internal policies you are given where they apply.

Return ONLY JSON:
{"action_items": ["..."], "departments": ["..."], "estimated_effort_hours": 0, "rationale": "..."}"""


# =============================================================================
# Call sites
# =============================================================================

def extract_obligations(
    *,
    text: str,
    source: str,
    client: LLMClient,
    change_type: str = "content",
    verify: bool = True,
) -> tuple[EvidenceReport, CallMeta]:
    """Extract obligations from regulatory text, then verify every citation.

    `text` must be the actual regulatory content. The legacy Agent 4 passed a
    generated stat sentence ("Detected 12 added lines") here, so the model never
    saw the document it was meant to read.
    """
    if not text.strip():
        raise ValueError("extract_obligations requires real source text, not a summary")

    result, meta = client.complete_json(
        system=EXTRACT_SYSTEM,
        user=f"SOURCE: {source}\nCHANGE TYPE: {change_type}\n\nTEXT:\n{text}",
        schema=ObligationSet,
        # A dense chunk quotes most of itself back, and thinking tokens count
        # too. Hitting the cap truncates the JSON and loses the whole chunk.
        max_tokens=16_384,
    )

    if not verify:
        return EvidenceReport(kept=result.obligations, rejected=[]), meta
    return verify_evidence(result.obligations, text), meta


def assess_change(
    *, removed: str, added: str, source: str, client: LLMClient
) -> tuple[ChangeAssessment, CallMeta]:
    """Judge whether a detected diff is legally significant.

    Replaces the line-count heuristic in agent_3, which scores a navigation edit
    the same as a new capital-adequacy rule.
    """
    return client.complete_json(
        system=ASSESS_SYSTEM,
        user=f"SOURCE: {source}\n\nREMOVED:\n{removed[:4000]}\n\nADDED:\n{added[:4000]}",
        schema=ChangeAssessment,
        max_tokens=1024,
    )


def draft_remediation(
    *, obligation: Obligation, policies: list[str], client: LLMClient
) -> tuple[RemediationPlan, CallMeta]:
    """Draft an action plan for one verified obligation."""
    return client.complete_json(
        system=REMEDIATE_SYSTEM,
        user=(
            f"OBLIGATION: {obligation.text}\n"
            f"SUMMARY: {obligation.summary}\n"
            f"TYPE: {obligation.type}\n"
            f"DEADLINE: {obligation.deadline}\n\n"
            f"INTERNAL POLICIES:\n" + "\n".join(f"- {p}" for p in policies)
        ),
        schema=RemediationPlan,
        max_tokens=2048,
    )
