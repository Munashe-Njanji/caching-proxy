"""Validated runtime configuration for the proxy."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from caching_proxy.redirects import normalise_redirect_host

DEFAULT_HOST = "127.0.0.1"
DEFAULT_TTL_SECONDS = 300.0
DEFAULT_MAX_ENTRIES = 1024
DEFAULT_MAX_BODY_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_CACHE_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_BUFFERED_BYTES = 128 * 1024 * 1024
DEFAULT_CACHE_FILE = "cache_data.json"
DEFAULT_UPSTREAM_TIMEOUT = 30.0
DEFAULT_UPSTREAM_CONNECTIONS = 100
DEFAULT_FLUSH_INTERVAL = 30.0
DEFAULT_ADMIN_PREFIX = "/__proxy"
DEFAULT_SHUTDOWN_TIMEOUT = 10.0
MIN_ADMIN_TOKEN_LENGTH = 16
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class ConfigError(ValueError):
    """Raised when the proxy is given an invalid setting."""


def normalise_origin(origin: str) -> str:
    """Return ``origin`` without a trailing slash, or raise :class:`ConfigError`.

    The origin must be an absolute ``http`` or ``https`` URL. It may carry a
    base path (``https://api.example.com/v1``) but not a query or fragment,
    because the client's own path and query are appended to it.
    """
    value = origin.strip()
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ConfigError(f"origin must be an absolute http(s) URL, got {origin!r}")
    if parts.query or parts.fragment:
        raise ConfigError("origin must not contain a query string or fragment")
    if parts.username is not None or parts.password is not None:
        # Credentials in the URL would show up in stats, logs and process
        # listings. Origins that need auth should get it from the client.
        raise ConfigError("origin must not contain a user name or password")
    return value.rstrip("/")


@dataclass(frozen=True)
class ProxyConfig:
    """Everything the proxy needs to run.

    Attributes:
        origin: Base URL that requests are forwarded to.
        port: TCP port to listen on.
        host: Interface to bind. Defaults to loopback so the proxy is not
            exposed to the network by accident.
        ttl: Seconds a response stays fresh when the origin does not say.
        max_entries: Most responses kept before the least recently used is
            evicted.
        max_body_bytes: Responses larger than this are served but not cached.
        max_cache_bytes: Most memory, in bytes, the cached responses may use
            in total. Least recently used entries are evicted to stay under it.
        max_buffered_bytes: Most bytes of origin responses being read into
            memory at once, across all requests. A response that would go
            over it is streamed to its client instead of buffered (and so is
            not cached), which bounds the memory a burst of large cache
            misses can take on top of the cache itself.
        cache_file: JSON file the cache is persisted to, or ``None`` to keep
            the cache in memory only.
        upstream_timeout: Seconds allowed to connect to the origin, and for
            each wait for data from it.
        upstream_connections: Most connections open to the origin at once.
            Requests beyond that wait for a free connection.
        respect_cache_control: Honour the origin's ``Cache-Control``,
            ``Vary`` and ``Set-Cookie`` headers when deciding what to cache.
        follow_redirects: Follow origin redirects for ``GET`` and ``HEAD`` and
            return (and cache) the final response, as the client would see
            it. Only redirects within the origin, or to ``redirect_hosts``,
            are followed; others are passed back to the client unchanged.
        redirect_hosts: Other hosts (``host`` or ``host:port``) the proxy may
            follow redirects to. Client credentials are not sent to them.
        stale_if_error: Seconds a response may still be served after it goes
            stale when the origin is down, times out or answers with a 5xx.
            ``0`` turns this off.
        flush_interval: Seconds between background saves of the cache file.
        shutdown_timeout: Seconds allowed on shutdown for requests and origin
            fetches still running to finish before they are cancelled.
        admin_prefix: Path prefix of the built-in health, stats and purge
            endpoints.
        tracing: Emit OpenTelemetry spans (needs the ``otel`` extra).
        admin_token: Bearer token required by every admin endpoint except
            health. ``None`` leaves them open, which is only allowed on
            loopback unless ``allow_unauthenticated_admin`` says otherwise.
        allow_unauthenticated_admin: Start on a non-loopback interface
            without an admin token, leaving stats, metrics, listing and purge
            open to the network. Off by default, so exposing them is a
            decision rather than an accident.
    """

    origin: str
    port: int = 3000
    host: str = DEFAULT_HOST
    ttl: float = DEFAULT_TTL_SECONDS
    max_entries: int = DEFAULT_MAX_ENTRIES
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    max_cache_bytes: int = DEFAULT_MAX_CACHE_BYTES
    max_buffered_bytes: int = DEFAULT_MAX_BUFFERED_BYTES
    cache_file: str | None = DEFAULT_CACHE_FILE
    upstream_timeout: float = DEFAULT_UPSTREAM_TIMEOUT
    upstream_connections: int = DEFAULT_UPSTREAM_CONNECTIONS
    respect_cache_control: bool = True
    follow_redirects: bool = True
    redirect_hosts: tuple[str, ...] = ()
    stale_if_error: float = 0.0
    flush_interval: float = DEFAULT_FLUSH_INTERVAL
    shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT
    admin_prefix: str = DEFAULT_ADMIN_PREFIX
    tracing: bool = False
    admin_token: str | None = field(default=None, repr=False)
    allow_unauthenticated_admin: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "origin", normalise_origin(self.origin))
        if not 1 <= self.port <= 65535:
            raise ConfigError(f"port must be between 1 and 65535, got {self.port}")
        if self.ttl <= 0:
            raise ConfigError(f"ttl must be positive, got {self.ttl}")
        if self.max_entries < 1:
            raise ConfigError(f"max_entries must be at least 1, got {self.max_entries}")
        if self.max_body_bytes < 0:
            raise ConfigError(f"max_body_bytes must not be negative, got {self.max_body_bytes}")
        if self.max_cache_bytes < 1:
            raise ConfigError(f"max_cache_bytes must be at least 1, got {self.max_cache_bytes}")
        if self.max_buffered_bytes < 1:
            raise ConfigError(
                f"max_buffered_bytes must be at least 1, got {self.max_buffered_bytes}"
            )
        if self.upstream_timeout <= 0:
            raise ConfigError(f"upstream_timeout must be positive, got {self.upstream_timeout}")
        if self.upstream_connections < 1:
            raise ConfigError(
                f"upstream_connections must be at least 1, got {self.upstream_connections}"
            )
        if self.stale_if_error < 0:
            raise ConfigError(f"stale_if_error must not be negative, got {self.stale_if_error}")
        if self.flush_interval <= 0:
            raise ConfigError(f"flush_interval must be positive, got {self.flush_interval}")
        if self.shutdown_timeout < 0:
            raise ConfigError(f"shutdown_timeout must not be negative, got {self.shutdown_timeout}")
        try:
            hosts = tuple(dict.fromkeys(normalise_redirect_host(h) for h in self.redirect_hosts))
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        object.__setattr__(self, "redirect_hosts", hosts)
        prefix = "/" + self.admin_prefix.strip("/")
        if prefix == "/":
            raise ConfigError("admin_prefix must not be the root path")
        object.__setattr__(self, "admin_prefix", prefix)
        if self.admin_token is not None and len(self.admin_token) < MIN_ADMIN_TOKEN_LENGTH:
            raise ConfigError(
                f"admin_token must be at least {MIN_ADMIN_TOKEN_LENGTH} characters long"
            )
        if self.admin_exposed and not self.allow_unauthenticated_admin:
            raise ConfigError(
                f"listening on {self.host} without an admin token would let anyone on the "
                "network read the stats and purge the cache; set --admin-token "
                "(CACHING_PROXY_ADMIN_TOKEN), or pass --allow-unauthenticated-admin"
            )

    @property
    def admin_exposed(self) -> bool:
        """Whether the admin endpoints are reachable from other machines without a token."""
        return self.admin_token is None and self.host not in LOOPBACK_HOSTS
