"""
Agent 3: Diff & Change Classifier.

Takes the current `Snapshot` and the previous one, returns a `ChangeAnalysis`.
The diffing in `tools.py` is unchanged.

What this stage used to do was the reason for Phase 1. Every field came out of
a `.get()` with a default::

    current_text  = snapshot.get("text", "")
    previous_text = previous_snapshot.get("text", "")
    current_hash  = snapshot.get("sha256", "")

Agent 1 emitted a nested envelope with none of those keys at the top level, so
each lookup returned `""`, the two empty strings compared equal, and the stage
reported "no change" -- successfully, on no input at all. Typed arguments mean
a mismatch now raises at the call, and `Snapshot.text` cannot be empty.

The in-memory `version_history` dict is gone too: the previous snapshot comes
from the `snapshots` table, so a restart does not lose the comparison baseline.
"""

from __future__ import annotations

from typing import Optional, Sequence

from agents.agent_3_diff import tools
from seraphs.db import Store
from seraphs.models import ChangeAnalysis, Severity, Snapshot, now_utc


class DiffAgent:
    """Agent 3: Diff & Change Classifier"""

    def __init__(self, store: Optional[Store] = None):
        # Optional so the stage can be exercised with an explicit previous
        # snapshot; when present, the baseline is looked up durably.
        self.store = store
        print("[INFO] Agent 3 initialized (Diff & Change Classifier)")

    def analyze_changes(
        self,
        snapshot: Snapshot,
        previous_snapshot: Optional[Snapshot] = None,
    ) -> ChangeAnalysis:
        """Compare a snapshot against the previous version of the same source."""
        if previous_snapshot is None and self.store is not None:
            previous_snapshot = self._lookup_previous(snapshot)

        print(f"\n[INFO] Analyzing changes: {snapshot.snapshot_id}")
        print(f"  Source: {snapshot.source}")

        if previous_snapshot is None:
            print("  Status: FIRST FETCH (no comparison)")
            return ChangeAnalysis(
                snapshot_id=snapshot.snapshot_id,
                source_id=snapshot.source_id,
                change_detected=False,
                is_first_fetch=True,
                severity=Severity.NONE,
                change_types=["first_fetch"],
                summary="First fetch of this regulatory source. No previous version to compare.",
                analyzed_at=now_utc(),
            )

        if previous_snapshot.source_id != snapshot.source_id:
            raise ValueError(
                f"cannot diff across sources: {previous_snapshot.source_id!r} vs "
                f"{snapshot.source_id!r}"
            )

        if snapshot.sha256 == previous_snapshot.sha256:
            print("  Status: NO CHANGE (identical hash)")
            return ChangeAnalysis(
                snapshot_id=snapshot.snapshot_id,
                source_id=snapshot.source_id,
                previous_snapshot_id=previous_snapshot.snapshot_id,
                previous_hash=previous_snapshot.sha256,
                change_detected=False,
                is_first_fetch=False,
                severity=Severity.NONE,
                change_types=["no_change"],
                summary="Content unchanged from previous version.",
                similarity_ratio=1.0,
                analyzed_at=now_utc(),
            )

        print("  Status: CHANGES DETECTED - analyzing...")

        previous_text, current_text = previous_snapshot.text, snapshot.text

        diff_result = tools.text_diff(previous_text, current_text)
        similarity = tools.semantic_similarity(previous_text, current_text)
        severity = tools.classify_change_severity(diff_result, similarity)
        change_types = tools.classify_change_type(diff_result, {"has_structural_change": False})
        changed_sections = tools.extract_changed_sections(previous_text, current_text, context_lines=2)
        new_obligations = tools.detect_new_obligations(previous_text, current_text)
        summary = tools.generate_change_summary(diff_result, severity, change_types)
        change_hash = tools.compute_change_hash(previous_snapshot.sha256, snapshot.sha256)

        result = ChangeAnalysis(
            snapshot_id=snapshot.snapshot_id,
            source_id=snapshot.source_id,
            previous_snapshot_id=previous_snapshot.snapshot_id,
            previous_hash=previous_snapshot.sha256,
            change_detected=True,
            is_first_fetch=False,
            severity=Severity(severity),
            change_types=change_types,
            summary=summary,
            similarity_ratio=diff_result["similarity_ratio"],
            semantic_similarity=similarity,
            added_lines=diff_result["added_lines"],
            removed_lines=diff_result["removed_lines"],
            changed_sections_count=len(changed_sections),
            new_obligations=new_obligations,
            change_hash=change_hash,
            hitl_required=severity in ("CRITICAL", "MAJOR") or bool(new_obligations),
            analyzed_at=now_utc(),
        )

        print(f"  Severity: {result.severity.value}")
        print(f"  Changes: +{result.added_lines} / -{result.removed_lines} lines")
        print(f"  Similarity: {similarity:.1%}")
        print(f"  New Obligations: {len(new_obligations)}")
        print(f"  HITL Required: {result.hitl_required}")

        return result

    def _lookup_previous(self, snapshot: Snapshot) -> Optional[Snapshot]:
        """Resolve the baseline from the database.

        `Snapshot.previous_hash` names it; None means Agent 1 saw no prior
        snapshot for this source, so there is nothing to diff against.
        """
        assert self.store is not None
        if snapshot.previous_hash is None:
            return None
        # Look the baseline up by hash, not by "most recent row" -- by the time
        # this stage runs, the current snapshot is itself the most recent row.
        return self.store.snapshot_by_hash(snapshot.source_id, snapshot.previous_hash)

    def analyze_batch(self, snapshots: Sequence[Snapshot]) -> list[ChangeAnalysis]:
        """Analyze a batch. Each snapshot's baseline is resolved individually."""
        print(f"\n[INFO] Analyzing batch of {len(snapshots)} snapshots...")

        results = [self.analyze_changes(snap) for snap in snapshots]

        changed = sum(1 for r in results if r.change_detected)
        print("\n[SUCCESS] Batch analysis complete:")
        print(f"  Total: {len(results)}")
        print(f"  Changes: {changed}")
        print(f"  Critical: {sum(1 for r in results if r.severity is Severity.CRITICAL)}, "
              f"Major: {sum(1 for r in results if r.severity is Severity.MAJOR)}")
        print(f"  HITL Required: {sum(1 for r in results if r.hitl_required)}")

        return results
