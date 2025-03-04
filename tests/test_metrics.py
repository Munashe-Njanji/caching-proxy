import pytest

from caching_proxy.metrics import Counter, Histogram, Registry, render, status_class

STATS = {
    "version": "1.1.0",
    "origin": 'https://example.com/a"b',
    "uptime_seconds": 12.5,
    "cache": {"entries": 3, "max_entries": 1024, "hits": 7, "misses": 3, "stale_hits": 0},
    "requests": {"coalesced": 2, "in_flight": 0, "unsaved_changes": True},
}


def test_render_produces_prometheus_text() -> None:
    text = render(STATS)

    assert text.endswith("\n")
    assert 'caching_proxy_info{version="1.1.0"} 1' in text
    assert "example.com" not in text
    assert "# TYPE caching_proxy_cache_hits_total counter" in text
    assert "caching_proxy_cache_hits_total 7" in text
    assert "caching_proxy_uptime_seconds 12.5" in text
    assert "caching_proxy_requests_coalesced_total 2" in text
    assert "# TYPE caching_proxy_inflight_fetches gauge" in text


def test_missing_values_are_skipped_rather_than_reported_as_zero() -> None:
    text = render(STATS)

    assert "caching_proxy_cache_evictions_total" not in text
    assert "caching_proxy_upstream_errors_total" not in text


def test_every_sample_has_help_and_type() -> None:
    lines = render(STATS).splitlines()
    samples = [line for line in lines if not line.startswith("#")]
    for sample in samples:
        name = sample.split("{")[0].split(" ")[0]
        assert f"# HELP {name} " in "\n".join(lines)
        assert f"# TYPE {name} " in "\n".join(lines)


def test_namespace_can_be_changed() -> None:
    assert "edge_cache_hits_total 7" in render(STATS, namespace="edge")


def test_histogram_buckets_are_cumulative() -> None:
    histogram = Histogram("latency_seconds", "Latency.", labels=("cache",), buckets=(0.1, 1.0))
    for value in (0.05, 0.5, 0.7, 3.0):
        histogram.observe(value, "MISS")
    histogram.observe(0.01, "HIT")

    lines = histogram.render("x")

    assert 'x_latency_seconds_bucket{cache="MISS",le="0.1"} 1' in lines
    assert 'x_latency_seconds_bucket{cache="MISS",le="1"} 3' in lines
    assert 'x_latency_seconds_bucket{cache="MISS",le="+Inf"} 4' in lines
    assert 'x_latency_seconds_count{cache="MISS"} 4' in lines
    assert 'x_latency_seconds_sum{cache="MISS"} 4.25' in lines
    assert 'x_latency_seconds_count{cache="HIT"} 1' in lines
    assert histogram.count("MISS") == 4


def test_counter_with_and_without_labels() -> None:
    plain = Counter("timeouts_total", "Timeouts.")
    plain.inc()
    plain.inc(2)
    labelled = Counter("responses_total", "Responses.", labels=("cache", "status_class"))
    labelled.inc(1, "HIT", "2xx")

    assert "x_timeouts_total 3" in plain.render("x")
    assert 'x_responses_total{cache="HIT",status_class="2xx"} 1' in labelled.render("x")


def test_wrong_label_count_is_an_error() -> None:
    with pytest.raises(ValueError, match="takes labels"):
        Counter("c", "C.", labels=("cache",)).inc(1)
    with pytest.raises(ValueError, match="takes labels"):
        Histogram("h", "H.").observe(1.0, "extra")


@pytest.mark.parametrize(
    ("status", "expected"), [(200, "2xx"), (304, "3xx"), (503, "5xx"), (42, "other")]
)
def test_status_class(status: int, expected: str) -> None:
    assert status_class(status) == expected


def test_registry_is_rendered_after_the_stats() -> None:
    registry = Registry()
    registry.request_duration.observe(0.002, "HIT")

    text = render(STATS, registry)

    assert "# TYPE caching_proxy_request_duration_seconds histogram" in text
    assert 'caching_proxy_request_duration_seconds_count{cache="HIT"} 1' in text
    assert "# TYPE caching_proxy_upstream_timeouts_total counter" in text
