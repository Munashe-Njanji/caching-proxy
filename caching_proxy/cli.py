"""Command-line interface.

Usage::

    caching-proxy --port 3000 --origin https://dummyjson.com
    caching-proxy --clear-cache
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from collections.abc import Sequence

from caching_proxy import __version__, logs, tracing
from caching_proxy.config import (
    DEFAULT_ADMIN_PREFIX,
    DEFAULT_CACHE_FILE,
    DEFAULT_FLUSH_INTERVAL,
    DEFAULT_HOST,
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_MAX_BUFFERED_BYTES,
    DEFAULT_MAX_CACHE_BYTES,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_SHUTDOWN_TIMEOUT,
    DEFAULT_TTL_SECONDS,
    DEFAULT_UPSTREAM_CONNECTIONS,
    DEFAULT_UPSTREAM_TIMEOUT,
    ConfigError,
    ProxyConfig,
)
from caching_proxy.storage import JsonFileStore

ENV_PREFIX = "CACHING_PROXY_"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


def _env(name: str, default: object = None) -> str | None:
    """Read ``CACHING_PROXY_<name>``, falling back to ``default`` as a string."""
    value = os.environ.get(ENV_PREFIX + name)
    if value is not None:
        return value
    return None if default is None else str(default)


def _env_flag(name: str) -> bool:
    return (os.environ.get(ENV_PREFIX + name) or "").strip().lower() in {"1", "true", "yes", "on"}


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser. Defaults come from environment variables when set."""
    parser = argparse.ArgumentParser(
        prog="caching-proxy",
        description=(
            "Start an HTTP caching proxy in front of an origin server. Responses are "
            "cached in memory with LRU eviction and saved to a JSON file between runs. "
            "Every response carries an X-Cache header: HIT, MISS or BYPASS."
        ),
        epilog=(
            "Every option can also be set with an environment variable named "
            "CACHING_PROXY_<OPTION>, for example CACHING_PROXY_ORIGIN or "
            "CACHING_PROXY_MAX_ENTRIES. Command-line flags take precedence."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--origin",
        default=_env("ORIGIN"),
        help="URL of the origin server, e.g. https://dummyjson.com (required to serve)",
    )
    parser.add_argument("--port", type=int, default=_env("PORT", 3000), help="port to listen on")
    parser.add_argument(
        "--host",
        default=_env("HOST", DEFAULT_HOST),
        help="interface to bind; use 0.0.0.0 to accept connections from other machines",
    )
    parser.add_argument(
        "--ttl",
        type=float,
        default=_env("TTL", DEFAULT_TTL_SECONDS),
        help="seconds a response stays fresh when the origin does not say",
    )
    parser.add_argument(
        "--max-entries",
        type=int,
        default=_env("MAX_ENTRIES", DEFAULT_MAX_ENTRIES),
        help="most responses kept before the least recently used is evicted",
    )
    parser.add_argument(
        "--max-body-bytes",
        type=int,
        default=_env("MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES),
        help="responses larger than this are streamed to the client, never buffered or cached",
    )
    parser.add_argument(
        "--max-cache-bytes",
        type=int,
        default=_env("MAX_CACHE_BYTES", DEFAULT_MAX_CACHE_BYTES),
        help="total memory the cached responses may use before the oldest are evicted",
    )
    parser.add_argument(
        "--max-buffered-bytes",
        type=int,
        default=_env("MAX_BUFFERED_BYTES", DEFAULT_MAX_BUFFERED_BYTES),
        metavar="BYTES",
        help=(
            "most bytes of origin responses held in memory while being read, across all "
            "requests; beyond it responses are streamed instead of cached"
        ),
    )
    parser.add_argument(
        "--cache-file",
        default=_env("CACHE_FILE", DEFAULT_CACHE_FILE),
        help="JSON file the cache is saved to between runs",
    )
    parser.add_argument(
        "--no-persist",
        action="store_true",
        default=_env_flag("NO_PERSIST"),
        help="keep the cache in memory only",
    )
    parser.add_argument(
        "--flush-interval",
        type=float,
        default=_env("FLUSH_INTERVAL", DEFAULT_FLUSH_INTERVAL),
        help="seconds between background saves of the cache file",
    )
    parser.add_argument(
        "--upstream-timeout",
        type=float,
        default=_env("UPSTREAM_TIMEOUT", DEFAULT_UPSTREAM_TIMEOUT),
        help="seconds allowed to connect to the origin and for each wait for data (then 504)",
    )
    parser.add_argument(
        "--upstream-connections",
        type=int,
        default=_env("UPSTREAM_CONNECTIONS", DEFAULT_UPSTREAM_CONNECTIONS),
        help="most connections open to the origin at once; further requests wait",
    )
    parser.add_argument(
        "--ignore-cache-control",
        action="store_true",
        default=_env_flag("IGNORE_CACHE_CONTROL"),
        help=(
            "use --ttl instead of the origin's freshness directives (max-age, s-maxage, "
            "no-cache); no-store, private, Set-Cookie and Vary are still respected"
        ),
    )
    parser.add_argument(
        "--stale-if-error",
        type=float,
        default=_env("STALE_IF_ERROR", 0),
        help=(
            "seconds a stale response may still be served when the origin fails "
            "or answers 5xx; 0 turns this off"
        ),
    )
    parser.add_argument(
        "--no-follow-redirects",
        action="store_true",
        default=_env_flag("NO_FOLLOW_REDIRECTS"),
        help="pass origin redirects back to the client instead of following them",
    )
    parser.add_argument(
        "--allow-redirect-host",
        dest="redirect_hosts",
        action="append",
        metavar="HOST",
        default=[h for h in (_env("ALLOW_REDIRECT_HOSTS") or "").split(",") if h.strip()],
        help=(
            "another host (or host:port) whose redirects may be followed; repeatable. "
            "By default only redirects within the origin are followed"
        ),
    )
    parser.add_argument(
        "--shutdown-timeout",
        type=float,
        default=_env("SHUTDOWN_TIMEOUT", DEFAULT_SHUTDOWN_TIMEOUT),
        metavar="SECONDS",
        help="time allowed on shutdown for running requests and origin fetches to finish",
    )
    parser.add_argument(
        "--admin-prefix",
        default=_env("ADMIN_PREFIX", DEFAULT_ADMIN_PREFIX),
        help="path prefix of the health, stats and purge endpoints",
    )
    parser.add_argument(
        "--admin-token",
        default=_env("ADMIN_TOKEN"),
        help=(
            "Bearer token required by the stats, metrics and cache endpoints "
            "(at least 16 characters); prefer the environment variable so it "
            "stays out of the process list"
        ),
    )
    parser.add_argument(
        "--allow-unauthenticated-admin",
        action="store_true",
        default=_env_flag("ALLOW_UNAUTHENTICATED_ADMIN"),
        help=(
            "start on a non-loopback --host without an admin token, leaving the stats, "
            "metrics and purge endpoints open (the health check is always open)"
        ),
    )
    parser.add_argument(
        "--otel",
        action="store_true",
        default=_env_flag("OTEL"),
        help=(
            "export OpenTelemetry traces over OTLP (configure with the standard "
            'OTEL_EXPORTER_OTLP_* variables; needs pip install "caching-proxy[otel]")'
        ),
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=LOG_LEVELS,
        default=_env("LOG_LEVEL", "INFO"),
        help="how much to log",
    )
    parser.add_argument(
        "--log-format",
        choices=("text", "json"),
        default=_env("LOG_FORMAT", "text"),
        help="readable text, or one JSON object per line for log pipelines",
    )
    parser.add_argument(
        "--log-file",
        default=_env("LOG_FILE"),
        help="also write logs to this file",
    )
    parser.add_argument(
        "--clear-cache",
        action="store_true",
        help=(
            "empty the cache of the proxy running on --host/--port, if there is one, "
            "and the cache file, then exit"
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def purge_running_proxy(
    host: str,
    port: int,
    admin_prefix: str,
    *,
    token: str | None = None,
    timeout: float = 2.0,
) -> int | None:
    """Ask a proxy listening on ``host:port`` to empty its in-memory cache.

    Returns how many responses it removed, or ``None`` if no caching proxy
    answered. Uses only the standard library, so ``--clear-cache`` works
    without starting the HTTP stack.
    """
    target = "127.0.0.1" if host in {"", "0.0.0.0", "::"} else host
    if ":" in target and not target.startswith("["):
        target = f"[{target}]"
    prefix = "/" + admin_prefix.strip("/")
    request = urllib.request.Request(f"http://{target}:{port}{prefix}/cache", method="DELETE")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    removed = data.get("removed") if isinstance(data, dict) else None
    return removed if isinstance(removed, int) else None


def configure_logging(level: str, log_file: str | None = None, fmt: str = "text") -> None:
    """Set up logging; see :func:`caching_proxy.logs.configure_logging`."""
    logs.configure_logging(level, log_file, fmt)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``caching-proxy`` command. Returns the exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_level, args.log_file, args.log_format)
    cache_file: str | None = None if args.no_persist else args.cache_file

    if args.clear_cache:
        # Clear a running proxy first: it saves its (now empty) cache to the
        # file, so clearing the file second leaves both empty either way.
        from_proxy = purge_running_proxy(
            args.host, args.port, args.admin_prefix, token=args.admin_token
        )
        if from_proxy is not None:
            print(f"Cleared {from_proxy} cached response(s) from the proxy on port {args.port}")
        if cache_file is not None:
            removed = JsonFileStore(cache_file).clear()
            print(f"Cleared {removed} cached response(s) from {cache_file}")
        elif from_proxy is None:
            parser.error(
                f"no caching proxy answered on port {args.port}, and --no-persist "
                "leaves no cache file to clear"
            )
        return 0

    if not args.origin:
        parser.error("--origin is required (or set CACHING_PROXY_ORIGIN)")

    try:
        config = ProxyConfig(
            origin=args.origin,
            port=args.port,
            host=args.host,
            ttl=args.ttl,
            max_entries=args.max_entries,
            max_body_bytes=args.max_body_bytes,
            max_cache_bytes=args.max_cache_bytes,
            max_buffered_bytes=args.max_buffered_bytes,
            cache_file=cache_file,
            upstream_timeout=args.upstream_timeout,
            upstream_connections=args.upstream_connections,
            respect_cache_control=not args.ignore_cache_control,
            follow_redirects=not args.no_follow_redirects,
            redirect_hosts=tuple(args.redirect_hosts),
            stale_if_error=args.stale_if_error,
            flush_interval=args.flush_interval,
            shutdown_timeout=args.shutdown_timeout,
            admin_prefix=args.admin_prefix,
            admin_token=args.admin_token,
            allow_unauthenticated_admin=args.allow_unauthenticated_admin,
            tracing=args.otel,
        )
    except ConfigError as exc:
        parser.error(str(exc))

    if config.tracing:
        try:
            tracing.setup_opentelemetry()
        except RuntimeError as exc:
            parser.error(str(exc))

    # Imported here so --help, --version and --clear-cache work without
    # loading the HTTP stack.
    from caching_proxy.server import run

    run(config)
    return 0
