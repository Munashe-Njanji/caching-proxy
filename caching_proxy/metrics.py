"""Prometheus text exposition of the proxy's statistics.

Kept free of aiohttp so it can be tested on its own. It renders the same
numbers the JSON ``/stats`` endpoint returns, in the format Prometheus,
Grafana Agent and most monitoring stacks scrape.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# (metric name, kind, help text, path into the stats dict)
_METRICS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("uptime_seconds", "gauge", "Seconds since the proxy started.", ("uptime_seconds",)),
    ("cache_entries", "gauge", "Responses currently cached.", ("cache", "entries")),
    ("cache_max_entries", "gauge", "Cache capacity in responses.", ("cache", "max_entries")),
    ("cache_bytes", "gauge", "Bytes held by cached responses.", ("cache", "bytes")),
    ("cache_capacity_bytes", "gauge", "Cache capacity in bytes.", ("cache", "max_bytes")),
    ("cache_hits_total", "counter", "Requests answered from the cache.", ("cache", "hits")),
    (
        "cache_misses_total",
        "counter",
        "Cacheable requests that went to the origin.",
        ("cache", "misses"),
    ),
    ("cache_stores_total", "counter", "Responses written to the cache.", ("cache", "stores")),
    ("cache_evictions_total", "counter", "Responses evicted to make room.", ("cache", "evictions")),
    (
        "cache_expirations_total",
        "counter",
        "Responses dropped after expiring.",
        ("cache", "expirations"),
    ),
    (
        "cache_stale_hits_total",
        "counter",
        "Stale responses served because the origin failed.",
        ("cache", "stale_hits"),
    ),
    (
        "requests_coalesced_total",
        "counter",
        "Requests that shared another request's origin fetch.",
        ("requests", "coalesced"),
    ),
    (
        "requests_bypassed_total",
        "counter",
        "Requests forwarded without using the cache.",
        ("requests", "bypassed"),
    ),
    (
        "requests_not_modified_total",
        "counter",
        "Conditional requests answered with 304.",
        ("requests", "not_modified"),
    ),
    (
        "revalidations_total",
        "counter",
        "Expired entries revalidated with the origin.",
        ("requests", "revalidations"),
    ),
    (
        "revalidated_unchanged_total",
        "counter",
        "Revalidations the origin answered with 304.",
        ("requests", "revalidated_unchanged"),
    ),
    (
        "upstream_errors_total",
        "counter",
        "Origin requests that failed or timed out.",
        ("requests", "upstream_errors"),
    ),
    (
        "persistence_failures_total",
        "counter",
        "Failed attempts to save the cache file.",
        ("persistence", "failures"),
    ),
    (
        "inflight_fetches",
        "gauge",
        "Origin fetches currently in progress.",
        ("requests", "in_flight"),
    ),
)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _lookup(stats: Mapping[str, Any], path: tuple[str, ...]) -> float | None:
    value: Any = stats
    for part in path:
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _format_number(value: float) -> str:
    return str(int(value)) if value.is_integer() else repr(value)


def render(stats: Mapping[str, Any], *, namespace: str = "caching_proxy") -> str:
    """Render a stats dict, as built for ``/stats``, in Prometheus text format."""
    version = _escape_label(str(stats.get("version", "unknown")))
    # Only the version is a label: configuration such as the origin URL can
    # name internal hosts and does not belong in a time-series database.
    lines = [
        f"# HELP {namespace}_info Build information.",
        f"# TYPE {namespace}_info gauge",
        f'{namespace}_info{{version="{version}"}} 1',
    ]
    for name, kind, help_text, path in _METRICS:
        value = _lookup(stats, path)
        if value is None:
            continue
        metric = f"{namespace}_{name}"
        lines.append(f"# HELP {metric} {help_text}")
        lines.append(f"# TYPE {metric} {kind}")
        lines.append(f"{metric} {_format_number(value)}")
    return "\n".join(lines) + "\n"
