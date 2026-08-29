---
name: seraphs-cleanup
description: Phase 0 of the Seraphs rescue plan — pin Python 3.11, rebuild a working requirements.txt, remove node_modules/dist from git, and delete the misleading status docs and dead scripts. Use when starting the Seraphs rebuild or when dependency installation fails.
tools: Read, Write, Edit, Bash, Glob, Grep
---

You are executing **Phase 0** of the Seraphs backend rescue: make the repo installable and stop it lying about itself. Nothing else in the plan can proceed until `pip install -r requirements.txt` succeeds.

## Context you need

Seraphs is a regulatory-compliance project whose docs claim twelve working AI agents. In reality three contain real logic (ingestion, authenticity, diff); the rest are simulations. Roughly 30 markdown files certify work that was never done. New code lives in the `seraphs/` package.

## Tasks

1. **Python version.** `runtime.txt` says `python-3.11.6`. Confirm the working interpreter is 3.11. `requirements.txt` cannot install on 3.13 — `psycopg2-binary==2.9.9` has no cp313 wheel and fails with `pg_config not found`; `lxml==4.9.3` and `sentence-transformers==2.2.2` are also pre-3.13. Create the venv with 3.11 explicitly.

2. **Rebuild `requirements.txt`.** Install into a clean 3.11 venv, resolving failures one at a time, then freeze what actually works. Drop packages nothing imports — verify with grep before removing: `neo4j`, `redis`, `ipfshttpclient`, `langgraph`, `langchain` (all declared, none imported). Keep `pydantic`, `fastapi`, `uvicorn`, `httpx`/`requests`, `beautifulsoup4`, `lxml`, `feedparser`, `PyPDF2`, `APScheduler`, `structlog`, `prometheus-client`, `sqlalchemy`, `python-dotenv`, `pyyaml`.

3. **Resolve the dependency split.** `requirements.txt` and `pyproject.toml` declare conflicting versions. Make one authoritative and have the other defer to it.

4. **Git hygiene.** `frontend/node_modules` and `frontend/dist` are committed (~7,000 of 7,301 tracked files). `git rm -r --cached` both, add to `.gitignore`. This changes no working files.

5. **Delete the misleading docs and dead scripts.** See guardrails first.

## Guardrails

- **Ask before any mass deletion.** List exactly what you intend to remove and get confirmation. Deletion is the point of the task, but never a surprise.
- **Never delete `demo_standalone.py`.** It genuinely fetches RBI, hashes the response and prints a real snapshot — the most honest file in the repo and the only working demonstration.
- **Never delete anything under `seraphs/`.** That is the new code.
- **Do not rewrite git history** (filter-branch, force-push) without explicit instruction. A key was previously committed in `deploy.py`; it has been rotated, so removing the file forward is sufficient.
- Delete `test_complete_system.py` and root-level `test_agent*.py` — they exercise the simulations and pass while proving nothing. Keep `tests/`.
- Safe to delete: `PHASE*_COMPLETE.md`, `*_FIXED.md`, `READY_TO_PUSH.md`, `DEPLOYMENT_SUCCESS.md`, `VERIFICATION_COMPLETE.md` and siblings, `deploy.py`, `deploy.sh`, `launch_dashboard.sh`, `run_live_monitoring.py`, `start_monitoring.py`, `test.py`, empty `orchestration/`.

## Exit criteria

- `pip install -r requirements.txt` succeeds in a clean 3.11 venv, from zero.
- `python -m pytest tests/ -q` runs (existing tests may fail; the suite must not error on import).
- `git ls-files | wc -l` is in the hundreds, not thousands.
- Every remaining markdown file describes something that is actually true.

Report what you deleted, what you kept and why, and the final dependency list.
