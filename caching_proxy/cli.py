"""Command-line interface.

Usage::

    caching-proxy --port 3000 --origin https://dummyjson.com
    caching-proxy --clear-cache
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Sequence

from caching_proxy import __version__
from caching_proxy.config import (
    DEFAULT_ADMIN_PREFIX,
    DEFAULT_CACHE_FILE,
    DEFAULT_FLUSH_INTERVAL,
    DEFAULT_HOST,
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_TTL_SECONDS,
    DEFAULT_UPSTREAM_TIMEOUT,
    ConfigError,
    ProxyConfig,
)
from caching_proxy.storage import JsonFileStore

ENV_PREFIX = "CACHING_PROXY_"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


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
        help="responses larger than this are served but not cached",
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
        help="seconds allowed for one origin request before answering 504",
    )
    parser.add_argument(
        "--ignore-cache-control",
        action="store_true",
        default=_env_flag("IGNORE_CACHE_CONTROL"),
        help="cache every 200 response for --ttl, whatever the origin's headers say",
    )
    parser.add_argument(
        "--no-follow-redirects",
        action="store_true",
        default=_env_flag("NO_FOLLOW_REDIRECTS"),
        help="pass origin redirects back to the client instead of following them",
    )
    parser.add_argument(
        "--admin-prefix",
        default=_env("ADMIN_PREFIX", DEFAULT_ADMIN_PREFIX),
        help="path prefix of the health, stats and purge endpoints",
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=LOG_LEVELS,
        default=_env("LOG_LEVEL", "INFO"),
        help="how much to log",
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
            "empty the cache file and exit; to clear a running proxy, send "
            "DELETE <admin-prefix>/cache instead"
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def configure_logging(level: str, log_file: str | None = None) -> None:
    """Log to stderr, and to ``log_file`` as well when one is given."""
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(level=level, format=LOG_FORMAT, handlers=handlers, force=True)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``caching-proxy`` command. Returns the exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_level, args.log_file)
    cache_file: str | None = None if args.no_persist else args.cache_file

    if args.clear_cache:
        if cache_file is None:
            parser.error("--clear-cache needs a cache file, so it cannot be used with --no-persist")
        removed = JsonFileStore(cache_file).clear()
        print(f"Cleared {removed} cached response(s) from {cache_file}")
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
            cache_file=cache_file,
            upstream_timeout=args.upstream_timeout,
            respect_cache_control=not args.ignore_cache_control,
            follow_redirects=not args.no_follow_redirects,
            flush_interval=args.flush_interval,
            admin_prefix=args.admin_prefix,
        )
    except ConfigError as exc:
        parser.error(str(exc))

    # Imported here so --help, --version and --clear-cache work without
    # loading the HTTP stack.
    from caching_proxy.server import run

    run(config)
    return 0
