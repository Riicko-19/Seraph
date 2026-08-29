"""One pipeline run, in a real process, designed to be hard-killed mid-run.

Used by `tests/test_resilience.py::test_hard_kill_mid_run_resumes_without_duplicates`.
The point is that the kill is real: `Process.kill()` is `TerminateProcess` on
Windows and `SIGKILL` on POSIX, so no `finally`, no atexit hook and no context
manager gets to run. Whatever state is on disk afterwards is state the pipeline
committed, not state it tidied up on the way out.

    python -m tests.crash_probe <db_path> <blob_dir> <run_id> [--hang]

`--hang` makes the SECOND source block forever inside its ingest stage, while
holding that stage's lease. The probe prints `READY_TO_KILL` on stdout just
before it blocks, so the parent kills at a known point rather than a hopeful
`sleep()`.

Without `--hang` the same run is completed normally -- that is the restart.
"""

from __future__ import annotations

import json
import sys
import time

from agents.agent_1_ingestion import tools as ingest_tools
from agents.agent_2_auth import tools as auth_tools
from seraphs.db import ObligationRow, Store
from seraphs.llm import Completion, CostBudget, LLMClient
from seraphs.models import SourceSpec

FIRST = SourceSpec(id="first", name="First Regulator", url="https://example.test/a", type="html")
SECOND = SourceSpec(id="second", name="Second Regulator", url="https://example.test/b", type="html")

QUOTE = ("All scheduled commercial banks shall submit the revised return "
         "within thirty days of this circular")
PAGE = f"<html><body><p>{QUOTE}.</p></body></html>"

# Short enough that the parent does not have to wait five minutes for the dead
# process's lease to expire. The sweep still only reclaims genuinely expired
# rows -- this shortens the clock, it does not weaken the rule.
LEASE_SECONDS = 2


class Stub:
    """A model that quotes the page it is shown."""
    name, model = "stub", "stub-1"

    def complete(self, system, user, max_tokens, temperature) -> Completion:
        if "REMOVED:" in user:
            body = json.dumps({"significant": True, "severity": "high",
                               "rationale": "New return.", "confidence": 0.9})
        else:
            body = json.dumps({"obligations": [{
                "text": QUOTE, "summary": "Revised return", "type": "reporting",
                "affected_entities": ["Banks"], "deadline": "not specified", "confidence": 0.9}]})
        return Completion(text=body, model=self.model, tokens_in=10, tokens_out=10)


def main() -> None:
    db_path, blob_dir, run_id = sys.argv[1], sys.argv[2], sys.argv[3]
    hang = "--hang" in sys.argv

    def fetch(url, headers=None, timeout=30):
        if url.endswith("/b") and hang:
            # The lease on (run, second, ingest) is held right now. Announce it,
            # then block until the parent kills this process.
            print("READY_TO_KILL", flush=True)
            time.sleep(600)
        return ingest_tools.FetchResult(
            url=url, status_code=200, content=PAGE.encode("utf-8"), headers={},
            content_type="text/html", encoding="utf-8", fetch_time=0.0,
        )

    ingest_tools.fetch_html = fetch  # type: ignore[assignment]
    auth_tools.tls_proof = lambda url, h: {"verified": True}  # type: ignore[assignment]
    auth_tools.cert_chain_verify = lambda url: {"valid": True}  # type: ignore[assignment]
    auth_tools.multi_fetch_consensus = lambda url, n=2, known_text=None: {  # type: ignore[assignment]
        "consensus_score": 1.0, "sources_checked": n, "hashes": [],
        "majority_hash": "x", "conclusive": True}
    auth_tools.dns_verification = lambda d: {"valid": True}  # type: ignore[assignment]
    auth_tools.domain_authenticity_check = lambda d: {  # type: ignore[assignment]
        "is_legitimate": True, "risk_score": 0.0}

    from seraphs.pipeline import run_pipeline

    store = Store(db_path, blob_dir=blob_dir)
    store.lease_seconds = LEASE_SECONDS
    store.seed_sources([FIRST, SECOND])

    client = LLMClient(providers=[Stub()], cache=store.llm_cache(),
                       budget=CostBudget(daily_limit_usd=100.0))
    result = run_pipeline(["first", "second"], run_id=run_id, store=store, client=client)

    # Per source, not in total: `first` and `second` are different sources and
    # one obligation each is correct. A DUPLICATE is two rows for the SAME
    # snapshot, which is what re-running an already-DONE extract stage produces.
    with store.session_factory() as s:
        from sqlalchemy import select
        per_source: dict[str, int] = {}
        for row in s.scalars(select(ObligationRow)):
            source = row.snapshot_id.split("-")[1]
            per_source[source] = per_source.get(source, 0) + 1
        total = sum(per_source.values())

    print("RESULT " + json.dumps({
        "obligations_in_db": total,
        "obligations_per_source": per_source,
        "kept_this_run": result.kept,
        "states": [o.state.value for o in result.outcomes],
    }), flush=True)
    store.close()


if __name__ == "__main__":
    main()
