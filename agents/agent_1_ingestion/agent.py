"""
Agent 1: Discovery & Ingestion.

Fetches regulatory content, extracts text, hashes it, and returns a typed
`Snapshot`. The fetching and parsing logic in `tools.py` is unchanged -- only
how data enters and leaves this stage.

What changed, and why:

* **No Redis, no IPFS.** The constructor used to *require* an `EventBus` and an
  `IPFSClient`, which is why nothing that imported this module could start
  without two daemons running. The bus had one publisher and zero subscribers;
  Phase 2's pipeline calls stages directly. IPFS provided content addressing we
  already compute ourselves -- the raw bytes now go to a local blob whose name
  IS the SHA-256, and tamper-evidence comes from that hash chain.

* **`previous_hash` is read from the database before the new snapshot is
  stored.** The old code did::

      is_new = detect_new_version(content_hash, self.last_hashes.get(source_id))
      self.last_hashes[source_id] = content_hash          # <-- overwrite
      ...
      version_info=VersionInfo(previous_hash=self.last_hashes.get(source_id))

  so `previous_hash` was read back *after* the overwrite and always equalled
  the current hash. Change detection was structurally incapable of reporting a
  change. It was written three times, once per `_fetch_*` method; there is now
  one code path.

* **`last_hashes` was an in-memory dict**, so every restart re-reported every
  source as new. State now comes from the `snapshots` table.
"""

from __future__ import annotations

import traceback
from typing import Any, Optional

from agents.agent_1_ingestion import tools
from seraphs.db import Store
from seraphs.models import Snapshot, SourceSpec, Stage, now_utc
from utils.logger import get_logger, bind_trace_id

logger = get_logger(__name__)


class IngestionAgent:
    """Fetch regulatory sources into typed, persisted snapshots."""

    def __init__(self, store: Store, sources: Optional[list[SourceSpec]] = None):
        self.store = store
        # Sources come from the `sources` table, which the store seeds from
        # config/sources.yaml. Passing them explicitly is for tests.
        self.sources = store.sources() if sources is None else list(sources)
        logger.info("agent_initialized", agent="agent-1-ingestion", sources=len(self.sources))

    # -- fetching ----------------------------------------------------------

    def fetch_source(self, spec: SourceSpec) -> Snapshot:
        """Fetch one source and persist the snapshot.

        Raises on failure. `fetch_all_sources()` is the single place that
        decides what a failure means for the run.
        """
        bind_trace_id(f"trace-{spec.id}-{now_utc().strftime('%Y%m%d%H%M%S')}")
        logger.info("fetching_source", source_id=spec.id, url=spec.url, type=spec.type)

        url = tools.validate_url(spec.url)
        raw, text, content_type, meta = self._fetch(spec.type, url)

        # Read the previous hash BEFORE writing this one. This ordering is the
        # whole fix; see the module docstring.
        last = self.store.last_snapshot(spec.id)
        previous_hash = last.sha256 if last else None

        # Same visible text means same regulation. Raw bytes differ on every
        # read of an ASP.NET page (ViewState, session tokens), and hashing those
        # reported a "change" -- and paid for an extraction -- every run.
        if last is not None and last.text == text:
            self.store.record_fetch_outcome(spec.id, ok=True)
            logger.info("fetch_complete", source_id=spec.id, snapshot_id=last.snapshot_id,
                        changed=False, first_fetch=False, stored=False)
            return last.model_copy(update={"previous_hash": last.sha256})

        sha256 = tools.compute_sha256(raw)

        snapshot = Snapshot(
            snapshot_id=f"snap-{spec.id}-{now_utc().strftime('%Y%m%d%H%M%S')}-{sha256[:8]}",
            source_id=spec.id,
            source=spec.name,
            url=url,
            type=spec.type,
            sha256=sha256,
            text=text,
            content_type=content_type,
            size_bytes=len(raw),
            blob_path=str(self.store.write_blob(sha256, raw)),
            previous_hash=previous_hash,
            meta=meta,
        )

        stored = self.store.save_snapshot(snapshot)
        if not stored and previous_hash is not None:
            # Reverted to a version we already hold. Carry on under the stored
            # row's id; the one minted above exists nowhere in the database.
            existing = self.store.snapshot_by_hash(spec.id, sha256)
            assert existing is not None
            self.store.mark_live_again(existing.snapshot_id, previous_hash)
            snapshot = existing.model_copy(update={"previous_hash": previous_hash})
        self.store.record_fetch_outcome(spec.id, ok=True)

        logger.info(
            "fetch_complete",
            source_id=spec.id,
            snapshot_id=snapshot.snapshot_id,
            changed=snapshot.changed,
            first_fetch=snapshot.is_first_fetch,
            stored=stored,
        )
        return snapshot

    def _fetch(self, source_type: str, url: str) -> tuple[bytes, str, str, dict[str, Any]]:
        """Dispatch to the right fetcher. Returns (raw bytes, text, mime, metadata).

        Hashing, change detection, storage and snapshot construction are shared
        by all three types -- duplicating them per type is how the same bug got
        written three times.
        """
        if source_type == "html":
            result = tools.fetch_html(url)
            html = result.content.decode(result.encoding, errors="replace")
            meta = tools.extract_metadata(html, result.content_type)
            meta["dom_tree"] = tools.capture_dom_tree(html)
            meta["external_links"] = len(tools.list_links(html, url))
            # Visible text, not markup: the extraction stage reads this field.
            return result.content, tools.extract_text_html(html), result.content_type, meta

        if source_type == "pdf":
            raw = tools.fetch_pdf(url)
            text = tools.normalize_text(tools.extract_text_pdf(raw))
            return raw, text, "application/pdf", {"format": "PDF"}

        if source_type == "rss":
            items = tools.fetch_rss(url)
            text = "\n\n".join(
                f"Title: {i['title']}\nLink: {i['link']}\n"
                f"Published: {i['published']}\nSummary: {i['summary']}"
                for i in items
            )
            return text.encode("utf-8"), text, "application/rss+xml", {"items_count": len(items)}

        raise ValueError(f"Unknown source type: {source_type}")

    # -- batch -------------------------------------------------------------

    def fetch_all_sources(self, run_id: Optional[str] = None) -> list[Snapshot]:
        """Fetch every enabled source. A failing source is recorded as a dead
        letter and does not stop the run."""
        logger.info("fetching_all_sources", total_sources=len(self.sources))

        snapshots: list[Snapshot] = []
        for spec in self.sources:
            if not spec.enabled:
                logger.debug("source_disabled", source_id=spec.id)
                continue
            try:
                snapshots.append(self.fetch_source(spec))
            except Exception as exc:
                logger.error("fetch_failed", source_id=spec.id, error=str(exc))
                self.store.record_fetch_outcome(spec.id, ok=False, error=str(exc))
                self.store.dead_letter(
                    Stage.INGEST,
                    f"{type(exc).__name__}: {exc}",
                    traceback=traceback.format_exc(),
                    run_id=run_id,
                    payload_ref=spec.url,
                )

        changed = sum(1 for s in snapshots if s.changed)
        logger.info(
            "fetch_complete", successful=len(snapshots),
            total=len(self.sources), changed=changed,
        )
        return snapshots


def main() -> None:
    """Fetch every source once. No Redis, no IPFS, no daemons."""
    store = Store()
    report = store.seed_sources_from_yaml()
    if report.rejected:
        for ident, why in report.rejected:
            logger.warning("source_rejected", source=ident, reason=why)
    IngestionAgent(store).fetch_all_sources()


if __name__ == "__main__":
    main()
