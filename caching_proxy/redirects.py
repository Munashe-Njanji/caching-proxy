"""Which origin redirects the proxy follows, and what it sends when it does.

The proxy runs inside its own network, so a redirect it follows is a request
made from there. An origin (or anyone who controls one of its responses)
could otherwise point it at ``http://127.0.0.1:8080/``, a cloud metadata
address or another internal service. So redirects are followed only within
the configured origin, or to hosts the operator listed explicitly, and the
client's credentials never travel to another host.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

#: Statuses that carry a ``Location`` to follow.
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

#: Redirects followed for one request before the last one is passed back.
MAX_REDIRECTS = 10

#: Request headers that still go with a request redirected to another host.
#: Everything else is dropped: ``Authorization`` and ``Cookie`` obviously,
#: but also custom credentials (``X-Api-Key`` and the like) that a generic
#: rule can't recognise.
CROSS_ORIGIN_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "pragma",
        "traceparent",
        "tracestate",
        "user-agent",
        "via",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-request-id",
    }
)

_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class _Site:
    scheme: str
    host: str
    port: int


def _site(url: str) -> _Site | None:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    try:
        port = parts.port or _DEFAULT_PORTS[scheme]
    except ValueError:  # a port that isn't a number
        return None
    return _Site(scheme, parts.hostname.lower(), port)


def same_origin(origin: str, url: str) -> bool:
    """Whether ``url`` is on the configured origin.

    Scheme, host and port must match, with one exception: moving from
    ``http`` on the default port to ``https`` on the default port of the same
    host is the usual "upgrade to TLS" redirect, and counts as the same origin.
    """
    base, target = _site(origin), _site(url)
    if base is None or target is None:
        return False
    if base == target:
        return True
    return (
        base.host == target.host
        and (base.scheme, base.port) == ("http", 80)
        and (target.scheme, target.port) == ("https", 443)
    )


def normalise_redirect_host(value: str) -> str:
    """Lower-case a ``host`` or ``host:port`` allowance, or raise ``ValueError``."""
    host = value.strip().lower()
    if not host or "/" in host or "@" in host or " " in host:
        raise ValueError(f"redirect host must be a host name or host:port, got {value!r}")
    name, colon, port = host.rpartition(":") if host.count(":") == 1 else (host, "", "")
    if colon and (not name or not port.isdigit() or not 1 <= int(port) <= 65535):
        raise ValueError(f"redirect host has an invalid port: {value!r}")
    return host


def allowed_host(url: str, hosts: Iterable[str]) -> bool:
    """Whether ``url``'s host is one the operator allowed redirects to.

    An allowance without a port matches any port on that host.
    """
    target = _site(url)
    if target is None:
        return False
    names = {target.host, f"{target.host}:{target.port}"}
    return any(allowance in names for allowance in hosts)


@dataclass(frozen=True)
class Redirect:
    """A redirect the proxy will follow."""

    url: str
    #: The new URL is not on the configured origin, so credentials are dropped.
    cross_origin: bool


def follow(origin: str, current: str, location: str, hosts: Iterable[str]) -> Redirect | None:
    """Decide whether to follow a redirect from ``current`` to ``location``.

    Returns ``None`` when the redirect should be passed back to the client:
    a scheme other than http(s), or a host that is neither the origin nor
    allowed. ``location`` may be relative to ``current``.
    """
    url = urljoin(current, location.strip())
    if _site(url) is None:
        return None
    if same_origin(origin, url):
        return Redirect(url, cross_origin=False)
    if allowed_host(url, hosts):
        return Redirect(url, cross_origin=True)
    return None


def cross_origin_headers(headers: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """Keep only the request headers that are safe to send to another host."""
    return [(name, value) for name, value in headers if name.lower() in CROSS_ORIGIN_HEADERS]
