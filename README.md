# Caching Proxy

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiohttp](https://img.shields.io/badge/built%20with-aiohttp-2C5BB4)](https://docs.aiohttp.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-strict-1f5082)](https://mypy-lang.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![roadmap.sh project](https://img.shields.io/badge/roadmap.sh-caching%20server-black)](https://roadmap.sh/projects/caching-server)

An asynchronous HTTP caching reverse proxy written in Python with [aiohttp](https://docs.aiohttp.org/).
Put it in front of an HTTP API and repeated requests are answered from memory instead of travelling
to the origin again.

```console
$ caching-proxy --port 3000 --origin https://dummyjson.com

$ curl -si http://localhost:3000/products | grep -iE 'x-cache|cache-status'
X-Cache: MISS
Cache-Status: caching-proxy; fwd=miss; stored
$ curl -si http://localhost:3000/products | grep -iE 'x-cache|cache-status'
X-Cache: HIT
Cache-Status: caching-proxy; hit; ttl=299
```

It started as my solution to the [roadmap.sh Caching Proxy project](https://roadmap.sh/projects/caching-server)
and grew into a study of what a shared HTTP cache has to get right: keeping users isolated,
invalidating correctly, following RFC 9111 on freshness and revalidation, bounding memory, and being
observable. Every requirement of the original brief still holds, and
[a test suite checks each one](#roadmapsh-requirements).

On a local benchmark against an origin with 50 ms latency, cache hits were about 17 times faster
than going to the origin (median 3.0 ms against 51.9 ms), a miss added 2 to 3 ms, 100
simultaneous requests for one uncached URL reached the origin once, and 100 simultaneous 9 MiB
misses peaked at 284 MiB of memory with the default buffering budget against 1.2 GiB without it.
[Method, full results and caveats](docs/benchmarks.md).

## Features

**Caching that follows HTTP**
- `X-Cache: HIT | MISS | BYPASS` on every response, plus the standard
  [`Cache-Status`](https://www.rfc-editor.org/rfc/rfc9211) header that says *why*.
- Freshness and age as [RFC 9111](https://www.rfc-editor.org/rfc/rfc9111) defines them:
  `s-maxage`, `max-age`, `Expires`, `Date` and upstream `Age` all count.
- Expired entries are **revalidated** with `ETag` / `Last-Modified`; a `304` reuses the stored body.
- `304 Not Modified` for clients that already hold the current version.
- Client directives `no-cache`, `no-store`, `max-age`, `min-fresh` and `only-if-cached`.
- Optional **stale-if-error**, which respects `must-revalidate` and `proxy-revalidate`.

**Correct and safe as a shared cache**
- Never stores responses to `Authorization`/`Cookie` requests, responses that set cookies, or
  `private`, `no-store` and `Vary`-dependent responses, and keeps no cookies in its upstream session.
- Successful `POST`/`PUT`/`PATCH`/`DELETE` **invalidate** the URL (and its `Location`), and a
  generation check stops in-flight fetches from putting stale data back.
- Bodies are relayed byte for byte (`no-transform` holds), with one cache entry per accepted
  encoding.
- Range requests, other preconditions and GET bodies bypass the cache instead of being mishandled.

**Bounded and resilient**
- LRU eviction by entry count **and total bytes**; large bodies are **streamed**, never buffered,
  and a shared budget caps how much of the origin's responses is held in memory at once.
- Request coalescing: a stampede of identical misses becomes one origin request.
- Atomic, serialised persistence to a JSON Lines file, written and read one entry at a time, so
  the cache survives restarts without doubling memory.
- `502` / `504` on origin failure, a cap on origin connections, graceful shutdown.

**Observable and operable**
- Prometheus metrics with latency histograms, traffic and error counters, and a ready-made
  **Grafana dashboard** and alert rules.
- **Request IDs** end to end and optional **JSON logs**, with query-string values redacted.
- Optional **OpenTelemetry** tracing over OTLP.
- Admin endpoints for health, stats, listing and purging, protected by a bearer token.
- Configured by flags or environment variables; ships as a non-root Docker image.

## Quick start

Requires Python 3.10 or newer.

```bash
git clone https://github.com/Munashe-Njanji/caching-proxy.git
cd caching-proxy
python -m venv .venv && source .venv/bin/activate
pip install .

caching-proxy --port 3000 --origin https://dummyjson.com
```

In another terminal, send two rounds of requests through it with the bundled client:

```bash
caching-proxy-client http://localhost:3000 /products /users /posts
```

The client prints a table with the status, `X-Cache` result, latency and size of each request.
The first round is all `MISS` and the second is all `HIT`.

The original commands still work from the repository root:

```bash
python proxy_server.py --port 3000 --origin https://dummyjson.com
python proxy_client.py http://localhost:3000
```

### With Docker

```bash
docker build -t caching-proxy .
docker run --rm -p 3000:3000 \
  -e CACHING_PROXY_ORIGIN=https://dummyjson.com \
  -e CACHING_PROXY_ADMIN_TOKEN="$(openssl rand -hex 24)" \
  caching-proxy
```

The image listens on `0.0.0.0`, so it refuses to start without an admin token (or an explicit
`CACHING_PROXY_ALLOW_UNAUTHENTICATED_ADMIN=1`). Mount a volume on `/data` to keep the cache
between container restarts.

### With the monitoring stack

```bash
docker compose -f deploy/docker-compose.yml up --build
```

This starts the proxy, Prometheus scraping its metrics, and Grafana, each published on
`127.0.0.1` only. Grafana is on
[localhost:3001](http://localhost:3001) with the Caching Proxy dashboard: hit ratio, latency
percentiles by cache result, origin latency and errors, bandwidth served from cache, coalescing,
revalidation and evictions.

## Usage

```text
caching-proxy --origin URL [--port 3000] [options]
caching-proxy --clear-cache [--port 3000] [--cache-file PATH]
```

| Flag | Environment variable | Default | What it does |
| --- | --- | --- | --- |
| `--origin` | `CACHING_PROXY_ORIGIN` | (required) | Server to forward to. May include a base path, e.g. `https://api.example.com/v1`. No credentials in the URL. |
| `--port` | `CACHING_PROXY_PORT` | `3000` | Port to listen on. |
| `--host` | `CACHING_PROXY_HOST` | `127.0.0.1` | Interface to bind. Use `0.0.0.0` to accept outside connections. |
| `--ttl` | `CACHING_PROXY_TTL` | `300` | Seconds a response stays fresh when the origin does not say. |
| `--max-entries` | `CACHING_PROXY_MAX_ENTRIES` | `1024` | Most responses kept. |
| `--max-cache-bytes` | `CACHING_PROXY_MAX_CACHE_BYTES` | `268435456` | Most memory, in bytes, the cached responses may use in total. |
| `--max-buffered-bytes` | `CACHING_PROXY_MAX_BUFFERED_BYTES` | `134217728` | Most bytes of origin responses held in memory while being read, across all requests. Past it, responses are streamed instead of cached. |
| `--max-body-bytes` | `CACHING_PROXY_MAX_BODY_BYTES` | `10485760` | Larger responses are streamed to the client, never buffered or cached. |
| `--cache-file` | `CACHING_PROXY_CACHE_FILE` | `cache_data.json` | Where the cache is saved between runs. |
| `--no-persist` | `CACHING_PROXY_NO_PERSIST` | off | Keep the cache in memory only. |
| `--flush-interval` | `CACHING_PROXY_FLUSH_INTERVAL` | `30` | Seconds between background saves. |
| `--upstream-timeout` | `CACHING_PROXY_UPSTREAM_TIMEOUT` | `30` | Seconds allowed to connect to the origin and for each wait for data, then `504`. |
| `--upstream-connections` | `CACHING_PROXY_UPSTREAM_CONNECTIONS` | `100` | Most connections open to the origin at once. |
| `--stale-if-error` | `CACHING_PROXY_STALE_IF_ERROR` | `0` | Seconds an expired response may still be served if the origin fails or answers `5xx`. `0` is off. |
| `--ignore-cache-control` | `CACHING_PROXY_IGNORE_CACHE_CONTROL` | off | Use `--ttl` instead of the origin's freshness directives. `no-store`, `private`, `Set-Cookie` and `Vary` still apply. |
| `--no-follow-redirects` | `CACHING_PROXY_NO_FOLLOW_REDIRECTS` | off | Pass origin redirects back instead of following them. |
| `--allow-redirect-host` | `CACHING_PROXY_ALLOW_REDIRECT_HOSTS` | none | Another host (`host` or `host:port`) whose redirects may be followed, without client credentials. Repeatable; comma-separated in the variable. |
| `--admin-prefix` | `CACHING_PROXY_ADMIN_PREFIX` | `/__proxy` | Path prefix of the admin endpoints. |
| `--admin-token` | `CACHING_PROXY_ADMIN_TOKEN` | none | Bearer token required by every admin endpoint except health (16 characters or more). |
| `--allow-unauthenticated-admin` | `CACHING_PROXY_ALLOW_UNAUTHENTICATED_ADMIN` | off | Start on a non-loopback `--host` without an admin token. Without this, that combination is refused. |
| `--shutdown-timeout` | `CACHING_PROXY_SHUTDOWN_TIMEOUT` | `10` | Seconds running requests and origin fetches get to finish on shutdown before they are cancelled. |
| `--otel` | `CACHING_PROXY_OTEL` | off | Export OpenTelemetry traces (needs `pip install "caching-proxy[otel]"`). |
| `--log-level` | `CACHING_PROXY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `--log-format` | `CACHING_PROXY_LOG_FORMAT` | `text` | `text`, or `json` for one JSON object per line. |
| `--log-file` | `CACHING_PROXY_LOG_FILE` | none | Also write logs to this file. |
| `--clear-cache` | | | Empty the cache of a running proxy and the cache file, then exit. |

Flags take precedence over environment variables. Run `caching-proxy --help` for the full text.

### Clearing the cache

```bash
caching-proxy --clear-cache                       # the running proxy and the cache file
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  "http://localhost:3000/__proxy/cache?key=/products"     # one URL, every encoding
curl -X DELETE -H "Authorization: Bearer $TOKEN" \
  "http://localhost:3000/__proxy/cache?prefix=/products"  # /products and everything beneath it
```

`--clear-cache` first asks a proxy running on `--host`/`--port` to empty its in-memory cache (sending
`CACHING_PROXY_ADMIN_TOKEN` if set), then empties the file, and reports what it cleared in each
place. It works whether or not a proxy is running.

### Admin endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /__proxy/health` | Liveness check. Always public. |
| `GET /__proxy/stats` | JSON counters: entries, bytes, hits, misses, hit ratio, evictions, invalidations, coalesced and bypassed requests, revalidations, 304s, origin and persistence errors. |
| `GET /__proxy/metrics` | Prometheus text format: the same counters plus latency histograms and byte counters. |
| `GET /__proxy/cache` | Every cached entry with its URL, encoding, status, size, age, remaining freshness and whether it is stale. |
| `DELETE /__proxy/cache` | Purge everything, one URL with `?key=`, or a path and everything beneath it with `?prefix=`. |

With `--admin-token`, every endpoint except health needs `Authorization: Bearer <token>`. Admin
responses are never cached, and unknown paths under the prefix get a `404` instead of being
forwarded to the origin.

## How it decides what to cache

The short version, with the full rules in [docs/cache-semantics.md](docs/cache-semantics.md):

| Situation | Result |
| --- | --- |
| `GET`/`HEAD`, stored copy fresh | `HIT`, with `Age`. A matching `If-None-Match`/`If-Modified-Since` gets `304`. |
| `GET`, stored copy expired but has an `ETag` or `Last-Modified` | Revalidated with the origin; a `304` reuses the stored body (`HIT`). |
| `GET`, nothing usable stored | `MISS`: fetched, and stored if the response allows it. |
| `POST`, `PUT`, `PATCH`, `DELETE`, ... | `BYPASS`, body streamed; a successful response invalidates the URL. |
| `Authorization`, `Cookie`, `no-store`, `Range`, `If-Match`... or a GET body | `BYPASS`. |
| Response is not `200`, or is `no-store`, `private`, sets a cookie or varies on a request header | Relayed, not stored. |
| Response bigger than `--max-body-bytes` | Streamed, not stored. |
| Origin down, slow or `5xx`, with `--stale-if-error` | An expired copy is served if the origin allowed it (`HIT`, `fwd=stale`). |

`X-Cache` stays a simple `HIT`, `MISS` or `BYPASS`. `Cache-Status` carries the detail:

| `Cache-Status` | Meaning |
| --- | --- |
| `caching-proxy; hit; ttl=240` | Served from the cache, fresh for another 240 seconds. |
| `caching-proxy; fwd=miss; stored` | Not cached yet; fetched and stored. |
| `caching-proxy; fwd=miss; stored; collapsed` | Shared another request's in-flight fetch. |
| `caching-proxy; hit; fwd=stale; fwd-status=304; ttl=120; stored` | Expired, revalidated with the origin, stored body reused. |
| `caching-proxy; fwd=request; stored` | The client asked for a fresh copy (`no-cache`, `max-age`). |
| `caching-proxy; fwd=method` / `fwd=bypass` | Not cacheable: another method, or credentials, a range or `no-store`. |
| `caching-proxy; hit; fwd=stale; ttl=0` | The origin failed, so an expired copy was served. |
| `caching-proxy; detail=only-if-cached` | The client accepted only a cached copy and there was none (`504`). |

## roadmap.sh requirements

[`tests/test_roadmap_spec.py`](tests/test_roadmap_spec.py) checks each requirement of the brief
against a real proxy and origin:

| Requirement | How it is met |
| --- | --- |
| `caching-proxy --port <number> --origin <url>` starts the server | The `caching-proxy` command, installed with `pip install .`. |
| Requests are forwarded to the origin and returned with headers | Every method and header is relayed, minus hop-by-hop headers; redirects within the origin are followed. |
| `X-Cache: MISS` from the origin, `X-Cache: HIT` from the cache | Set on every response. |
| A repeated request is answered from the cache | LRU cache keyed on path, query and accepted encoding. |
| `caching-proxy --clear-cache` clears the cache | Empties a running proxy and the cache file. |

## Architecture

```mermaid
flowchart LR
    C[Client] --> MW[request ID, metrics<br/>and tracing middleware] --> H[handle_proxy]
    H --> R{Cacheable<br/>request?}
    R -->|no| F[Stream to and from origin] --> B[X-Cache: BYPASS]
    F -->|2xx/3xx write| INV[Invalidate URL]
    R -->|yes| L{Fresh entry?}
    L -->|yes| HIT[X-Cache: HIT]
    L -->|expired, has validators| RV[Revalidate: 304 reuses body]
    L -->|no| S[Shared fetch<br/>one per key]
    RV --> O[(Origin)]
    S --> O
    S -->|storable| M[ResponseCache<br/>LRU, TTL, byte limit]
    S -->|too large| ST[Stream, don't store]
    S --> MISS[X-Cache: MISS]
    M <-->|load on start,<br/>save in the background| J[(cache_data.json)]
```

| Module | Responsibility |
| --- | --- |
| [`config.py`](caching_proxy/config.py) | `ProxyConfig`, a frozen dataclass that validates every setting. |
| [`cache.py`](caching_proxy/cache.py) | `ResponseCache`: LRU with per-entry expiry, entry and byte limits, generations for safe invalidation, encoding variants. |
| [`headers.py`](caching_proxy/headers.py) | Pure HTTP rules: hop-by-hop filtering, `Cache-Control` parsing, freshness and age, cacheability, conditional requests, `Cache-Status`. |
| [`server.py`](caching_proxy/server.py) | The aiohttp application: forwarding, streaming, coalescing, revalidation, invalidation, lifecycle and admin endpoints. |
| [`storage.py`](caching_proxy/storage.py) | `JsonFileStore`: a versioned JSON Lines file, one base64-encoded entry per line, written atomically. |
| [`metrics.py`](caching_proxy/metrics.py) | Counters and histograms in Prometheus text format, with no dependency. |
| [`logs.py`](caching_proxy/logs.py), [`redaction.py`](caching_proxy/redaction.py) | Request IDs, JSON logs and query-string redaction. |
| [`tracing.py`](caching_proxy/tracing.py) | Optional OpenTelemetry spans and context propagation. |
| [`cli.py`](caching_proxy/cli.py), [`client.py`](caching_proxy/client.py) | The `caching-proxy` and `caching-proxy-client` commands. |

The reasoning behind the main choices is in [docs/adr](docs/adr): why the cache is process-local,
how coalescing works, why encodings are relayed untouched, and which redirects are followed.

## Observability

- **Metrics** at `/__proxy/metrics`: `request_duration_seconds` and
  `upstream_request_duration_seconds` histograms, `responses_total` by cache result and status
  class, `response_bytes_total` and `upstream_response_bytes_total`, upstream timeouts (waiting
  for headers or partway through a body) and errors, responses cut short after their headers
  were sent (`incomplete_responses_total` by cause: origin timeout, origin error, client gone),
  redirects followed or refused, the buffering budget's use and overflows,
  plus every cache counter (hits, misses, evictions, invalidations, revalidations, stale hits,
  coalesced requests, persistence failures) and gauges for entries and bytes. Labels only take
  values from small fixed sets, never paths or client addresses.
- **Dashboard and alerts** in [`deploy/`](deploy): a Grafana dashboard and Prometheus rules for
  origin errors, a low hit ratio, failing persistence and a full cache.
- **Logs**: one access line per request with the cache result and duration, in text or JSON
  (`--log-format json`), every line tagged with the request ID. Query-string values are always
  redacted.
- **Request IDs**: the client's `X-Request-ID` if it is safe, otherwise a new one, returned to the
  client and forwarded to the origin.
- **Tracing**: with `--otel`, a server span per request and a client span per origin call, with
  `traceparent` propagated both ways. The client span ends when the origin's headers arrive; the
  server span covers the whole body and records `caching_proxy.stream_outcome` when a streamed
  body is cut short.

## Limitations

- Byte ranges are forwarded to the origin rather than served from the cache.
- The cache lives in one process. Several instances each keep their own, and an invalidation
  reaches only the instance that saw the write.
- Responses that vary on request headers other than `Accept-Encoding` are not cached.
- The `max-stale` request directive is ignored, which errs on the side of fresher responses.
- WebSocket upgrades are not proxied.

## Development

```bash
make install     # editable install with dev tools, plus pre-commit hooks
make check       # ruff, mypy --strict and pytest, the same as CI
make coverage    # tests with an HTML coverage report
make bench       # the benchmark, against a local origin
make run         # start the proxy against https://dummyjson.com
```

The suite has more than 340 tests: unit tests for the cache, header rules, storage, metrics,
logging, tracing, config and CLI, and end-to-end tests that run a real origin and a real proxy,
covering isolation, invalidation races, revalidation, streaming, failures, persistence and the
roadmap.sh requirements.

```text
caching_proxy/      the package
tests/              unit and end-to-end tests
bench/              the benchmark and its test origin
deploy/             Prometheus, Grafana and Docker Compose
docs/               cache semantics, decision records, benchmark results
proxy_server.py     backwards-compatible entry point for the server
proxy_client.py     backwards-compatible entry point for the client
```

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and
[CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE) © Munashe Njanji
