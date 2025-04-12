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
        "buffered_bytes",
        "gauge",
        "Bytes of origin responses being read into memory right now.",
        ("buffering", "bytes"),
    ),
    (
        "buffered_capacity_bytes",
        "gauge",
        "Most bytes of origin responses that may be read into memory at once.",
        ("buffering", "max_bytes"),
    ),
    (
        "buffer_overflows_total",
        "counter",
        "Responses streamed instead of cached because the buffering budget was in use.",
        ("buffering", "overflows"),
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


#: Latency buckets in seconds: sub-millisecond cache hits up to slow origins.
DEFAULT_BUCKETS = (
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

LabelValues = tuple[str, ...]


def _label_text(names: tuple[str, ...], values: LabelValues, extra: str = "") -> str:
    pairs = [f'{n}="{_escape_label(v)}"' for n, v in zip(names, values, strict=True)]
    if extra:
        pairs.append(extra)
    return "{" + ",".join(pairs) + "}" if pairs else ""


class Counter:
    """A monotonically increasing count, optionally split by a few bounded labels.

    Label values must come from small fixed sets (a cache result, a status
    class), never from paths, client addresses or IDs: every distinct value
    is a separate time series in the monitoring system.
    """

    def __init__(self, name: str, help_text: str, labels: tuple[str, ...] = ()) -> None:
        self.name = name
        self.help_text = help_text
        self.labels = labels
        self._values: dict[LabelValues, float] = {}

    def inc(self, amount: float = 1.0, *labels: str) -> None:
        if len(labels) != len(self.labels):
            raise ValueError(f"{self.name} takes labels {self.labels}, got {labels}")
        self._values[labels] = self._values.get(labels, 0.0) + amount

    def value(self, *labels: str) -> float:
        return self._values.get(labels, 0.0)

    def render(self, namespace: str) -> list[str]:
        metric = f"{namespace}_{self.name}"
        lines = [f"# HELP {metric} {self.help_text}", f"# TYPE {metric} counter"]
        for labels, value in sorted(self._values.items()):
            lines.append(f"{metric}{_label_text(self.labels, labels)} {_format_number(value)}")
        return lines


class Histogram:
    """A Prometheus histogram: cumulative bucket counts, a sum and a count per label set."""

    def __init__(
        self,
        name: str,
        help_text: str,
        labels: tuple[str, ...] = (),
        buckets: tuple[float, ...] = DEFAULT_BUCKETS,
    ) -> None:
        self.name = name
        self.help_text = help_text
        self.labels = labels
        self.buckets = tuple(sorted(buckets))
        self._counts: dict[LabelValues, list[int]] = {}
        self._sums: dict[LabelValues, float] = {}

    def observe(self, value: float, *labels: str) -> None:
        if len(labels) != len(self.labels):
            raise ValueError(f"{self.name} takes labels {self.labels}, got {labels}")
        counts = self._counts.setdefault(labels, [0] * (len(self.buckets) + 1))
        for index, bound in enumerate(self.buckets):
            if value <= bound:
                counts[index] += 1
                break
        else:
            counts[-1] += 1  # only in +Inf
        self._sums[labels] = self._sums.get(labels, 0.0) + value

    def count(self, *labels: str) -> int:
        return sum(self._counts.get(labels, []))

    def render(self, namespace: str) -> list[str]:
        metric = f"{namespace}_{self.name}"
        lines = [f"# HELP {metric} {self.help_text}", f"# TYPE {metric} histogram"]
        for labels in sorted(self._counts):
            counts = self._counts[labels]
            cumulative = 0
            for bound, count in zip(self.buckets, counts, strict=False):
                cumulative += count
                le = f'le="{_format_number(bound)}"'
                lines.append(f"{metric}_bucket{_label_text(self.labels, labels, le)} {cumulative}")
            cumulative += counts[-1]
            inf = _label_text(self.labels, labels, 'le="+Inf"')
            lines.append(f"{metric}_bucket{inf} {cumulative}")
            lines.append(
                f"{metric}_sum{_label_text(self.labels, labels)} "
                f"{_format_number(round(self._sums[labels], 6))}"
            )
            lines.append(f"{metric}_count{_label_text(self.labels, labels)} {cumulative}")
        return lines


class Registry:
    """The proxy's own latency, traffic and error measurements.

    The counters in the stats dict say *what* happened; these say how long
    it took and how much data moved, which is what tells an operator whether
    the cache is actually helping.
    """

    def __init__(self) -> None:
        self.request_duration = Histogram(
            "request_duration_seconds",
            "Time to answer a proxied request, by cache result.",
            labels=("cache",),
        )
        self.upstream_duration = Histogram(
            "upstream_request_duration_seconds",
            "Time until the origin's response headers arrived, by outcome.",
            labels=("outcome",),
        )
        self.responses = Counter(
            "responses_total",
            "Proxied responses by cache result and status class.",
            labels=("cache", "status_class"),
        )
        self.response_bytes = Counter(
            "response_bytes_total",
            "Body bytes sent to clients, by cache result.",
            labels=("cache",),
        )
        self.upstream_bytes = Counter(
            "upstream_response_bytes_total", "Body bytes received from the origin."
        )
        self.upstream_timeouts = Counter(
            "upstream_timeouts_total",
            "Origin requests that timed out, waiting for the headers or partway through the body.",
            labels=("phase",),
        )
        self.incomplete_responses = Counter(
            "incomplete_responses_total",
            "Streamed responses cut short after their headers were sent, by cause.",
            labels=("reason",),
        )
        self.redirects = Counter(
            "upstream_redirects_total",
            "Origin redirects: followed, refused by the redirect policy, or over the limit.",
            labels=("outcome",),
        )

    def all(self) -> tuple[Counter | Histogram, ...]:
        return (
            self.request_duration,
            self.upstream_duration,
            self.responses,
            self.response_bytes,
            self.upstream_bytes,
            self.upstream_timeouts,
            self.incomplete_responses,
            self.redirects,
        )


def status_class(status: int) -> str:
    """``200`` -> ``"2xx"``: a bounded label value for a status code."""
    return f"{status // 100}xx" if 100 <= status <= 599 else "other"


def render(
    stats: Mapping[str, Any],
    registry: Registry | None = None,
    *,
    namespace: str = "caching_proxy",
) -> str:
    """Render a stats dict (as built for ``/stats``) and the registry in Prometheus text format."""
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
    if registry is not None:
        for collector in registry.all():
            lines.extend(collector.render(namespace))
    return "\n".join(lines) + "\n"
