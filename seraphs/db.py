"""
The durable store. SQLite, SQLAlchemy 2.0, eight tables.

Load is 18 sources every 6 hours -- 72 events a day. SQLite in WAL mode
handles that with room to spare, and it does it without a daemon to keep
running, a port to secure, or a second thing to be down at 3am.

Two design points carry weight:

  * `UNIQUE(source_id, sha256)` on `snapshots`. Re-running the ingest stage
    for a source whose content has not changed is an insert-or-ignore, not a
    duplicate row -- and therefore not a duplicate obligation downstream.
    Idempotency is a schema property here, not something every retry path has
    to remember to implement.

  * `PRAGMA synchronous=FULL`. WAL's default (`NORMAL`) can lose the tail of
    the log on power loss. For a ledger that claims "resuming a crashed run
    equals continuing it", losing the last few committed work items is the one
    failure that makes the claim false.

`last_snapshot()` is what replaces Agent 1's in-memory `last_hashes` dict.
That dict meant every process restart re-reported every source as new.
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, MutableMapping, Optional

import yaml
from pydantic import ValidationError
from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    create_engine,
    event,
    func,
    select,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from seraphs import metrics
from seraphs.llm import CostBudget
from seraphs.models import (
    BreakerState,
    Snapshot,
    SourceSpec,
    Stage,
    WorkState,
    now_utc,
)
from seraphs.resilience import breaker_after, breaker_gate

DEFAULT_DB_PATH = "seraphs.db"
DEFAULT_BLOB_DIR = "blobs"   # sibling of the database file, see Store.__init__
BACKUPS_KEPT = 7

# How long a claimed work item stays claimed without a heartbeat. Long enough
# that a slow-but-alive stage is never stolen, short enough that a crashed one
# is reclaimed on the next run rather than the next quarter.
LEASE_SECONDS = 300


# =============================================================================
# UTC-aware datetime column
# =============================================================================

class UtcDateTime(TypeDecorator):
    """Store aware UTC, read back aware UTC.

    SQLite has no timezone type, so a plain `DateTime` column round-trips an
    aware datetime into a NAIVE one. Comparing that against `now_utc()` raises
    `TypeError: can't compare offset-naive and offset-aware datetimes` -- at
    lease-expiry check time, i.e. only under load. Fix it once, in the column.
    """
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], dialect) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def process_result_value(self, value: Optional[datetime], dialect) -> Optional[datetime]:
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class Base(DeclarativeBase):
    pass


# =============================================================================
# Tables
# =============================================================================

class Run(Base):
    """One scheduled execution of the pipeline."""
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now_utc, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(UtcDateTime)
    outcome: Mapped[Optional[str]] = mapped_column(String(32))
    notes: Mapped[Optional[str]] = mapped_column(Text)
    # Share of extracted obligations whose quote was NOT in the source. This is
    # the extraction layer's error rate; if it drifts up, the model or the
    # prompt regressed. NULL means the run extracted nothing to measure.
    fabrication_rate: Mapped[Optional[float]] = mapped_column(Float)


class Source(Base):
    """Runtime replacement for config/sources.yaml."""
    __tablename__ = "sources"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False, default="html")
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    schedule: Mapped[Optional[str]] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    breaker_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default=BreakerState.CLOSED.value
    )
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_fetch_at: Mapped[Optional[datetime]] = mapped_column(UtcDateTime)
    last_error: Mapped[Optional[str]] = mapped_column(Text)


class SnapshotRow(Base):
    """Fetched content plus its hash. The UNIQUE constraint is load-bearing."""
    __tablename__ = "snapshots"
    __table_args__ = (
        UniqueConstraint("source_id", "sha256", name="uq_snapshots_source_sha256"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    snapshot_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    source_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("sources.id"), nullable=False, index=True
    )
    source_name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)

    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    blob_path: Mapped[Optional[str]] = mapped_column(Text)

    previous_hash: Mapped[Optional[str]] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now_utc, nullable=False)
    # `fetched_at` is when this content was FIRST captured and never moves. This
    # is when it last became the live version: a page that goes A -> B -> A has
    # two rows, and without it B stays "latest" forever.
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(UtcDateTime)
    meta_json: Mapped[Optional[str]] = mapped_column(Text)

    def to_model(self) -> Snapshot:
        return Snapshot(
            snapshot_id=self.snapshot_id,
            source_id=self.source_id,
            source=self.source_name,
            url=self.url,
            type=self.type,  # type: ignore[arg-type]
            fetched_at=self.fetched_at,
            sha256=self.sha256,
            text=self.text,
            content_type=self.content_type,
            size_bytes=self.size_bytes,
            blob_path=self.blob_path,
            previous_hash=self.previous_hash,
            meta=json.loads(self.meta_json) if self.meta_json else {},
        )

    @classmethod
    def from_model(cls, s: Snapshot) -> "SnapshotRow":
        return cls(
            snapshot_id=s.snapshot_id,
            source_id=s.source_id,
            source_name=s.source,
            url=s.url,
            type=s.type,
            sha256=s.sha256,
            text=s.text,
            content_type=s.content_type,
            size_bytes=s.size_bytes,
            blob_path=s.blob_path,
            previous_hash=s.previous_hash,
            fetched_at=s.fetched_at,
            meta_json=json.dumps(s.meta, default=str) if s.meta else None,
        )


class WorkItem(Base):
    """The job ledger. One row per (stage, unit of work)."""
    __tablename__ = "work_items"
    __table_args__ = (
        # `checkpoint()` and `claim()` both do select-then-insert. With one
        # worker that is fine; with two, both selects miss and both insert, and
        # the stage runs twice. The constraint is what makes the read-modify-
        # write safe -- SQLite raises instead of duplicating, and the loser
        # re-reads. Replayed items carry run_id=NULL, and SQLite treats NULLs
        # as distinct, so replays never collide with the run they came from.
        UniqueConstraint("run_id", "source_id", "stage", name="uq_work_items_run_source_stage"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), ForeignKey("runs.run_id"), index=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    source_id: Mapped[Optional[str]] = mapped_column(String(64), ForeignKey("sources.id"))
    snapshot_id: Mapped[Optional[str]] = mapped_column(String(128))

    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default=WorkState.PENDING.value, index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(UtcDateTime, index=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(UtcDateTime)
    last_error: Mapped[Optional[str]] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now_utc, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=now_utc, onupdate=now_utc, nullable=False
    )


class ObligationRow(Base):
    """Extraction output."""
    __tablename__ = "obligations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    snapshot_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    obligation_type: Mapped[str] = mapped_column(String(32), nullable=False, default="other")
    evidence_ref: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    produced_by: Mapped[str] = mapped_column(String(128), nullable=False)
    degraded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    deadline: Mapped[Optional[str]] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now_utc, nullable=False)


class LLMCacheRow(Base):
    """Response cache, keyed on the sha256 LLMClient already computes."""
    __tablename__ = "llm_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now_utc, nullable=False)


class LLMSpend(Base):
    """Model spend per UTC day. The ceiling is daily, so it must outlive a run."""
    __tablename__ = "llm_spend"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


class DeadLetter(Base):
    """Terminal failures. Kept whole so a fixed bug can be replayed against them."""
    __tablename__ = "dead_letters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[Optional[str]] = mapped_column(String(64))
    work_item_id: Mapped[Optional[int]] = mapped_column(Integer)
    stage: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # Which source failed, and how it was classified. Without the source id a
    # dead letter cannot be replayed -- payload_ref held a URL or a snapshot id
    # depending on the stage that wrote it, and neither identifies the work.
    source_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    fault: Mapped[Optional[str]] = mapped_column(String(16))
    error: Mapped[str] = mapped_column(Text, nullable=False)
    traceback: Mapped[Optional[str]] = mapped_column(Text)
    payload_ref: Mapped[Optional[str]] = mapped_column(Text)
    replayed_at: Mapped[Optional[datetime]] = mapped_column(UtcDateTime)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now_utc, nullable=False)


# =============================================================================
# Engine
# =============================================================================

def make_engine(db_path: str = DEFAULT_DB_PATH, *, echo: bool = False) -> Engine:
    """SQLite engine with WAL and synchronous=FULL."""
    engine = create_engine(f"sqlite:///{db_path}", echo=echo, future=True)

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=FULL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return engine


# =============================================================================
# LLM cache -- a MutableMapping[str, str] backed by `llm_cache`
# =============================================================================

class SqlLLMCache(MutableMapping[str, str]):
    """`LLMClient.cache` accepts any MutableMapping[str, str]; this is one.

    Implemented against the existing interface rather than by changing
    `seraphs/llm.py`, which is built and tested.
    """

    def __init__(self, session_factory: sessionmaker[Session]):
        self._sf = session_factory

    def __getitem__(self, key: str) -> str:
        with self._sf() as s:
            row = s.get(LLMCacheRow, key)
            if row is None:
                raise KeyError(key)
            return row.value

    def __setitem__(self, key: str, value: str) -> None:
        with self._sf() as s:
            row = s.get(LLMCacheRow, key)
            if row is None:
                s.add(LLMCacheRow(key=key, value=value))
            else:
                row.value = value
            s.commit()

    def __delitem__(self, key: str) -> None:
        with self._sf() as s:
            row = s.get(LLMCacheRow, key)
            if row is None:
                raise KeyError(key)
            s.delete(row)
            s.commit()

    def __contains__(self, key: object) -> bool:
        # LLMClient does `if key in self.cache` before `self.cache[key]`;
        # the MutableMapping default would raise-and-catch on every miss.
        if not isinstance(key, str):
            return False
        with self._sf() as s:
            return s.get(LLMCacheRow, key) is not None

    def __iter__(self) -> Iterator[str]:
        with self._sf() as s:
            return iter(list(s.scalars(select(LLMCacheRow.key))))

    def __len__(self) -> int:
        with self._sf() as s:
            return len(list(s.scalars(select(LLMCacheRow.key))))


class DailyBudget(CostBudget):
    """`CostBudget` whose running total lives in `llm_spend`, keyed by UTC day.

    The in-memory one starts at zero with every `LLMClient`, i.e. every run, so
    the "daily" ceiling was really a per-run ceiling.
    """

    def __init__(self, session_factory: sessionmaker[Session], daily_limit_usd: float):
        super().__init__(daily_limit_usd=daily_limit_usd)
        self._sf = session_factory

    @staticmethod
    def _today() -> str:
        return now_utc().date().isoformat()

    def check(self) -> None:
        with self._sf() as s:
            row = s.get(LLMSpend, self._today())
            self.spent_usd = row.usd if row else 0.0
        super().check()

    def record(self, usd: float) -> None:
        with self._sf() as s:
            stmt = sqlite_insert(LLMSpend).values(day=self._today(), usd=usd)
            s.execute(stmt.on_conflict_do_update(
                index_elements=[LLMSpend.day], set_={"usd": LLMSpend.usd + usd}))
            s.commit()


# =============================================================================
# Seeding
# =============================================================================

class SeedReport:
    """What seeding actually did. Rejections are RETURNED, never swallowed --
    config/sources.yaml has entries that lost fields in a bad merge, and a
    seeder that silently skipped them would hide that."""

    def __init__(self) -> None:
        self.inserted: list[str] = []
        self.updated: list[str] = []
        self.rejected: list[tuple[str, str]] = []

    @property
    def ok(self) -> bool:
        return not self.rejected

    def __repr__(self) -> str:
        return (
            f"SeedReport(inserted={len(self.inserted)}, updated={len(self.updated)}, "
            f"rejected={len(self.rejected)})"
        )


def parse_sources_yaml(path: str = "config/sources.yaml") -> tuple[list[SourceSpec], list[tuple[str, str]]]:
    """Validate every entry. Returns (specs, rejections)."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    specs: list[SourceSpec] = []
    rejected: list[tuple[str, str]] = []
    seen: set[str] = set()

    for i, entry in enumerate(raw.get("sources") or []):
        ident = (entry or {}).get("id") or f"<entry {i}>"
        try:
            spec = SourceSpec.model_validate(entry)
        except ValidationError as exc:
            rejected.append((ident, "; ".join(e["msg"] for e in exc.errors())))
            continue
        if spec.id in seen:
            rejected.append((spec.id, "duplicate id"))
            continue
        seen.add(spec.id)
        specs.append(spec)

    return specs, rejected


