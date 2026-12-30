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

import contextlib
import difflib
import sys
import time
import traceback
from dataclasses import dataclass, field
from typing import Iterator, Optional

import structlog

from agents.agent_1_ingestion.agent import IngestionAgent
from agents.agent_2_auth.agent import AuthenticityAgent
from agents.agent_3_diff.agent import DiffAgent
from seraphs import metrics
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
from seraphs.resilience import (
    Abandoned,
    Deadline,
    Fault,
    Heartbeat,
    classify,
    retry,
    signature,
)
from utils.logger import get_logger

logger = get_logger(__name__)

# Characters per extraction call. Longer documents are read in several calls,
# never truncated. The overlap means a sentence straddling a cut is whole in at
# least one chunk; the duplicate it can produce is dropped by save_obligations().
CHUNK_CHARS = 20_000
CHUNK_OVERLAP = 500

# Attempts spent on one source WITHIN a run. Lower than `resilience.MAX_ATTEMPTS`
# on purpose: the schedule already retries everything every six hours, so the
# in-run budget only has to survive a blip. Five attempts with a 300-second cap
# is up to eight minutes on ONE source out of eighteen, inside a thirty-minute
# window -- the retry policy would become the reason the run misses its deadline.
INGEST_ATTEMPTS = 3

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
    verified: int = 0  # citations that checked out, including ones already stored
    degraded_stages: list[str] = field(default_factory=list)
    error: Optional[str] = None
    # Set when the source was never attempted: breaker open, or the run ran out
    # of its window. Distinguishes "we chose not to" from "we tried and failed".
    skipped: bool = False
    fault: Optional[str] = None


@dataclass
class RunResult:
    run_id: str
    outcomes: list[SourceOutcome] = field(default_factory=list)
    kept: int = 0
    rejected: int = 0
    verified: int = 0
    cost_usd: float = 0.0

    @property
    def fabrication_rate(self) -> Optional[float]:
        """Share of extracted obligations whose quote was not in the source.
        None when nothing was extracted -- 0.0 would claim a clean run."""
        total = self.verified + self.rejected
        return self.rejected / total if total else None

    @property
    def degraded(self) -> list[SourceOutcome]:
        return [o for o in self.outcomes if o.state is WorkState.DEGRADED]

    @property
    def failed(self) -> list[SourceOutcome]:
        return [o for o in self.outcomes if o.state is WorkState.FAILED]

    @property
    def skipped(self) -> list[SourceOutcome]:
        return [o for o in self.outcomes if o.skipped]

    @property
    def quarantined(self) -> list[SourceOutcome]:
        return [o for o in self.outcomes if o.state is WorkState.DEAD]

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


