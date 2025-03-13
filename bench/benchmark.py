"""Reproducible benchmark: direct origin vs. the proxy, cold and warm.

Starts a local origin with fixed latency (bench/origin.py) and the proxy as
separate processes, drives them with an aiohttp load generator and prints a
Markdown report. Nothing here talks to the internet.

    python bench/benchmark.py                 # default run, about a minute
    python bench/benchmark.py --requests 2000 --concurrency 50
    python bench/benchmark.py --output docs/benchmarks.md
"""

from __future__ import annotations

import argparse
import asyncio
import os
import platform
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def peak_rss_mib(pid: int) -> float | None:
    """Peak resident memory of a process (Linux only), in MiB."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) / 1024
    except OSError:
        return None
    return None


async def wait_until_up(url: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    async with aiohttp.ClientSession() as session:
        while time.monotonic() < deadline:
            try:
                async with session.get(url) as response:
                    if response.status < 500:
                        return
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(0.1)
    raise RuntimeError(f"{url} did not come up")


@dataclass
class Result:
    name: str
    requests: int
    seconds: float
    latencies: list[float]
    origin_requests: int
    errors: int
    rss_mib: float | None = None

    def percentile(self, fraction: float) -> float:
        ordered = sorted(self.latencies)
        return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))] * 1000

    def row(self) -> str:
        rss = f"{self.rss_mib:.0f}" if self.rss_mib is not None else "n/a"
        return (
            f"| {self.name} | {self.requests / self.seconds:,.0f} | {self.percentile(0.5):.1f} "
            f"| {self.percentile(0.95):.1f} | {self.percentile(0.99):.1f} "
            f"| {self.origin_requests} | {self.errors} | {rss} |"
        )


async def drive(base: str, paths: list[str], concurrency: int) -> tuple[list[float], float, int]:
    latencies: list[float] = []
    errors = 0
    queue: asyncio.Queue[str] = asyncio.Queue()
    for path in paths:
        queue.put_nowait(path)

    async def worker(session: aiohttp.ClientSession) -> None:
        nonlocal errors
        while True:
            try:
                path = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            started = time.perf_counter()
            try:
                async with session.get(base + path) as response:
                    await response.read()
                    if response.status != 200:
                        errors += 1
            except aiohttp.ClientError:
                errors += 1
            latencies.append(time.perf_counter() - started)

    connector = aiohttp.TCPConnector(limit=concurrency)
    async with aiohttp.ClientSession(connector=connector) as session:
        started = time.perf_counter()
        await asyncio.gather(*(worker(session) for _ in range(concurrency)))
        elapsed = time.perf_counter() - started
    return latencies, elapsed, errors


def spawn(command: list[str], env: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
    return subprocess.Popen(command, env=env)


class Stack:
    """Runs the origin and, optionally, a proxy in front of it."""

    def __init__(self, latency: float) -> None:
        self.latency = latency
        self.origin_port = free_port()
        self.processes: list[subprocess.Popen[bytes]] = []
        self.proxy: subprocess.Popen[bytes] | None = None

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.origin_port}"

    async def start_origin(self) -> None:
        self.processes.append(
            spawn(
                [
                    sys.executable,
                    str(ROOT / "bench" / "origin.py"),
                    "--port",
                    str(self.origin_port),
                    "--latency",
                    str(self.latency),
                ],
            )
        )
        await wait_until_up(self.origin + "/__count")

    async def start_proxy(self) -> str:
        port = free_port()
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        self.proxy = spawn(
            [
                sys.executable,
                "-m",
                "caching_proxy",
                "--origin",
                self.origin,
                "--port",
                str(port),
                "--no-persist",
                "--log-level",
                "WARNING",
                "--max-body-bytes",
                str(16 * 1024 * 1024),
            ],
            env=env,
        )
        self.processes.append(self.proxy)
        base = f"http://127.0.0.1:{port}"
        await wait_until_up(base + "/__proxy/health")
        return base

    def stop_proxy(self) -> None:
        if self.proxy is not None:
            self.proxy.terminate()
            self.proxy.wait(timeout=10)
            self.processes.remove(self.proxy)
            self.proxy = None

    async def origin_count(self, reset: bool = False) -> int:
        async with aiohttp.ClientSession() as session:
            async with session.get(self.origin + "/__count") as response:
                count = int((await response.json())["count"])
            if reset:
                async with session.post(self.origin + "/__reset"):
                    pass
        return count

    def close(self) -> None:
        for process in self.processes:
            process.terminate()
        for process in self.processes:
            process.wait(timeout=10)


async def scenario(
    stack: Stack,
    name: str,
    base: str,
    paths: list[str],
    concurrency: int,
    warm: list[str] | None = None,
) -> Result:
    if warm:
        await drive(base, warm, concurrency)
    await stack.origin_count(reset=True)
    latencies, seconds, errors = await drive(base, paths, concurrency)
    origin_requests = await stack.origin_count(reset=True)
    rss = peak_rss_mib(stack.proxy.pid) if stack.proxy and base != stack.origin else None
    return Result(name, len(paths), seconds, latencies, origin_requests, errors, rss)


async def run(args: argparse.Namespace) -> str:
    stack = Stack(args.latency)
    results: list[Result] = []
    coalescing: list[str] = []
    try:
        await stack.start_origin()
        n, c = args.requests, args.concurrency
        for size, label in ((1024, "1 KiB"), (64 * 1024, "64 KiB"), (1024 * 1024, "1 MiB")):
            same = [f"/payload?size={size}&id=hot"] * n
            unique = [f"/payload?size={size}&id={index}" for index in range(n)]
            results.append(
                await scenario(stack, f"Direct to origin, {label}", stack.origin, same, c)
            )
            proxy = await stack.start_proxy()
            results.append(
                await scenario(
                    stack, f"Proxy, cold (every request a miss), {label}", proxy, unique, c
                )
            )
            results.append(
                await scenario(
                    stack,
                    f"Proxy, warm (every request a hit), {label}",
                    proxy,
                    same,
                    c,
                    warm=same[:1],
                )
            )
            stack.stop_proxy()

        for clients in (10, 100):
            proxy = await stack.start_proxy()
            await stack.origin_count(reset=True)
            await drive(proxy, ["/payload?size=1024&id=stampede"] * clients, clients)
            hits = await stack.origin_count(reset=True)
            coalescing.append(f"| {clients} | {hits} |")
            stack.stop_proxy()
    finally:
        stack.close()

    lines = [
        "| Scenario | Requests/s | p50 ms | p95 ms | p99 ms | Origin requests | Errors "
        "| Proxy peak RSS MiB |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        *(result.row() for result in results),
        "",
        "Simultaneous requests for one uncached URL (a cache stampede), "
        f"origin latency {args.latency * 1000:.0f} ms:",
        "",
        "| Concurrent clients | Requests that reached the origin |",
        "| ---: | ---: |",
        *coalescing,
    ]
    header = [
        f"Run on {platform.platform()}, Python {platform.python_version()}, "
        f"{os.cpu_count()} CPUs, {time.strftime('%Y-%m-%d')}.",
        f"{args.requests} requests per scenario, {args.concurrency} concurrent clients, "
        f"origin latency {args.latency * 1000:.0f} ms, everything on 127.0.0.1.",
        "",
    ]
    return "\n".join(header + lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--latency", type=float, default=0.05, help="origin latency in seconds")
    parser.add_argument("--output", type=Path, help="also write the report to this file")
    args = parser.parse_args()
    report = asyncio.run(run(args))
    print(report)
    if args.output:
        args.output.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
