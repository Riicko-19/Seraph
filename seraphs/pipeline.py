"""The pipeline. One run, one source at a time, four stages, a ledger row after each.

This replaces `agents/agent_12_orchestrator`, whose every `_run_agent_N` was
`await asyncio.sleep(0.1); return {"status": "success"}` -- it reported a
successful twelve-agent pipeline without calling a single agent.

Three properties are worth stating because they are what the code is shaped
around:

* **Checkpoints, not retries-from-scratch.** Every stage writes its outcome to
  `work_items` keyed on `(run_id, source_id, stage)`. Re-running the same
  `run_id` skips the stages already marked DONE, so a crash after ingest does
  not re-fetch and a crash after extraction does not re-pay for the tokens.

* **Partial success is the normal outcome.** One source failing is a row in the
  ledger and a dead letter, not a failed run. Eighteen regulators are eighteen
  independent servers; requiring all of them to be up is requiring the run to
  never finish.

* **Degradation is never fabrication.** When no model can be reached, the item
  is marked DEGRADED, the provider chain that was tried is recorded, and the
  run continues with *zero* obligations written. There is no fallback that
  invents one. `agents/agent_4_legal/tools.py` used to seed `random` from an
  MD5 of the prompt and return canned JSON; that is the failure mode this
  module exists to make impossible.

A straight loop over a work queue, deliberately: the stage order is a straight
line, so a state-graph framework would add a dependency and buy nothing, and
nondeterministic orchestration would break the resume guarantee the ledger
makes.

    python -m seraphs.pipeline            # every enabled source
    python -m seraphs.pipeline rbi sebi   # named sources
"""

from __future__ import annotations

import difflib
import sys
import traceback
from dataclasses import dataclass, field
from typing import Optional

import structlog

from agents.agent_1_ingestion.agent import IngestionAgent
from agents.agent_2_auth.agent import AuthenticityAgent
from agents.agent_3_diff.agent import DiffAgent
from seraphs.agents import assess_change, extract_obligations
from seraphs.db import Store
from seraphs.llm import LLMClient, LLMError
from seraphs.models import (
    ChangeAnalysis,
    ObligationRecord,
    Severity,
    Snapshot,
    SourceSpec,
    Stage,
    WorkState,
    now_utc,
)
from utils.logger import get_logger

logger = get_logger(__name__)

# The extractor sees at most this much text, and `verify_evidence()` checks
# quotes against exactly the same slice -- so truncation can never turn a
# genuine quote into a "fabricated" one.
# ponytail: flat cap. If regulators start publishing documents where the
# obligations live past 20k chars, chunk per section and extract per chunk.
MAX_EXTRACT_CHARS = 20_000

# The LLM grades change significance on five levels; the ledger's `Severity`
# has four. Nothing is lost: the model's own wording lands in
# `ChangeAnalysis.summary`.
_SEVERITY = {
    "critical": Severity.CRITICAL,
    "high": Severity.MAJOR,
    "medium": Severity.MINOR,
    "low": Severity.MINOR,
    "none": Severity.NONE,
}


# =============================================================================
# Results
# =============================================================================

@dataclass
class SourceOutcome:
    """What happened to one source. `degraded_stages` names the stages that
    completed without model judgement."""
    source_id: str
    state: WorkState
    snapshot_id: Optional[str] = None
    changed: bool = False
    severity: str = Severity.NONE.value
    obligations: int = 0
    rejected: int = 0
    degraded_stages: list[str] = field(default_factory=list)
    error: Optional[str] = None


@dataclass
class RunResult:
    run_id: str
    outcomes: list[SourceOutcome] = field(default_factory=list)
    kept: int = 0
    rejected: int = 0
    cost_usd: float = 0.0

    @property
    def fabrication_rate(self) -> Optional[float]:
        """Share of extracted obligations whose quote was not in the source.
        None when nothing was extracted -- 0.0 would claim a clean run."""
        total = self.kept + self.rejected
        return self.rejected / total if total else None

    @property
    def degraded(self) -> list[SourceOutcome]:
        return [o for o in self.outcomes if o.state is WorkState.DEGRADED]

    @property
    def failed(self) -> list[SourceOutcome]:
        return [o for o in self.outcomes if o.state is WorkState.FAILED]

    def __repr__(self) -> str:
        return (
            f"RunResult(run_id={self.run_id!r}, sources={len(self.outcomes)}, "
            f"degraded={len(self.degraded)}, failed={len(self.failed)}, "
            f"obligations={self.kept}, rejected={self.rejected}, "
            f"cost=${self.cost_usd:.4f})"
        )


