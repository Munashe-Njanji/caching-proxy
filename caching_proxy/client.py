"""A small async client that exercises the proxy and reports cache behaviour.

Usage::

    caching-proxy-client http://localhost:3000 /products /users --repeat 2
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass

import aiohttp

DEFAULT_PATHS = ("/products", "/users", "/todos", "/carts", "/posts", "/comments")


@dataclass(frozen=True)
class FetchResult:
    """What happened to one request sent through the proxy."""

    path: str
    status: int | None
    cache: str
    elapsed_ms: float
    size: int
    error: str | None = None


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024 or unit == "MB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


class ProxyClient:
    """Sends GET requests through a caching proxy and records the ``X-Cache`` result."""

    def __init__(self, proxy_url: str, *, timeout: float = 30.0) -> None:
        self.proxy_url = proxy_url.rstrip("/")
        self.timeout = timeout

    async def fetch(self, session: aiohttp.ClientSession, path: str) -> FetchResult:
        """Request ``path`` once. Network errors are recorded, not raised."""
        started = time.perf_counter()
        try:
            async with session.get(f"{self.proxy_url}{path}") as response:
                body = await response.read()
                return FetchResult(
                    path=path,
                    status=response.status,
                    cache=response.headers.get("X-Cache", "-"),
                    elapsed_ms=_elapsed_ms(started),
                    size=len(body),
                )
        except asyncio.TimeoutError:
            error = "timed out"
        except aiohttp.ClientError as exc:
            error = str(exc) or type(exc).__name__
        return FetchResult(path, None, "-", _elapsed_ms(started), 0, error)

    async def fetch_all(
        self, paths: Sequence[str], *, repeat: int = 1, concurrency: int = 1
    ) -> list[FetchResult]:
        """Request every path ``repeat`` times, at most ``concurrency`` at once.

        Rounds run one after another, so with ``repeat=2`` the second round
        shows whether the first one filled the cache.
        """
        semaphore = asyncio.Semaphore(concurrency)
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        results: list[FetchResult] = []

        async with aiohttp.ClientSession(timeout=timeout) as session:

            async def bounded(path: str) -> FetchResult:
                async with semaphore:
                    return await self.fetch(session, path)

            for _ in range(repeat):
                results.extend(await asyncio.gather(*(bounded(path) for path in paths)))
        return results


def format_report(results: Sequence[FetchResult]) -> str:
    """Render results as an aligned table with a one-line summary."""
    header = ("PATH", "STATUS", "X-CACHE", "TIME", "SIZE")
    rows = [header] + [
        (
            result.path,
            str(result.status) if result.status is not None else "-",
            result.cache,
            f"{result.elapsed_ms:.1f} ms",
            result.error if result.error else _human_size(result.size),
        )
        for result in results
    ]
    widths = [max(len(row[column]) for row in rows) for column in range(len(header))]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]
    hits = sum(result.cache == "HIT" for result in results)
    misses = sum(result.cache == "MISS" for result in results)
    errors = sum(result.error is not None for result in results)
    lines.append("")
    lines.append(f"{len(results)} requests: {hits} hits, {misses} misses, {errors} errors")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="caching-proxy-client",
        description="Send requests through the caching proxy and report the X-Cache result.",
    )
    parser.add_argument(
        "proxy_url",
        nargs="?",
        default=os.environ.get("CACHING_PROXY_URL"),
        help="base URL of the proxy, e.g. http://localhost:3000 (asked for if omitted)",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=list(DEFAULT_PATHS),
        help="paths to request (default: %(default)s)",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=2,
        help="rounds of requests; the second should be all hits (default: %(default)s)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="requests in flight at once (default: %(default)s)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="seconds allowed per request (default: %(default)s)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``caching-proxy-client``. Exits 1 if any request failed."""
    parser = build_parser()
    args = parser.parse_args(argv)
    proxy_url = args.proxy_url or input("Enter the proxy URL (e.g., http://localhost:3002): ")
    proxy_url = proxy_url.strip()
    if not proxy_url.startswith(("http://", "https://")):
        parser.error("the proxy URL must start with http:// or https://")
    if args.repeat < 1 or args.concurrency < 1:
        parser.error("--repeat and --concurrency must be at least 1")

    client = ProxyClient(proxy_url, timeout=args.timeout)
    results = asyncio.run(
        client.fetch_all(args.paths, repeat=args.repeat, concurrency=args.concurrency)
    )
    print(format_report(results))
    return 0 if all(result.error is None for result in results) else 1
