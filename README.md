# Caching Proxy

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiohttp](https://img.shields.io/badge/built%20with-aiohttp-2C5BB4)](https://docs.aiohttp.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-strict-1f5082)](https://mypy-lang.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![roadmap.sh project](https://img.shields.io/badge/roadmap.sh-caching%20server-black)](https://roadmap.sh/projects/caching-server)

An asynchronous HTTP caching proxy written in Python with [aiohttp](https://docs.aiohttp.org/).
Put it in front of any HTTP API and repeated requests are answered from memory instead of
travelling to the origin again.

```console
$ caching-proxy --port 3000 --origin https://dummyjson.com

$ curl -si http://localhost:3000/products | grep -i x-cache
X-Cache: MISS
$ curl -si http://localhost:3000/products | grep -i x-cache
X-Cache: HIT
```

It started as my solution to the [roadmap.sh Caching Proxy project](https://roadmap.sh/projects/caching-server)
and has since been hardened into something closer to what you would run for real: bounded memory,
correct HTTP semantics, protection against cache stampedes, observability, tests and a container image.

## Features

- **`X-Cache: HIT | MISS | BYPASS`** on every response, plus standard `Age` and `Via` headers.
- **LRU eviction with per-entry TTLs**, so memory stays bounded and stale data expires.
- **Respects HTTP caching rules**: honours `Cache-Control` (`no-store`, `no-cache`, `private`,
  `max-age`, `s-maxage`), never shares responses that set cookies or vary on request headers, and
  passes authenticated requests straight through.
- **Request coalescing**: a burst of identical misses becomes a single origin request.
- **Correct proxying**: forwards every HTTP method, keeps query strings in the cache key, relays
  binary bodies byte for byte, strips hop-by-hop headers and adds `X-Forwarded-*`.
- **Survives restarts**: the cache is saved atomically to a JSON file and reloaded on start-up.
- **Admin endpoints** for health checks, live statistics and purging.
- **Graceful failure**: `502` when the origin is unreachable and `504` when it is too slow.
- **Configurable by flags or environment variables**, and shipped as a non-root Docker image.
- **Tested end to end** against a real local origin server, linted with Ruff and type-checked with
  mypy in strict mode.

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
docker run --rm -p 3000:3000 -e CACHING_PROXY_ORIGIN=https://dummyjson.com caching-proxy
```

Mount a volume on `/data` to keep the cache between container restarts.

## Usage

```text
caching-proxy --origin URL [--port 3000] [options]
caching-proxy --clear-cache [--cache-file PATH]
```

| Flag | Environment variable | Default | What it does |
| --- | --- | --- | --- |
| `--origin` | `CACHING_PROXY_ORIGIN` | (required) | Server to forward requests to. May include a base path, e.g. `https://api.example.com/v1`. |
| `--port` | `CACHING_PROXY_PORT` | `3000` | Port to listen on. |
| `--host` | `CACHING_PROXY_HOST` | `127.0.0.1` | Interface to bind. Use `0.0.0.0` to accept outside connections. |
| `--ttl` | `CACHING_PROXY_TTL` | `300` | Seconds a response stays fresh when the origin does not say. |
| `--max-entries` | `CACHING_PROXY_MAX_ENTRIES` | `1024` | Responses kept before the least recently used is evicted. |
| `--max-body-bytes` | `CACHING_PROXY_MAX_BODY_BYTES` | `10485760` | Larger responses are served but not cached. |
| `--cache-file` | `CACHING_PROXY_CACHE_FILE` | `cache_data.json` | Where the cache is saved between runs. |
| `--no-persist` | `CACHING_PROXY_NO_PERSIST` | off | Keep the cache in memory only. |
| `--flush-interval` | `CACHING_PROXY_FLUSH_INTERVAL` | `30` | Seconds between background saves. |
| `--upstream-timeout` | `CACHING_PROXY_UPSTREAM_TIMEOUT` | `30` | Seconds allowed per origin request before answering `504`. |
| `--ignore-cache-control` | `CACHING_PROXY_IGNORE_CACHE_CONTROL` | off | Cache every `200` for `--ttl`, whatever the origin's headers say. |
| `--admin-prefix` | `CACHING_PROXY_ADMIN_PREFIX` | `/__proxy` | Path prefix of the admin endpoints. |
| `--log-level` | `CACHING_PROXY_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `--log-file` | `CACHING_PROXY_LOG_FILE` | none | Also write logs to this file. |
| `--clear-cache` | | | Empty the cache file and exit. |

Flags take precedence over environment variables. Run `caching-proxy --help` for the full text.

### Clearing the cache

```bash
caching-proxy --clear-cache                                        # empties cache_data.json and exits
curl -X DELETE http://localhost:3000/__proxy/cache                 # clears a running proxy
curl -X DELETE "http://localhost:3000/__proxy/cache?key=/products" # drops one entry
```

Use the `DELETE` endpoint while the proxy is running: a running proxy keeps its cache in memory and
would write it back to the file on its next save.

### Admin endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /__proxy/health` | Liveness check for load balancers and the Docker `HEALTHCHECK`. |
| `GET /__proxy/stats` | Entries, hits, misses, hit ratio, evictions, coalesced and bypassed requests, origin errors. |
| `DELETE /__proxy/cache` | Purge everything, or one entry with `?key=/path?query`. |

`GET /__proxy/stats` returns JSON shaped like this:

```json
{
  "version": "1.0.0",
  "origin": "https://dummyjson.com",
  "uptime_seconds": 42.0,
  "cache": {"entries": 3, "max_entries": 1024, "default_ttl": 300.0, "hits": 3, "misses": 3,
            "stores": 3, "evictions": 0, "expirations": 0, "hit_ratio": 0.5},
  "requests": {"coalesced": 0, "bypassed": 0, "upstream_errors": 0, "in_flight": 0},
  "persistence": {"file": "cache_data.json", "unsaved_changes": true}
}
```

## How it decides what to cache

| Situation | Result |
| --- | --- |
| `GET`, stored copy is fresh | Served from memory, `X-Cache: HIT` with `Age`. |
| `HEAD` | Answered from the `GET` entry; a miss fetches with `GET` so the body can be stored. |
| `POST`, `PUT`, `PATCH`, `DELETE`, ... | Forwarded untouched, `X-Cache: BYPASS`. |
| Request has `Authorization` or `Cookie` | Forwarded, never cached (`BYPASS`), so one user's data is never served to another. |
| Request has `Cache-Control: no-store` | `BYPASS`. |
| Request has `Cache-Control: no-cache` or `Pragma: no-cache` | Refetched from the origin; the fresh copy replaces the stored one. |
| Origin status other than `200` | Relayed, not cached. Redirects are passed back, not followed. |
| Origin sends `no-store`, `no-cache` or `private` | Relayed, not cached. |
| Origin sends `s-maxage` or `max-age` | Cached for that long (`s-maxage` wins; `0` means do not cache). |
| Origin sends `Set-Cookie`, or `Vary` on anything but `Accept-Encoding` | Relayed, not cached. |
| Body larger than `--max-body-bytes` | Relayed, not cached. |
| Otherwise | Cached for `--ttl` seconds. |

The cache key is the request path plus its query string, exactly as the client sent them, so
`/products?page=1` and `/products?page=2` are separate entries.

## Architecture

```mermaid
flowchart LR
    C[Client] -->|HTTP| H[handle_proxy]
    H --> R{Cacheable<br/>request?}
    R -->|no: other method,<br/>credentials, no-store| F[Forward to origin] --> B[X-Cache: BYPASS]
    R -->|yes| L{Fresh entry<br/>in cache?}
    L -->|yes| HIT[X-Cache: HIT]
    L -->|no| S[Shared fetch<br/>one per URL]
    S --> O[(Origin)]
    S -->|response rules allow| M[ResponseCache<br/>LRU + TTL]
    S --> MISS[X-Cache: MISS]
    M <-->|load on start,<br/>save periodically and on exit| J[(cache_data.json)]
```

| Module | Responsibility |
| --- | --- |
| [`config.py`](caching_proxy/config.py) | `ProxyConfig`, a frozen dataclass that validates every setting. |
| [`cache.py`](caching_proxy/cache.py) | `ResponseCache`: an `OrderedDict`-backed LRU with per-entry expiry, statistics and dirty tracking. |
| [`storage.py`](caching_proxy/storage.py) | `JsonFileStore`: versioned, base64-encoded JSON written atomically through a temporary file. |
| [`headers.py`](caching_proxy/headers.py) | Pure functions for hop-by-hop filtering, `Cache-Control` parsing and cacheability. |
| [`server.py`](caching_proxy/server.py) | The aiohttp application: forwarding, request coalescing, lifecycle and admin endpoints. |
| [`cli.py`](caching_proxy/cli.py) | The `caching-proxy` command and its environment variable defaults. |
| [`client.py`](caching_proxy/client.py) | The `caching-proxy-client` demo and load tool. |

### Request coalescing

Without coalescing, a popular URL expiring under load sends every waiting client to the origin at
once (a "cache stampede"). Here the first miss starts one background fetch and later misses for the
same URL wait for it:

```mermaid
sequenceDiagram
    participant A as Client A
    participant B as Client B
    participant P as Proxy
    participant O as Origin
    A->>P: GET /products
    P->>O: GET /products (shared task)
    B->>P: GET /products
    Note over P: B joins A's in-flight fetch
    O-->>P: 200 OK
    P-->>A: 200, X-Cache: MISS
    P-->>B: 200, X-Cache: MISS
```

The shared fetch runs as its own task behind `asyncio.shield`, so one client disconnecting does not
cancel it for the others. If the response turns out not to be shareable (for example it sets a
cookie), each waiting client fetches its own copy.

### Design decisions

- **One event loop, no locks.** Every cache operation is synchronous and runs on the loop, so no two
  coroutines can interleave inside it. That keeps the cache a plain `OrderedDict`.
- **Persistence off the hot path.** The first version rewrote the whole file on every request. Now a
  background task saves every `--flush-interval` seconds, and on shutdown, only when something
  changed. File I/O runs in a worker thread so it never blocks requests.
- **Atomic writes.** Data goes to a temporary file that replaces the real one with `os.replace`, so
  a crash leaves the previous cache intact rather than a truncated file. A corrupt or old-format
  file is logged and ignored instead of stopping start-up.
- **Bytes, not text.** Bodies are stored as bytes (base64 in the file). Decoding them as text, as
  the first version did, corrupted images and other binary responses.
- **Decompress once.** aiohttp decompresses origin responses, so the proxy drops
  `Content-Encoding` and `Content-Length` and lets the server recompute the length. Forwarding the
  original `Content-Encoding: gzip` with an already-decoded body breaks clients.
- **Safe defaults.** It binds to `127.0.0.1` unless told otherwise, verifies TLS, never caches
  credentialed requests, and runs as a non-root user in Docker.

### Limitations

- Responses are buffered in full before being relayed, so it is not suited to streaming or very
  large downloads (they are still relayed, just not streamed).
- The cache is local to one process. Several instances would each keep their own; a shared store
  such as Redis would be the next step.
- Stale entries are refetched rather than revalidated with `ETag` or `Last-Modified`.
- WebSocket upgrades are not proxied.

## Development

```bash
make install     # editable install with dev tools, plus pre-commit hooks
make check       # ruff, mypy --strict and pytest, the same as CI
make coverage    # tests with an HTML coverage report
make run         # start the proxy against https://dummyjson.com
```

The tests in [`tests/`](tests) are split into fast unit tests for the cache, storage, header rules,
config and CLI, and end-to-end tests that start a real origin server and a real proxy in front of
it, covering hits and misses, expiry, eviction, coalescing, compression, binary bodies, failures and
persistence across restarts.

```text
caching_proxy/      the package
tests/              unit and end-to-end tests
proxy_server.py     backwards-compatible entry point for the server
proxy_client.py     backwards-compatible entry point for the client
Dockerfile          multi-stage, non-root image
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and [CHANGELOG.md](CHANGELOG.md) for what
changed between versions.

## License

[MIT](LICENSE) © Munashe Njanji
