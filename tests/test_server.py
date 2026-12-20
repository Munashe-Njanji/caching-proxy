"""End-to-end tests: a real proxy in front of a real (local) origin server."""

from __future__ import annotations

import asyncio
import email.utils
import io
import json
import logging
import socket
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from caching_proxy.config import ProxyConfig
from caching_proxy.server import RedactingAccessLogger, create_app

BINARY = bytes(range(256)) * 4
LARGE = bytes(range(256)) * 8192  # 2 MiB


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Origin:
    """A small origin server that records every request it receives."""

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()
        self.methods: list[str] = []
        self.delay = 0.0
        self.conditional_headers_seen = False
        self.etag_version = 1
        self.broken = False
        self.server: TestServer | None = None

        @web.middleware
        async def record(
            request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
        ) -> web.StreamResponse:
            self.calls[request.path_qs] += 1
            self.methods.append(request.method)
            if self.broken:
                return web.Response(status=503, text="maintenance")
            return await handler(request)

        self.app = web.Application(middlewares=[record])
        self.app.router.add_get("/products", self.products)
        self.app.router.add_get("/no-store", self.no_store)
        self.app.router.add_get("/no-cache", self.no_cache)
        self.app.router.add_get("/private-slow", self.private_slow)
        self.app.router.add_get("/cookie", self.cookie)
        self.app.router.add_get("/slow", self.slow)
        self.app.router.add_get("/image", self.image)
        self.app.router.add_get("/compressed", self.compressed)
        self.app.router.add_get("/no-transform", self.no_transform)
        self.app.router.add_get("/headers", self.headers)
        self.app.router.add_get("/redirect", self.redirect)
        self.app.router.add_route("*", "/to/{status}", self.redirect_with)
        self.app.router.add_get("/away", self.redirect_away)
        self.app.router.add_get("/loop", self.redirect_loop)
        self.elsewhere = "http://127.0.0.1:9/"
        self.app.router.add_get("/etag", self.etag)
        self.app.router.add_get("/aged", self.aged)
        self.app.router.add_get("/dated", self.dated)
        self.app.router.add_get("/large", self.large)
        self.app.router.add_get("/large-chunked", self.large_chunked)
        self.app.router.add_get("/truncated", self.truncated)
        self.app.router.add_get("/drip", self.drip)
        self.drip_pause = 0.0
        self.drip_chunks = 20
        self.app.router.add_post("/upload", self.upload)
        self.app.router.add_get("/strict", self.strict)
        self.flip_mode = "ok"
        self.app.router.add_get("/flip", self.flip)
        self.app.router.add_get("/raw/{tail:.*}", self.raw)
        self.app.router.add_post("/echo", self.echo)
        self.app.router.add_get("/echo", self.echo)
        self.item_version = 1
        self.app.router.add_get("/items/{id}", self.get_item)
        self.app.router.add_put("/items/{id}", self.put_item)
        self.app.router.add_delete("/items/{id}", self.delete_item)
        self.app.router.add_post("/items", self.create_item)

    @property
    def url(self) -> str:
        assert self.server is not None
        return str(self.server.make_url("/"))

    async def products(self, request: web.Request) -> web.Response:
        return web.json_response({"products": ["laptop", "phone"], "query": request.query_string})

    async def no_store(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})

    async def no_cache(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True}, headers={"Cache-Control": "no-cache, max-age=0"})

    async def private_slow(self, request: web.Request) -> web.Response:
        await asyncio.sleep(self.delay)
        return web.json_response({"ok": True}, headers={"Cache-Control": "private"})

    async def cookie(self, request: web.Request) -> web.Response:
        response = web.json_response({"ok": True})
        response.set_cookie("session", "abc")
        return response

    async def slow(self, request: web.Request) -> web.Response:
        await asyncio.sleep(self.delay)
        return web.json_response({"ok": True})

    async def image(self, request: web.Request) -> web.Response:
        return web.Response(body=BINARY, content_type="image/png")

    async def compressed(self, request: web.Request) -> web.Response:
        response = web.Response(text="hello " * 500)
        response.enable_compression()
        return response

    async def no_transform(self, request: web.Request) -> web.Response:
        response = web.Response(
            text="untouched " * 200, headers={"Cache-Control": "no-transform, max-age=60"}
        )
        response.enable_compression()
        return response

    async def headers(self, request: web.Request) -> web.Response:
        return web.json_response(dict(request.headers), headers={"Cache-Control": "no-store"})

    async def etag(self, request: web.Request) -> web.Response:
        self.conditional_headers_seen = any(
            name in request.headers for name in ("If-None-Match", "If-Modified-Since")
        )
        tag = f'"v{self.etag_version}"'
        if request.headers.get("If-None-Match") == tag:
            return web.Response(status=304, headers={"ETag": tag, "Cache-Control": "max-age=120"})
        return web.json_response(
            {"version": self.etag_version},
            headers={"ETag": tag, "Last-Modified": "Wed, 21 Oct 2026 07:28:00 GMT"},
        )

    async def strict(self, request: web.Request) -> web.Response:
        directive = request.query.get("cc", "max-age=10, must-revalidate")
        return web.json_response({"ok": True}, headers={"Cache-Control": directive})

    async def large(self, request: web.Request) -> web.Response:
        await asyncio.sleep(self.delay)
        return web.Response(body=LARGE, content_type="application/octet-stream")

    async def large_chunked(self, request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()  # no Content-Length: the size is only known by reading
        await response.prepare(request)
        for offset in range(0, len(LARGE), 100_000):
            await response.write(LARGE[offset : offset + 100_000])
        await response.write_eof()
        return response

    async def truncated(self, request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        response.content_length = len(LARGE)  # promises 2 MiB...
        await response.prepare(request)
        await response.write(LARGE[:300_000])  # ...sends 300 KB and hangs up
        assert request.transport is not None
        request.transport.close()
        return response

    async def drip(self, request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        for _ in range(self.drip_chunks):
            await response.write(b"x" * 65_536)
            await asyncio.sleep(self.drip_pause)
        await response.write_eof()
        return response

    async def upload(self, request: web.Request) -> web.Response:
        size = 0
        async for chunk in request.content.iter_chunked(65536):
            size += len(chunk)
        return web.json_response({"received": size})

    async def aged(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True}, headers={"Cache-Control": "max-age=60", "Age": "50"})

    async def dated(self, request: web.Request) -> web.Response:
        # Generated 100 seconds ago (by the Date header), with no Age header.
        date = email.utils.formatdate(time.time() - 100, usegmt=True)
        return web.json_response(
            {"ok": True}, headers={"Cache-Control": "max-age=300", "Date": date}
        )

    async def flip(self, request: web.Request) -> web.Response:
        if self.flip_mode == "gone":
            return web.json_response({"error": "gone"}, status=404)
        if self.flip_mode == "no-store":
            return web.json_response({"v": 2}, headers={"Cache-Control": "no-store"})
        if self.flip_mode == "down":
            return web.json_response({"error": "down"}, status=503)
        return web.json_response({"v": 1})

    async def redirect(self, request: web.Request) -> web.Response:
        raise web.HTTPFound("/products")

    async def redirect_with(self, request: web.Request) -> web.Response:
        target = "/echo" if request.method != "GET" else "/products"
        return web.Response(status=int(request.match_info["status"]), headers={"Location": target})

    async def redirect_away(self, request: web.Request) -> web.Response:
        raise web.HTTPFound(self.elsewhere + "internal")

    async def redirect_loop(self, request: web.Request) -> web.Response:
        raise web.HTTPFound("/loop")

    async def raw(self, request: web.Request) -> web.Response:
        return web.json_response({"raw_path": request.raw_path})

    async def get_item(self, request: web.Request) -> web.Response:
        await asyncio.sleep(self.delay)
        return web.json_response({"id": request.match_info["id"], "version": self.item_version})

    async def put_item(self, request: web.Request) -> web.Response:
        if request.match_info["id"] == "locked":
            return web.json_response({"error": "locked"}, status=409)
        self.item_version += 1
        return web.json_response({"version": self.item_version})

    async def delete_item(self, request: web.Request) -> web.Response:
        return web.Response(status=204)

    async def create_item(self, request: web.Request) -> web.Response:
        return web.json_response(
            {"id": "43"},
            status=201,
            headers={"Location": "/items/43", "Content-Location": "http://elsewhere.test/items/1"},
        )

    async def echo(self, request: web.Request) -> web.Response:
        return web.json_response({"method": request.method, "body": await request.text()})


ProxyFactory = Callable[..., Awaitable[TestClient]]


@pytest.fixture
async def origin(aiohttp_server: Any) -> Origin:
    origin = Origin()
    origin.server = await aiohttp_server(origin.app)
    return origin


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_proxy(
    aiohttp_client: Any, origin: Origin, tmp_path: Path, clock: FakeClock
) -> ProxyFactory:
    async def factory(**overrides: Any) -> TestClient:
        settings: dict[str, Any] = {
            "origin": origin.url,
            "cache_file": str(tmp_path / "cache.json"),
            "flush_interval": 3600,
            **overrides,
        }
        tracing = settings.pop("tracing", None)
        config = ProxyConfig(**settings)
        client: TestClient = await aiohttp_client(create_app(config, clock=clock, tracing=tracing))
        return client

    return factory


@pytest.fixture
async def proxy(make_proxy: ProxyFactory) -> TestClient:
    return await make_proxy()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


# Caching behaviour -----------------------------------------------------------


async def test_first_request_misses_and_second_hits(proxy: TestClient, origin: Origin) -> None:
    first = await proxy.get("/products")
    second = await proxy.get("/products")

    assert first.status == second.status == 200
    assert first.headers["X-Cache"] == "MISS"
    assert second.headers["X-Cache"] == "HIT"
    assert second.headers["Age"] == "0"
    assert await first.json() == await second.json()
    assert second.headers["Content-Type"].startswith("application/json")
    assert origin.calls["/products"] == 1


async def test_query_strings_are_part_of_the_cache_key(proxy: TestClient, origin: Origin) -> None:
    page1 = await proxy.get("/products?page=1")
    page2 = await proxy.get("/products?page=2")
    page1_again = await proxy.get("/products?page=1")

    assert (await page1.json())["query"] == "page=1"
    assert (await page2.json())["query"] == "page=2"
    assert page2.headers["X-Cache"] == "MISS"
    assert page1_again.headers["X-Cache"] == "HIT"


async def test_entries_expire_after_the_ttl(
    make_proxy: ProxyFactory, origin: Origin, clock: FakeClock
) -> None:
    proxy = await make_proxy(ttl=30)
    await proxy.get("/products")

    clock.advance(10)
    assert (await proxy.get("/products")).headers["Age"] == "10"

    clock.advance(25)
    assert (await proxy.get("/products")).headers["X-Cache"] == "MISS"
    assert origin.calls["/products"] == 2


async def test_upstream_age_shortens_freshness_and_is_reported(
    proxy: TestClient, clock: FakeClock
) -> None:
    await proxy.get("/aged")

    hit = await proxy.get("/aged")
    assert hit.headers["Age"] == "50"
    assert hit.headers["Cache-Status"] == "caching-proxy; hit; ttl=10"

    clock.advance(11)
    assert (await proxy.get("/aged")).headers["X-Cache"] == "MISS"


async def test_least_recently_used_entry_is_evicted(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    proxy = await make_proxy(max_entries=2)
    for path in ("/products?a", "/products?b", "/products?a", "/products?c"):
        await proxy.get(path)

    assert (await proxy.get("/products?a")).headers["X-Cache"] == "HIT"
    assert (await proxy.get("/products?b")).headers["X-Cache"] == "MISS"


@pytest.mark.parametrize("path", ["/missing", "/no-store", "/cookie"])
async def test_uncacheable_responses_are_not_stored(
    proxy: TestClient, origin: Origin, path: str
) -> None:
    await proxy.get(path)
    proxy.session.cookie_jar.clear()  # behave like a second client, not one that stored the cookie
    second = await proxy.get(path)

    assert second.headers["X-Cache"] == "MISS"
    assert origin.calls[path] == 2


async def test_freshness_directives_can_be_ignored(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    proxy = await make_proxy(respect_cache_control=False)
    await proxy.get("/no-cache")

    assert (await proxy.get("/no-cache")).headers["X-Cache"] == "HIT"


@pytest.mark.parametrize("path", ["/no-store", "/cookie", "/private-slow"])
async def test_ignoring_cache_control_still_refuses_unsafe_responses(
    make_proxy: ProxyFactory, origin: Origin, path: str
) -> None:
    proxy = await make_proxy(respect_cache_control=False)
    await proxy.get(path)
    proxy.session.cookie_jar.clear()

    assert (await proxy.get(path)).headers["X-Cache"] == "MISS"


async def test_cache_memory_is_bounded(make_proxy: ProxyFactory) -> None:
    limit = len(BINARY) * 3 // 2  # room for one image, not two
    proxy = await make_proxy(max_cache_bytes=limit)
    await proxy.get("/image?first")
    await proxy.get("/image?second")  # pushes the first one out

    stats = await (await proxy.get("/__proxy/stats")).json()
    assert 0 < stats["cache"]["bytes"] <= limit
    assert stats["cache"]["evictions"] == 1
    assert (await proxy.get("/image?first")).headers["X-Cache"] == "MISS"


async def test_large_bodies_are_served_but_not_cached(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    proxy = await make_proxy(max_body_bytes=10)
    first = await proxy.get("/products")
    second = await proxy.get("/products")

    assert (await first.json())["products"] == ["laptop", "phone"]
    assert second.headers["X-Cache"] == "MISS"


@pytest.mark.parametrize("path", ["/large", "/large-chunked"])
async def test_oversized_responses_are_streamed_intact_and_not_cached(
    make_proxy: ProxyFactory, origin: Origin, path: str
) -> None:
    proxy = await make_proxy(max_body_bytes=64 * 1024)

    first = await proxy.get(path)
    second = await proxy.get(path)

    assert await first.read() == LARGE
    assert await second.read() == LARGE
    assert first.headers["X-Cache"] == second.headers["X-Cache"] == "MISS"
    assert origin.calls[path] == 2
    stats = await (await proxy.get("/__proxy/stats")).json()
    assert stats["cache"]["entries"] == 0


async def test_streamed_responses_keep_the_origin_length(make_proxy: ProxyFactory) -> None:
    proxy = await make_proxy(max_body_bytes=64 * 1024)

    response = await proxy.get("/large")

    assert response.headers["Content-Length"] == str(len(LARGE))
    head = await proxy.head("/large")
    assert await head.read() == b""


async def test_concurrent_oversized_requests_each_get_the_full_body(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    proxy = await make_proxy(max_body_bytes=64 * 1024)
    origin.delay = 0.1

    responses = await asyncio.gather(*(proxy.get("/large") for _ in range(4)))

    for response in responses:
        assert await response.read() == LARGE


async def test_uploads_are_streamed_to_the_origin(proxy: TestClient) -> None:
    body = b"x" * (5 * 1024 * 1024)  # above aiohttp's 1 MiB default for buffered bodies

    response = await proxy.post("/upload", data=io.BytesIO(body))

    assert response.status == 200
    assert await response.json() == {"received": len(body)}


async def test_binary_bodies_survive_caching(proxy: TestClient) -> None:
    miss = await proxy.get("/image")
    hit = await proxy.get("/image")

    assert await miss.read() == BINARY
    assert await hit.read() == BINARY
    assert hit.headers["Content-Type"] == "image/png"


async def test_compressed_responses_are_relayed_untransformed(proxy: TestClient) -> None:
    for expected in ("MISS", "HIT"):
        response = await proxy.get("/compressed", headers={"Accept-Encoding": "gzip"})
        assert response.headers["X-Cache"] == expected
        # The proxy passes the gzip bytes through; the client decodes them.
        assert response.headers["Content-Encoding"] == "gzip"
        assert await response.text() == "hello " * 500


async def test_each_accepted_encoding_gets_its_own_cache_entry(
    proxy: TestClient, origin: Origin
) -> None:
    gzipped = await proxy.get("/compressed", headers={"Accept-Encoding": "gzip"})
    plain = await proxy.get("/compressed", headers={"Accept-Encoding": "identity"})
    plain_again = await proxy.get("/compressed", headers={"Accept-Encoding": "identity"})

    assert gzipped.headers["Content-Encoding"] == "gzip"
    assert "Content-Encoding" not in plain.headers
    assert plain.headers["X-Cache"] == "MISS"
    assert plain_again.headers["X-Cache"] == "HIT"
    assert await plain_again.text() == "hello " * 500
    assert origin.calls["/compressed"] == 2


async def test_equivalent_accept_encoding_headers_share_an_entry(proxy: TestClient) -> None:
    await proxy.get("/compressed", headers={"Accept-Encoding": "gzip, deflate"})
    again = await proxy.get("/compressed", headers={"Accept-Encoding": "deflate;q=0.8, gzip"})

    assert again.headers["X-Cache"] == "HIT"


async def test_no_transform_responses_keep_their_encoding(proxy: TestClient) -> None:
    response = await proxy.get("/no-transform", headers={"Accept-Encoding": "gzip"})

    assert response.headers["Content-Encoding"] == "gzip"
    assert "no-transform" in response.headers["Cache-Control"]
    assert await response.text() == "untouched " * 200


async def test_updating_a_url_invalidates_every_encoding_variant(proxy: TestClient) -> None:
    await proxy.get("/items/42", headers={"Accept-Encoding": "gzip"})
    await proxy.get("/items/42", headers={"Accept-Encoding": "identity"})

    await proxy.put("/items/42")

    for encoding in ("gzip", "identity"):
        response = await proxy.get("/items/42", headers={"Accept-Encoding": encoding})
        assert response.headers["X-Cache"] == "MISS"


async def test_head_is_answered_from_the_get_cache(proxy: TestClient, origin: Origin) -> None:
    head_miss = await proxy.head("/products")
    head_hit = await proxy.head("/products")
    get_hit = await proxy.get("/products")

    assert head_miss.headers["X-Cache"] == "MISS"
    assert head_hit.headers["X-Cache"] == "HIT"
    assert await head_hit.read() == b""
    assert get_hit.headers["X-Cache"] == "HIT"
    assert origin.methods == ["GET"]


async def test_client_no_cache_forces_a_refresh(proxy: TestClient, origin: Origin) -> None:
    await proxy.get("/products")
    refreshed = await proxy.get("/products", headers={"Cache-Control": "no-cache"})
    after = await proxy.get("/products")

    assert refreshed.headers["X-Cache"] == "MISS"
    assert after.headers["X-Cache"] == "HIT"
    assert origin.calls["/products"] == 2


async def test_cache_status_header_explains_each_response(
    proxy: TestClient, origin: Origin
) -> None:
    miss = await proxy.get("/products")
    hit = await proxy.get("/products")
    refreshed = await proxy.get("/products", headers={"Cache-Control": "no-cache"})
    uncacheable = await proxy.get("/no-store")
    posted = await proxy.post("/echo", data=b"x")
    authed = await proxy.get("/products", headers={"Authorization": "Bearer t"})

    assert miss.headers["Cache-Status"] == "caching-proxy; fwd=miss; stored"
    assert hit.headers["Cache-Status"] == "caching-proxy; hit; ttl=300"
    assert refreshed.headers["Cache-Status"] == "caching-proxy; fwd=request; stored"
    assert uncacheable.headers["Cache-Status"] == "caching-proxy; fwd=miss"
    assert posted.headers["Cache-Status"] == "caching-proxy; fwd=method"
    assert authed.headers["Cache-Status"] == "caching-proxy; fwd=bypass"


async def test_conditional_get_on_a_hit_returns_304(proxy: TestClient) -> None:
    await proxy.get("/etag")

    matching = await proxy.get("/etag", headers={"If-None-Match": '"v1"'})
    stale_tag = await proxy.get("/etag", headers={"If-None-Match": '"v0"'})
    by_date = await proxy.get(
        "/etag", headers={"If-Modified-Since": "Thu, 22 Oct 2026 00:00:00 GMT"}
    )

    assert matching.status == 304
    assert matching.headers["X-Cache"] == "HIT"
    assert matching.headers["ETag"] == '"v1"'
    assert await matching.read() == b""
    assert stale_tag.status == 200
    assert await stale_tag.json() == {"version": 1}
    assert by_date.status == 304


async def test_expired_entries_are_revalidated_with_the_origin(
    proxy: TestClient, origin: Origin, clock: FakeClock
) -> None:
    await proxy.get("/etag")
    clock.advance(301)  # past the default 300 s TTL

    revalidated = await proxy.get("/etag")
    after = await proxy.get("/etag")

    assert origin.conditional_headers_seen is True
    assert revalidated.status == 200
    assert await revalidated.json() == {"version": 1}
    assert revalidated.headers["X-Cache"] == "HIT"
    assert revalidated.headers["Cache-Status"] == (
        "caching-proxy; hit; fwd=stale; fwd-status=304; ttl=120; stored"
    )
    assert revalidated.headers["Cache-Control"] == "max-age=120"  # updated by the 304
    assert after.headers["Cache-Status"] == "caching-proxy; hit; ttl=120"
    assert origin.calls["/etag"] == 2
    stats = await (await proxy.get("/__proxy/stats")).json()
    assert stats["requests"]["revalidated_unchanged"] == 1


async def test_a_changed_resource_replaces_the_entry_on_revalidation(
    proxy: TestClient, origin: Origin, clock: FakeClock
) -> None:
    await proxy.get("/etag")
    clock.advance(301)
    origin.etag_version = 2

    response = await proxy.get("/etag")

    assert response.headers["X-Cache"] == "MISS"
    assert await response.json() == {"version": 2}
    assert (await proxy.get("/etag")).headers["X-Cache"] == "HIT"


async def test_client_no_cache_revalidates_instead_of_refetching(
    proxy: TestClient, origin: Origin
) -> None:
    await proxy.get("/etag")

    response = await proxy.get("/etag", headers={"Cache-Control": "no-cache"})

    assert response.headers["X-Cache"] == "HIT"
    assert "fwd=request; fwd-status=304" in response.headers["Cache-Status"]
    assert await response.json() == {"version": 1}


async def test_conditional_get_on_a_miss_still_fills_the_cache(
    proxy: TestClient, origin: Origin
) -> None:
    first = await proxy.get("/etag", headers={"If-None-Match": '"v1"'})
    second = await proxy.get("/etag")

    assert first.status == 304
    assert first.headers["X-Cache"] == "MISS"
    assert origin.conditional_headers_seen is False
    assert second.status == 200
    assert second.headers["X-Cache"] == "HIT"
    assert await second.json() == {"version": 1}


async def test_client_max_age_rejects_entries_that_are_too_old(
    proxy: TestClient, origin: Origin, clock: FakeClock
) -> None:
    await proxy.get("/products")
    clock.advance(30)

    young_enough = await proxy.get("/products", headers={"Cache-Control": "max-age=60"})
    too_old = await proxy.get("/products", headers={"Cache-Control": "max-age=10"})

    assert young_enough.headers["X-Cache"] == "HIT"
    assert too_old.headers["X-Cache"] == "MISS"
    assert too_old.headers["Cache-Status"].startswith("caching-proxy; fwd=request")
    assert origin.calls["/products"] == 2


async def test_client_min_fresh_refreshes_entries_about_to_expire(
    proxy: TestClient, origin: Origin, clock: FakeClock
) -> None:
    await proxy.get("/products")  # fresh for the default 300 seconds
    clock.advance(290)

    enough = await proxy.get("/products", headers={"Cache-Control": "min-fresh=5"})
    too_little = await proxy.get("/products", headers={"Cache-Control": "min-fresh=60"})
    refreshed = await proxy.get("/products", headers={"Cache-Control": "min-fresh=60"})

    assert enough.headers["X-Cache"] == "HIT"
    assert too_little.headers["X-Cache"] == "MISS"
    assert too_little.headers["Cache-Status"].startswith("caching-proxy; fwd=request")
    # The refresh replaced the entry, so it now has plenty of freshness left.
    assert refreshed.headers["X-Cache"] == "HIT"
    assert origin.calls["/products"] == 2


async def test_min_fresh_with_only_if_cached_does_not_contact_the_origin(
    proxy: TestClient, origin: Origin, clock: FakeClock
) -> None:
    await proxy.get("/products")
    clock.advance(290)
    response = await proxy.get(
        "/products", headers={"Cache-Control": "min-fresh=60, only-if-cached"}
    )

    assert response.status == 504
    assert origin.calls["/products"] == 1


async def test_a_miss_reports_the_corrected_age(
    proxy: TestClient, origin: Origin, clock: FakeClock
) -> None:
    clock.now = time.time()  # compare against the origin's real Date header

    miss = await proxy.get("/dated")
    clock.advance(5)
    hit = await proxy.get("/dated")

    assert miss.headers["X-Cache"] == "MISS"
    assert 99 <= int(miss.headers["Age"]) <= 101
    assert int(hit.headers["Age"]) == int(miss.headers["Age"]) + 5


async def test_a_miss_keeps_the_origins_age_when_it_is_larger(proxy: TestClient) -> None:
    miss = await proxy.get("/aged")  # Age: 50

    assert miss.headers["Age"] == "50"


async def test_only_if_cached(proxy: TestClient, origin: Origin) -> None:
    missing = await proxy.get("/products", headers={"Cache-Control": "only-if-cached"})
    await proxy.get("/products")
    present = await proxy.get("/products", headers={"Cache-Control": "only-if-cached"})

    assert missing.status == 504
    assert missing.headers["Cache-Status"] == "caching-proxy; detail=only-if-cached"
    assert present.status == 200
    assert present.headers["X-Cache"] == "HIT"
    assert origin.calls["/products"] == 1


@pytest.mark.parametrize(
    ("method", "headers", "data"),
    [
        ("GET", {"Authorization": "Bearer secret"}, None),
        ("GET", {"Cookie": "session=abc"}, None),
        ("GET", {"Range": "bytes=0-10"}, None),
        ("GET", {"If-Match": '"v1"'}, None),
        ("GET", {"Cache-Control": "no-store, only-if-cached"}, None),
        ("GET", {}, b"a body"),
        ("POST", {}, b"a body"),
    ],
)
async def test_only_if_cached_never_reaches_the_origin_for_uncacheable_requests(
    proxy: TestClient,
    origin: Origin,
    method: str,
    headers: dict[str, str],
    data: bytes | None,
) -> None:
    await proxy.get("/echo")  # warm whatever could be cached for the URL
    calls_before = origin.calls["/echo"]
    merged = {"Cache-Control": "only-if-cached", **headers}
    if "only-if-cached" not in merged["Cache-Control"]:
        merged["Cache-Control"] += ", only-if-cached"

    response = await proxy.request(method, "/echo", headers=merged, data=data)

    assert response.status == 504
    assert response.headers["Cache-Status"] == "caching-proxy; detail=only-if-cached"
    assert origin.calls["/echo"] == calls_before


async def test_only_if_cached_with_no_cache_is_a_miss(proxy: TestClient, origin: Origin) -> None:
    await proxy.get("/products")
    response = await proxy.get("/products", headers={"Cache-Control": "no-cache, only-if-cached"})

    assert response.status == 504
    assert origin.calls["/products"] == 1


async def test_clients_refusing_identity_bypass_the_cache_with_their_own_preference(
    proxy: TestClient, origin: Origin
) -> None:
    preference = "gzip, identity;q=0"
    for _ in range(2):
        response = await proxy.get("/products", headers={"Accept-Encoding": preference})
        assert response.headers["X-Cache"] == "BYPASS"
    seen = await proxy.get("/headers", headers={"Accept-Encoding": preference})

    assert origin.calls["/products"] == 2
    assert (await seen.json())["Accept-Encoding"] == preference


async def test_wildcard_refusal_without_identity_also_bypasses(
    proxy: TestClient, origin: Origin
) -> None:
    refused = await proxy.get("/products", headers={"Accept-Encoding": "*;q=0"})
    allowed = await proxy.get("/products", headers={"Accept-Encoding": "*;q=0, identity"})
    again = await proxy.get("/products", headers={"Accept-Encoding": "identity"})

    assert refused.headers["X-Cache"] == "BYPASS"
    assert allowed.headers["X-Cache"] == "MISS"
    assert again.headers["X-Cache"] == "HIT"  # same identity variant


# Pass-through behaviour ------------------------------------------------------


async def test_non_get_requests_bypass_the_cache(proxy: TestClient, origin: Origin) -> None:
    for _ in range(2):
        response = await proxy.post("/echo", data=b"hello")
        assert response.headers["X-Cache"] == "BYPASS"
        assert await response.json() == {"method": "POST", "body": "hello"}
    assert origin.calls["/echo"] == 2


async def test_authenticated_requests_bypass_the_cache(proxy: TestClient, origin: Origin) -> None:
    private = await proxy.get("/products", headers={"Authorization": "Bearer token"})
    public = await proxy.get("/products")

    assert private.headers["X-Cache"] == "BYPASS"
    assert public.headers["X-Cache"] == "MISS"


@pytest.mark.parametrize(
    "header",
    [
        ("Range", "bytes=0-9"),
        ("If-Range", '"v1"'),
        ("If-Match", '"v1"'),
        ("If-Unmodified-Since", "Wed, 21 Oct 2026 07:28:00 GMT"),
    ],
)
async def test_unsupported_preconditions_bypass_a_warm_cache(
    proxy: TestClient, origin: Origin, header: tuple[str, str]
) -> None:
    await proxy.get("/products")

    response = await proxy.get("/products", headers=dict([header]))

    assert response.headers["X-Cache"] == "BYPASS"
    assert origin.calls["/products"] == 2


async def test_get_with_a_body_is_forwarded_not_cached(proxy: TestClient, origin: Origin) -> None:
    for _ in range(2):
        response = await proxy.request("GET", "/echo", data=b"search terms")
        assert response.headers["X-Cache"] == "BYPASS"
        assert await response.json() == {"method": "GET", "body": "search terms"}
    assert origin.calls["/echo"] == 2


async def test_request_headers_are_cleaned_and_annotated(proxy: TestClient, origin: Origin) -> None:
    response = await proxy.get(
        "/headers",
        headers={
            "X-Custom": "kept",
            "Proxy-Authorization": "Basic secret",
            "Accept-Encoding": "br",
        },
    )
    seen = await response.json()

    assert seen["X-Custom"] == "kept"
    assert "Proxy-Authorization" not in seen
    assert seen["Accept-Encoding"] == "br"  # normalised, and matching the cache variant
    assert seen["Host"] == origin.url.split("://", 1)[1].rstrip("/")
    assert seen["X-Forwarded-For"] == "127.0.0.1"
    assert "caching-proxy" in seen["Via"]
    assert "caching-proxy" in response.headers["Via"]


async def test_origin_cookies_are_not_shared_between_clients(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    # A host name rather than an IP: aiohttp's default cookie jar ignores
    # cookies from IP addresses, which would hide the leak this guards against.
    proxy = await make_proxy(origin=origin.url.replace("127.0.0.1", "localhost"))
    first = await proxy.get("/cookie")
    assert "session=abc" in first.headers["Set-Cookie"]  # client A gets its cookie

    proxy.session.cookie_jar.clear()  # client B has never been sent a cookie
    seen = await (await proxy.get("/headers")).json()

    assert "Cookie" not in seen


async def test_client_cookies_are_still_forwarded(proxy: TestClient) -> None:
    seen = await (await proxy.get("/headers", headers={"Cookie": "theme=dark"})).json()

    assert seen["Cookie"] == "theme=dark"


async def test_redirects_are_followed_and_cached_by_default(
    proxy: TestClient, origin: Origin
) -> None:
    first = await proxy.get("/redirect", allow_redirects=False)
    second = await proxy.get("/redirect", allow_redirects=False)

    assert first.status == 200
    assert (await first.json())["products"] == ["laptop", "phone"]
    assert first.headers["X-Cache"] == "MISS"
    assert second.headers["X-Cache"] == "HIT"
    assert origin.calls["/redirect"] == 1


class Internal:
    """Another server on the proxy's network that the origin tries to send it to."""

    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        self.app = web.Application()
        self.app.router.add_get("/internal", self.handle)
        self.server: TestServer | None = None

    async def handle(self, request: web.Request) -> web.Response:
        self.requests.append(dict(request.headers))
        return web.json_response({"secret": "internal"})


@pytest.fixture
async def internal(aiohttp_server: Any, origin: Origin) -> Internal:
    internal = Internal()
    internal.server = await aiohttp_server(internal.app)
    origin.elsewhere = str(internal.server.make_url("/"))
    return internal


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_same_origin_redirects_are_followed_for_get(
    proxy: TestClient, origin: Origin, status: int
) -> None:
    response = await proxy.get(f"/to/{status}", allow_redirects=False)

    assert response.status == 200
    assert (await response.json())["products"] == ["laptop", "phone"]
    assert origin.calls["/products"] == 1


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirects_of_unsafe_methods_go_back_to_the_client(
    proxy: TestClient, origin: Origin, status: int
) -> None:
    response = await proxy.post(f"/to/{status}", data=b"payload", allow_redirects=False)

    # The body was streamed to the origin once and can't be replayed, and
    # changing the method is the client's decision, so the client decides.
    assert response.status == status
    assert response.headers["Location"] == "/echo"
    assert origin.calls["/echo"] == 0
    assert origin.methods.count("POST") == 1


async def test_redirects_to_other_hosts_are_not_followed(
    proxy: TestClient, origin: Origin, internal: Internal
) -> None:
    response = await proxy.get("/away", allow_redirects=False)
    metrics_text = await (await proxy.get("/__proxy/metrics")).text()

    assert response.status == 302
    assert response.headers["Location"] == origin.elsewhere + "internal"
    assert internal.requests == []
    assert 'caching_proxy_upstream_redirects_total{outcome="refused"} 1' in metrics_text


async def test_allowed_redirect_hosts_are_followed_without_credentials(
    make_proxy: ProxyFactory, origin: Origin, internal: Internal
) -> None:
    assert internal.server is not None
    proxy = await make_proxy(redirect_hosts=(f"127.0.0.1:{internal.server.port}",))

    response = await proxy.get(
        "/away",
        headers={
            "Authorization": "Bearer secret",
            "Cookie": "session=abc",
            "X-Api-Key": "key",
            "Accept-Language": "en",
        },
        allow_redirects=False,
    )

    assert response.status == 200
    assert await response.json() == {"secret": "internal"}
    [seen] = internal.requests
    assert "Authorization" not in seen
    assert "Cookie" not in seen
    assert "X-Api-Key" not in seen
    assert seen["Accept-Language"] == "en"
    assert "X-Request-ID" in seen


async def test_same_origin_redirects_keep_the_client_headers(
    proxy: TestClient, origin: Origin
) -> None:
    response = await proxy.get("/to/302", headers={"X-Api-Key": "key"}, allow_redirects=False)

    assert response.status == 200
    assert origin.calls["/products"] == 1


async def test_redirect_loops_stop_and_pass_the_last_redirect_back(
    proxy: TestClient, origin: Origin
) -> None:
    response = await proxy.get("/loop", allow_redirects=False)

    assert response.status == 302
    assert origin.calls["/loop"] == 11  # the request plus ten redirects


async def test_redirects_can_be_passed_through(make_proxy: ProxyFactory) -> None:
    proxy = await make_proxy(follow_redirects=False)

    response = await proxy.get("/redirect", allow_redirects=False)

    assert response.status == 302
    assert response.headers["Location"] == "/products"
    assert response.headers["X-Cache"] == "MISS"


async def test_encoded_paths_are_forwarded_unchanged(proxy: TestClient) -> None:
    response = await proxy.get("/raw/a%2Fb%20c")

    assert (await response.json())["raw_path"] == "/raw/a%2Fb%20c"


# Invalidation ----------------------------------------------------------------


async def test_successful_writes_invalidate_the_cached_target(
    proxy: TestClient, origin: Origin
) -> None:
    assert (await (await proxy.get("/items/42")).json())["version"] == 1
    assert (await proxy.get("/items/42")).headers["X-Cache"] == "HIT"

    updated = await proxy.put("/items/42", json={"name": "new"})
    after = await proxy.get("/items/42")

    assert updated.status == 200
    assert after.headers["X-Cache"] == "MISS"
    assert (await after.json())["version"] == 2


@pytest.mark.parametrize("method", ["DELETE", "PATCH", "POST"])
async def test_every_unsafe_method_invalidates(
    proxy: TestClient, origin: Origin, method: str
) -> None:
    # The origin accepts DELETE but answers 405 to PATCH and POST on this path,
    # so this checks both the success and the failure branch.
    await proxy.get("/items/42")
    response = await proxy.request(method, "/items/42")

    expected = "MISS" if response.status < 400 else "HIT"
    assert (await proxy.get("/items/42")).headers["X-Cache"] == expected


async def test_failed_writes_do_not_invalidate(proxy: TestClient) -> None:
    await proxy.get("/items/locked")

    rejected = await proxy.put("/items/locked")

    assert rejected.status == 409
    assert (await proxy.get("/items/locked")).headers["X-Cache"] == "HIT"


async def test_location_of_a_created_resource_is_invalidated(proxy: TestClient) -> None:
    await proxy.get("/items/43")

    created = await proxy.post("/items")

    assert created.status == 201
    assert (await proxy.get("/items/43")).headers["X-Cache"] == "MISS"


@pytest.mark.parametrize("mode", ["gone", "no-store"])
async def test_a_refresh_that_cannot_be_cached_drops_the_old_entry(
    proxy: TestClient, origin: Origin, mode: str
) -> None:
    await proxy.get("/flip")
    origin.flip_mode = mode

    refreshed = await proxy.get("/flip", headers={"Cache-Control": "no-cache"})
    after = await proxy.get("/flip")

    assert refreshed.headers["X-Cache"] == "MISS"
    assert after.headers["X-Cache"] == "MISS"  # not the old 200 served as a HIT
    assert (await after.json()).get("v") != 1


async def test_a_failed_refresh_keeps_the_old_entry(proxy: TestClient, origin: Origin) -> None:
    await proxy.get("/flip")
    origin.flip_mode = "down"

    await proxy.get("/flip", headers={"Cache-Control": "no-cache"})

    assert (await proxy.get("/flip")).headers["X-Cache"] == "HIT"


async def test_purge_during_an_in_flight_fetch_wins(proxy: TestClient, origin: Origin) -> None:
    origin.delay = 0.3
    slow = asyncio.ensure_future(proxy.get("/items/7"))
    await asyncio.sleep(0.1)  # the fetch is now in flight

    await proxy.delete("/__proxy/cache", params={"key": "/items/7"})
    first = await slow
    origin.delay = 0.0
    second = await proxy.get("/items/7")

    assert first.status == 200
    assert second.headers["X-Cache"] == "MISS"  # the pre-purge response was not stored
    stats = await (await proxy.get("/__proxy/stats")).json()
    assert stats["cache"]["discarded_stores"] == 1


async def test_write_during_an_in_flight_fetch_is_not_undone(
    proxy: TestClient, origin: Origin
) -> None:
    origin.delay = 0.3
    slow = asyncio.ensure_future(proxy.get("/items/42"))
    await asyncio.sleep(0.1)

    await proxy.put("/items/42")
    await slow
    origin.delay = 0.0

    after = await proxy.get("/items/42")
    assert after.headers["X-Cache"] == "MISS"
    assert (await after.json())["version"] == 2


# Concurrency -----------------------------------------------------------------


async def test_concurrent_misses_are_coalesced(proxy: TestClient, origin: Origin) -> None:
    origin.delay = 0.2

    responses = await asyncio.gather(*(proxy.get("/slow") for _ in range(5)))

    assert [r.status for r in responses] == [200] * 5
    assert origin.calls["/slow"] == 1
    stats = await (await proxy.get("/__proxy/stats")).json()
    assert stats["requests"]["coalesced"] == 4
    statuses = sorted(r.headers["Cache-Status"] for r in responses)
    assert (
        statuses
        == ["caching-proxy; fwd=miss; stored"] + ["caching-proxy; fwd=miss; stored; collapsed"] * 4
    )


async def test_uncacheable_coalesced_responses_are_fetched_per_client(
    proxy: TestClient, origin: Origin
) -> None:
    origin.delay = 0.2

    responses = await asyncio.gather(*(proxy.get("/private-slow") for _ in range(3)))

    assert [r.status for r in responses] == [200] * 3
    assert origin.calls["/private-slow"] == 3


# Failure handling ------------------------------------------------------------


async def test_unreachable_origin_returns_502(make_proxy: ProxyFactory) -> None:
    proxy = await make_proxy(origin=f"http://127.0.0.1:{free_port()}")

    response = await proxy.get("/products")

    assert response.status == 502
    assert "error" in await response.json()


async def test_slow_origin_returns_504(make_proxy: ProxyFactory, origin: Origin) -> None:
    origin.delay = 1.0
    proxy = await make_proxy(upstream_timeout=0.2)

    response = await proxy.get("/slow")

    assert response.status == 504
    stats = await (await proxy.get("/__proxy/stats")).json()
    assert stats["requests"]["upstream_errors"] == 1


async def test_stale_copy_is_served_when_the_origin_fails(
    make_proxy: ProxyFactory, origin: Origin, clock: FakeClock
) -> None:
    proxy = await make_proxy(ttl=10, stale_if_error=60)
    await proxy.get("/products")
    clock.advance(30)  # stale, but inside the 60 s window
    origin.broken = True

    response = await proxy.get("/products")

    assert response.status == 200
    assert response.headers["X-Cache"] == "HIT"
    assert response.headers["Cache-Status"] == "caching-proxy; hit; fwd=stale; ttl=0"
    assert response.headers["Age"] == "30"
    assert (await response.json())["products"] == ["laptop", "phone"]


async def test_stale_copy_is_served_when_the_origin_is_unreachable(
    make_proxy: ProxyFactory, origin: Origin, clock: FakeClock
) -> None:
    proxy = await make_proxy(ttl=10, stale_if_error=60, upstream_timeout=0.2)
    await proxy.get("/slow")
    clock.advance(30)
    origin.delay = 1.0

    response = await proxy.get("/slow")

    assert response.status == 200
    assert response.headers["X-Cache"] == "HIT"


@pytest.mark.parametrize(
    "directive", ["max-age=10, must-revalidate", "max-age=10, proxy-revalidate", "s-maxage=10"]
)
async def test_stale_if_error_respects_revalidation_directives(
    make_proxy: ProxyFactory, origin: Origin, clock: FakeClock, directive: str
) -> None:
    proxy = await make_proxy(stale_if_error=600)
    path = f"/strict?cc={directive}"
    await proxy.get(path)
    clock.advance(30)
    origin.broken = True

    response = await proxy.get(path)

    assert response.status == 503  # the origin's rule wins over --stale-if-error


async def test_without_stale_if_error_failures_are_passed_on(
    make_proxy: ProxyFactory, origin: Origin, clock: FakeClock
) -> None:
    proxy = await make_proxy(ttl=10)
    await proxy.get("/products")
    clock.advance(30)
    origin.broken = True

    response = await proxy.get("/products")

    assert response.status == 503
    assert response.headers["X-Cache"] == "MISS"


async def test_stale_window_has_an_end(
    make_proxy: ProxyFactory, origin: Origin, clock: FakeClock
) -> None:
    proxy = await make_proxy(ttl=10, stale_if_error=60)
    await proxy.get("/products")
    clock.advance(100)
    origin.broken = True

    assert (await proxy.get("/products")).status == 503


# Persistence and admin -------------------------------------------------------


async def test_cache_survives_a_restart(make_proxy: ProxyFactory, origin: Origin) -> None:
    first = await make_proxy()
    await first.get("/products")
    await first.close()

    second = await make_proxy()
    response = await second.get("/products")

    assert response.headers["X-Cache"] == "HIT"
    assert origin.calls["/products"] == 1


async def test_upgraded_cache_files_keep_must_revalidate(
    make_proxy: ProxyFactory, origin: Origin, clock: FakeClock, tmp_path: Path
) -> None:
    first = await make_proxy()
    await first.get("/strict")  # max-age=10, must-revalidate
    await first.close()
    # Rewrite the file as 1.x wrote it: one JSON object, no allow_stale field.
    path = tmp_path / "cache.json"
    entries = {}
    for line in path.read_text().splitlines()[1:]:
        entry = json.loads(line)
        del entry["allow_stale"]
        entries[entry.pop("key")] = entry
    path.write_text(json.dumps({"version": 1, "entries": entries}))

    upgraded = await make_proxy(stale_if_error=600)
    clock.advance(30)
    origin.broken = True
    response = await upgraded.get("/strict")

    assert response.status == 503  # not served stale despite --stale-if-error


async def test_prefix_purge_does_not_cancel_unrelated_fetches(
    proxy: TestClient, origin: Origin
) -> None:
    origin.delay = 0.2
    unrelated = asyncio.ensure_future(proxy.get("/slow"))
    purged = asyncio.ensure_future(proxy.get("/items/1"))
    await asyncio.sleep(0.05)  # both fetches are now waiting on the origin

    await proxy.delete("/__proxy/cache", params={"prefix": "/items"})
    await asyncio.gather(unrelated, purged)
    origin.delay = 0

    assert (await proxy.get("/slow")).headers["X-Cache"] == "HIT"
    assert (await proxy.get("/items/1")).headers["X-Cache"] == "MISS"


async def test_cache_can_be_memory_only(
    make_proxy: ProxyFactory, origin: Origin, tmp_path: Path
) -> None:
    proxy = await make_proxy(cache_file=None)
    await proxy.get("/products")
    await proxy.close()

    assert not (tmp_path / "cache.json").exists()


async def test_health_endpoint(proxy: TestClient) -> None:
    response = await proxy.get("/__proxy/health")

    assert response.status == 200
    assert (await response.json())["status"] == "ok"


async def test_stats_endpoint_reports_hits_and_misses(proxy: TestClient) -> None:
    await proxy.get("/products")
    await proxy.get("/products")

    stats = await (await proxy.get("/__proxy/stats")).json()

    assert stats["cache"]["entries"] == 1
    assert stats["cache"]["hits"] == 1
    assert stats["cache"]["misses"] == 1
    assert stats["cache"]["hit_ratio"] == 0.5


async def test_purge_one_key_or_everything(proxy: TestClient, origin: Origin) -> None:
    await proxy.get("/products")
    await proxy.get("/image")

    one = await proxy.delete("/__proxy/cache", params={"key": "/products"})
    assert await one.json() == {"removed": 1}
    assert (await proxy.get("/products")).headers["X-Cache"] == "MISS"
    assert (await proxy.get("/image")).headers["X-Cache"] == "HIT"

    everything = await proxy.delete("/__proxy/cache")
    assert await everything.json() == {"removed": 2}


async def test_metrics_endpoint_speaks_prometheus(proxy: TestClient) -> None:
    await proxy.get("/products")
    await proxy.get("/products")

    response = await proxy.get("/__proxy/metrics")
    text = await response.text()

    assert response.status == 200
    assert response.headers["Content-Type"].startswith("text/plain")
    assert "caching_proxy_cache_hits_total 1" in text
    assert "caching_proxy_cache_misses_total 1" in text
    assert "caching_proxy_cache_entries 1" in text


async def test_list_and_purge_by_prefix(proxy: TestClient) -> None:
    for path in ("/products?page=1", "/products?page=2", "/image"):
        await proxy.get(path)

    listing = await (await proxy.get("/__proxy/cache")).json()
    assert listing["count"] == 3
    assert [entry["url"] for entry in listing["entries"]] == [
        "/image",
        "/products?page=2",
        "/products?page=1",
    ]
    assert listing["entries"][0]["size_bytes"] == len(BINARY)

    purged = await proxy.delete("/__proxy/cache", params={"prefix": "/products"})
    assert await purged.json() == {"removed": 2}
    remaining = await (await proxy.get("/__proxy/cache")).json()
    assert [entry["url"] for entry in remaining["entries"]] == ["/image"]


TOKEN = "correct-horse-battery-staple"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/__proxy/stats"),
        ("GET", "/__proxy/metrics"),
        ("GET", "/__proxy/cache"),
        ("DELETE", "/__proxy/cache"),
    ],
)
async def test_admin_endpoints_require_the_token_when_set(
    make_proxy: ProxyFactory, method: str, path: str
) -> None:
    proxy = await make_proxy(admin_token=TOKEN)

    missing = await proxy.request(method, path)
    wrong = await proxy.request(method, path, headers={"Authorization": "Bearer nope"})
    right = await proxy.request(method, path, headers={"Authorization": f"Bearer {TOKEN}"})

    assert missing.status == wrong.status == 401
    assert missing.headers["WWW-Authenticate"].startswith("Bearer")
    assert right.status == 200
    assert right.headers["Cache-Control"] == "no-store"


async def test_health_stays_public_with_a_token(make_proxy: ProxyFactory) -> None:
    proxy = await make_proxy(admin_token=TOKEN)

    response = await proxy.get("/__proxy/health")

    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"


async def test_unknown_admin_paths_are_not_forwarded(proxy: TestClient, origin: Origin) -> None:
    for method, path in [
        ("GET", "/__proxy/secret"),
        ("POST", "/__proxy/cache"),
        ("GET", "/__proxy"),
    ]:
        response = await proxy.request(method, path)
        assert response.status == 404
    assert sum(origin.calls.values()) == 0


async def test_admin_prefix_is_configurable(make_proxy: ProxyFactory) -> None:
    proxy = await make_proxy(admin_prefix="/_admin")

    assert (await proxy.get("/_admin/health")).status == 200


def test_access_log_redacts_query_values(caplog: pytest.LogCaptureFixture) -> None:
    from aiohttp.test_utils import make_mocked_request

    request = make_mocked_request("GET", "/reset?token=hunter2&user=7")
    response = web.Response(body=b"ok", headers={"X-Cache": "MISS"})
    access_logger = RedactingAccessLogger(logging.getLogger("test.access"), "")

    with caplog.at_level(logging.INFO, logger="test.access"):
        access_logger.log(request, response, 0.0123)

    assert "hunter2" not in caplog.text
    assert '"GET /reset?token=*&user=* HTTP/1.1" 200' in caplog.text
    assert "MISS" in caplog.text
    (record,) = caplog.records
    assert record.path == "/reset?token=*&user=*"  # type: ignore[attr-defined]
    assert record.cache == "MISS"  # type: ignore[attr-defined]


async def test_proxy_log_lines_redact_query_values(
    proxy: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="caching_proxy"):
        await proxy.get("/products?api_key=hunter2")
        await proxy.get("/products?api_key=hunter2")

    assert "hunter2" not in caplog.text
    assert "/products?api_key=*" in caplog.text


async def test_overlapping_saves_cannot_resurrect_purged_entries(
    make_proxy: ProxyFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time as real_time

    from caching_proxy import server as server_module
    from caching_proxy.storage import JsonFileStore

    original_save = JsonFileStore.save
    order: list[int] = []
    first_save_started = threading.Event()

    def slow_save(self: JsonFileStore, entries: Any) -> None:
        if not first_save_started.is_set():
            first_save_started.set()
            real_time.sleep(0.3)  # the first save is slow...
        order.append(len(entries))
        original_save(self, entries)

    monkeypatch.setattr(JsonFileStore, "save", slow_save)
    proxy = await make_proxy()
    await proxy.get("/products")
    state = proxy.server.app[server_module.STATE]

    periodic = asyncio.ensure_future(server_module._flush(state))  # snapshot has 1 entry
    await asyncio.to_thread(first_save_started.wait)
    await proxy.delete("/__proxy/cache")  # ...and a purge saves an empty cache meanwhile
    await periodic

    assert order == [1, 0]  # the purge's save ran second, so it wins
    assert JsonFileStore(tmp_path / "cache.json").load() == {}


async def test_a_failing_save_is_counted_not_fatal(
    make_proxy: ProxyFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caching_proxy.storage import JsonFileStore

    def broken_save(self: JsonFileStore, entries: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(JsonFileStore, "save", broken_save)
    proxy = await make_proxy()
    await proxy.get("/products")
    await proxy.delete("/__proxy/cache", params={"key": "/nothing"})  # triggers a save

    stats = await (await proxy.get("/__proxy/stats")).json()
    assert stats["persistence"]["failures"] == 1
    assert (await proxy.get("/products")).headers["X-Cache"] == "HIT"


async def test_every_response_carries_a_request_id(proxy: TestClient) -> None:
    miss = await proxy.get("/products")
    hit = await proxy.get("/products")
    error = await proxy.get("/__proxy/nope")

    ids = {miss.headers["X-Request-ID"], hit.headers["X-Request-ID"], error.headers["X-Request-ID"]}
    assert len(ids) == 3
    assert all(len(value) == 32 for value in ids)


async def test_client_request_ids_are_kept_and_forwarded(proxy: TestClient) -> None:
    response = await proxy.get("/headers", headers={"X-Request-ID": "trace-abc"})
    seen = await response.json()

    assert response.headers["X-Request-ID"] == "trace-abc"
    assert seen["X-Request-ID"] == "trace-abc"


async def test_unsafe_request_ids_are_replaced(proxy: TestClient) -> None:
    response = await proxy.get("/headers", headers={"X-Request-ID": "bad id with spaces"})

    assert response.headers["X-Request-ID"] != "bad id with spaces"
    assert (await response.json())["X-Request-ID"] == response.headers["X-Request-ID"]


async def test_streamed_responses_carry_the_request_id(make_proxy: ProxyFactory) -> None:
    proxy = await make_proxy(max_body_bytes=1024)

    response = await proxy.get("/large", headers={"X-Request-ID": "big-1"})
    await response.read()

    assert response.headers["X-Request-ID"] == "big-1"


async def test_log_lines_carry_the_request_id(
    proxy: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    from caching_proxy.logs import RequestIdFilter

    caplog.handler.addFilter(RequestIdFilter())
    with caplog.at_level(logging.INFO, logger="caching_proxy"):
        await proxy.get("/products", headers={"X-Request-ID": "follow-me"})

    assert any(getattr(r, "request_id", None) == "follow-me" for r in caplog.records)


async def test_latency_traffic_and_error_metrics(make_proxy: ProxyFactory, origin: Origin) -> None:
    proxy = await make_proxy(upstream_timeout=0.2)
    await proxy.get("/products")  # MISS
    await proxy.get("/products")  # HIT
    await proxy.post("/echo", data=b"x")  # BYPASS
    origin.delay = 1.0
    await proxy.get("/slow")  # times out: 504
    await proxy.get("/__proxy/stats")  # admin calls are not counted

    text = await (await proxy.get("/__proxy/metrics")).text()

    assert 'caching_proxy_request_duration_seconds_count{cache="HIT"} 1' in text
    assert 'caching_proxy_request_duration_seconds_count{cache="MISS"} 1' in text
    assert 'caching_proxy_request_duration_seconds_count{cache="BYPASS"} 1' in text
    assert 'caching_proxy_responses_total{cache="ERROR",status_class="5xx"} 1' in text
    assert 'caching_proxy_upstream_request_duration_seconds_count{outcome="2xx"} 2' in text
    assert 'caching_proxy_upstream_request_duration_seconds_count{outcome="timeout"} 1' in text
    assert 'caching_proxy_upstream_timeouts_total{phase="headers"} 1' in text
    assert "stats" not in text  # no path labels, ever


async def test_byte_counters_cover_buffered_and_streamed_bodies(make_proxy: ProxyFactory) -> None:
    proxy = await make_proxy(max_body_bytes=64 * 1024)
    await (await proxy.get("/image")).read()
    await (await proxy.get("/image")).read()
    await (await proxy.get("/large")).read()

    text = await (await proxy.get("/__proxy/metrics")).text()

    assert f'caching_proxy_response_bytes_total{{cache="HIT"}} {len(BINARY)}' in text
    assert f'caching_proxy_response_bytes_total{{cache="MISS"}} {len(BINARY) + len(LARGE)}' in text
    assert f"caching_proxy_upstream_response_bytes_total {len(BINARY) + len(LARGE)}" in text


async def test_requests_are_traced_end_to_end(make_proxy: ProxyFactory, origin: Origin) -> None:
    from tests.test_tracing import fake_tracing

    tracing, tracer = fake_tracing()
    proxy = await make_proxy(tracing=tracing)

    seen = await (await proxy.get("/headers?token=secret")).json()
    await proxy.get("/products")
    await proxy.get("/products")

    server_spans = [s for s in tracer.spans if s.kind == "SERVER"]
    client_spans = [s for s in tracer.spans if s.kind == "CLIENT"]
    assert len(server_spans) == 3
    assert len(client_spans) == 2  # the HIT never reached the origin
    assert all(c.parent in server_spans for c in client_spans)
    assert seen["traceparent"].startswith("00-")  # the origin can join the trace
    assert server_spans[0].attributes["url.path"] == "/headers?token=*"
    assert [s.attributes["caching_proxy.cache"] for s in server_spans] == ["MISS", "MISS", "HIT"]
    assert client_spans[0].attributes["http.response.status_code"] == 200


async def test_origin_failures_are_recorded_on_the_client_span(make_proxy: ProxyFactory) -> None:
    from tests.test_tracing import fake_tracing

    tracing, tracer = fake_tracing()
    proxy = await make_proxy(origin=f"http://127.0.0.1:{free_port()}", tracing=tracing)

    await proxy.get("/products")

    client = next(s for s in tracer.spans if s.kind == "CLIENT")
    server = next(s for s in tracer.spans if s.kind == "SERVER")
    assert client.exceptions
    assert client.attributes["error.type"] == "ClientConnectorError"
    assert server.attributes["error.type"] == "502"


# Interrupted streams ---------------------------------------------------------


async def metric_lines(proxy: TestClient, name: str) -> list[str]:
    text = await (await proxy.get("/__proxy/metrics")).text()
    return [line for line in text.splitlines() if line.startswith(f"caching_proxy_{name}")]


async def test_origin_hanging_up_midway_is_recorded_as_incomplete(
    make_proxy: ProxyFactory, caplog: pytest.LogCaptureFixture
) -> None:
    proxy = await make_proxy(max_body_bytes=1024)

    response = await proxy.get("/truncated")
    assert response.status == 200  # the headers had already gone out
    with pytest.raises(Exception):  # noqa: B017, PT011 - the body is cut short
        await response.read()

    lines = await metric_lines(proxy, "incomplete_responses_total")
    assert 'caching_proxy_incomplete_responses_total{reason="upstream_error"} 1' in lines
    assert "ended early (upstream_error)" in caplog.text


async def test_origin_stalling_midway_is_a_body_timeout(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    proxy = await make_proxy(max_body_bytes=1024, upstream_timeout=0.2)
    origin.drip_pause = 0.5

    response = await proxy.get("/drip")
    with pytest.raises(Exception):  # noqa: B017, PT011
        await response.read()

    timeouts = await metric_lines(proxy, "upstream_timeouts_total")
    incomplete = await metric_lines(proxy, "incomplete_responses_total")
    assert 'caching_proxy_upstream_timeouts_total{phase="body"} 1' in timeouts
    assert 'caching_proxy_incomplete_responses_total{reason="upstream_timeout"} 1' in incomplete


async def test_buffered_body_timeout_is_counted_as_a_body_timeout(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    proxy = await make_proxy(upstream_timeout=0.2)  # 1.25 MiB fits the 10 MiB buffer
    origin.drip_pause = 0.5

    response = await proxy.get("/drip")

    assert response.status == 504
    timeouts = await metric_lines(proxy, "upstream_timeouts_total")
    assert 'caching_proxy_upstream_timeouts_total{phase="body"} 1' in timeouts


async def test_client_disconnecting_midway_is_recorded(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    proxy = await make_proxy(max_body_bytes=1024)
    origin.drip_pause = 0.02
    origin.drip_chunks = 200

    host, port = proxy.server.host, proxy.server.port
    reader, writer = await asyncio.open_connection(host, port)
    writer.write(f"GET /drip HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
    await writer.drain()
    await reader.readuntil(b"\r\n\r\n")  # headers arrive...
    writer.close()  # ...and the client leaves
    await writer.wait_closed()

    for _ in range(100):
        lines = await metric_lines(proxy, "incomplete_responses_total")
        if lines:
            break
        await asyncio.sleep(0.05)
    assert 'caching_proxy_incomplete_responses_total{reason="client_disconnect"} 1' in lines


async def test_complete_streams_are_not_counted_as_incomplete(make_proxy: ProxyFactory) -> None:
    proxy = await make_proxy(max_body_bytes=1024)

    response = await proxy.get("/large-chunked")
    assert len(await response.read()) == len(LARGE)

    lines = await metric_lines(proxy, "incomplete_responses_total")
    assert [line for line in lines if not line.startswith("#")] == []


# Shutdown --------------------------------------------------------------------


async def test_shutdown_cancels_fetches_detached_by_an_invalidation(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    from caching_proxy.server import STATE

    proxy = await make_proxy(shutdown_timeout=0.1)
    state = proxy.server.app[STATE]
    origin.delay = 30
    request = asyncio.ensure_future(proxy.get("/items/1"))
    await asyncio.sleep(0.05)
    await proxy.delete("/__proxy/cache", params={"key": "/items/1"})
    fetches = set(state.fetch_tasks)
    assert len(fetches) == 1
    assert state.inflight == {}  # detached, but still running

    request.cancel()
    loop = asyncio.get_running_loop()
    started = loop.time()
    await proxy.close()

    assert loop.time() - started < 5
    assert all(task.done() for task in fetches)
    assert state.fetch_tasks == set()


async def test_shutdown_flushes_trace_spans(make_proxy: ProxyFactory) -> None:
    from caching_proxy.tracing import Tracing
    from tests.test_tracing import FakeTracer

    closed: list[bool] = []
    proxy = await make_proxy(tracing=Tracing(FakeTracer(), shutdown=lambda: closed.append(True)))
    await proxy.get("/products")
    await proxy.close()

    assert closed == [True]


# Buffering budget ------------------------------------------------------------


async def test_responses_are_buffered_and_cached_within_the_budget(
    make_proxy: ProxyFactory,
) -> None:
    from caching_proxy.server import STATE

    proxy = await make_proxy(max_buffered_bytes=4096)
    await proxy.get("/image")  # 1 KiB with a declared length

    assert (await proxy.get("/image")).headers["X-Cache"] == "HIT"
    assert proxy.server.app[STATE].buffered_bytes == 0  # released after the read


async def test_responses_are_streamed_when_the_budget_is_in_use(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    from caching_proxy.server import STATE

    proxy = await make_proxy(max_buffered_bytes=4096)
    state = proxy.server.app[STATE]
    state.buffered_bytes = 4000  # other requests are reading large bodies

    busy = await proxy.get("/image")
    assert await busy.read() == BINARY  # still served in full, by streaming
    assert busy.headers["X-Cache"] == "MISS"
    state.buffered_bytes = 0
    after = await proxy.get("/image")

    assert after.headers["X-Cache"] == "MISS"  # the streamed copy was not cached
    assert (await proxy.get("/image")).headers["X-Cache"] == "HIT"
    stats = await (await proxy.get("/__proxy/stats")).json()
    assert stats["buffering"] == {"bytes": 0, "max_bytes": 4096, "overflows": 1}


async def test_bodies_of_unknown_length_switch_to_streaming_at_the_budget(
    make_proxy: ProxyFactory,
) -> None:
    from caching_proxy.server import STATE

    proxy = await make_proxy(max_body_bytes=4 * 1024 * 1024, max_buffered_bytes=512 * 1024)

    response = await proxy.get("/large-chunked")  # 2 MiB, no Content-Length

    assert await response.read() == LARGE
    assert (await proxy.get("/large-chunked")).headers["X-Cache"] == "MISS"
    assert proxy.server.app[STATE].buffered_bytes == 0
    text = await (await proxy.get("/__proxy/metrics")).text()
    assert "caching_proxy_buffer_overflows_total 2" in text


async def test_budget_is_released_when_the_origin_fails_midway(
    make_proxy: ProxyFactory, origin: Origin
) -> None:
    from caching_proxy.server import STATE

    proxy = await make_proxy(upstream_timeout=0.2)
    origin.drip_pause = 0.5
    assert (await proxy.get("/drip")).status == 504

    assert proxy.server.app[STATE].buffered_bytes == 0
