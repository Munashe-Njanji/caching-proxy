"""The roadmap.sh Caching Proxy requirements, one test each.

https://roadmap.sh/projects/caching-server

These run the real proxy in front of a local origin. Every extension in
this project has to keep them passing.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient

from caching_proxy import cli, server
from caching_proxy.config import ProxyConfig
from caching_proxy.server import create_app


@pytest.fixture
async def origin_calls_and_url(aiohttp_server: Any) -> tuple[list[str], str]:
    calls: list[str] = []

    async def products(request: web.Request) -> web.Response:
        calls.append(request.path)
        return web.json_response({"products": []}, headers={"X-Origin-Header": "kept"})

    app = web.Application()
    app.router.add_get("/products", products)
    origin = await aiohttp_server(app)
    return calls, str(origin.make_url("/"))


@pytest.fixture
async def proxy(
    aiohttp_client: Any, origin_calls_and_url: tuple[list[str], str], tmp_path: Path
) -> TestClient:
    _, origin_url = origin_calls_and_url
    config = ProxyConfig(origin=origin_url, cache_file=str(tmp_path / "cache.json"))
    client: TestClient = await aiohttp_client(create_app(config))
    return client


def test_cli_starts_with_port_and_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """caching-proxy --port <number> --origin <url>"""
    started: list[ProxyConfig] = []
    monkeypatch.setattr(server, "run", started.append)
    monkeypatch.setattr(cli, "configure_logging", lambda *args, **kwargs: None)

    assert cli.main(["--port", "3000", "--origin", "http://dummyjson.com"]) == 0

    assert started[0].port == 3000
    assert started[0].origin == "http://dummyjson.com"


async def test_requests_are_forwarded_and_returned_with_headers(proxy: TestClient) -> None:
    """GET localhost:3000/products is forwarded to <origin>/products, headers included."""
    response = await proxy.get("/products")

    assert response.status == 200
    assert await response.json() == {"products": []}
    assert response.headers["X-Origin-Header"] == "kept"


async def test_x_cache_says_where_the_response_came_from(proxy: TestClient) -> None:
    """X-Cache: MISS from the origin, X-Cache: HIT from the cache."""
    assert (await proxy.get("/products")).headers["X-Cache"] == "MISS"
    assert (await proxy.get("/products")).headers["X-Cache"] == "HIT"


async def test_repeated_requests_do_not_reach_the_origin(
    proxy: TestClient, origin_calls_and_url: tuple[list[str], str]
) -> None:
    """The same request again returns the cached response instead of forwarding."""
    calls, _ = origin_calls_and_url
    for _ in range(3):
        await proxy.get("/products")

    assert calls == ["/products"]


async def test_clear_cache_command(
    proxy: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """caching-proxy --clear-cache empties the cache, even of a running proxy."""
    monkeypatch.setattr(cli, "configure_logging", lambda *args, **kwargs: None)
    await proxy.get("/products")

    argv = [
        "--clear-cache",
        "--port",
        str(proxy.port),
        "--cache-file",
        str(tmp_path / "cache.json"),
    ]
    assert await asyncio.to_thread(cli.main, argv) == 0

    assert (await proxy.get("/products")).headers["X-Cache"] == "MISS"