# =============================================================================
# Helpers
# =============================================================================

def _added_removed(previous_text: str, current_text: str) -> tuple[str, str]:
    """The added and removed text of a diff, as two blocks.

    `agent_3.tools.text_diff()` returns counts and a three-line sample, which
    is enough to score a heuristic and not enough to judge. The model needs the
    actual prose.
    """
    diff = list(difflib.unified_diff(
        previous_text.splitlines(), current_text.splitlines(), lineterm="", n=0
    ))
    added = [l[1:] for l in diff if l.startswith("+") and not l.startswith("+++")]
    removed = [l[1:] for l in diff if l.startswith("-") and not l.startswith("---")]
    return "\n".join(added), "\n".join(removed)


def _provider_chain(client: LLMClient) -> str:
    """Which providers were available to try. Recorded on every degradation so
    'no model was reachable' is answerable months later."""
    return ",".join(f"{p.name}:{p.model}" for p in client.providers) or "<none configured>"


def _done(store: Store, run_id: str, source_id: str, stage: Stage) -> tuple[bool, Optional[str]]:
    state, snapshot_id = store.stage_state(run_id, source_id, stage)
    return state == WorkState.DONE.value, snapshot_id


# =============================================================================
# Stages
# =============================================================================

def _ingest(store: Store, ingest: IngestionAgent, spec: SourceSpec, run_id: str) -> Snapshot:
    """Fetch, or reuse the snapshot a previous attempt of this run already fetched."""
    resumable, snapshot_id = _done(store, run_id, spec.id, Stage.INGEST)
    if resumable and snapshot_id:
        existing = store.snapshot(snapshot_id)
        if existing is not None:
            logger.info("stage_resumed", stage=Stage.INGEST.value, source_id=spec.id,
                        snapshot_id=snapshot_id)
            return existing

    snapshot = ingest.fetch_source(spec)
    store.checkpoint(Stage.INGEST, WorkState.DONE, run_id=run_id, source_id=spec.id,
                     snapshot_id=snapshot.snapshot_id)
    return snapshot


