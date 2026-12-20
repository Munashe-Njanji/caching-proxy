"""Reproducible benchmark: direct origin vs. the proxy, cold and warm.

Starts a local origin with fixed latency (bench/origin.py) and the proxy as
separate processes, drives them with an aiohttp load generator and prints a
Markdown report. Nothing here talks to the internet.

    python bench/benchmark.py                 # default run, a few minutes
    python bench/benchmark.py --runs 1 --skip-memory --skip-persistence   # quick look
    python bench/benchmark.py --output docs/benchmarks-latest.md
"""

from __future__ import annotations

import argparse
import asyncio
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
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


def current_rss_mib(pid: int) -> float | None:
    """Resident memory of a process right now (Linux only), in MiB."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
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

    @property
    def throughput(self) -> float:
        return self.requests / self.seconds


def median_row(runs: list[Result]) -> str:
    """One table row: the median of each figure across repeated runs.

    Errors are summed and peak RSS is the highest seen, since those are
    the figures where the worst run matters.
    """
    first = runs[0]
    rss_values = [run.rss_mib for run in runs if run.rss_mib is not None]
    rss = f"{max(rss_values):.0f}" if rss_values else "n/a"
    p50 = statistics.median(run.percentile(0.5) for run in runs)
    p95 = statistics.median(run.percentile(0.95) for run in runs)
    p99 = statistics.median(run.percentile(0.99) for run in runs)
    throughput = statistics.median(run.throughput for run in runs)
    origin = statistics.median(run.origin_requests for run in runs)
    errors = sum(run.errors for run in runs)
    return (
        f"| {first.name} | {throughput:,.0f} | {p50:.1f} | {p95:.1f} | {p99:.1f} "
        f"| {origin:.0f} | {errors} | {rss} |"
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

    async def start_proxy(self, *options: str) -> str:
        """Start a proxy with ``options`` (default: no persistence, 16 MiB bodies)."""
        port = free_port()
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        defaults = ["--no-persist", "--max-body-bytes", str(16 * 1024 * 1024)]
        self.proxy = spawn(
            [
                sys.executable,
                "-m",
                "caching_proxy",
                "--origin",
                self.origin,
                "--port",
                str(port),
                "--log-level",
                "WARNING",
                *(options or defaults),
            ],
            env=env,
        )
        self.processes.append(self.proxy)
        base = f"http://127.0.0.1:{port}"
        await wait_until_up(base + "/__proxy/health", timeout=120)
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


async def stats(base: str) -> dict[str, object]:
    async with aiohttp.ClientSession() as session, session.get(base + "/__proxy/stats") as response:
        data: dict[str, object] = await response.json()
        return data


async def latency_tables(stack: Stack, args: argparse.Namespace) -> list[str]:
    """Direct, cold and warm at three body sizes, each repeated ``--runs`` times."""
    n, c = args.requests, args.concurrency
    rows: list[str] = []
    for size, label in ((1024, "1 KiB"), (64 * 1024, "64 KiB"), (1024 * 1024, "1 MiB")):
        direct: list[Result] = []
        cold: list[Result] = []
        warm: list[Result] = []
        for run in range(args.runs):
            same = [f"/payload?size={size}&id=hot{run}"] * n
            unique = [f"/payload?size={size}&id={run}-{index}" for index in range(n)]
            direct.append(
                await scenario(stack, f"Direct to origin, {label}", stack.origin, same, c)
            )
            proxy = await stack.start_proxy()
            cold.append(
                await scenario(
                    stack, f"Proxy, cold (every request a miss), {label}", proxy, unique, c
                )
            )
            warm.append(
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
        rows += [median_row(direct), median_row(cold), median_row(warm)]

    coalescing: list[str] = []
    for clients in (10, 100):
        proxy = await stack.start_proxy()
        await stack.origin_count(reset=True)
        await drive(proxy, ["/payload?size=1024&id=stampede"] * clients, clients)
        hits = await stack.origin_count(reset=True)
        coalescing.append(f"| {clients} | {hits} |")
        stack.stop_proxy()

    return [
        f"### Latency and throughput (median of {args.runs} runs)",
        "",
        "| Scenario | Requests/s | p50 ms | p95 ms | p99 ms | Origin requests | Errors "
        "| Proxy peak RSS MiB |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        *rows,
        "",
        "### Cache stampede",
        "",
        f"Simultaneous requests for one uncached URL, origin latency {args.latency * 1000:.0f} ms:",
        "",
        "| Concurrent clients | Requests that reached the origin |",
        "| ---: | ---: |",
        *coalescing,
    ]


#: Just under the default --max-body-bytes (10 MiB), so every response is buffered.
LARGE_BODY = 9 * 1024 * 1024


async def memory_table(stack: Stack, args: argparse.Namespace) -> list[str]:
    """Many large misses at once, with the default buffering budget and with it lifted."""
    budgets = (
        ("128 MiB (default)", str(128 * 1024 * 1024)),
        ("off (64 GiB)", str(64 * 1024**3)),
    )
    rows: list[str] = []
    for clients in (20, 50, 100):
        for label, budget in budgets:
            proxy = await stack.start_proxy("--no-persist", "--max-buffered-bytes", budget)
            paths = [f"/payload?size={LARGE_BODY}&id=mem{clients}-{i}" for i in range(clients)]
            _, seconds, errors = await drive(proxy, paths, clients)
            data = await stats(proxy)
            buffering = data["buffering"]
            cache = data["cache"]
            assert isinstance(buffering, dict)
            assert isinstance(cache, dict)
            assert stack.proxy is not None
            rss = peak_rss_mib(stack.proxy.pid) or 0.0
            stack.stop_proxy()
            await stack.origin_count(reset=True)
            rows.append(
                f"| {clients} | {label} | {rss:.0f} | {buffering['overflows']} "
                f"| {cache['entries']} | {seconds:.1f} | {errors} |"
            )
    return [
        "### Many large misses at once",
        "",
        f"Each client asks once for a different {LARGE_BODY // 1024**2} MiB response, all at the "
        "same moment. The cache limit is the default 256 MiB.",
        "",
        "| Concurrent misses | Buffering budget | Proxy peak RSS MiB | Streamed instead "
        "| Cached | Seconds | Errors |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: |",
        *rows,
    ]


async def persistence_table(stack: Stack, args: argparse.Namespace) -> list[str]:
    """The same 200 MiB workload with and without the cache file, then a restart."""
    paths = [f"/payload?size={1024 * 1024}&id=persist-{i}" for i in range(200)]
    rows: list[str] = []
    with tempfile.TemporaryDirectory() as folder:
        cache_file = str(Path(folder) / "cache.json")
        for label, options in (
            ("Memory only", ("--no-persist",)),
            ("Saved every second", ("--cache-file", cache_file, "--flush-interval", "1")),
        ):
            proxy = await stack.start_proxy(*options)
            await drive(proxy, paths, args.concurrency)
            await asyncio.sleep(3)  # let a few background saves run
            assert stack.proxy is not None
            peak = peak_rss_mib(stack.proxy.pid) or 0.0
            steady = current_rss_mib(stack.proxy.pid) or 0.0
            stack.stop_proxy()
            rows.append(f"| {label} | {steady:.0f} | {peak:.0f} |")
        await stack.origin_count(reset=True)

        size_mib = os.path.getsize(cache_file) / 1024**2  # noqa: ASYNC240 - one stat call
        started = time.perf_counter()
        proxy = await stack.start_proxy("--cache-file", cache_file, "--flush-interval", "3600")
        restart = time.perf_counter() - started
        assert stack.proxy is not None
        restored_peak = peak_rss_mib(stack.proxy.pid) or 0.0
        data = await stats(proxy)
        cache = data["cache"]
        assert isinstance(cache, dict)
        _, _, errors = await drive(proxy, paths, args.concurrency)
        origin_requests = await stack.origin_count(reset=True)
        stack.stop_proxy()
    return [
        "### Persistence",
        "",
        "200 different 1 MiB responses (200 MiB) are cached, then the proxy idles for 3 seconds.",
        "",
        "| Cache file | Proxy RSS after, MiB | Proxy peak RSS MiB |",
        "| --- | ---: | ---: |",
        *rows,
        "",
        "Restarting from that file:",
        "",
        "| File size MiB | Start-up until healthy, s | Peak RSS after loading, MiB "
        "| Entries restored | Origin requests for the same 200 URLs | Errors |",
        "| ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| {size_mib:.0f} | {restart:.1f} | {restored_peak:.0f} | {cache['entries']} "
        f"| {origin_requests} | {errors} |",
    ]


async def run(args: argparse.Namespace) -> str:
    stack = Stack(args.latency)
    sections: list[str] = []
    try:
        await stack.start_origin()
        sections += await latency_tables(stack, args)
        if not args.skip_memory:
            sections += ["", *await memory_table(stack, args)]
        if not args.skip_persistence:
            sections += ["", *await persistence_table(stack, args)]
    finally:
        stack.close()

    header = [
        f"Run on {platform.platform()}, Python {platform.python_version()}, "
        f"{os.cpu_count()} CPUs, {time.strftime('%Y-%m-%d')}.",
        f"{args.requests} requests per scenario, {args.concurrency} concurrent clients, "
        f"origin latency {args.latency * 1000:.0f} ms, everything on 127.0.0.1.",
        "",
    ]
    return "\n".join(header + sections) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--latency", type=float, default=0.05, help="origin latency in seconds")
    parser.add_argument("--runs", type=int, default=3, help="repeats of each latency scenario")
    parser.add_argument("--skip-memory", action="store_true", help="skip the large-miss test")
    parser.add_argument("--skip-persistence", action="store_true", help="skip the cache-file test")
    parser.add_argument("--output", type=Path, help="also write the report to this file")
    args = parser.parse_args()
    report = asyncio.run(run(args))
    print(report)
    if args.output:
        args.output.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
