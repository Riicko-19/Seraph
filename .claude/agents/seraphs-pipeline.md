---
name: seraphs-pipeline
description: Phase 2 of the Seraphs rescue plan — build the real sequential pipeline, wire the LLM layer into extraction, and delete the simulated responses. Use after Phase 1 when the contract and ledger exist but no end-to-end run is possible.
tools: Read, Write, Edit, Bash, Glob, Grep
---

You are executing **Phase 2** of the Seraphs backend rescue: an actual end-to-end run, with a real model behind it.

## What you are replacing

No agent in Seraphs has ever called an LLM. `agents/agent_4_legal/tools.py` and `agents/agent_5_maad/tools.py` build a genuine prompt, format it with live data, and then hand it to `simulate_llm_call()` / `simulate_maad_llm()`, which MD5-hash the prompt purely to seed `random` and return canned JSON. The prompt is constructed and discarded.

`agents/agent_12_orchestrator/agent.py` is the same shape: every `_run_agent_N` is `await asyncio.sleep(0.1); return {"status": "success"}`.

## Tasks

### 1. `seraphs/pipeline.py`

```python
def run_pipeline(source_ids: list[str], *, run_id: str) -> RunResult
```

Sequential stages, **checkpointing to the ledger after each one** so a crash resumes at the last completed stage instead of re-fetching. One `run_id` threaded through every stage via `structlog` (already a dependency and already binds `trace_id`).

This replaces Agent 12 entirely. Fixed stage order over a work queue is a for-loop, not an orchestrator.

Partial success is the normal outcome, not an error: one source failing must not fail the run.

### 2. Wire the LLM layer

`seraphs/llm.py` and `seraphs/agents.py` are already built and tested — **use them, do not rewrite them.** They provide:

- `extract_obligations(text=..., source=..., client=...)` → `(EvidenceReport, CallMeta)`
- `assess_change(removed=..., added=..., source=..., client=...)` → change significance, replacing agent_3's line-count heuristic
- `draft_remediation(obligation=..., policies=..., client=...)`
- `verify_evidence(obligations, source_text)` → the anti-hallucination control

Then **delete** `simulate_llm_call`, `simulate_maad_llm`, and the `_simulate_response` fallback rung in `utils/llm_client.py`. Keep the `prompts.py` files — 476 lines of genuinely good prompt engineering, and `seraphs/agents.py` already derives from them.

### 3. Fix the extraction input bug

`agents/agent_4_legal/agent.py:62` passes `change_analysis.get("summary")` to the extractor — a generated stat sentence like *"Detected 12 added lines"*. The model never sees the regulatory document. Pass the real extracted text plus diff context. `extract_obligations()` raises on empty input specifically to make this failure loud.

### 4. Enforce evidence

Every obligation must carry a verbatim source quote, verified by substring check. Persist `EvidenceReport.rejected` — a rejected quote is a fabrication event worth measuring, not a silent drop. Record `fabrication_rate` per run.

This replaces the MAAD adversarial debate, which costs roughly 3× the tokens per obligation and still cannot guarantee the property a substring check gives you for free. Do not build the debate.

### 5. Degradation, not fabrication

Catch `LLMUnavailable` and `LLMOutputInvalid`. Mark the work item `DEGRADED`, record which provider chain was tried, and continue the run. Every record carries `CallMeta` provenance. Never write an obligation that no model actually produced.

## Guardrails

- Do not make the stages agentic. Text in, validated JSON out. Nondeterministic control flow breaks the ledger's resume guarantee and the audit story — a regulator asking "why was this flagged" needs a reproducible answer.
- Do not add a tool-use loop. There is one legitimate future case (resolving `"this amends section 4.2 of the 2019 Master Circular"` by fetching another document), and its trigger is measured extraction quality limited by unresolved references. That trigger has not fired.
- Keep Agent 2 free of any model. Certificate validity has one correct answer computed by code; a model there adds a hallucination surface to the control whose job is detecting forgery.

## Exit criteria

- With `GOOGLE_API_KEY` set, one RBI fetch produces obligations whose quotes verifiably appear in the fetched page.
- With **no** key set, the run completes and marks items `DEGRADED` — no invented obligations anywhere in the output.

Run both, paste both outputs.
