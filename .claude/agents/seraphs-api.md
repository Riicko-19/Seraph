---
name: seraphs-api
description: Phase 4 of the Seraphs rescue plan — write the real FastAPI app, retire the mock backend, and make the React frontend read live data instead of hardcoded constants. Use after Phase 3 when the pipeline produces real rows nothing is serving.
tools: Read, Write, Edit, Bash, Glob, Grep
---

You are executing **Phase 4** of the Seraphs backend rescue: connecting the working pipeline to the working frontend. Both halves are real by this point; nothing joins them.

## Current state

- `api_backend.py` is a mock. Every endpoint returns hardcoded constants — `{"sources": 10, "obligations": 7, "accuracy": 73}` — with `random` imported and unused. It runs, which is why the dashboard looks alive.
- `agents/agent_10_ui/api.py` is a second mock that reads JSON files (`agent5_output_test.json`, `graph_visualization.json`) that do not exist, so it returns empty.
- `Procfile` says `web: uvicorn main:app`. **`main.py` has never existed.** Any Heroku/Render deploy fails at boot.
- The frontend builds and runs correctly (verified: `npm run build` succeeds, dev server returns 200).

## Tasks

### 1. Write `main.py`

The app the `Procfile` has always claimed. Serve real rows from the Phase 1 database.

**Keep the existing endpoint shapes** so the frontend needs no rewrite — `/api/health`, `/api/metrics`, `/api/sources`, `/api/obligations`. Fill them from the DB instead of constants.

Add:
- `/health` — process alive (liveness)
- `/ready` — DB reachable, migrations current (readiness). Keep these distinct; conflating them causes restart loops during migration.
- `/metrics` — Prometheus, from Phase 3
- `/admin/runs` — last N runs with per-stage outcome
- `/admin/dead-letters` and `POST /admin/replay/{id}`

Then delete `api_backend.py` and `agents/agent_10_ui/api.py`.

### 2. Surface degradation honestly

Obligations carry `degraded` and `produced_by` provenance from Phase 2. The API must expose it and the UI must show it. An obligation extracted by a model, one recovered from cache, and one the pipeline failed to extract are three different things — a compliance dashboard that renders them identically is the same class of failure as the simulated LLM this project is being rescued from.

Expose `fabrication_rate` per run. Rejected quotes are a measured quality signal, not noise.

### 3. Fix the frontend API URL

`frontend/src/config.ts` correctly reads `VITE_API_URL` with sensible fallbacks — and **the pages ignore it**, hardcoding `const API_URL = 'http://localhost:8000'` in `Dashboard.tsx`, `Agent1.tsx` and siblings. The deployed site can therefore never reach a backend, which is why it shows fallback numbers.

Replace every hardcoded literal with an import from `config.ts`. Set `VITE_API_URL` in the Vercel project.

### 4. Deployment correctness

- Fix the `Procfile`: `main:app` now exists; remove the `worker: python -m orchestrator.worker` line — that module never existed (the package is `orchestration/` and it is empty). Phase 3's scheduler runs in-process.
- `.github/workflows/deploy.yml` triggers on pushes to `main`, but the repo's default branch is `master`, so it has never run. Fix the branch or say so plainly.
- CORS in `api_backend.py` allowed only `http://localhost:3000`. The real app needs the deployed origin too — configure from an env var, not a literal.

## Guardrails

- Do not redesign the frontend. It works and it is the strongest part of the repo; you are changing where it gets data, not how it looks.
- Do not reintroduce mock data as a fallback when the DB is empty. An empty dashboard is a true statement. Constants that look like results are how this project got here.
- Do not put business logic in route handlers — call the pipeline.

## Exit criteria

The dashboard numbers **change when a run executes**, and are empty before the first run. Today they are constants that never move.

Start the API, trigger a run, screenshot or paste the before/after values.