# =============================================================================
# Store
# =============================================================================

class Store:
    """Everything the stages need from the database, behind one object."""

    def __init__(
        self,
        db_path: str | None = None,
        *,
        blob_dir: str | Path | None = None,
        create: bool = True,
    ):
        # `SERAPHS_DB` already redirects Alembic (see migrations/env.py); it has
        # to redirect the application too, or `alembic upgrade head` and the
        # code it migrates for point at different files.
        self.db_path = db_path or os.getenv("SERAPHS_DB", DEFAULT_DB_PATH)
        # Beside the database, not in the working directory: on a host with a
        # mounted disk the database is on the disk and the cwd is not, so blobs
        # (the raw evidence) vanished on every redeploy.
        self.blob_dir = Path(blob_dir) if blob_dir else Path(self.db_path).parent / DEFAULT_BLOB_DIR
        # Per-store so a deployment whose stages are fast can hold shorter
        # leases (a crash is then noticed in seconds, not minutes) without
        # every call site passing the number.
        self.lease_seconds = LEASE_SECONDS
        self.engine = make_engine(self.db_path)
        self.session_factory = sessionmaker(bind=self.engine, future=True)
        if create:
            Base.metadata.create_all(self.engine)
            self._stamp_head()

    def _stamp_head(self) -> None:
        """Record the current head in `alembic_version`.

        `create_all()` builds the schema without telling Alembic, so a later
        `alembic upgrade head` on the same file would try to re-create tables
        that already exist. Stamping keeps the two paths from disagreeing.
        Best-effort: a missing migrations/ directory is not a reason to refuse
        to open the database.
        """
        try:
            from alembic.config import Config
            from alembic.runtime.migration import MigrationContext
            from alembic.script import ScriptDirectory

            ini = Path(__file__).resolve().parents[1] / "alembic.ini"
            if not ini.exists():
                return
            head = ScriptDirectory.from_config(Config(str(ini))).get_current_head()
            if head is None:
                return
            with self.engine.begin() as conn:
                ctx = MigrationContext.configure(conn)
                if ctx.get_current_revision() is None:
                    ctx.stamp(ScriptDirectory.from_config(Config(str(ini))), "head")
        except Exception:  # pragma: no cover - stamping is a convenience
            pass

    # -- plumbing ----------------------------------------------------------

    @contextmanager
    def session(self) -> Iterator[Session]:
        s = self.session_factory()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def llm_cache(self) -> SqlLLMCache:
        return SqlLLMCache(self.session_factory)

    def llm_budget(self) -> DailyBudget:
        return DailyBudget(self.session_factory,
                           float(os.getenv("LLM_DAILY_BUDGET_USD") or CostBudget.daily_limit_usd))

    def close(self) -> None:
        self.engine.dispose()

    # -- sources -----------------------------------------------------------

    def seed_sources(self, specs: Iterable[SourceSpec]) -> SeedReport:
        report = SeedReport()
        with self.session() as s:
            for spec in specs:
                row = s.get(Source, spec.id)
                if row is None:
                    s.add(Source(
                        id=spec.id, name=spec.name, url=spec.url, type=spec.type,
                        priority=spec.priority, schedule=spec.schedule, enabled=spec.enabled,
                    ))
                    report.inserted.append(spec.id)
                else:
                    row.name, row.url, row.type = spec.name, spec.url, spec.type
                    row.priority, row.schedule, row.enabled = spec.priority, spec.schedule, spec.enabled
                    report.updated.append(spec.id)
        return report

    def seed_sources_from_yaml(self, path: str = "config/sources.yaml") -> SeedReport:
        specs, rejected = parse_sources_yaml(path)
        report = self.seed_sources(specs)
        report.rejected.extend(rejected)
        return report

    def sources(self, *, enabled_only: bool = True) -> list[SourceSpec]:
        with self.session() as s:
            q = select(Source)
            if enabled_only:
                q = q.where(Source.enabled.is_(True))
            return [
                SourceSpec(
                    id=r.id, name=r.name, url=r.url, type=r.type,  # type: ignore[arg-type]
                    priority=r.priority, schedule=r.schedule, enabled=r.enabled,  # type: ignore[arg-type]
                )
                for r in s.scalars(q)
            ]

    def record_fetch_outcome(self, source_id: str, *, ok: bool, error: str | None = None) -> None:
        """Circuit-breaker bookkeeping, persisted -- so it survives the restart
        that repeated failure tends to cause."""
        with self.session() as s:
            row = s.get(Source, source_id)
            if row is None:
                return
            state, failures = breaker_after(ok, row.breaker_state, row.consecutive_failures)
            # `last_fetch_at` doubles as "when did the breaker open": while OPEN
            # no fetch happens, so it stays pinned at the failure that opened it
            # and the 30-minute cooldown is measured from the right instant.
            row.last_fetch_at = now_utc()
            row.breaker_state, row.consecutive_failures = state.value, failures
            row.last_error = None if ok else error
        metrics.fetch_total.labels(source=source_id, outcome="ok" if ok else "error").inc()
        metrics.breaker_state.labels(source=source_id).set(metrics.BREAKER_LEVEL[state.value])

    def breaker_allows(self, source_id: str) -> bool:
        """May we fetch this source? Applies the OPEN -> HALF_OPEN transition
        and persists it, so the one probe after the cooldown is granted exactly
        once even across processes."""
        with self.session() as s:
            row = s.get(Source, source_id)
            if row is None:
                return True
            state, allowed = breaker_gate(
                row.breaker_state, row.consecutive_failures, row.last_fetch_at, now_utc()
            )
            row.breaker_state = state.value
        metrics.breaker_state.labels(source=source_id).set(metrics.BREAKER_LEVEL[state.value])
        return allowed

    def breaker_status(self, source_id: str) -> tuple[str, int]:
        with self.session() as s:
            row = s.get(Source, source_id)
            return (row.breaker_state, row.consecutive_failures) if row else ("closed", 0)

    # -- snapshots ---------------------------------------------------------

    def last_snapshot(self, source_id: str) -> Optional[Snapshot]:
        """Most recent snapshot for a source. This is Agent 1's `last_hashes`,
        made durable -- which is what stops every restart re-reporting every
        source as new."""
        with self.session() as s:
            row = s.scalars(
                select(SnapshotRow)
                .where(SnapshotRow.source_id == source_id)
                .order_by(func.coalesce(SnapshotRow.last_seen_at, SnapshotRow.fetched_at).desc(),
                          SnapshotRow.id.desc())
                .limit(1)
            ).first()
            return row.to_model() if row else None

    def last_hash(self, source_id: str) -> Optional[str]:
        snap = self.last_snapshot(source_id)
        return snap.sha256 if snap else None

    def save_snapshot(self, snap: Snapshot, raw: bytes | None = None) -> bool:
        """Persist a snapshot and its raw bytes. Returns False when
        `UNIQUE(source_id, sha256)` says we already have this exact content --
        which makes re-running the ingest stage safe rather than duplicative.
        """
        with self.session() as s:
            existing = s.scalars(
                select(SnapshotRow).where(
                    SnapshotRow.source_id == snap.source_id,
                    SnapshotRow.sha256 == snap.sha256,
                )
            ).first()
            if existing is not None:
                return False
            if raw is not None:
                snap = snap.model_copy(update={"blob_path": str(self.write_blob(snap.sha256, raw))})
            s.add(SnapshotRow.from_model(snap))
        return True

    def mark_live_again(self, snapshot_id: str, previous_hash: str) -> None:
        """The source reverted to content we already hold. `UNIQUE(source_id,
        sha256)` means there is no second row to insert, so move this one."""
        with self.session() as s:
            row = s.scalars(
                select(SnapshotRow).where(SnapshotRow.snapshot_id == snapshot_id)
            ).one()
            row.last_seen_at, row.previous_hash = now_utc(), previous_hash

    def snapshot_by_hash(self, source_id: str, sha256: str) -> Optional[Snapshot]:
        """Exactly one row can match, by UNIQUE(source_id, sha256)."""
        with self.session() as s:
            row = s.scalars(
                select(SnapshotRow).where(
                    SnapshotRow.source_id == source_id,
                    SnapshotRow.sha256 == sha256,
                )
            ).first()
            return row.to_model() if row else None

    def snapshot(self, snapshot_id: str) -> Optional[Snapshot]:
        with self.session() as s:
            row = s.scalars(
                select(SnapshotRow).where(SnapshotRow.snapshot_id == snapshot_id)
            ).first()
            return row.to_model() if row else None

    # -- blobs -------------------------------------------------------------

    def write_blob(self, sha256: str, raw: bytes) -> Path:
        """Local content-addressed blob. Replaces the IPFS put: the SHA-256
        chain already provides tamper-evidence, and IPFS added a daemon
        dependency for addressing we compute ourselves."""
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise ValueError("blob does not match its declared sha256")
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        path = self.blob_dir / sha256
        if not path.exists():
            path.write_bytes(raw)
        return path

    def read_blob(self, sha256: str) -> bytes:
        return (self.blob_dir / sha256).read_bytes()

    # -- ledger ------------------------------------------------------------

    def start_run(self, run_id: str) -> None:
        """Idempotent: resuming a crashed run reuses its row rather than
        colliding with the primary key."""
        with self.session() as s:
            if s.get(Run, run_id) is None:
                s.add(Run(run_id=run_id, started_at=now_utc()))

    def finish_run(
        self,
        run_id: str,
        outcome: str,
        notes: str | None = None,
        *,
        fabrication_rate: float | None = None,
    ) -> None:
        with self.session() as s:
            row = s.get(Run, run_id)
            if row is not None:
                row.finished_at, row.outcome, row.notes = now_utc(), outcome, notes
                row.fabrication_rate = fabrication_rate

    def checkpoint(
        self,
        stage: Stage,
        state: WorkState,
        *,
        run_id: str,
        source_id: str,
        snapshot_id: str | None = None,
        error: str | None = None,
        retry_at: datetime | None = None,
    ) -> None:
        """Record the outcome of one (run, source, stage) in the ledger.

        Upsert rather than insert: resuming a run reuses the row, so `attempts`
        counts real attempts instead of accumulating one row per retry. This is
        the checkpoint `run_pipeline()` writes after every stage -- a crash
        resumes at the first stage that is not DONE.
        """
        with self.session() as s:
            row = s.scalars(
                select(WorkItem).where(
                    WorkItem.run_id == run_id,
                    WorkItem.source_id == source_id,
                    WorkItem.stage == stage.value,
                )
            ).first()
            if row is None:
                # `attempts=0` explicitly: column defaults are applied at flush,
                # so a freshly constructed row has None there until then.
                row = WorkItem(run_id=run_id, source_id=source_id, stage=stage.value, attempts=0)
                s.add(row)
            # A leased row already had this attempt counted by `claim()`.
            # Counting it again here would double every number the retry and
            # poison logic reads.
            if row.state != WorkState.LEASED.value:
                row.attempts += 1
            row.state = state.value
            row.last_error = error
            row.lease_expires_at = None  # the work is over; stop holding the lease
            # NULL means "do not come back": a quarantined item is not waiting
            # for a clock, it is waiting for a human or a replay.
            row.next_attempt_at = retry_at
            if snapshot_id is not None:
                row.snapshot_id = snapshot_id

    def stage_state(
        self, run_id: str, source_id: str, stage: Stage
    ) -> tuple[Optional[str], Optional[str]]:
        """`(state, snapshot_id)` for one ledger row; `(None, None)` if it never ran."""
        with self.session() as s:
            row = s.scalars(
                select(WorkItem).where(
                    WorkItem.run_id == run_id,
                    WorkItem.source_id == source_id,
                    WorkItem.stage == stage.value,
                )
            ).first()
            return (row.state, row.snapshot_id) if row else (None, None)

    def extraction_done(self, snapshot_id: str) -> bool:
        """Has ANY run finished extracting this content?

        This, not "did the page change since last fetch", decides whether to
        extract. A run that fetched a new circular and then lost the model left
        a page that looks unchanged to every later run.
        """
        with self.session() as s:
            return s.scalars(
                select(WorkItem.id).where(
                    WorkItem.stage == Stage.EXTRACT.value,
                    WorkItem.state == WorkState.DONE.value,
                    WorkItem.snapshot_id == snapshot_id,
                ).limit(1)
            ).first() is not None

    # -- leases ------------------------------------------------------------

    def claim(
        self,
        stage: Stage,
        *,
        run_id: str,
        source_id: str,
        lease_seconds: int | None = None,
    ) -> tuple[int, Optional[str]]:
        """Take the lease on one (run, source, stage). Returns
        `(work_item_id, previous error)`.

        The previous error is what makes poison detectable: an identical
        signature two attempts running means the retry changed nothing.
        """
        now = now_utc()
        ttl = self.lease_seconds if lease_seconds is None else lease_seconds
        with self.session() as s:
            row = s.scalars(
                select(WorkItem).where(
                    WorkItem.run_id == run_id,
                    WorkItem.source_id == source_id,
                    WorkItem.stage == stage.value,
                )
            ).first()
            if row is None:
                row = WorkItem(run_id=run_id, source_id=source_id, stage=stage.value, attempts=0)
                s.add(row)
            prior_error = row.last_error
            row.state = WorkState.LEASED.value
            row.attempts += 1
            row.lease_expires_at = now + timedelta(seconds=ttl)
            row.next_attempt_at = None
            s.flush()
            return row.id, prior_error

    def heartbeat(self, work_item_id: int, *, lease_seconds: int | None = None) -> None:
        """Push the lease out while the work is genuinely still running.

        Conditional on the row still being LEASED: if a sweep already reclaimed
        it, this must not silently take it back.
        """
        with self.session() as s:
            s.execute(
                WorkItem.__table__.update()
                .where(WorkItem.id == work_item_id, WorkItem.state == WorkState.LEASED.value)
                .values(lease_expires_at=now_utc() + timedelta(
                    seconds=self.lease_seconds if lease_seconds is None else lease_seconds))
            )

    def reclaim_expired_leases(self, *, now: Optional[datetime] = None) -> int:
        """Startup sweep. Returns how many rows were reclaimed.

        `lease_expires_at < now` is the ONLY test. A row sitting in LEASED is
        not evidence of a dead worker -- a slow fetch looks identical -- so a
        sweep that reclaimed on state alone would hand live work to a second
        worker and run the stage twice. One conditional UPDATE, so two workers
        sweeping at once cannot both win the same row.
        """
        now = now or now_utc()
        with self.session() as s:
            result = s.execute(
                WorkItem.__table__.update()
                .where(
                    WorkItem.state == WorkState.LEASED.value,
                    WorkItem.lease_expires_at.is_not(None),
                    WorkItem.lease_expires_at < now,
                )
                .values(
                    state=WorkState.PENDING.value,
                    lease_expires_at=None,
                    next_attempt_at=now,
                    last_error="lease expired -- worker died mid-stage",
                )
            )
            return int(result.rowcount or 0)

    def work_item_counts(self) -> dict[str, int]:
        """Ledger census, and the source of the `work_items_by_state` gauge."""
        with self.session() as s:
            counts = dict(
                s.execute(select(WorkItem.state, func.count()).group_by(WorkItem.state)).all()
            )
        for state in WorkState:
            metrics.work_items_by_state.labels(state=state.value).set(counts.get(state.value, 0))
        return counts

    # -- queue -------------------------------------------------------------

    def enqueue(
        self,
        stage: Stage,
        *,
        run_id: str | None = None,
        source_id: str | None = None,
        snapshot_id: str | None = None,
    ) -> int:
        with self.session() as s:
            item = WorkItem(
                run_id=run_id, stage=stage.value, source_id=source_id,
                snapshot_id=snapshot_id, state=WorkState.PENDING.value,
                next_attempt_at=now_utc(),
            )
            s.add(item)
            s.flush()
            return item.id

    def dead_letter(
        self,
        stage: Stage,
        error: str,
        *,
        traceback: str | None = None,
        run_id: str | None = None,
        work_item_id: int | None = None,
        payload_ref: str | None = None,
        source_id: str | None = None,
        fault: str | None = None,
    ) -> int:
        with self.session() as s:
            row = DeadLetter(
                run_id=run_id, work_item_id=work_item_id, stage=stage.value,
                source_id=source_id, fault=fault,
                error=error, traceback=traceback, payload_ref=payload_ref,
            )
            s.add(row)
            s.flush()
            return row.id

    def dead_letters(self, *, unreplayed_only: bool = False) -> list[DeadLetter]:
        with self.session_factory() as s:
            q = select(DeadLetter).order_by(DeadLetter.id)
            if unreplayed_only:
                q = q.where(DeadLetter.replayed_at.is_(None))
            return list(s.scalars(q))

    def replay_dead_letter(self, dead_letter_id: int) -> int:
        """Re-enqueue the work a dead letter records. Returns the new work item id.

        The replayed item carries `run_id=None`: it is a fresh unit of work, not
        a resumption of a run that already finished, and a NULL run_id is what
        keeps it from colliding with the finished run's ledger row. The dead
        letter is stamped rather than deleted -- the failure happened, and a
        record that erases itself on replay cannot answer "how often did this
        break" later.
        """
        with self.session() as s:
            row = s.get(DeadLetter, dead_letter_id)
            if row is None:
                raise KeyError(f"no dead letter {dead_letter_id}")
            if row.source_id is None:
                raise ValueError(
                    f"dead letter {dead_letter_id} has no source_id; nothing to replay"
                )
            if row.fault == "fabrication":
                # A rejected citation is not failed work. Nothing errored: the
                # model cited something that was not in the document, and the
                # pipeline correctly refused to write it. Re-running extraction
                # cannot "fix" that, and stamping `replayed_at` would erase a
                # quality measurement that feeds runs.fabrication_rate.
                raise ValueError(
                    f"dead letter {dead_letter_id} is a rejected citation, not a failure; "
                    "there is no work to replay"
                )
            item = WorkItem(
                run_id=None, stage=row.stage, source_id=row.source_id,
                snapshot_id=row.payload_ref if str(row.payload_ref).startswith("snap-") else None,
                state=WorkState.PENDING.value, attempts=0, next_attempt_at=now_utc(),
                last_error=None,  # a replay starts clean, or it is poison on arrival
            )
            s.add(item)
            row.replayed_at = now_utc()
            s.flush()
            return item.id

    def pending_replays(self) -> list[str]:
        """Source ids with a replay waiting. Replays are the NULL-run_id rows."""
        with self.session() as s:
            return list(s.scalars(
                select(WorkItem.source_id).where(
                    WorkItem.run_id.is_(None),
                    WorkItem.source_id.is_not(None),
                    WorkItem.state == WorkState.PENDING.value,
                ).distinct()
            ))

    def settle_source(self, source_id: str, *, run_id: str, state: WorkState,
                      error: str | None = None) -> None:
        """A run just processed this source: close the replays waiting on it.

        On success, failures left by EARLIER runs are closed too -- the work
        they record has now been done. This run's own letters stay open.
        """
        with self.session() as s:
            s.execute(
                WorkItem.__table__.update()
                .where(WorkItem.run_id.is_(None), WorkItem.source_id == source_id,
                       WorkItem.state == WorkState.PENDING.value)
                .values(state=state.value, last_error=error, next_attempt_at=None,
                        attempts=WorkItem.attempts + 1, updated_at=now_utc())
            )
            if state is WorkState.DONE:
                s.execute(
                    DeadLetter.__table__.update()
                    .where(DeadLetter.source_id == source_id,
                           DeadLetter.replayed_at.is_(None),
                           DeadLetter.fault.is_distinct_from("fabrication"),
                           DeadLetter.run_id.is_distinct_from(run_id))
                    .values(replayed_at=now_utc())
                )

    # -- read models (what the API serves) ---------------------------------
    #
    # These live here rather than in `main.py` so a route handler is a call and
    # a return. Every number below is a COUNT or an AVG over rows that exist:
    # none of them has a floor, a default, or a "looks better than empty"
    # fallback. An empty database reports zeros because there is nothing there.

    def migration_state(self) -> tuple[Optional[str], Optional[str]]:
        """`(applied revision, head revision)`. Either may be None.

        `applied is None` means the file has never been migrated; `applied !=
        head` means it is behind. This is what separates readiness from
        liveness: the process is up either way, but it must not take traffic
        against a schema it does not understand.
        """
        from alembic.config import Config
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory

        ini = Path(__file__).resolve().parents[1] / "alembic.ini"
        head = ScriptDirectory.from_config(Config(str(ini))).get_current_head() if ini.exists() else None
        with self.engine.connect() as conn:
            return MigrationContext.configure(conn).get_current_revision(), head

    def metrics(self) -> dict[str, Any]:
        """The dashboard's numbers.

        `avg_confidence` is None, not 0.0, when nothing has been extracted --
        zero confidence is a measurement, "we have measured nothing" is not.
        `obligations_degraded` is carried separately because an obligation
        produced without model judgement is not the same fact as one produced
        with it, and a compliance dashboard that adds them together is lying.
        """
        def count(model, *where) -> int:
            return int(s.scalar(select(func.count()).select_from(model).where(*where)) or 0)

        with self.session_factory() as s:
            last_run = s.scalars(select(Run).order_by(Run.started_at.desc()).limit(1)).first()
            return {
                "sources_monitored": count(Source, Source.enabled.is_(True)),
                "sources_total": count(Source),
                "snapshots": count(SnapshotRow),
                "obligations_extracted": count(ObligationRow),
                "obligations_degraded": count(ObligationRow, ObligationRow.degraded.is_(True)),
                "obligations_by_producer": dict(
                    s.execute(
                        select(ObligationRow.produced_by, func.count())
                        .group_by(ObligationRow.produced_by)
                    ).all()
                ),
                "avg_confidence": s.scalar(select(func.avg(ObligationRow.confidence))),
                "rejected_citations": count(DeadLetter, DeadLetter.fault == "fabrication"),
                "runs": count(Run),
                # Rejected citations are counted above and can never be
                # replayed, so including them here made this only ever grow.
                "dead_letters_open": count(DeadLetter, DeadLetter.replayed_at.is_(None),
                                           DeadLetter.fault.is_distinct_from("fabrication")),
                "last_run": None if last_run is None else {
                    "run_id": last_run.run_id,
                    "outcome": last_run.outcome,
                    "started_at": last_run.started_at,
                    "finished_at": last_run.finished_at,
                    "fabrication_rate": last_run.fabrication_rate,
                    "notes": last_run.notes,
                },
            }

    def source_rows(self) -> list[dict[str, Any]]:
        """Every source with its breaker. `breaker_state` and `last_error` are
        on the same row on purpose: "why is this source being skipped" is one
        question, not two lookups."""
        with self.session_factory() as s:
            return [
                {
                    "id": r.id, "name": r.name, "url": r.url, "type": r.type,
                    "priority": r.priority, "enabled": r.enabled,
                    "breaker_state": r.breaker_state,
                    "consecutive_failures": r.consecutive_failures,
                    "last_fetch": r.last_fetch_at,
                    "last_error": r.last_error,
                }
                for r in s.scalars(select(Source).order_by(Source.id))
            ]

    def obligation_rows(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Extracted obligations, newest first, each carrying its provenance.

        `produced_by` and `degraded` are not optional decoration -- they are
        what separates "a model read this and cited it" from "no model was
        reachable". Serving the text without them would put the two on screen
        as the same thing.
        """
        with self.session_factory() as s:
            rows = s.execute(
                select(ObligationRow, SnapshotRow.source_name, SnapshotRow.url)
                .outerjoin(SnapshotRow, SnapshotRow.snapshot_id == ObligationRow.snapshot_id)
                .order_by(ObligationRow.id.desc())
                .limit(limit)
            ).all()
            return [
                {
                    "id": o.id, "text": o.text, "summary": o.summary,
                    "type": o.obligation_type, "confidence": o.confidence,
                    "deadline": o.deadline, "evidence_ref": o.evidence_ref,
                    "produced_by": o.produced_by, "degraded": o.degraded,
                    "snapshot_id": o.snapshot_id, "source": source_name, "url": url,
                    "created_at": o.created_at,
                }
                for o, source_name, url in rows
            ]

    def recent_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Runs newest first, each with its ledger rows folded into
        `{stage: {state: count}}` -- the per-stage outcome, from the ledger the
        pipeline actually wrote, rather than a summary the run reported about
        itself."""
        with self.session_factory() as s:
            runs = list(s.scalars(select(Run).order_by(Run.started_at.desc()).limit(limit)))
            stages: dict[str, dict[str, dict[str, int]]] = {}
            if runs:
                for run_id, stage, state, n in s.execute(
                    select(WorkItem.run_id, WorkItem.stage, WorkItem.state, func.count())
                    .where(WorkItem.run_id.in_([r.run_id for r in runs]))
                    .group_by(WorkItem.run_id, WorkItem.stage, WorkItem.state)
                ):
                    stages.setdefault(run_id, {}).setdefault(stage, {})[state] = n
            return [
                {
                    "run_id": r.run_id, "started_at": r.started_at,
                    "finished_at": r.finished_at, "outcome": r.outcome,
                    "notes": r.notes,
                    # NULL, not 0.0: a run that extracted nothing has no
                    # fabrication rate to report, and 0.0 would read as clean.
                    "fabrication_rate": r.fabrication_rate,
                    "stages": stages.get(r.run_id, {}),
                }
                for r in runs
            ]

    def dead_letter_rows(self, *, limit: int = 100, unreplayed_only: bool = False) -> list[dict[str, Any]]:
        with self.session_factory() as s:
            q = select(DeadLetter).order_by(DeadLetter.id.desc()).limit(limit)
            if unreplayed_only:
                q = q.where(DeadLetter.replayed_at.is_(None))
            return [
                {
                    "id": d.id, "run_id": d.run_id, "stage": d.stage,
                    "source_id": d.source_id, "fault": d.fault, "error": d.error,
                    "payload_ref": d.payload_ref, "replayed_at": d.replayed_at,
                    "created_at": d.created_at,
                }
                for d in s.scalars(q)
            ]

    # -- backup ------------------------------------------------------------

    def vacuum_into(self, directory: str | Path | None = None) -> Path:
        """Consistent on-line backup to a timestamped file.

        `VACUUM INTO` is SQLite's own snapshot: it holds a read transaction, so
        it is safe while the pipeline is writing, and it produces a single
        compacted file with no WAL to reunite. Copying the .db out from under
        WAL is the thing that silently produces a truncated backup.

        Keeps the newest `BACKUPS_KEPT`; unpruned nightly copies fill the disk
        the live database is on.
        """
        directory = Path(directory) if directory else Path(self.db_path).parent / "backups"
        target = directory / f"seraphs-{now_utc().strftime('%Y%m%dT%H%M%SZ')}.db"
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.engine.connect() as conn:
            # No bind parameters: VACUUM INTO takes a literal. The path is ours,
            # not user input, and the quote-doubling keeps it valid anyway.
            conn.exec_driver_sql(f"VACUUM INTO '{str(target).replace(chr(39), chr(39) * 2)}'")
        for old in sorted(directory.glob("seraphs-*Z.db"))[:-BACKUPS_KEPT]:
            old.unlink()
        return target

    def save_obligations(self, records: Iterable[Any]) -> int:
        """Persist ObligationRecord models, skipping ones this source already has.

        Extraction reads the whole document, so one new clause re-extracts every
        old one. Returns how many were NEW.
        ponytail: exact match on the quote; the same clause quoted with a
        different boundary is a second row. Fuzzy-match if that shows up.
        """
        n = 0
        with self.session() as s:
            seen: dict[str, set[str]] = {}
            for r in records:
                if r.snapshot_id not in seen:
                    siblings = select(SnapshotRow.snapshot_id).where(
                        SnapshotRow.source_id == select(SnapshotRow.source_id)
                        .where(SnapshotRow.snapshot_id == r.snapshot_id).scalar_subquery())
                    seen[r.snapshot_id] = set(s.scalars(
                        select(ObligationRow.text).where(ObligationRow.snapshot_id.in_(siblings))))
                if r.text in seen[r.snapshot_id]:
                    continue
                seen[r.snapshot_id].add(r.text)
                s.add(ObligationRow(
                    snapshot_id=r.snapshot_id, text=r.text, summary=r.summary,
                    obligation_type=r.obligation_type, evidence_ref=r.evidence_ref,
                    confidence=r.confidence, produced_by=r.produced_by,
                    degraded=r.degraded, deadline=r.deadline,
                ))
                n += 1
        return n


__all__ = [
    "Base", "Store", "SeedReport", "SqlLLMCache", "UtcDateTime",
    "Run", "Source", "SnapshotRow", "WorkItem", "ObligationRow",
    "LLMCacheRow", "LLMSpend", "DailyBudget", "DeadLetter",
    "make_engine", "parse_sources_yaml",
    "DEFAULT_DB_PATH", "DEFAULT_BLOB_DIR", "LEASE_SECONDS",
]
