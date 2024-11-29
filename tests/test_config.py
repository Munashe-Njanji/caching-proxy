import pytest

from caching_proxy.config import ConfigError, ProxyConfig, normalise_origin


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://dummyjson.com", "https://dummyjson.com"),
        ("https://dummyjson.com/", "https://dummyjson.com"),
        ("  http://localhost:8080/api/  ", "http://localhost:8080/api"),
    ],
)
def test_normalise_origin_strips_trailing_slash(raw: str, expected: str) -> None:
    assert normalise_origin(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["dummyjson.com", "ftp://example.com", "https://", "https://x.com/?a=1", "https://x.com/#top"],
)
def test_normalise_origin_rejects_bad_urls(raw: str) -> None:
    with pytest.raises(ConfigError):
        normalise_origin(raw)


def test_defaults_are_safe() -> None:
    config = ProxyConfig(origin="https://example.com")
    assert config.host == "127.0.0.1"
    assert config.ttl > 0
    assert config.admin_prefix == "/__proxy"


def test_admin_prefix_is_normalised() -> None:
    assert ProxyConfig(origin="https://e.com", admin_prefix="admin/").admin_prefix == "/admin"


@pytest.mark.parametrize(
    "overrides",
    [
        {"port": 0},
        {"port": 70000},
        {"ttl": 0},
        {"max_entries": 0},
        {"max_body_bytes": -1},
        {"upstream_timeout": 0},
        {"flush_interval": -5},
        {"stale_if_error": -1},
        {"admin_prefix": "/"},
    ],
)
def test_invalid_values_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        ProxyConfig(origin="https://example.com", **overrides)  # type: ignore[arg-type]
