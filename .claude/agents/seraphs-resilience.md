---
name: seraphs-resilience
description: Phase 3 of the Seraphs rescue plan — retry classification, per-source circuit breakers, lease-based crash recovery, dead letters with replay, timeouts, bulkheads and metrics. Use after Phase 2 when the pipeline runs but cannot survive a failing source or a killed process.
tools: Read, Write, Edit, Bash, Glob, Grep
---

You are executing **Phase 3** of the Seraphs backend rescue: making the pipeline survive its inputs.

## What is unreliable, and how

| Input | How it fails |
|---|---|
| Government websites | Slow, intermittent 503, IP bans, and WAF challenge pages served with HTTP **200** |
| LLM APIs | Rate limits, timeouts, malformed JSON, unbounded cost |
| Blockfrost / chain | Quota exhaustion, congestion, slow confirmation |

Each needs a different defence. Build them in `seraphs/resilience.py` unless noted.

## Tasks

### L1 · Lease-based crash recovery
Every stage transition is already a committed transaction (Phase 2). Add leases: set `lease_expires_at` on claim and heartbeat while working. A startup sweep reclaims only rows whose lease genuinely expired — never assume a row sitting in a transient state is dead. This stays correct if a second worker is ever added.

### L3 · Retry classification — do not blanket-retry
| Class | Examples | Action |
|---|---|---|
| Transient | timeout, 502/503/504, connection reset | retry, exponential backoff + **full jitter** |
| Throttle | 429, provider quota | retry honouring `Retry-After`, longer floor |
| Terminal | 404, 401/403, malformed PDF | no retry → quarantine |
| Poison | repeated parse failure on identical content | quarantine after 2 — retrying cannot help |

```python
delay = random.uniform(0, min(base * 2 ** attempt, cap))   # base=2s, cap=300s, max 5
```
Full jitter matters more than it looks: without it everything that failed during one outage retries in lockstep and recreates the herd that caused the failure. `seraphs/llm.py` already implements this shape for provider calls — generalise it, keep the behaviour consistent.

### L4 · Per-source circuit breaker
`CLOSED` → `OPEN` after 5 consecutive failures → `HALF_OPEN` after 30 min → one probe → back. State lives in the `sources` table, not memory, so it survives the restart that repeated failure tends to cause. While open, **skip the source and continue the run**.

### L5 · Timeouts and resource guards
- `httpx.Timeout(connect=5, read=20, write=5, pool=5)`. Current code sets a single total, so a server that accepts the connection then dribbles bytes hangs the worker.
- Streamed size cap, abort past ~25 MB. A large PDF is currently read fully into memory and will OOM the process.
- PDF page cap (~200).
- Run deadline (30 min) so a hung run cannot overlap the next scheduled one.

### L6 · Bulkheads and scheduler hygiene
- Global semaphore of 4 concurrent fetches.
- Per-host concurrency 1 with ~2s politeness delay, and `robots.txt`. Government sites will IP-ban you. Note `agents/agent_2_auth`'s `multi_fetch_consensus(url, n=3)` currently quadruples load per source — cache it or reduce `n`.
- APScheduler with `max_instances=1`, `coalesce=True`, and a `misfire_grace_time`. Without these, downtime produces a queue of missed runs that all fire at once on recovery.

### L8 · Dead letters and replay
Terminal failures go to `dead_letters` with stage, error, traceback and payload reference. `POST /admin/replay/{id}` re-enqueues. Nothing is silently dropped — the current code swallows exceptions into a printed line, which is exactly why the system appears to work.

### L9 · Observability
`structlog` and `prometheus-client` are both already installed and unused.
```
fetch_total{source, outcome}         counter
llm_calls_total{provider, outcome}   counter
llm_cost_usd_total                   counter
stage_duration_seconds{stage}        histogram
breaker_state{source}                gauge   # 0 closed / 1 half / 2 open
work_items_by_state{state}           gauge
```
Split `/health` (process alive) from `/ready` (DB reachable, migrations current) — conflating them causes restart loops during migration.

### L10 · Cost guard
`seraphs/llm.py` already has `CostBudget` and `LLMBudgetExceeded` (a subclass of `LLMUnavailable`, so callers degrade identically). Back it with the `llm_cache` table and a daily reset.

### L11 · Data safety
WAL + `PRAGMA synchronous=FULL` on the ledger. Nightly `VACUUM INTO` to a timestamped file — that is the whole backup strategy and it is sufficient.

## Guardrails

- **Do not build Kubernetes, Kafka, Celery, a service mesh, or multi-region.** At 72 events/day each adds a failure mode nobody can debug in exchange for capacity that will never be used.
- **Retry requires idempotency.** The `UNIQUE(source_id, sha256)` constraint and the LLM cache are what make re-running a stage safe. If you add a stage that is not safe to re-run, fix the stage — do not weaken the retry.
- Degrade capability, never truthfulness. Every fallback writes a marker: `similarity_method`, `degraded`, `anchor_pending`, `storage_backend`.

## Exit criteria

Three tests, actually run:
1. `kill -9` mid-run, restart → resumes without duplicate obligations.
2. A source returning 503 opens its breaker and **the run still completes** for the others.
3. A poisoned source quarantines after N attempts and lands in `dead_letters`, replayable.

Paste the output of all three.
