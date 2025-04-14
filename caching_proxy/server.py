"""The aiohttp application: forwarding, caching and the admin endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from aiohttp import (
    ClientError,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    DummyCookieJar,
    TCPConnector,
    web,
)
from aiohttp.abc import AbstractAccessLogger
from aiohttp.web import BaseRequest, StreamResponse
from multidict import CIMultiDict
from yarl import URL

from caching_proxy import __version__, metrics, redirects
from caching_proxy.cache import (
    CachedResponse,
    Clock,
    ResponseCache,
    Token,
    base_key,
    under_path,
    variant_key,
)
from caching_proxy.config import ProxyConfig
from caching_proxy.headers import (
    CONDITIONAL_REQUEST_HEADERS,
    accepts_identity,
    filter_request_headers,
    filter_response_headers,
    format_cache_status,
    get_header,
    is_not_modified,
    merge_not_modified,
    normalise_accept_encoding,
    parse_cache_control,
    request_allows_cache,
    request_wants_fresh,
    response_freshness,
    stale_allowed,
)
from caching_proxy.logs import REQUEST_ID_HEADER, choose_request_id, current_request_id
from caching_proxy.redaction import redact_target
from caching_proxy.storage import JsonFileStore
from caching_proxy.tracing import Tracing

logger = logging.getLogger(__name__)

VIA = f"1.1 caching-proxy/{__version__}"


#: Request headers the proxy rewrites itself rather than copying from the client.
_FORWARDING_HEADERS = frozenset({"via", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto"})

#: Methods that cannot change state on the origin (RFC 9110, 9.2.1). A successful
#: response to any other method invalidates what the cache holds for its target.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

#: Headers a 304 Not Modified response repeats from the full response (RFC 9110, 15.4.5).
_NOT_MODIFIED_HEADERS = frozenset(
    {"cache-control", "content-location", "date", "etag", "expires", "last-modified", "vary"}
)


@dataclass(frozen=True)
class UpstreamResponse:
    """A response read in full from the origin, with unsafe headers removed."""

    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes
    request_time: float = 0.0
    response_time: float = 0.0


#: Size of the pieces large bodies are relayed in.
STREAM_CHUNK_BYTES = 64 * 1024


@dataclass
class OpenStream:
    """An origin response too large to buffer, still open, to be relayed piece by piece.

    ``head`` holds the bytes already read before the size limit was crossed.
    Whoever receives one must relay it with :func:`_stream_to_client` or
    release it.
    """

    response: ClientResponse
    head: bytes = b""

    @property
    def status(self) -> int:
        return self.response.status

    def release(self) -> None:
        self.response.release()


@dataclass(frozen=True)
class FetchOutcome:
    """The result of a (possibly shared) origin fetch for a cacheable request."""

    response: UpstreamResponse | OpenStream
    stored: bool
    collapsed: bool = False
    #: The origin confirmed the stored body with 304, so it was not downloaded again.
    revalidated: bool = False
    #: For a stored response: its age when it arrived (RFC 9111 4.2.3), from
    #: the origin's Age and Date and the time the request took.
    initial_age: float | None = None


@dataclass
class ProxyState:
    """Everything the request handlers share, stored on the application."""

    config: ProxyConfig
    cache: ResponseCache
    store: JsonFileStore | None
    session: ClientSession | None = None
    #: The fetch each key's new requests join (see :func:`_fetch_shared`).
    inflight: dict[str, asyncio.Task[FetchOutcome]] = field(default_factory=dict)
    #: Every fetch still running, including ones an invalidation detached
    #: from ``inflight``, so shutdown can wait for or cancel all of them.
    fetch_tasks: set[asyncio.Task[FetchOutcome]] = field(default_factory=set)
    started_at: float = field(default_factory=time.time)
    coalesced: int = 0
    bypassed: int = 0
    not_modified: int = 0
    revalidations: int = 0
    revalidated_unchanged: int = 0
    upstream_errors: int = 0
    persistence_failures: int = 0
    #: Bytes of origin responses currently being read into memory.
    buffered_bytes: int = 0
    #: Responses streamed instead of buffered because buffered_bytes was full.
    buffer_overflows: int = 0
    flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    metrics: metrics.Registry = field(default_factory=metrics.Registry)
    tracing: Tracing = field(default_factory=Tracing)


STATE = web.AppKey("caching_proxy_state", ProxyState)


def create_app(
    config: ProxyConfig, *, clock: Clock = time.time, tracing: Tracing | None = None
) -> web.Application:
    """Build the proxy application.

    Args:
        config: Validated proxy settings. The cache is built from them, so
            every setting reaches it.
        clock: Source of the current time for freshness calculations.
            Tests pass a fake clock to move time without sleeping.
        tracing: Tracing to use instead of the one ``config.tracing`` selects.
    """
    if tracing is None:
        tracing = Tracing.from_opentelemetry() if config.tracing else Tracing()
    state = ProxyState(
        config=config,
        cache=ResponseCache(
            max_entries=config.max_entries,
            max_bytes=config.max_cache_bytes,
            default_ttl=config.ttl,
            stale_window=config.stale_if_error,
            clock=clock,
        ),
        store=JsonFileStore(config.cache_file) if config.cache_file else None,
        tracing=tracing,
    )
    app = web.Application(middlewares=[request_id_middleware, metrics_middleware])
    app[STATE] = state
    app.cleanup_ctx.append(_lifespan)

    prefix = config.admin_prefix
    app.router.add_get(f"{prefix}/health", _admin(handle_health, public=True))
    app.router.add_get(f"{prefix}/stats", _admin(handle_stats))
    app.router.add_get(f"{prefix}/metrics", _admin(handle_metrics))
    app.router.add_get(f"{prefix}/cache", _admin(handle_list))
    app.router.add_delete(f"{prefix}/cache", _admin(handle_purge))
    # Anything else under the admin prefix is answered here, never forwarded.
    app.router.add_route("*", prefix, _admin(handle_admin_not_found, public=True))
    app.router.add_route("*", prefix + "/{tail:.*}", _admin(handle_admin_not_found, public=True))
    app.router.add_route("*", "/{tail:.*}", handle_proxy)
    return app


def run(config: ProxyConfig) -> None:
    """Serve the proxy until interrupted (Ctrl+C or SIGTERM), then shut down cleanly."""
    if config.admin_exposed:
        logger.warning(
            "Admin endpoints under %s are reachable on %s without a token. "
            "Set --admin-token (CACHING_PROXY_ADMIN_TOKEN) to protect them.",
            config.admin_prefix,
            config.host,
        )
    logger.info(
        "Forwarding http://%s:%d to %s (ttl=%ss, max_entries=%d, cache_file=%s)",
        config.host,
        config.port,
        config.origin,
        config.ttl,
        config.max_entries,
        config.cache_file or "disabled",
    )
    web.run_app(
        create_app(config),
        host=config.host,
        port=config.port,
        print=lambda message: logger.info(message.splitlines()[0].strip("= ")),
        access_log_class=RedactingAccessLogger,
        shutdown_timeout=config.shutdown_timeout,
    )


REQUEST_ID_KEY = "caching_proxy.request_id"


@web.middleware
async def request_id_middleware(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """Give every request an ID, log under it, forward it and send it back."""
    request_id = choose_request_id(request.headers.get(REQUEST_ID_HEADER))
    request[REQUEST_ID_KEY] = request_id
    token = current_request_id.set(request_id)
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        exc.headers[REQUEST_ID_HEADER] = request_id
        raise
    finally:
        current_request_id.reset(token)
    if not response.prepared:  # streamed responses set it before sending headers
        response.headers[REQUEST_ID_HEADER] = request_id
    return response


BODY_BYTES_KEY = "caching_proxy.body_bytes"
STREAM_OUTCOME_KEY = "caching_proxy.stream_outcome"
_CACHE_RESULTS = frozenset({"HIT", "MISS", "BYPASS"})


@web.middleware
async def metrics_middleware(
    request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
) -> web.StreamResponse:
    """Time every proxied request and count its status and bytes (admin calls excluded)."""
    state = request.app[STATE]
    prefix = state.config.admin_prefix
    if request.path == prefix or request.path.startswith(prefix + "/"):
        return await handler(request)
    started = time.perf_counter()
    attributes = {
        "http.request.method": request.method,
        "url.path": redact_target(request.raw_path),
        "caching_proxy.request_id": request.get(REQUEST_ID_KEY, "-"),
    }
    with state.tracing.server_span(request.method, request.headers, attributes) as span:
        try:
            response = await handler(request)
        except Exception:
            _record_request(state, "ERROR", 500, 0, time.perf_counter() - started)
            raise
        outcome = request.get(STREAM_OUTCOME_KEY, STREAM_COMPLETE)
        if span is not None:
            span.set_attribute("http.response.status_code", response.status)
            span.set_attribute("caching_proxy.cache", response.headers.get("X-Cache", "ERROR"))
            span.set_attribute("caching_proxy.stream_outcome", outcome)
            if response.status >= 500:
                span.set_attribute("error.type", str(response.status))
            elif outcome != STREAM_COMPLETE:
                span.set_attribute("error.type", outcome)
    cache = response.headers.get("X-Cache", "")
    cache = cache if cache in _CACHE_RESULTS else "ERROR"
    if BODY_BYTES_KEY in request:
        sent = int(request[BODY_BYTES_KEY])
    elif request.method == "HEAD" or not isinstance(response, web.Response):
        sent = 0
    else:
        sent = len(response.body) if isinstance(response.body, bytes) else 0
    _record_request(state, cache, response.status, sent, time.perf_counter() - started)
    return response


def _record_request(state: ProxyState, cache: str, status: int, sent: int, seconds: float) -> None:
    registry = state.metrics
    registry.request_duration.observe(seconds, cache)
    registry.responses.inc(1, cache, metrics.status_class(status))
    registry.response_bytes.inc(sent, cache)


class RedactingAccessLogger(AbstractAccessLogger):
    """One line per request, with query-string values redacted.

    For example ``127.0.0.1 "GET /reset?token=* HTTP/1.1" 200 4821 HIT 0.0007s``:
    client, request line, status, bytes, cache result and time taken.
    aiohttp's built-in ``%r`` would log the token itself.
    """

    def log(self, request: BaseRequest, response: StreamResponse, time: float) -> None:
        path = redact_target(request.raw_path)
        cache = response.headers.get("X-Cache", "-")
        self.logger.info(
            '%s "%s %s HTTP/%d.%d" %d %s %s %.4fs',
            request.remote or "-",
            request.method,
            path,
            request.version.major,
            request.version.minor,
            response.status,
            response.body_length,
            cache,
            time,
            extra={
                # The request has finished, so the context variable is gone;
                # the ID travels on the request object instead.
                "request_id": request.get(REQUEST_ID_KEY, "-"),
                "client": request.remote,
                "method": request.method,
                "path": path,
                "status": response.status,
                "bytes": response.body_length,
                "cache": cache,
                "stream": request.get(STREAM_OUTCOME_KEY),
                "duration_ms": round(time * 1000, 3),
            },
        )


# Lifecycle -------------------------------------------------------------------


async def _lifespan(app: web.Application) -> AsyncIterator[None]:
    """Open shared resources on startup and release them on shutdown."""
    state = app[STATE]
    if state.store is not None:
        entries = await asyncio.to_thread(state.store.load)
        loaded = state.cache.restore(entries)
        logger.info("Loaded %d cached responses from %s", loaded, state.store.path)

    # One session is shared by every client, so it must not keep cookies: a
    # default cookie jar would store one client's Set-Cookie and send it on
    # another client's request. Cookies still pass through in both directions
    # as ordinary headers; each client keeps its own.
    #
    # Bodies are relayed exactly as the origin encoded them (no automatic
    # decompression), so the proxy never transforms a representation, which
    # Cache-Control: no-transform forbids, and compressed responses stay
    # compressed in memory and on disk.
    #
    # The timeout bounds connecting and each wait for data rather than the
    # whole exchange, so a large body that keeps arriving is not cut off.
    # The connector caps concurrent origin connections, so a burst of clients
    # queues here instead of opening unbounded sockets.
    timeout = state.config.upstream_timeout
    state.session = ClientSession(
        timeout=ClientTimeout(total=None, connect=timeout, sock_read=timeout),
        connector=TCPConnector(limit=state.config.upstream_connections),
        cookie_jar=DummyCookieJar(),
        auto_decompress=False,
    )
    flusher = asyncio.create_task(_flush_periodically(state))
    try:
        yield
    finally:
        # By now the server has stopped accepting requests and given running
        # handlers their time (aiohttp's shutdown_timeout).
        flusher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await flusher
        await _stop_fetches(state)
        await state.session.close()
        state.session = None
        try:
            await asyncio.to_thread(state.tracing.close)
        except Exception:
            logger.exception("Could not flush the remaining trace spans")
        await _flush(state)


async def _stop_fetches(state: ProxyState) -> None:
    """Give origin fetches still running a moment to finish, then cancel them.

    ``state.fetch_tasks`` covers fetches an invalidation detached from the
    in-flight table too. Any open stream a finished fetch was holding for a
    client that is no longer there is released.
    """
    tasks = set(state.fetch_tasks)
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=state.config.shutdown_timeout)
    for task in pending:
        task.cancel()
    if pending:
        logger.warning("Cancelled %d origin fetches still running at shutdown", len(pending))
        await asyncio.gather(*pending, return_exceptions=True)
    for task in tasks:
        _release_unclaimed_stream(task)
    state.inflight.clear()


async def _flush(state: ProxyState) -> None:
    """Save the cache to disk if it changed since the last save.

    Saves run one at a time. Without the lock, a periodic save and a save
    after a purge could overlap in their worker threads, and the older
    snapshot could finish last and put purged entries back on disk. With it,
    each save takes its snapshot only once the previous save has finished,
    so the newest state is always the one written last.
    """
    if state.store is None:
        return
    async with state.flush_lock:
        if not state.cache.dirty:
            return
        version = state.cache.version
        snapshot = state.cache.snapshot()
        try:
            await asyncio.to_thread(state.store.save, snapshot)
        except OSError:
            state.persistence_failures += 1
            logger.exception("Could not save the cache to %s", state.store.path)
            return
        state.cache.mark_saved(version)
        logger.debug("Saved %d cached responses to %s", len(snapshot), state.store.path)


async def _flush_periodically(state: ProxyState) -> None:
    while True:
        await asyncio.sleep(state.config.flush_interval)
        state.cache.prune_expired()
        await _flush(state)


# Proxying --------------------------------------------------------------------


async def handle_proxy(request: web.Request) -> web.StreamResponse:
    """Answer a client request from the cache or by forwarding it to the origin."""
    state = request.app[STATE]
    method = request.method
    target = request.raw_path  # path and query string exactly as the client sent them
    client_headers = list(request.headers.items())
    accept_encoding = request.headers.get("Accept-Encoding")
    encoding = normalise_accept_encoding(accept_encoding)
    key = variant_key(target, encoding)  # one entry per URL and accepted encodings
    # A client that refuses the uncompressed form (identity;q=0) can't be
    # described by a cache variant, which falls back to identity, so its
    # request bypasses the cache with its own Accept-Encoding intact.
    negotiable = accepts_identity(accept_encoding)
    upstream_headers = _upstream_headers(request, encoding if negotiable else None)
    # A GET body has no defined meaning and is not part of the cache key, so a
    # request that sends one is forwarded with it rather than cached without it.
    cacheable = (
        request_allows_cache(method, client_headers) and not request.body_exists and negotiable
    )
    wants_fresh = cacheable and request_wants_fresh(client_headers)
    # Read before anything can reach the origin: only-if-cached forbids
    # forwarding even for requests the cache would otherwise pass through.
    directives = parse_cache_control(get_header(client_headers, "cache-control"))
    if directives.only_if_cached and not cacheable:
        # RFC 9111 5.2.1.7: a request that may not use the shared cache
        # (credentials, a range, a body, another method) has no stored
        # response to accept, so the answer is 504 without contacting the origin.
        return _only_if_cached_miss()

    try:
        if not cacheable:
            state.bypassed += 1
            # Nothing here is cached, so neither direction is buffered: the
            # request body is streamed to the origin and the response back.
            if request.content_length is not None:
                upstream_headers.append(("Content-Length", str(request.content_length)))
            response = await _open(
                state,
                method,
                target,
                upstream_headers,
                request.content if request.body_exists else None,
            )
            logger.info("BYPASS %s %s -> %d", method, redact_target(target), response.status)
            if method not in _SAFE_METHODS and response.status < 400:
                _invalidate_after_write(state, target, response.headers.items())
            reason = "bypass" if method in {"GET", "HEAD"} else "method"
            return await _stream_to_client(
                request, OpenStream(response), "BYPASS", format_cache_status(fwd=reason)
            )

        if not wants_fresh:
            stored = state.cache.peek(key)
            cached = state.cache.get(
                key, max_age=directives.max_age, min_fresh=directives.min_fresh
            )
            if cached is not None:
                now = state.cache.clock()
                logger.info("HIT %s %s", method, redact_target(target))
                detail = format_cache_status(hit=True, ttl=cached.ttl_remaining(now))
                return _answer(state, cached, client_headers, "HIT", detail, cached.age(now))
            # A fresh entry the client found too old (max-age) or too close to
            # expiring (min-fresh) is a refresh it asked for.
            now = state.cache.clock()
            wants_fresh = stored is not None and stored.is_fresh(now)

        if directives.only_if_cached:
            # RFC 9111 5.2.1.7: answer from the cache or with 504, never forward.
            return _only_if_cached_miss()

        # The client's own validators are evaluated here, not by the origin,
        # so the shared fetch always brings back a full, cacheable response.
        unconditional = [
            (name, value)
            for name, value in upstream_headers
            if name.lower() not in CONDITIONAL_REQUEST_HEADERS
        ]
        outcome = await _fetch_shared(state, key, unconditional)
        if outcome.response.status >= 500 and not wants_fresh:
            stale = _serve_stale(state, key, client_headers)
            if stale is not None:
                if isinstance(outcome.response, OpenStream):
                    outcome.response.release()
                return stale
        if isinstance(outcome.response, OpenStream):
            detail = format_cache_status(fwd="request" if wants_fresh else "miss")
            return await _stream_to_client(request, outcome.response, "MISS", detail)
        if outcome.revalidated:
            # The body came from the cache; the origin only confirmed it.
            refreshed = state.cache.peek(key)
            now = state.cache.clock()
            detail = format_cache_status(
                hit=True,
                fwd="request" if wants_fresh else "stale",
                fwd_status=304,
                ttl=refreshed.ttl_remaining(now) if refreshed else None,
                stored=outcome.stored,
                collapsed=outcome.collapsed,
            )
            age = refreshed.age(now) if refreshed else None
            return _answer(state, outcome.response, client_headers, "HIT", detail, age)
        detail = format_cache_status(
            fwd="request" if wants_fresh else "miss",
            stored=outcome.stored,
            collapsed=outcome.collapsed,
        )
        age = None
        if outcome.initial_age is not None:
            # The same corrected age later hits report, so Age never goes
            # backwards between the miss and the first hit.
            waited = max(0.0, state.cache.clock() - outcome.response.response_time)
            age = int(outcome.initial_age + waited)
        return _answer(state, outcome.response, client_headers, "MISS", detail, age)
    except asyncio.TimeoutError:
        state.upstream_errors += 1
        logger.warning("Origin timed out for %s %s", method, redact_target(target))
        status, message = 504, "The origin server did not respond in time."
    except ClientError as exc:
        state.upstream_errors += 1
        logger.warning(
            "Origin request failed for %s %s: %s", method, redact_target(target), type(exc).__name__
        )
        status, message = 502, "The origin server could not be reached."

    if cacheable and not wants_fresh:
        stale = _serve_stale(state, key, client_headers)
        if stale is not None:
            return stale
    return _error(status, message)


def _only_if_cached_miss() -> web.Response:
    return _error(
        504,
        "Only a cached response was acceptable and none is available.",
        cache_status="MISS",
        detail=format_cache_status(detail="only-if-cached"),
    )


def _serve_stale(
    state: ProxyState, key: str, client_headers: list[tuple[str, str]]
) -> web.Response | None:
    """Serve an expired copy of ``key`` if it is inside the stale-if-error window."""
    stale = state.cache.get_stale(key)
    if stale is None:
        return None
    now = state.cache.clock()
    logger.warning(
        "Origin failed; serving a stale copy of %s (age %ds)", redact_target(key), stale.age(now)
    )
    detail = format_cache_status(hit=True, fwd="stale", ttl=0)
    return _answer(state, stale, client_headers, "HIT", detail, stale.age(now))


async def _fetch_shared(
    state: ProxyState, key: str, headers: list[tuple[str, str]]
) -> FetchOutcome:
    """Fetch ``key`` once even if many clients miss on it at the same moment.

    The first request starts a background task that fetches and caches the
    response; requests that arrive while it runs wait for the same task
    instead of each hitting the origin. The task is shielded so a client
    disconnecting does not cancel the fetch for everyone else.
    """
    task = state.inflight.get(key)
    if task is not None:
        state.coalesced += 1
        shared = await asyncio.shield(task)
        if shared.stored:
            return FetchOutcome(
                shared.response,
                stored=True,
                collapsed=True,
                revalidated=shared.revalidated,
                initial_age=shared.initial_age,
            )
        # The response was not shareable (it varies on request headers, or is
        # too large to buffer and so can't be fanned out), so this client
        # needs its own copy.
        own = await _fetch(state, "GET", base_key(key), headers)
        return FetchOutcome(own, stored=False)

    task = asyncio.create_task(_fetch_and_store(state, key, headers))
    state.inflight[key] = task
    state.fetch_tasks.add(task)
    task.add_done_callback(state.fetch_tasks.discard)
    task.add_done_callback(functools.partial(_forget_inflight, state.inflight, key))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # This client went away. If the fetch hands back an open stream, it
        # was meant for this client alone, so close it rather than leak it.
        task.add_done_callback(_release_unclaimed_stream)
        raise


def _release_unclaimed_stream(task: asyncio.Task[FetchOutcome]) -> None:
    if task.cancelled() or task.exception() is not None:
        return
    outcome = task.result()
    if isinstance(outcome.response, OpenStream):
        outcome.response.release()


def _forget_inflight(
    inflight: dict[str, asyncio.Task[FetchOutcome]],
    key: str,
    task: asyncio.Task[FetchOutcome],
) -> None:
    if inflight.get(key) is task:
        del inflight[key]
    if not task.cancelled():
        task.exception()  # mark any error as retrieved; the waiters handle it


async def _fetch_and_store(
    state: ProxyState, key: str, headers: list[tuple[str, str]]
) -> FetchOutcome:
    """Fetch ``key`` from the origin and cache it if the rules allow."""
    token = state.cache.token(key)  # taken first, so a purge during the fetch wins
    previous = state.cache.peek(key)
    validators = previous.validators if previous is not None and previous.status == 200 else {}
    request_headers = list(headers)
    if "etag" in validators:
        request_headers.append(("If-None-Match", validators["etag"]))
    if "last-modified" in validators:
        request_headers.append(("If-Modified-Since", validators["last-modified"]))
    if validators:
        state.revalidations += 1

    upstream = await _fetch(state, "GET", base_key(key), request_headers)
    if isinstance(upstream, OpenStream):
        # Over --max-body-bytes: relay it, never buffer or store it.
        logger.info(
            "MISS GET %s -> %d (too large to cache, streaming)", redact_target(key), upstream.status
        )
        if upstream.status < 500 and key in state.cache:
            _invalidate(state, key)
        return FetchOutcome(upstream, stored=False)
    if upstream.status == 304 and previous is not None and validators:
        return _apply_not_modified(state, key, previous, upstream, token)
    config = state.config
    freshness = response_freshness(
        upstream.status,
        upstream.headers,
        default_ttl=config.ttl,
        respect_cache_control=config.respect_cache_control,
        request_time=upstream.request_time,
        response_time=upstream.response_time,
    )
    if freshness is None:
        logger.info("MISS GET %s -> %d (not cacheable)", redact_target(key), upstream.status)
        if upstream.status < 500 and key in state.cache:
            # The origin has answered with something newer than what is
            # stored (a 404, a no-store response, a larger body...). Keeping
            # the old entry would let the next client read it as fresh. A 5xx
            # is treated as a failure, not a new representation, so the old
            # entry stays available for stale-if-error.
            _invalidate(state, key)
            logger.info(
                "Dropped the stored copy of %s, which the origin has replaced", redact_target(key)
            )
        return FetchOutcome(upstream, stored=False)
    stored = state.cache.store(
        key,
        status=upstream.status,
        headers=upstream.headers,
        body=upstream.body,
        ttl=freshness.lifetime,
        age=freshness.initial_age,
        token=token,
        allow_stale=stale_allowed(upstream.headers),
    )
    if stored is None:
        logger.info(
            "MISS GET %s -> %d (invalidated during the fetch, not cached)",
            redact_target(key),
            upstream.status,
        )
        return FetchOutcome(upstream, stored=False)
    logger.info(
        "MISS GET %s -> %d (cached, fresh for %ds)",
        redact_target(key),
        upstream.status,
        freshness.remaining,
    )
    return FetchOutcome(upstream, stored=True, initial_age=freshness.initial_age)


def _apply_not_modified(
    state: ProxyState,
    key: str,
    previous: CachedResponse,
    upstream: UpstreamResponse,
    token: Token,
) -> FetchOutcome:
    """The origin answered our revalidation with 304: reuse the stored body.

    The stored headers are updated from the 304 (new Cache-Control, Date,
    ETag...), freshness is recalculated from them, and the entry is stored
    again, so the body is not downloaded a second time.
    """
    state.revalidated_unchanged += 1
    config = state.config
    headers = tuple(merge_not_modified(previous.headers, upstream.headers))
    response = UpstreamResponse(
        status=200,
        headers=headers,
        body=previous.body,
        request_time=upstream.request_time,
        response_time=upstream.response_time,
    )
    freshness = response_freshness(
        200,
        headers,
        default_ttl=config.ttl,
        respect_cache_control=config.respect_cache_control,
        request_time=upstream.request_time,
        response_time=upstream.response_time,
    )
    if freshness is None:
        # Still valid, but the origin now says it may not be cached.
        _invalidate(state, key)
        return FetchOutcome(response, stored=False, revalidated=True)
    stored = state.cache.store(
        key,
        status=200,
        headers=headers,
        body=previous.body,
        ttl=freshness.lifetime,
        age=freshness.initial_age,
        token=token,
        allow_stale=stale_allowed(headers),
    )
    logger.info(
        "REVALIDATED GET %s -> 304 (stored body reused, fresh for %ds)",
        redact_target(key),
        freshness.remaining,
    )
    return FetchOutcome(response, stored=stored is not None, revalidated=True)


def _invalidate(state: ProxyState, key: str) -> bool:
    """Drop ``key`` from the cache and detach any fetch for it that is in flight.

    The detached fetch still answers the clients already waiting on it, but
    it may not store its result, and new requests start a fresh fetch.
    """
    url = base_key(key)
    for inflight_key in [k for k in state.inflight if base_key(k) == url]:
        del state.inflight[inflight_key]
    return state.cache.delete(key)


def _same_origin_key(origin: str, target: str, reference: str) -> str | None:
    """Turn a ``Location`` or ``Content-Location`` value into a cache key, if it is ours.

    Only URLs under the configured origin count; anything else belongs to
    another server and is not this cache's to invalidate.
    """
    base = urlsplit(origin)
    resolved = urlsplit(urljoin(origin + target, reference.strip()))
    if (resolved.scheme, resolved.netloc) != (base.scheme, base.netloc):
        return None
    base_path = base.path.rstrip("/")
    path = resolved.path or "/"
    if base_path:
        if path != base_path and not path.startswith(base_path + "/"):
            return None
        path = path[len(base_path) :] or "/"
    return path + (f"?{resolved.query}" if resolved.query else "")


def _invalidate_after_write(
    state: ProxyState, target: str, response_headers: Iterable[tuple[str, str]]
) -> None:
    """Apply RFC 9111 section 4.4: a successful unsafe request invalidates its target.

    The ``Location`` and ``Content-Location`` of the response are invalidated
    too when they point at the same origin.
    """
    keys = {target}
    for name, value in response_headers:
        if name.lower() in {"location", "content-location"}:
            key = _same_origin_key(state.config.origin, target, value)
            if key is not None:
                keys.add(key)
    for key in sorted(keys):
        if _invalidate(state, key):
            logger.info("Invalidated %s after a successful write", redact_target(key))


async def _open(
    state: ProxyState,
    method: str,
    target: str,
    headers: list[tuple[str, str]],
    data: Any = None,
) -> ClientResponse:
    """Send one request to the origin and return the response with its body unread.

    The caller owns the response and must read it fully or release it.
    """
    session = state.session
    if session is None:
        raise RuntimeError("the proxy is not running")
    url = URL(state.config.origin + target, encoded=True)
    registry = state.metrics
    attributes = {
        "http.request.method": method,
        "server.address": url.host or "",
        "url.path": redact_target(target),
    }
    with state.tracing.client_span(method, attributes) as span:
        headers = list(headers)
        state.tracing.inject(headers)  # traceparent for the origin's own spans
        started = time.perf_counter()
        try:
            response = await session.request(
                method, url, headers=CIMultiDict(headers), data=data, allow_redirects=False
            )
            # Redirects are only followed for requests that can be repeated
            # as they are: a streamed body can't be sent twice, and turning
            # a POST into a GET behind the client's back would be a surprise.
            if state.config.follow_redirects and method in {"GET", "HEAD"} and data is None:
                response = await _follow_redirects(state, method, url, headers, response)
        except asyncio.TimeoutError as exc:
            registry.upstream_duration.observe(time.perf_counter() - started, "timeout")
            registry.upstream_timeouts.inc(1, "headers")
            if span is not None:
                span.record_exception(exc)
                span.set_attribute("error.type", "timeout")
            raise
        except ClientError as exc:
            registry.upstream_duration.observe(time.perf_counter() - started, "error")
            if span is not None:
                span.record_exception(exc)
                span.set_attribute("error.type", type(exc).__name__)
            raise
        registry.upstream_duration.observe(
            time.perf_counter() - started, metrics.status_class(response.status)
        )
        if span is not None:
            span.set_attribute("http.response.status_code", response.status)
        return response


async def _follow_redirects(
    state: ProxyState,
    method: str,
    url: URL,
    headers: list[tuple[str, str]],
    response: ClientResponse,
) -> ClientResponse:
    """Follow ``response``'s redirects where the redirect policy allows.

    Redirects within the origin are followed with the client's headers;
    redirects to an allowed host are followed with only the headers in
    :data:`redirects.CROSS_ORIGIN_HEADERS`; any other redirect is passed
    back to the client, as is the last one if there are too many.
    """
    config = state.config
    registry = state.metrics
    session = state.session
    assert session is not None
    current = str(url)
    for _ in range(redirects.MAX_REDIRECTS):
        location = response.headers.get("Location")
        if response.status not in redirects.REDIRECT_STATUSES or not location:
            return response
        decision = redirects.follow(config.origin, current, location, config.redirect_hosts)
        if decision is None:
            registry.redirects.inc(1, "refused")
            logger.warning(
                "Not following a %d redirect to another host; passing it to the client",
                response.status,
            )
            return response
        registry.redirects.inc(1, "followed")
        response.release()
        if decision.cross_origin:
            headers = redirects.cross_origin_headers(headers)
        current = decision.url
        response = await session.request(
            method,
            URL(current, encoded=True),
            headers=CIMultiDict(headers),
            allow_redirects=False,
        )
    if response.status in redirects.REDIRECT_STATUSES:
        registry.redirects.inc(1, "limit")
        logger.warning(
            "Stopped after %d redirects; passing the last one on", redirects.MAX_REDIRECTS
        )
    return response


async def _fetch(
    state: ProxyState,
    method: str,
    target: str,
    headers: list[tuple[str, str]],
) -> UpstreamResponse | OpenStream:
    """Fetch from the origin, buffering the body only while it fits in --max-body-bytes.

    Small responses come back fully read. A response that declares, or turns
    out to have, a larger body comes back as an :class:`OpenStream`, so peak
    memory per request stays bounded by the limit however large the origin's
    answer is.
    """
    limit = state.config.max_body_bytes
    request_time = state.cache.clock()
    response = await _open(state, method, target, headers)
    keep_open = False
    reserved = 0
    try:
        declared = response.content_length
        if declared is not None and declared > limit:
            keep_open = True
            return OpenStream(response)
        if declared is not None and not _reserve(state, declared):
            keep_open = True
            return OpenStream(response)
        reserved = declared or 0
        chunks: list[bytes] = []
        size = 0
        try:
            async for chunk in response.content.iter_chunked(STREAM_CHUNK_BYTES):
                size += len(chunk)
                if size > reserved:
                    # Length not declared (or the origin sent more than it
                    # said): reserve as the body arrives.
                    if size > limit or not _reserve(state, size - reserved):
                        keep_open = True
                        state.metrics.upstream_bytes.inc(size)
                        chunks.append(chunk)
                        return OpenStream(response, head=b"".join(chunks))
                    reserved = size
                chunks.append(chunk)
        except asyncio.TimeoutError:
            state.metrics.upstream_timeouts.inc(1, "body")
            raise
        state.metrics.upstream_bytes.inc(size)
        return UpstreamResponse(
            status=response.status,
            headers=tuple(filter_response_headers(response.headers.items())),
            body=b"".join(chunks),
            request_time=request_time,
            response_time=state.cache.clock(),
        )
    finally:
        state.buffered_bytes -= reserved
        if not keep_open:
            response.release()


def _reserve(state: ProxyState, amount: int) -> bool:
    """Claim ``amount`` bytes of the shared buffering budget (--max-buffered-bytes).

    Returns ``False``, and counts an overflow, when the budget can't cover
    it; the caller then streams the response instead of buffering it.
    """
    if state.buffered_bytes + amount > state.config.max_buffered_bytes:
        state.buffer_overflows += 1
        return False
    state.buffered_bytes += amount
    return True


#: How a streamed response ended. Only "complete" delivered the whole body.
STREAM_COMPLETE = "complete"
STREAM_UPSTREAM_TIMEOUT = "upstream_timeout"
STREAM_UPSTREAM_ERROR = "upstream_error"
STREAM_CLIENT_DISCONNECT = "client_disconnect"
STREAM_CANCELLED = "cancelled"


async def _stream_to_client(
    request: web.Request, upstream: OpenStream, cache_status: str, detail: str
) -> web.StreamResponse:
    """Relay an open origin response to the client piece by piece, without buffering it.

    Once the headers have gone out the status can't change, so a transfer
    that fails halfway is recorded instead: the outcome goes on the request
    (for the access log and the request's span) and into
    ``incomplete_responses_total``, and the connection is closed so the
    client sees a short body rather than a clean ending.
    """
    origin = upstream.response
    headers: CIMultiDict[str] = CIMultiDict(filter_response_headers(origin.headers.items()))
    headers[REQUEST_ID_HEADER] = request[REQUEST_ID_KEY]
    headers["X-Cache"] = cache_status
    headers["Cache-Status"] = detail
    headers.add("Via", VIA)
    response = web.StreamResponse(status=origin.status, headers=headers)
    if origin.content_length is not None:
        # The body is relayed unmodified, so the origin's length still holds.
        response.content_length = origin.content_length
    sent = 0
    received = len(upstream.head)
    outcome = STREAM_COMPLETE
    registry = request.app[STATE].metrics
    try:
        await response.prepare(request)
        if request.method != "HEAD":
            if upstream.head:
                await response.write(upstream.head)
                sent += len(upstream.head)
            while True:
                try:
                    chunk = await origin.content.read(STREAM_CHUNK_BYTES)
                except asyncio.TimeoutError:
                    outcome = STREAM_UPSTREAM_TIMEOUT
                    registry.upstream_timeouts.inc(1, "body")
                    break
                except ClientError:
                    outcome = STREAM_UPSTREAM_ERROR
                    break
                if not chunk:
                    break
                received += len(chunk)
                registry.upstream_bytes.inc(len(chunk))
                await response.write(chunk)
                sent += len(chunk)
        if outcome == STREAM_COMPLETE:
            await response.write_eof()
        else:
            # The status line has gone out, so the only honest signal left is
            # to cut the connection short rather than end the body cleanly.
            # Closing the transport (not just marking the connection for
            # closing) matters for chunked bodies: otherwise aiohttp ends the
            # response with the final empty chunk, and the client takes the
            # truncated body for a complete one.
            response.force_close()
            if request.transport is not None:
                request.transport.close()
    except ConnectionResetError:
        # The client went away (aiohttp's ClientConnectionResetError is one).
        outcome = STREAM_CLIENT_DISCONNECT
    except asyncio.CancelledError:
        # aiohttp cancels the handler when the client's connection drops
        # (with handler cancellation on), so a closed transport means the
        # client left; otherwise the server is shutting down.
        transport = request.transport
        gone = transport is None or transport.is_closing()
        outcome = STREAM_CLIENT_DISCONNECT if gone else STREAM_CANCELLED
        raise
    finally:
        upstream.release()
        request[BODY_BYTES_KEY] = sent
        request[STREAM_OUTCOME_KEY] = outcome
        if outcome != STREAM_COMPLETE:
            registry.incomplete_responses.inc(1, outcome)
            logger.warning(
                "Response for %s ended early (%s): %d bytes from the origin, %d sent",
                redact_target(request.raw_path),
                outcome,
                received,
                sent,
            )
    return response


def _upstream_headers(request: web.Request, encoding: str | None) -> list[tuple[str, str]]:
    """The client's headers, cleaned for forwarding, plus standard proxy headers.

    ``Accept-Encoding`` is sent in its normalised form (``identity`` when the
    client accepts no compression), so what the origin returns always
    matches the variant it is cached under. With ``encoding=None`` the
    client's own ``Accept-Encoding`` is forwarded unchanged instead.
    """
    headers = [
        (name, value)
        for name, value in filter_request_headers(request.headers.items())
        if name.lower() not in _FORWARDING_HEADERS
    ]
    client = request.remote or "unknown"
    prior_for = request.headers.get("X-Forwarded-For")
    prior_via = request.headers.get("Via")
    headers.append(("X-Forwarded-For", f"{prior_for}, {client}" if prior_for else client))
    headers.append(("X-Forwarded-Host", request.host))
    headers.append(("X-Forwarded-Proto", request.scheme))
    headers.append(("Via", f"{prior_via}, {VIA}" if prior_via else VIA))
    if encoding is not None:
        headers.append(("Accept-Encoding", encoding or "identity"))
    else:
        headers.extend(
            ("Accept-Encoding", value) for value in request.headers.getall("Accept-Encoding", [])
        )
    headers = [(n, v) for n, v in headers if n.lower() != REQUEST_ID_HEADER.lower()]
    headers.append((REQUEST_ID_HEADER, request[REQUEST_ID_KEY]))
    return headers


def _respond(
    source: UpstreamResponse | CachedResponse,
    cache_status: str,
    *,
    detail: str,
    age: int | None = None,
) -> web.Response:
    """Build the client response with ``X-Cache`` (HIT, MISS or BYPASS) and ``Cache-Status``."""
    headers: CIMultiDict[str] = CIMultiDict(source.headers)
    headers["X-Cache"] = cache_status
    headers["Cache-Status"] = detail
    headers.add("Via", VIA)
    if age is not None:
        headers["Age"] = str(age)
    return web.Response(status=source.status, body=source.body or None, headers=headers)


def _answer(
    state: ProxyState,
    source: UpstreamResponse | CachedResponse,
    client_headers: list[tuple[str, str]],
    cache_status: str,
    detail: str,
    age: int | None = None,
) -> web.Response:
    """Send ``source`` in full, or ``304 Not Modified`` if the client already has it."""
    if source.status == 200 and is_not_modified(client_headers, source.headers):
        state.not_modified += 1
        headers: CIMultiDict[str] = CIMultiDict(
            (name, value) for name, value in source.headers if name.lower() in _NOT_MODIFIED_HEADERS
        )
        headers["X-Cache"] = cache_status
        headers["Cache-Status"] = detail
        headers.add("Via", VIA)
        if age is not None:
            headers["Age"] = str(age)
        return web.Response(status=304, headers=headers)
    return _respond(source, cache_status, detail=detail, age=age)


def _error(
    status: int,
    message: str,
    *,
    cache_status: str | None = None,
    detail: str | None = None,
) -> web.Response:
    headers = {"Via": VIA}
    if cache_status is not None:
        headers["X-Cache"] = cache_status
    if detail is not None:
        headers["Cache-Status"] = detail
    return web.json_response({"error": message}, status=status, headers=headers)


# Admin endpoints -------------------------------------------------------------

Handler = Callable[[web.Request], Awaitable[web.Response]]


def _authorized(request: web.Request, token: str) -> bool:
    scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(supplied.strip().encode(), token.encode())


def _admin(handler: Handler, *, public: bool = False) -> Handler:
    """Protect an admin handler with the admin token and keep its answers out of caches.

    ``public`` handlers (the health check) are reachable without the token so
    load balancers and container health checks keep working.
    """

    @functools.wraps(handler)
    async def wrapped(request: web.Request) -> web.Response:
        token = request.app[STATE].config.admin_token
        if not public and token is not None and not _authorized(request, token):
            return web.json_response(
                {"error": "This endpoint needs the admin token as a Bearer token."},
                status=401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="caching-proxy"',
                    "Cache-Control": "no-store",
                },
            )
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    return wrapped


async def handle_admin_not_found(request: web.Request) -> web.Response:
    """Unknown admin paths are answered by the proxy, never forwarded to the origin."""
    return web.json_response({"error": "Unknown admin endpoint."}, status=404)


async def handle_health(request: web.Request) -> web.Response:
    """Liveness check for load balancers and container orchestrators."""
    return web.json_response({"status": "ok", "version": __version__})


def _collect_stats(state: ProxyState) -> dict[str, Any]:
    return {
        "version": __version__,
        "origin": state.config.origin,
        "uptime_seconds": round(time.time() - state.started_at, 1),
        "cache": {
            "entries": len(state.cache),
            "max_entries": state.cache.max_entries,
            "bytes": state.cache.size_bytes,
            "max_bytes": state.cache.max_bytes,
            "default_ttl": state.cache.default_ttl,
            **state.cache.stats.as_dict(),
        },
        "requests": {
            "coalesced": state.coalesced,
            "bypassed": state.bypassed,
            "not_modified": state.not_modified,
            "revalidations": state.revalidations,
            "revalidated_unchanged": state.revalidated_unchanged,
            "upstream_errors": state.upstream_errors,
            "in_flight": len(state.inflight),
        },
        "buffering": {
            "bytes": state.buffered_bytes,
            "max_bytes": state.config.max_buffered_bytes,
            "overflows": state.buffer_overflows,
        },
        "persistence": {
            "file": str(state.store.path) if state.store else None,
            "unsaved_changes": state.cache.dirty,
            "failures": state.persistence_failures,
        },
    }


async def handle_stats(request: web.Request) -> web.Response:
    """Cache and traffic counters as JSON, for debugging and dashboards."""
    return web.json_response(_collect_stats(request.app[STATE]))


async def handle_metrics(request: web.Request) -> web.Response:
    """The same counters in Prometheus text format, for scraping."""
    state = request.app[STATE]
    text = metrics.render(_collect_stats(state), state.metrics)
    return web.Response(body=text.encode("utf-8"), headers={"Content-Type": metrics.CONTENT_TYPE})


async def handle_list(request: web.Request) -> web.Response:
    """List what is cached, most recently used first."""
    state = request.app[STATE]
    entries = state.cache.describe()
    return web.json_response({"count": len(entries), "entries": entries})


async def handle_purge(request: web.Request) -> web.Response:
    """Drop one entry (``?key=``), every entry under a path (``?prefix=``) or everything."""
    state = request.app[STATE]
    key = request.query.get("key")
    prefix = request.query.get("prefix")
    if key is not None:
        removed = int(_invalidate(state, key))
    elif prefix is not None:
        removed = state.cache.delete_prefix(prefix)
        for inflight_key in [k for k in state.inflight if under_path(k, prefix)]:
            del state.inflight[inflight_key]
    else:
        removed = state.cache.clear()
        state.inflight.clear()
    await _flush(state)
    logger.info("Purged %d cached responses", removed)
    return web.json_response({"removed": removed})
