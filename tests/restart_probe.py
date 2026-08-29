"""One ingest, in a fresh process, against an existing database.

Used by `tests/test_contract.py::test_change_detection_survives_process_restart`.
The point is that this really is a new interpreter: nothing in `Store` or
`IngestionAgent` can be carrying state in memory from the previous fetch, so
whatever `previous_hash` comes out has to have come off disk.

    python -m tests.restart_probe <db_path> <blob_dir> <content>

Prints one JSON object to stdout.
"""

import json
import sys

from agents.agent_1_ingestion import tools
from agents.agent_1_ingestion.agent import IngestionAgent
from seraphs.db import Store
from seraphs.models import SourceSpec

SPEC = SourceSpec(id="probe", name="Probe Source", url="https://example.test/doc", type="html")


def main() -> None:
    db_path, blob_dir, content = sys.argv[1], sys.argv[2], sys.argv[3]

    # No network: substitute the fetch, leave every other code path real.
    raw = content.encode("utf-8")
    tools.fetch_html = lambda url, headers=None, timeout=30: tools.FetchResult(  # type: ignore[assignment]
        url=url, status_code=200, content=raw, headers={},
        content_type="text/html", encoding="utf-8", fetch_time=0.0,
    )

    store = Store(db_path, blob_dir=blob_dir)
    store.seed_sources([SPEC])
    snapshot = IngestionAgent(store, sources=[SPEC]).fetch_source(SPEC)
    store.close()

    print("RESULT " + json.dumps({
        "snapshot_id": snapshot.snapshot_id,
        "sha256": snapshot.sha256,
        "previous_hash": snapshot.previous_hash,
        "changed": snapshot.changed,
        "is_first_fetch": snapshot.is_first_fetch,
    }))


if __name__ == "__main__":
    main()
