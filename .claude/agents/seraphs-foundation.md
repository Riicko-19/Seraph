---
name: seraphs-foundation
description: Phase 1 of the Seraphs rescue plan — define one Pydantic pipeline contract, build the SQLite work ledger with SQLAlchemy and Alembic, and fix the change-detection bugs. Use after Phase 0 cleanup, when the repo installs but stages cannot talk to each other.
tools: Read, Write, Edit, Bash, Glob, Grep
---

You are executing **Phase 1** of the Seraphs backend rescue: one data contract and one durable store. Everything after this depends on it.

## The problem you are solving

Seraphs has two incompatible schemas and they have never been run together:

- **Agent 1** emits a nested Pydantic `EventEnvelope` wrapping `IngestionSnapshotPayload` — content at `payload.hashes.sha256`, `payload.source.name`.
- **Agents 2 and 3** read a flat dict — `snapshot['sha256']`, `snapshot['text']`, `snapshot['source']` as a bare string.

Because every downstream access uses `.get()` with a default, a mismatch never raises. It degrades to `""` and the stage reports success on empty input. That silent-failure pattern is the single most important thing to eliminate.

## Tasks

### 1. `seraphs/models.py` — the pipeline spine

Typed models every stage takes and returns. `schemas/events.py` already contains good Pydantic definitions — reuse them where they fit rather than reinventing. Flatten where agents 2/3 need it, but keep validation at every boundary. No `.get()` chains across stage boundaries.

### 2. `seraphs/db.py` + Alembic migration

SQLAlchemy 2.0 (already a dependency), SQLite in WAL mode, `PRAGMA synchronous=FULL` on the ledger. Seven tables:

| Table | Purpose | Notes |
|---|---|---|
| `work_items` | The job ledger | `stage`, `state`, `attempts`, `next_attempt_at`, `lease_expires_at`, `last_error` |
| `runs` | One scheduled execution | groups work items for reporting |
| `sources` | Replaces `config/sources.yaml` at runtime | carries `breaker_state`, `consecutive_failures` |
| `snapshots` | Fetched content + hash | **`UNIQUE(source_id, sha256)`** |
| `obligations` | Extraction output | `evidence_ref`, `confidence`, `produced_by`, `degraded` |
| `llm_cache` | Response cache | keyed on prompt sha256 |
| `dead_letters` | Terminal failures, replayable | full context for replay |

The unique constraint on `snapshots` is load-bearing: it makes re-running a stage an insert-or-ignore rather than a duplicate obligation, which is what makes every retry in Phase 3 safe. Idempotency is a schema property here, not application code.

Use Alembic for migrations. Never `create_all()` against a database with data in it.

Wire `seraphs/llm.py`'s `LLMClient.cache` to a dict-like backed by `llm_cache` (it accepts any `MutableMapping[str, str]`).

### 3. Adapt agents 1, 2, 3 to the contract

Their algorithms are genuinely good — fetch/hash/extract, TLS and cert verification, Merkle aggregation, `difflib` diffing. Keep the logic; change only how they receive and return data. Do not rewrite the cryptography.

### 4. Fix these bugs

- **`agents/agent_1_ingestion/agent.py` (~L132–172, all three `_fetch_*` methods):** `self.last_hashes[source_id]` is overwritten with the current hash and then read back as `previous_hash`. Previous always equals current, so change detection is structurally incapable of reporting a change.
- **Same file:** `last_hashes` is an in-memory dict, so every restart re-reports every source as new. Persist it — the `snapshots` table now holds this.
- **`agents/agent_6_kg/agent.py:95`:** `source_name = "Unknown Source"` hardcoded.
- **Throughout:** `datetime.utcnow()` is deprecated and returns naive datetimes later compared against aware ones. Use `datetime.now(timezone.utc)`.

## Guardrails

- Do not touch `seraphs/llm.py` or `seraphs/agents.py` — already built and tested (`tests/test_llm_layer.py`, 15 passing). Consume them.
- Do not add Redis, Neo4j or IPFS. Load is 18 sources every 6 hours — 72 events/day. `utils/event_bus.py` and `utils/ipfs_client.py` are superseded; leave them for later deletion rather than extending them.
- Keep stages synchronous and deterministic. Reproducibility is what lets the ledger promise that resuming a crashed run equals continuing it.

## Exit criteria

A test proves a snapshot round-trips 1 → 2 → 3 with a correct `previous_hash` and correct change detection **across a process restart** — the state must come from the database, not memory. Run it, paste the output.
