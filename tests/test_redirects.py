"""Unit tests for the redirect policy."""

from __future__ import annotations

import pytest

from caching_proxy.redirects import (
    allowed_host,
    cross_origin_headers,
    follow,
    normalise_redirect_host,
    same_origin,
)

ORIGIN = "http://api.example.com"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://api.example.com/x", True),
        ("http://API.example.com:80/x", True),
        # The usual upgrade to TLS on the same host.
        ("https://api.example.com/x", True),
        ("https://api.example.com:443/x", True),
        ("https://api.example.com:8443/x", False),
        ("http://api.example.com:8080/x", False),
        ("http://example.com/x", False),
        ("http://api.example.com.evil.test/x", False),
        ("http://127.0.0.1/x", False),
        ("http://169.254.169.254/latest/meta-data", False),
        ("ftp://api.example.com/x", False),
        ("http://api.example.com:notaport/x", False),
    ],
)
def test_same_origin(url: str, expected: bool) -> None:
    assert same_origin(ORIGIN, url) is expected


def test_same_origin_does_not_downgrade_tls() -> None:
    assert same_origin("https://api.example.com", "http://api.example.com/x") is False
    assert same_origin("https://api.example.com", "https://api.example.com/x") is True


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/products", ("http://api.example.com/products", False)),
        ("products", ("http://api.example.com/v1/products", False)),
        ("https://api.example.com/v1/x", ("https://api.example.com/v1/x", False)),
        ("https://cdn.example.net/file", ("https://cdn.example.net/file", True)),
        ("http://127.0.0.1:8080/internal", None),
        ("file:///etc/passwd", None),
        ("javascript:alert(1)", None),
        ("//evil.test/x", None),
    ],
)
def test_follow(location: str, expected: tuple[str, bool] | None) -> None:
    decision = follow(ORIGIN, "http://api.example.com/v1/items", location, ["cdn.example.net"])
    if expected is None:
        assert decision is None
    else:
        assert decision is not None
        assert (decision.url, decision.cross_origin) == expected


@pytest.mark.parametrize(
    ("hosts", "url", "expected"),
    [
        (["cdn.example.net"], "https://cdn.example.net/x", True),
        (["cdn.example.net"], "http://cdn.example.net:8080/x", True),
        (["cdn.example.net:443"], "https://cdn.example.net/x", True),
        (["cdn.example.net:443"], "http://cdn.example.net/x", False),
        (["cdn.example.net"], "https://other.example.net/x", False),
        ([], "https://cdn.example.net/x", False),
    ],
)
def test_allowed_host(hosts: list[str], url: str, expected: bool) -> None:
    assert allowed_host(url, hosts) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [("CDN.Example.net", "cdn.example.net"), (" cdn.example.net:8443 ", "cdn.example.net:8443")],
)
def test_normalise_redirect_host(value: str, expected: str) -> None:
    assert normalise_redirect_host(value) == expected


@pytest.mark.parametrize(
    "value", ["", "https://cdn.example.net", "user@cdn.example.net", "cdn:0", "cdn:http", ":80"]
)
def test_normalise_redirect_host_rejects_urls_and_bad_ports(value: str) -> None:
    with pytest.raises(ValueError, match="redirect host"):
        normalise_redirect_host(value)


def test_cross_origin_headers_drop_credentials() -> None:
    headers = [
        ("Authorization", "Bearer secret"),
        ("Cookie", "a=b"),
        ("X-Api-Key", "key"),
        ("Proxy-Authorization", "Basic x"),
        ("Accept", "application/json"),
        ("X-Request-ID", "abc"),
        ("traceparent", "00-1-2-01"),
    ]
    assert cross_origin_headers(headers) == [
        ("Accept", "application/json"),
        ("X-Request-ID", "abc"),
        ("traceparent", "00-1-2-01"),
    ]
