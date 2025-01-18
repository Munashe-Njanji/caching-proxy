from caching_proxy.metrics import render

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
