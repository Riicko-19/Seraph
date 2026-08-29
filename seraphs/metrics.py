"""Prometheus metrics. Definitions only -- the HTTP endpoint is Phase 4.

One module so a metric is defined exactly once: `prometheus_client` raises
`Duplicated timeseries` if the same name is registered twice, which is what
happens the moment two modules each declare their own.

`render()` is what a `/metrics` handler will return; it exists here so the
Phase 4 endpoint is three lines and cannot get the content type wrong.
"""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Gauge, Histogram, generate_latest

fetch_total = Counter(
    "fetch_total", "HTTP fetches attempted", ["source", "outcome"],
)
llm_calls_total = Counter(
    "llm_calls_total", "Model calls completed", ["provider", "outcome"],
)
llm_cost_usd_total = Counter(
    "llm_cost_usd_total", "Estimated model spend, USD",
)
stage_duration_seconds = Histogram(
    "stage_duration_seconds", "Wall time per pipeline stage", ["stage"],
)
breaker_state = Gauge(
    "breaker_state", "0 closed / 1 half_open / 2 open", ["source"],
)
work_items_by_state = Gauge(
    "work_items_by_state", "Work ledger rows by state", ["state"],
)

BREAKER_LEVEL = {"closed": 0, "half_open": 1, "open": 2}


def render() -> tuple[bytes, str]:
    """`(body, content_type)` for a /metrics response."""
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


__all__ = [
    "fetch_total", "llm_calls_total", "llm_cost_usd_total",
    "stage_duration_seconds", "breaker_state", "work_items_by_state",
    "BREAKER_LEVEL", "render",
]