def _auth(store: Store, auth: AuthenticityAgent, snapshot: Snapshot, run_id: str) -> None:
    """Verify authenticity. Advisory: a TLS or DNS hiccup is recorded and the
    run moves on, because nothing downstream consumes the proof yet and losing
    the extraction over it would cost more than it protects.

    No model here, on purpose. Certificate validity has one correct answer that
    code computes; putting a model in the control whose job is detecting forgery
    would add a hallucination surface to the one stage that must not have one.
    """
    if _done(store, run_id, snapshot.source_id, Stage.AUTH)[0]:
        logger.info("stage_resumed", stage=Stage.AUTH.value, source_id=snapshot.source_id)
        return
    try:
        proof = auth.verify_snapshot(snapshot)
        store.checkpoint(Stage.AUTH, WorkState.DONE, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
        logger.info("auth_complete", source_id=snapshot.source_id, verified=proof.verified,
                    confidence=proof.confidence, hitl_required=proof.hitl_required)
    except Exception as exc:
        store.checkpoint(Stage.AUTH, WorkState.FAILED, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id,
                         error=f"{type(exc).__name__}: {exc}")
        store.dead_letter(Stage.AUTH, f"{type(exc).__name__}: {exc}",
                          traceback=traceback.format_exc(), run_id=run_id,
                          payload_ref=snapshot.snapshot_id)
        logger.warning("auth_failed", source_id=snapshot.source_id, error=str(exc))


def _diff(
    store: Store, diff: DiffAgent, snapshot: Snapshot, run_id: str,
    client: LLMClient, outcome: SourceOutcome,
) -> tuple[ChangeAnalysis, str, str]:
    """Deterministic diff, then a model judgement on whether it matters.

    The line-count heuristic in `agent_3.tools.classify_change_severity()`
    scores a reworded navigation menu the same as a new capital requirement. It
    stays as the floor: when no model is reachable, its answer is kept and the
    item is marked degraded rather than dropped.
    """
    analysis = diff.analyze_changes(snapshot)
    added = removed = ""

    if analysis.change_detected and analysis.previous_hash:
        previous = store.snapshot_by_hash(snapshot.source_id, analysis.previous_hash)
        if previous is not None:
            added, removed = _added_removed(previous.text, snapshot.text)

    if not analysis.change_detected:
        store.checkpoint(Stage.DIFF, WorkState.DONE, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
        return analysis, added, removed

    try:
        verdict, meta = assess_change(
            removed=removed, added=added, source=snapshot.source, client=client
        )
    except LLMError as exc:
        outcome.degraded_stages.append(Stage.DIFF.value)
        store.checkpoint(Stage.DIFF, WorkState.DEGRADED, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id,
                         error=f"{type(exc).__name__}: {exc}")
        store.dead_letter(
            Stage.DIFF,
            f"{type(exc).__name__}: {exc} | providers tried: {_provider_chain(client)}",
            run_id=run_id, payload_ref=snapshot.snapshot_id,
        )
        logger.warning("diff_degraded", source_id=snapshot.source_id, error=str(exc),
                       providers=_provider_chain(client),
                       fallback_severity=analysis.severity.value)
        return analysis, added, removed

    analysis = analysis.model_copy(update={
        "severity": _SEVERITY[verdict.severity],
        "summary": f"{verdict.rationale} [{meta.provider}:{meta.model}]",
        "hitl_required": verdict.significant and verdict.severity in ("critical", "high"),
    })
    store.checkpoint(Stage.DIFF, WorkState.DONE, run_id=run_id,
                     source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
    logger.info("diff_assessed", source_id=snapshot.source_id, significant=verdict.significant,
                severity=verdict.severity, provider=meta.provider, cost_usd=meta.cost_usd)
    return analysis, added, removed


def _extract(
    store: Store, snapshot: Snapshot, analysis: ChangeAnalysis, added: str,
    run_id: str, client: LLMClient, outcome: SourceOutcome,
) -> float:
    """Extract obligations from the document, verify every citation, persist both sides.

    The input is the REAL extracted text. `agents/agent_4_legal/agent.py:62`
    passed `change_analysis["summary"]` -- a generated stat sentence like
    "Detected 12 added lines" -- so the model never saw the regulation. The
    prompt was built, formatted, and thrown away.
    """
    if _done(store, run_id, snapshot.source_id, Stage.EXTRACT)[0]:
        logger.info("stage_resumed", stage=Stage.EXTRACT.value, source_id=snapshot.source_id)
        return 0.0

    if not (analysis.change_detected or analysis.is_first_fetch):
        store.checkpoint(Stage.EXTRACT, WorkState.DONE, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
        logger.info("extract_skipped", source_id=snapshot.source_id, reason="no change")
        return 0.0

    text = snapshot.text[:MAX_EXTRACT_CHARS]
    context = ", ".join(analysis.change_types) or "content"
    if added:
        context += f" | newly added text:\n{added[:2000]}"

    try:
        report, meta = extract_obligations(
            text=text, source=snapshot.source, client=client, change_type=context
        )
    except (LLMError, ValueError) as exc:
        # ValueError: extract_obligations() refuses empty input rather than
        # letting a stage report success on nothing.
        outcome.state = WorkState.DEGRADED
        outcome.degraded_stages.append(Stage.EXTRACT.value)
        outcome.error = f"{type(exc).__name__}: {exc}"
        store.checkpoint(Stage.EXTRACT, WorkState.DEGRADED, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id,
                         error=outcome.error)
        store.dead_letter(
            Stage.EXTRACT,
            f"{outcome.error} | providers tried: {_provider_chain(client)}",
            run_id=run_id, payload_ref=snapshot.snapshot_id,
        )
        logger.warning("extract_degraded", source_id=snapshot.source_id, error=str(exc),
                       providers=_provider_chain(client), obligations_written=0)
        return 0.0

    produced_by = f"{meta.provider}:{meta.model}"
    store.save_obligations(
        ObligationRecord(
            snapshot_id=snapshot.snapshot_id,
            text=o.text,
            summary=o.summary,
            obligation_type=o.type,
            evidence_ref=o.text,   # the verified verbatim quote
            confidence=o.confidence,
            produced_by=produced_by,
            degraded=False,        # only a model ever writes one of these
            deadline=o.deadline,
        )
        for o in report.kept
    )

    # A rejected quote is a fabrication event. Dropping it silently would make
    # a model that invents citations indistinguishable from one that does not,
    # so each one is kept whole in `dead_letters` and counted into the run's
    # fabrication_rate.
    for obligation, reason in report.rejected:
        store.dead_letter(
            Stage.EXTRACT, f"rejected citation ({reason}): {obligation.text!r}",
            run_id=run_id, payload_ref=snapshot.snapshot_id,
        )

    outcome.obligations = len(report.kept)
    outcome.rejected = len(report.rejected)
    store.checkpoint(Stage.EXTRACT, WorkState.DONE, run_id=run_id,
                     source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
    logger.info("extract_complete", source_id=snapshot.source_id, kept=len(report.kept),
                rejected=len(report.rejected), fabrication_rate=report.fabrication_rate,
                produced_by=produced_by, cost_usd=meta.cost_usd)
    return meta.cost_usd


# =============================================================================
# Run
# =============================================================================

def run_pipeline(
    source_ids: list[str],
    *,
    run_id: str,
    store: Store,
    client: Optional[LLMClient] = None,
) -> RunResult:
    """Run every named source through ingest -> auth -> diff -> extract.

    `client` defaults to an `LLMClient` backed by the `llm_cache` table, so a
    resumed or repeated run never pays twice for an identical prompt. Pass one
    explicitly to inject providers.
    """
    if client is None:
        client = LLMClient(cache=store.llm_cache())

    structlog.contextvars.bind_contextvars(run_id=run_id)
    store.start_run(run_id)

    by_id = {s.id: s for s in store.sources(enabled_only=False)}
    ingest = IngestionAgent(store, sources=[by_id[i] for i in source_ids if i in by_id])
    auth = AuthenticityAgent()
    diff = DiffAgent(store)

    result = RunResult(run_id=run_id)
    logger.info("run_started", sources=len(source_ids), providers=_provider_chain(client))

    for source_id in source_ids:
        spec = by_id.get(source_id)
        if spec is None:
            # An unknown id is a configuration error, not a reason to abandon
            # the other seventeen sources.
            result.outcomes.append(SourceOutcome(source_id, WorkState.FAILED,
                                                 error="unknown source id"))
            store.dead_letter(Stage.INGEST, f"unknown source id: {source_id!r}", run_id=run_id)
            logger.error("unknown_source", source_id=source_id)
            continue

        outcome = SourceOutcome(source_id=source_id, state=WorkState.DONE)
        try:
            snapshot = _ingest(store, ingest, spec, run_id)
            outcome.snapshot_id = snapshot.snapshot_id
            outcome.changed = snapshot.changed

            _auth(store, auth, snapshot, run_id)

            analysis, added, _removed = _diff(store, diff, snapshot, run_id, client, outcome)
            outcome.severity = analysis.severity.value
            if outcome.degraded_stages:
                outcome.state = WorkState.DEGRADED

            result.cost_usd += _extract(
                store, snapshot, analysis, added, run_id, client, outcome
            )
        except Exception as exc:
            # Anything the stages did not classify: fetch failure, parse
            # failure, a bug. One source, one dead letter, run continues.
            outcome.state = WorkState.FAILED
            outcome.error = f"{type(exc).__name__}: {exc}"
            store.checkpoint(Stage.INGEST, WorkState.FAILED, run_id=run_id,
                             source_id=source_id, error=outcome.error)
            store.dead_letter(Stage.INGEST, outcome.error, traceback=traceback.format_exc(),
                              run_id=run_id, payload_ref=spec.url)
            logger.error("source_failed", source_id=source_id, error=str(exc))

        result.kept += outcome.obligations
        result.rejected += outcome.rejected
        result.outcomes.append(outcome)

    outcome_label = (
        "failed" if len(result.failed) == len(result.outcomes) and result.outcomes
        else "degraded" if result.degraded or result.failed
        else "success"
    )
    store.finish_run(
        run_id, outcome_label,
        notes=f"{len(result.outcomes)} sources, {result.kept} obligations, "
              f"{result.rejected} rejected citations, ${result.cost_usd:.4f}",
        fabrication_rate=result.fabrication_rate,
    )
    logger.info("run_finished", outcome=outcome_label, obligations=result.kept,
                rejected=result.rejected, fabrication_rate=result.fabrication_rate,
                degraded=len(result.degraded), failed=len(result.failed),
                cost_usd=round(result.cost_usd, 4))
    structlog.contextvars.clear_contextvars()
    return result


def main(argv: Optional[list[str]] = None) -> RunResult:
    from utils.logger import configure_logging

    configure_logging()
    argv = list(sys.argv[1:] if argv is None else argv)

    store = Store()
    report = store.seed_sources_from_yaml()
    for ident, why in report.rejected:
        logger.warning("source_rejected", source=ident, reason=why)

    source_ids = argv or [s.id for s in store.sources()]
    run_id = f"run-{now_utc().strftime('%Y%m%d-%H%M%S')}"
    result = run_pipeline(source_ids, run_id=run_id, store=store)
    print(result)
    return result


if __name__ == "__main__":
    main()
