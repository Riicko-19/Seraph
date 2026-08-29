"""
The pipeline spine: one typed object per stage boundary.

Before this module there were two schemas. Agent 1 emitted a nested
`EventEnvelope` wrapping `IngestionSnapshotPayload` (content at
`payload.hashes.sha256`); agents 2 and 3 read a flat dict
(`snapshot['sha256']`, `snapshot['text']`). They had never been run together,
and because agent 3 reached for its fields with `.get(key, "")`, a mismatch
never raised. It degraded to empty string and the stage reported success on
empty input.

So the rule here is: every stage takes a model and returns a model, and the
model validates. A stage that receives garbage raises at the boundary instead
of quietly producing a confident empty answer.

Two invariants are enforced structurally rather than by convention:

  * `Snapshot.changed` and `.is_first_fetch` are DERIVED from
    `previous_hash` vs `sha256`. Agent 1 used to overwrite its
    `last_hashes[source_id]` entry with the current hash and then read it back
    as `previous_hash`, so previous always equalled current and change
    detection was structurally incapable of reporting a change. Deriving the
    flags makes that bug unrepresentable.
  * `Snapshot.text` must be non-empty. An empty extraction is a failed fetch,
    not a successful one.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, computed_field, field_validator


def now_utc() -> datetime:
    """Timezone-aware UTC now.

    The `utcnow()` this replaces is deprecated in 3.12+ and, worse, returns a
    NAIVE datetime that raises `TypeError` the moment it is compared against an
    aware one -- which is exactly what the ledger does when it checks
    `lease_expires_at`.
    """
    return datetime.now(timezone.utc)


_SHA256 = re.compile(r"^[0-9a-f]{64}$")

SourceType = Literal["html", "pdf", "rss"]
Priority = Literal["critical", "high", "medium", "low"]


class Stage(str, Enum):
    """Pipeline stages. The work ledger keys retries on these."""
    INGEST = "ingest"
    AUTH = "auth"
    DIFF = "diff"
    EXTRACT = "extract"
    REMEDIATE = "remediate"


class WorkState(str, Enum):
    PENDING = "pending"
    LEASED = "leased"
    DONE = "done"
    FAILED = "failed"      # retryable
    DEGRADED = "degraded"  # completed without LLM judgement
    DEAD = "dead"          # terminal; a dead_letters row exists


class BreakerState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class Severity(str, Enum):
    NONE = "NONE"
    MINOR = "MINOR"
    MAJOR = "MAJOR"
    CRITICAL = "CRITICAL"


# =============================================================================
# Sources
# =============================================================================

class SourceSpec(BaseModel):
    """One regulatory source, as declared in config/sources.yaml.

    Validating this is what turns a malformed YAML entry into a named rejection
    instead of a row with a NULL url that fails months later mid-fetch.
    """
    id: str
    name: str
    url: str
    type: SourceType = "html"
    priority: Priority = "medium"
    schedule: Optional[str] = None
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def _http_only(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError(f"url must be http(s): {v!r}")
        return v


# =============================================================================
# Stage 1 output: Snapshot -- the object the whole pipeline is built around
# =============================================================================

class Snapshot(BaseModel):
    """Fetched content plus its identity.

    Field names are deliberately FLAT and match what agents 2 and 3 already
    reached for (`sha256`, `text`, `source`, `url`), so adapting them was a
    change of accessor, not of algorithm.
    """
    snapshot_id: str
    source_id: str
    source: str = Field(description="Human-readable source name; agents 2/3 read this")
    url: str
    type: SourceType
    fetched_at: datetime = Field(default_factory=now_utc)

    sha256: str
    text: str = Field(min_length=1, description="Normalized extracted text; empty means the fetch failed")
    content_type: str
    size_bytes: int = Field(ge=0)
    blob_path: Optional[str] = Field(
        default=None,
        description="Local path to the raw bytes. Replaces the IPFS CID: "
                    "tamper-evidence comes from the SHA-256 chain, not from content addressing.",
    )

    previous_hash: Optional[str] = Field(
        default=None,
        description="sha256 of the LAST snapshot of this source, read from the DB "
                    "BEFORE this one was stored. None means first fetch ever.",
    )
    meta: dict[str, Any] = Field(default_factory=dict)

    @field_validator("sha256", "previous_hash")
    @classmethod
    def _hex64(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not _SHA256.match(v):
            raise ValueError(f"not a lowercase sha256 hex digest: {v!r}")
        return v

    @field_validator("fetched_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_first_fetch(self) -> bool:
        return self.previous_hash is None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def changed(self) -> bool:
        """Derived, never assigned. See module docstring."""
        return self.previous_hash != self.sha256


# =============================================================================
# Stage 2 output: authenticity proof
# =============================================================================

class AuthProof(BaseModel):
    """Agent 2's verdict. The crypto sub-results stay as opaque dicts because
    the tools that build them (TLS, cert chain, Merkle) are correct and were
    not to be rewritten."""
    snapshot_id: str
    sha256: str
    verified: bool
    confidence: float = Field(ge=0.0, le=1.0)
    hitl_required: bool
    tls_proof: dict[str, Any]
    certificate: dict[str, Any]
    consensus: dict[str, Any]
    dns: dict[str, Any]
    domain_check: dict[str, Any]
    timestamp: dict[str, Any]
    witness: str
    verified_at: datetime = Field(default_factory=now_utc)


class AuthBatch(BaseModel):
    # None when nothing verified: an empty batch has no root, and inventing one
    # would produce a proof of nothing that looks like a proof of something.
    merkle_root: Optional[str] = None
    proofs: list[AuthProof]
    failures: list[dict[str, Any]] = Field(default_factory=list)
    verified_at: datetime = Field(default_factory=now_utc)


# =============================================================================
# Stage 3 output: change analysis
# =============================================================================

class ChangeAnalysis(BaseModel):
    snapshot_id: str
    source_id: str
    previous_snapshot_id: Optional[str] = None
    previous_hash: Optional[str] = None
    change_detected: bool
    is_first_fetch: bool
    severity: Severity
    change_types: list[str] = Field(default_factory=list)
    summary: str
    similarity_ratio: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    semantic_similarity: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    added_lines: int = 0
    removed_lines: int = 0
    changed_sections_count: int = 0
    new_obligations: list[str] = Field(default_factory=list)
    change_hash: Optional[str] = None
    hitl_required: bool = False
    analyzed_at: datetime = Field(default_factory=now_utc)


# =============================================================================
# Extraction output (persisted to `obligations`)
# =============================================================================

class ObligationRecord(BaseModel):
    """One extracted obligation, ready to persist.

    `evidence_ref` is the verbatim quote `seraphs.agents.verify_evidence()`
    checked against the source. `degraded` is true when the row was produced
    without LLM judgement (provider unavailable) -- so a reader can always tell
    a real extraction from a fallback.
    """
    snapshot_id: str
    text: str
    summary: str = ""
    obligation_type: str = "other"
    evidence_ref: str
    confidence: float = Field(ge=0.0, le=1.0)
    produced_by: str = Field(description="provider:model, or 'deterministic'")
    degraded: bool = False
    deadline: Optional[str] = None
