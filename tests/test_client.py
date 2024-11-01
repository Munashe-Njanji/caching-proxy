from __future__ import annotations

import socket
from typing import Any

from aiohttp import web

from caching_proxy.client import FetchResult, ProxyClient, format_report


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def test_fetch_all_records_cache_results_per_round(aiohttp_server: Any) -> None:
    seen: set[str] = set()

    async def handler(request: web.Request) -> web.Response:
        status = "HIT" if request.path in seen else "MISS"
        seen.add(request.path)
        return web.Response(text="payload", headers={"X-Cache": status})

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    server = await aiohttp_server(app)
    client = ProxyClient(str(server.make_url("/")))

    results = await client.fetch_all(["/a", "/b"], repeat=2, concurrency=2)

    assert [(r.path, r.cache) for r in results] == [
        ("/a", "MISS"),
        ("/b", "MISS"),
        ("/a", "HIT"),
        ("/b", "HIT"),
    ]
    assert all(r.status == 200 and r.size == len("payload") for r in results)


async def test_connection_errors_are_recorded_not_raised() -> None:
    client = ProxyClient(f"http://127.0.0.1:{free_port()}", timeout=2)

    (result,) = await client.fetch_all(["/products"])

    assert result.status is None
    assert result.error


def test_format_report_aligns_columns_and_summarises() -> None:
    report = format_report(
        [
            FetchResult("/products", 200, "MISS", 120.04, 2048),
            FetchResult("/products", 200, "HIT", 1.5, 2048),
            FetchResult("/users", None, "-", 3.0, 0, "connection refused"),
        ]
    )
    lines = report.splitlines()

    assert lines[0].split() == ["PATH", "STATUS", "X-CACHE", "TIME", "SIZE"]
    assert "2.0 KB" in lines[1]
    assert "connection refused" in lines[3]
    assert lines[-1] == "3 requests: 1 hits, 1 misses, 1 errors"
    assert lines[1].index("MISS") == lines[2].index("HIT")
