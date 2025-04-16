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
    [
        "dummyjson.com",
        "ftp://example.com",
        "https://",
        "https://x.com/?a=1",
        "https://x.com/#top",
        "https://user:secret@x.com",
        "https://token@x.com",
    ],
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
        {"max_cache_bytes": 0},
        {"upstream_timeout": 0},
        {"upstream_connections": 0},
        {"flush_interval": -5},
        {"shutdown_timeout": -1},
        {"max_buffered_bytes": 0},
        {"stale_if_error": -1},
        {"admin_prefix": "/"},
        {"admin_token": "too-short"},
    ],
)
def test_invalid_values_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        ProxyConfig(origin="https://example.com", **overrides)  # type: ignore[arg-type]


def test_admin_token_is_hidden_from_repr() -> None:
    config = ProxyConfig(origin="https://e.com", admin_token="s3cret-s3cret-s3cret")
    assert "s3cret" not in repr(config)


@pytest.mark.parametrize(
    ("host", "token", "allow", "exposed"),
    [
        ("127.0.0.1", None, False, False),
        ("::1", None, False, False),
        ("0.0.0.0", "a-long-enough-token", False, False),
        ("0.0.0.0", None, True, True),
    ],
)
def test_admin_exposed(host: str, token: str | None, allow: bool, exposed: bool) -> None:
    config = ProxyConfig(
        origin="https://e.com", host=host, admin_token=token, allow_unauthenticated_admin=allow
    )
    assert config.admin_exposed is exposed


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10"])
def test_open_admin_on_the_network_needs_an_explicit_choice(host: str) -> None:
    with pytest.raises(ConfigError, match="without an admin token"):
        ProxyConfig(origin="https://e.com", host=host)


def test_redirect_hosts_are_normalised_and_deduplicated() -> None:
    config = ProxyConfig(
        origin="https://e.com", redirect_hosts=("CDN.e.net", "cdn.e.net", "auth.e.net:8443")
    )
    assert config.redirect_hosts == ("cdn.e.net", "auth.e.net:8443")


def test_redirect_hosts_must_be_host_names() -> None:
    with pytest.raises(ConfigError, match="redirect host"):
        ProxyConfig(origin="https://e.com", redirect_hosts=("https://cdn.e.net",))
