# Seraphs — Regulatory Compliance Monitoring

**Live site: https://seraph-eosin-pi.vercel.app**

The data panels show a dash until the API is deployed and `VITE_API_URL` points
at it (see [Deployment](#deployment)).

Seraphs fetches regulatory publications, hashes them for tamper-evidence, and
detects what changed between versions. Longer term it is meant to extract legal
obligations and produce compliance action plans.

## Honest status

This repository is mid-rescue. Read this before judging the code by its
directory names.

| Area | State |
|---|---|
| `seraphs/` | The system. `pipeline.py` runs ingest → auth → diff → extract with a checkpoint in the ledger after each stage; `llm.py` validates model output against a Pydantic schema and **raises** when every provider fails; `agents.py` holds the three model-backed stages and the evidence check; `db.py`/`models.py` are the store and the contract. |
| `agents/agent_1_ingestion` | Real. Fetches HTML/PDF/RSS, extracts visible text, SHA-256, links/metadata. |
| `agents/agent_2_auth` | Real, and deliberately model-free. TLS proof, certificate chain, multi-fetch consensus, Merkle roots. |
| `agents/agent_3_diff` | Real. Textual diffing between snapshots. The pipeline replaces its line-count severity score with a model judgement, and falls back to it when no model is reachable. |
| `agents/agent_6_kg`, `agent_7_oracle`, `agent_8_remediation`, `agent_10_ui`, `agent_11_ops` | Not wired into the pipeline. Treat as unverified. |
| `main.py` | FastAPI over the store. Runs the scheduled pipeline in-process when `ENABLE_SCHEDULER=true`. |
| `frontend/` | React/Vite dashboard over `main.py`. Several agent pages still describe features that were never built; those carry a "not shipped" banner. |
| `docs/` | Design documents and phase plans. They describe intent, not shipped behaviour. |

No blockchain anchoring, zero-knowledge proof, Neo4j, or Postgres code is
wired up, despite references to all four across the docs.

Agents 4, 5, 9 and 12 have been deleted. They built a real prompt and handed it
to `simulate_llm_call()` / `simulate_maad_llm()`, which MD5-hashed it to seed
`random` and returned canned JSON; the orchestrator's every stage was
`await asyncio.sleep(0.1); return {"status": "success"}`; and the Cardano
anchor returned an invented transaction hash with a working-looking
cardanoscan URL. `agents/agent_4_legal/prompts.py` is kept — `seraphs/agents.py`
derives its extraction prompt from it.

## Requirements

Python 3.11 (see `runtime.txt`). Dependencies are declared once, in
`requirements.txt`; `pyproject.toml` reads that file.

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
source .venv/bin/activate     # macOS / Linux
pip install -r requirements.txt
```

If you do not have Python 3.11, [uv](https://docs.astral.sh/uv/) will fetch one
without touching your system Python:

```bash
uv python install 3.11
uv venv --seed --python 3.11 .venv
```

## Run the pipeline

```bash
python -m seraphs.pipeline            # every enabled source in config/sources.yaml
python -m seraphs.pipeline rbi sebi   # named sources
```

Each source goes through ingest → auth → diff → extract, and each stage writes
its outcome to the `work_items` ledger. Extraction runs for any page version
that no earlier run finished extracting, so after a crash or a model outage the
next run picks the work up. Model answers are cached, so it is not paid for
twice.

Three things this run will not do:

- **Fail because one source failed.** A dead source is a `dead_letters` row and
  a `failed` work item. The others still run.
- **Invent an obligation.** With no API key set, extraction is marked
  `degraded`, the provider chain that was tried is recorded, and **zero**
  obligations are written. Every obligation row carries `produced_by`.
- **Trust a citation.** Every extracted obligation must quote the source
  verbatim; the quote is substring-checked against the fetched text. Quotes
  that fail are kept in `dead_letters` and counted into `runs.fabrication_rate`
  rather than silently dropped.

`demo_standalone.py` fetches the live RBI site and prints one snapshot, without
touching the database.

## Tests

```bash
python -m pytest tests/ -q
```

`tests/test_pipeline.py` runs the pipeline end to end against a stub provider —
no network, no API key — and checks the guarantees above. `tests/test_llm_layer.py`
covers the LLM layer with injected fake providers. `tests/test_contract.py`
covers the stage contracts and the ledger. `tests/test_regressions.py` has one
test per failure found by attacking the system. `tests/test_agent_1.py` covers
Agent 1's tools.

## Configuration

Copy `.env.example` to `.env`; the pipeline, the scheduler and the API all load it. For anything LLM-backed, `GOOGLE_API_KEY` is the
only required key; Gemini is the configured primary provider. The Anthropic and
OpenAI SDKs are imported lazily and are not installed by default — add them to
`requirements.txt` if you want those fallbacks. Without any key the pipeline
still runs; it degrades rather than fabricating.

`LLM_DAILY_BUDGET_USD` (default 5) caps model spend per UTC day across all runs.

`SERAPHS_DB` overrides the database path for both the application and
`alembic upgrade head`. Blobs and backups are kept beside that file.

`/admin/*` needs `Authorization: Bearer $SERAPHS_ADMIN_TOKEN` and answers 503
until that variable is set.

Upgrading an existing database: run `alembic upgrade head` first.

## Deployment

Two pieces deploy separately: the React frontend (Vercel) and the FastAPI
backend (Render). They are joined by one environment variable.

### Frontend on Vercel

Import the repo and set **Root Directory** to `frontend`. `frontend/vercel.json`
supplies the rest, including the SPA rewrite — without it every deep link
(`/dashboard`, `/agent/4`) returns 404, because the router is client-side and
Vercel would look for files that do not exist.

Set one environment variable in the Vercel project:

| Variable | Value |
|---|---|
| `VITE_API_URL` | the deployed backend origin, e.g. `https://seraphs-api.onrender.com` |

Vite inlines this at **build** time, so changing it needs a redeploy, not a
restart. With it unset in production the app calls its own origin and logs a
warning — a true statement about an unconfigured deploy, rather than the
previous behaviour of silently calling a hardcoded Railway host nobody owns.

### Backend on Render

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/Riicko-19/Seraph)

`render.yaml` is a Blueprint — point Render at the repo and it reads it. Three
details there are load-bearing:

- **The disk.** The store is SQLite. Without the mounted disk the database sits
  on ephemeral container storage and every redeploy starts from an empty
  ledger, which looks exactly like a working deploy. This is why the blueprint
  asks for a paid instance type.
- **The scheduler runs inside the API** (`ENABLE_SCHEDULER=true`, one worker).
  Render lets only one service mount a disk, so a separate worker could not
  reach the database.
- **Migrations run in the start command**, because Render's pre-deploy step
  cannot see the disk. `/ready` compares the applied Alembic
  revision against head and returns 503 until they match, so the service would
  otherwise stay alive and permanently not-ready.

Set these secrets in the Render dashboard:

| Variable | Value |
|---|---|
| `SERAPHS_CORS_ORIGINS` | your Vercel origin, e.g. `https://seraphs.vercel.app` |
| `GOOGLE_API_KEY` | Gemini key; without it extraction marks results `DEGRADED` |

Point the health check at `/ready`, not `/health` — `/health` only says the
process is up, which stays true while the database is unusable.

### Verifying a deploy

```bash
curl https://<backend>/ready          # {"status":"ready","applied":"...","head":"..."}
curl https://<backend>/api/metrics    # zeros until a pipeline run happens
```

Zeros are the correct answer for a fresh deploy. Nothing is seeded, and no
endpoint invents a number to look populated.

## Optional infrastructure

None. `utils/event_bus.py` (Redis) and `utils/ipfs_client.py` (IPFS) are on
disk but nothing imports them; content addressing is a local `blobs/` directory
named by SHA-256, and the stages call each other directly.