def _chunks(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> Iterator[str]:
    """Overlapping slices covering all of `text`, cut at a line or sentence end
    when there is one in the second half of the slice."""
    start = 0
    while len(text) - start > size:
        window = text[start:start + size]
        cut = max(window.rfind("\n"), window.rfind(". ") + 1)
        cut = cut if cut > size // 2 else size
        yield window[:cut]
        start += cut - overlap
    yield text[start:]


def _provider_chain(client: LLMClient) -> str:
    """Which providers were available to try. Recorded on every degradation so
    'no model was reachable' is answerable months later."""
    return ",".join(f"{p.name}:{p.model}" for p in client.providers) or "<none configured>"


def _done(store: Store, run_id: str, source_id: str, stage: Stage) -> tuple[bool, Optional[str]]:
    state, snapshot_id = store.stage_state(run_id, source_id, stage)
    return state == WorkState.DONE.value, snapshot_id


def _record_llm(meta) -> None:
    """Counters for one completed model call. Recorded here rather than inside
    `llm.py`, which is under test and not to be edited this phase."""
    metrics.llm_calls_total.labels(
        provider=meta.provider, outcome="cache_hit" if meta.cache_hit else "ok"
    ).inc()
    if meta.cost_usd:
        metrics.llm_cost_usd_total.inc(meta.cost_usd)


@contextlib.contextmanager
def _timed(stage: Stage) -> Iterator[None]:
    started = time.monotonic()
    try:
        yield
    finally:
        metrics.stage_duration_seconds.labels(stage=stage.value).observe(time.monotonic() - started)


@contextlib.contextmanager
def _leased(store: Store, stage: Stage, *, run_id: str, source_id: str) -> Iterator[Optional[str]]:
    """Hold the lease on one stage, heartbeating, and yield the previous error.

    The lease is what makes a hard kill recoverable: the row is left LEASED with
    an expiry in the past, and the next process's sweep reclaims it. Nothing
    reclaims a row whose lease is still in the future, because a slow stage and
    a dead one look identical from outside and only the clock can tell them
    apart.
    """
    item_id, prior_error = store.claim(stage, run_id=run_id, source_id=source_id)
    with Heartbeat(lambda: store.heartbeat(item_id)), _timed(stage):
        yield prior_error


# =============================================================================
# Stages
# =============================================================================

def _sleep_within(deadline: Deadline):
    """A `sleep` that can never outlast the run's own window. A 300-second
    backoff inside a run with 40 seconds left is 260 seconds of doing nothing
    and then missing the deadline anyway."""
    def sleep(seconds: float) -> None:
        time.sleep(max(0.0, min(seconds, deadline.remaining)))
    return sleep


def _record_source_failure(
    store: Store, run_id: str, spec: SourceSpec, outcome: SourceOutcome, exc: BaseException,
    stage: Stage = Stage.INGEST,
) -> None:
    """One source's run ended badly. Classify it, park it in the right state,
    and leave a replayable record.

    The distinction that matters: a TERMINAL or POISON failure is QUARANTINED
    (state DEAD) because another attempt is another identical failure, while an
    exhausted transient stays FAILED with a `next_attempt_at` -- it is expected
    back.
    """
    fault = exc.fault if isinstance(exc, Abandoned) else classify(exc)
    error = signature(exc.error if isinstance(exc, Abandoned) else exc)
    quarantined = fault in (Fault.TERMINAL, Fault.POISON)

    outcome.state = WorkState.DEAD if quarantined else WorkState.FAILED
    outcome.error, outcome.fault = error, fault.value

    store.checkpoint(
        stage, outcome.state, run_id=run_id, source_id=spec.id, error=error,
        retry_at=None if quarantined else now_utc(),
    )
    store.dead_letter(
        stage, error, traceback=traceback.format_exc(), run_id=run_id,
        source_id=spec.id, fault=fault.value, payload_ref=outcome.snapshot_id or spec.url,
    )
    logger.error("source_failed", source_id=spec.id, stage=stage.value, fault=fault.value,
                 quarantined=quarantined, error=error)


def _ingest(store: Store, ingest: IngestionAgent, spec: SourceSpec, run_id: str,
            deadline: Deadline) -> Snapshot:
    """Fetch, or reuse the snapshot a previous attempt of this run already fetched.

    Every failed attempt is recorded against the source's breaker. That is
    deliberate rather than once-per-run: a source that is down stays down for
    all five attempts, and a breaker that needed five separate RUNS to open
    would take a day and a half to notice an outage that the first run already
    proved.
    """
    resumable, snapshot_id = _done(store, run_id, spec.id, Stage.INGEST)
    if resumable and snapshot_id:
        existing = store.snapshot(snapshot_id)
        if existing is not None:
            logger.info("stage_resumed", stage=Stage.INGEST.value, source_id=spec.id,
                        snapshot_id=snapshot_id)
            return existing

    def failed(attempt: int, fault: Fault, delay: float, exc: BaseException) -> None:
        store.record_fetch_outcome(spec.id, ok=False, error=signature(exc))
        logger.warning("fetch_retry", source_id=spec.id, attempt=attempt, fault=fault.value,
                       delay_seconds=round(delay, 2), error=str(exc))

    with _leased(store, Stage.INGEST, run_id=run_id, source_id=spec.id) as prior_error:
        try:
            snapshot = retry(
                lambda: ingest.fetch_source(spec),
                attempts=INGEST_ATTEMPTS,
                prior_error=prior_error,
                sleep=_sleep_within(deadline),
                on_retry=failed,
            )
        except Abandoned as abandoned:
            # `fetch_source` records only its successes; without this the
            # breaker could never open on the pipeline's own code path.
            store.record_fetch_outcome(spec.id, ok=False, error=signature(abandoned.error))
            raise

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
        with _leased(store, Stage.AUTH, run_id=run_id, source_id=snapshot.source_id):
            proof = auth.verify_snapshot(snapshot)
        store.checkpoint(Stage.AUTH, WorkState.DONE, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
        logger.info("auth_complete", source_id=snapshot.source_id, verified=proof.verified,
                    confidence=proof.confidence, hitl_required=proof.hitl_required,
                    consensus=proof.consensus.get("consensus_score"),
                    consensus_conclusive=proof.consensus.get("conclusive"))
    except Exception as exc:
        store.checkpoint(Stage.AUTH, WorkState.FAILED, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id,
                         error=signature(exc))
        store.dead_letter(Stage.AUTH, signature(exc),
                          traceback=traceback.format_exc(), run_id=run_id,
                          source_id=snapshot.source_id, fault=Fault.TRANSIENT.value,
                          payload_ref=snapshot.snapshot_id)
        logger.warning("auth_failed", source_id=snapshot.source_id, error=str(exc))


def _diff(
    store: Store, diff: DiffAgent, snapshot: Snapshot, run_id: str,
    client: LLMClient, outcome: SourceOutcome,
) -> ChangeAnalysis:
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
        return analysis

    try:
        with _leased(store, Stage.DIFF, run_id=run_id, source_id=snapshot.source_id):
            verdict, meta = assess_change(
                removed=removed, added=added, source=snapshot.source, client=client
            )
        _record_llm(meta)
    except LLMError as exc:
        metrics.llm_calls_total.labels(provider="none", outcome="unavailable").inc()
        outcome.degraded_stages.append(Stage.DIFF.value)
        store.checkpoint(Stage.DIFF, WorkState.DEGRADED, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id,
                         error=f"{type(exc).__name__}: {exc}")
        store.dead_letter(
            Stage.DIFF,
            f"{signature(exc)} | providers tried: {_provider_chain(client)}",
            run_id=run_id, payload_ref=snapshot.snapshot_id,
            source_id=snapshot.source_id, fault=Fault.TRANSIENT.value,
        )
        logger.warning("diff_degraded", source_id=snapshot.source_id, error=str(exc),
                       providers=_provider_chain(client),
                       fallback_severity=analysis.severity.value)
        return analysis

    analysis = analysis.model_copy(update={
        "severity": _SEVERITY[verdict.severity],
        "summary": f"{verdict.rationale} [{meta.provider}:{meta.model}]",
        "hitl_required": verdict.significant and verdict.severity in ("critical", "high"),
    })
    store.checkpoint(Stage.DIFF, WorkState.DONE, run_id=run_id,
                     source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
    logger.info("diff_assessed", source_id=snapshot.source_id, significant=verdict.significant,
                severity=verdict.severity, provider=meta.provider, cost_usd=meta.cost_usd)
    return analysis


def _extract(
    store: Store, snapshot: Snapshot, run_id: str, client: LLMClient, outcome: SourceOutcome,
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

    if store.extraction_done(snapshot.snapshot_id):
        store.checkpoint(Stage.EXTRACT, WorkState.DONE, run_id=run_id,
                         source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
        logger.info("extract_skipped", source_id=snapshot.source_id, reason="already extracted")
        return 0.0

    cost = 0.0
    try:
        with _leased(store, Stage.EXTRACT, run_id=run_id, source_id=snapshot.source_id):
            # All chunks or nothing: a partial result marked DONE would never be
            # finished. Completed chunks are cached, so a retry pays only for
            # the ones that are left.
            results = []
            for chunk in _chunks(snapshot.text):
                results.append(extract_obligations(
                    # Nothing run-specific in here: the prompt is the cache key,
                    # and a retry must hit the chunks already paid for.
                    text=chunk, source=snapshot.source, client=client
                ))
                _record_llm(results[-1][1])
                cost += results[-1][1].cost_usd
    except (LLMError, ValueError) as exc:
        # ValueError: extract_obligations() refuses empty input rather than
        # letting a stage report success on nothing.
        metrics.llm_calls_total.labels(provider="none", outcome="unavailable").inc()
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
            source_id=snapshot.source_id, fault=Fault.TRANSIENT.value,
        )
        logger.warning("extract_degraded", source_id=snapshot.source_id, error=str(exc),
                       providers=_provider_chain(client), obligations_written=0)
        return cost  # chunks before the failure were still paid for

    kept = [(o, f"{meta.provider}:{meta.model}") for report, meta in results for o in report.kept]
    rejected = [r for report, _ in results for r in report.rejected]
    written = store.save_obligations(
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
        for o, produced_by in kept
    )

    # A rejected quote is a fabrication event. Dropping it silently would make
    # a model that invents citations indistinguishable from one that does not,
    # so each one is kept whole in `dead_letters` and counted into the run's
    # fabrication_rate.
    for obligation, reason in rejected:
        store.dead_letter(
            Stage.EXTRACT, f"rejected citation ({reason}): {obligation.text!r}",
            run_id=run_id, payload_ref=snapshot.snapshot_id,
            # Not a retry class: nothing failed, the model cited something that
            # was not there. Labelled so it never looks replayable.
            source_id=snapshot.source_id, fault="fabrication",
        )

    outcome.obligations = written
    outcome.rejected = len(rejected)
    outcome.verified = len(kept)
    store.checkpoint(Stage.EXTRACT, WorkState.DONE, run_id=run_id,
                     source_id=snapshot.source_id, snapshot_id=snapshot.snapshot_id)
    logger.info("extract_complete", source_id=snapshot.source_id, kept=len(kept),
                new=written, rejected=len(rejected), chunks=len(results), cost_usd=cost)
    return cost


# =============================================================================
# Run
# =============================================================================

def run_pipeline(
    source_ids: list[str],
    *,
    run_id: str,
    store: Store,
    client: Optional[LLMClient] = None,
    deadline: Optional[Deadline] = None,
) -> RunResult:
    """Run every named source through ingest -> auth -> diff -> extract.

    `client` defaults to an `LLMClient` backed by the `llm_cache` table, so a
    resumed or repeated run never pays twice for an identical prompt. Pass one
    explicitly to inject providers.

    Three things guard the run as a whole:

    * a **startup sweep** reclaims work items whose lease genuinely expired --
      the rows a hard-killed process left behind. Rows whose lease is still
      running are left alone; a slow stage and a dead one are indistinguishable
      except by the clock.
    * a **per-source breaker**: while it is open the source is SKIPPED and the
      run continues. Eighteen regulators are eighteen independent servers.
    * a **deadline**: a run that cannot finish inside its window stops with a
      ledger that says so, rather than overlapping the next scheduled run.
    """
    if client is None:
        client = LLMClient(cache=store.llm_cache(), budget=store.llm_budget())
    deadline = deadline or Deadline()

    structlog.contextvars.bind_contextvars(run_id=run_id)
    store.start_run(run_id)

    reclaimed = store.reclaim_expired_leases()
    if reclaimed:
        logger.warning("leases_reclaimed", count=reclaimed)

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

        if deadline.expired():
            # Not a failure of this source -- it was never tried. Skipping the
            # rest is what stops a wedged run from overlapping the next one.
            outcome.state, outcome.skipped = WorkState.PENDING, True
            outcome.error = "run deadline exceeded before this source was attempted"
            store.checkpoint(Stage.INGEST, WorkState.PENDING, run_id=run_id,
                             source_id=source_id, error=outcome.error)
            logger.warning("source_skipped", source_id=source_id, reason="deadline")
            result.outcomes.append(outcome)
            continue

        if not store.breaker_allows(source_id):
            state, failures = store.breaker_status(source_id)
            outcome.state, outcome.skipped = WorkState.PENDING, True
            outcome.error = f"circuit breaker {state} after {failures} consecutive failures"
            logger.warning("source_skipped", source_id=source_id, reason="breaker_open",
                           consecutive_failures=failures)
            result.outcomes.append(outcome)
            continue

        stage = Stage.INGEST  # what to blame if the next line raises
        try:
            snapshot = _ingest(store, ingest, spec, run_id, deadline)
            outcome.snapshot_id = snapshot.snapshot_id
            outcome.changed = snapshot.changed

            stage = Stage.AUTH
            _auth(store, auth, snapshot, run_id)

            stage = Stage.DIFF
            analysis = _diff(store, diff, snapshot, run_id, client, outcome)
            outcome.severity = analysis.severity.value
            if outcome.degraded_stages:
                outcome.state = WorkState.DEGRADED

            stage = Stage.EXTRACT
            result.cost_usd += _extract(
                store, snapshot, run_id, client, outcome
            )
        except Exception as exc:
            # Anything the stages did not classify: fetch failure, parse
            # failure, a bug. One source, one dead letter, run continues.
            _record_source_failure(store, run_id, spec, outcome, exc, stage)

        result.kept += outcome.obligations
        result.rejected += outcome.rejected
        result.verified += outcome.verified
        store.settle_source(source_id, run_id=run_id, state=outcome.state, error=outcome.error)
        result.outcomes.append(outcome)

    store.work_item_counts()  # refresh the ledger gauges

    attempted = [o for o in result.outcomes if not o.skipped]
    outcome_label = (
        "failed" if attempted and len(result.failed) + len(result.quarantined) == len(attempted)
        else "degraded" if result.degraded or result.failed or result.quarantined or result.skipped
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
    from dotenv import load_dotenv

    from utils.logger import configure_logging

    load_dotenv()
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
