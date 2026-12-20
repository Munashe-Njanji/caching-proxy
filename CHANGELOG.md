# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [3.0.0] - 2026-12-20

A correctness and release-hardening release, from a second review of 2.0.0. Two defaults change
for safety (redirects and open admin endpoints), hence the major version. The roadmap.sh
interface is unchanged.

### Changed (breaking)

- Redirects are followed only within the origin (including the `http` to `https` upgrade of the
  same host), and only for `GET` and `HEAD` without a body. Other hosts need
  `--allow-redirect-host` and never receive the client's `Authorization`, `Cookie` or custom
  headers. Every other redirect is passed back to the client.
- The proxy refuses to start on a non-loopback interface without an admin token, unless
  `--allow-unauthenticated-admin` is given. The health check stays public.
- `caching_proxy_upstream_timeouts_total` has a `phase` label (`headers` or `body`).

### Changed

- The cache file is JSON Lines (format version 2), saved and loaded one entry at a time, so a
  save no longer needs a second encoded copy of the whole cache in memory. Version 1 files still
  load, and a damaged line is skipped instead of discarding the file.

### Added

- `min-fresh` request directive.
- `--max-buffered-bytes`: a memory budget shared by every response being read from the origin;
  responses beyond it are streamed instead of cached.
- `--shutdown-timeout` for running requests and origin fetches on shutdown.
- `caching_proxy_incomplete_responses_total{reason}`, a `stream` field in JSON access logs and a
  `caching_proxy.stream_outcome` span attribute for responses cut short after their headers.
- `caching_proxy_upstream_redirects_total{outcome}`, buffering gauges and
  `caching_proxy_buffer_overflows_total`.
- A dependency audit job and an SBOM for the Docker image in CI.
- Benchmarks repeated three times (medians reported), plus large concurrent misses and
  persistence.
- ADR 0004 on the redirect policy.

### Fixed

- `Cache-Control: only-if-cached` was ignored on requests that bypass the cache (credentials,
  ranges, preconditions, GET bodies); they now get `504` without contacting the origin.
- `If-None-Match: *` now matches a response without an `ETag`, and quoted tags containing commas
  are parsed correctly.
- `Accept-Encoding: identity;q=0` was forwarded as `Accept-Encoding: identity`; such requests now
  bypass the cache with the client's own header. Malformed weights are ignored.
- Entries loaded from 1.x cache files derive `allow_stale` from their headers instead of
  defaulting to allowed, so `must-revalidate` survives an upgrade.
- A prefix purge no longer stops unrelated in-flight fetches from being cached.
- A streamed chunked response cut short by the origin ended with the final chunk, so clients took
  it for complete; the connection is now closed instead.
- Fetches detached by an invalidation are now tracked and stopped on shutdown.
- The first miss reports the corrected `Age` that later hits continue from.
- Buffered trace spans are flushed when the proxy stops.
- The benchmark's test origin rebuilt every body on each request, which made it the bottleneck
  in 2.0.0's large-body results.

### Security

- The Compose monitoring stack publishes its ports on `127.0.0.1` only.

## [2.0.0] - 2025-03-21

A hardening release that makes the proxy safe to run as a shared cache, follows RFC 9111 more
closely, bounds memory, and adds full observability. The roadmap.sh interface is unchanged:
`caching-proxy --port <number> --origin <url>`, `X-Cache: HIT/MISS` and `--clear-cache` behave
as before.

### Added

- Successful `POST`, `PUT`, `PATCH` and `DELETE` responses invalidate the URL and its `Location`,
  and a generation check stops in-flight fetches from storing data the write made stale.
- Revalidation of expired entries with `If-None-Match` / `If-Modified-Since`; a `304` reuses the
  stored body and merges the new headers.
- Freshness from `s-maxage`, `max-age`, `Expires` and `Date`, and `Age` that includes upstream age.
- Client `max-age` and `only-if-cached` request directives (`504` when nothing is cached).
- `--max-cache-bytes` limit on total cached memory, alongside `--max-entries`.
- Responses larger than `--max-body-bytes` are streamed instead of buffered.
- `--upstream-connections` cap on concurrent origin connections.
- `--admin-token` bearer token for every admin endpoint except health.
- Request IDs (`X-Request-ID`) passed to the origin and back, and `--log-format json`.
- Prometheus histograms for request and origin latency, response and origin byte counters,
  responses by cache result and status class, timeouts, revalidations and persistence failures.
- Optional OpenTelemetry tracing with `--otel` and the `otel` extra.
- One cache entry per accepted encoding, so compressed and plain clients are both served.
- Docker Compose stack with Prometheus, alert rules and a Grafana dashboard.
- A benchmark with its own test origin, and measured results in `docs/benchmarks.md`.
- `docs/cache-semantics.md`, architecture decision records and a security policy.

### Changed

- **Breaking:** `--ignore-cache-control` only replaces freshness; `no-store`, `private`,
  `Set-Cookie` and `Vary` are always respected.
- **Breaking:** response bodies and `Content-Encoding` are relayed untouched instead of being
  decompressed.
- **Breaking:** `--upstream-timeout` limits connecting and each wait for data, not the whole
  response, so long downloads can finish.
- **Breaking:** `DELETE /__proxy/cache?prefix=` matches whole path segments, so `/api` no longer
  removes `/apiary`.
- **Breaking:** the `caching_proxy_info` metric carries only a `version` label.
- Range requests, `If-Match`, `If-Unmodified-Since` and GET requests with a body bypass the cache.
- Admin responses send `Cache-Control: no-store`, and unknown admin paths return `404`.
- The Docker health check follows a custom port and admin prefix.

### Fixed

- Cookies set by the origin were kept in the upstream session and sent with later users'
  requests; the session now keeps no cookies.
- A refresh that came back uncacheable left the old entry in place; it is now removed.
- Background saves and the shutdown save could run at the same time; saves are now serialised.

### Security

- Query-string values are redacted from access logs and error messages.
- An origin URL with credentials, a query or a fragment is rejected at start-up.

## [1.1.0] - 2024-12-13

New features that extend the proxy without changing what the roadmap.sh brief asks for: the
command line, forwarding and the `X-Cache` header behave as before.

### Added

- `Cache-Status` header (RFC 9211) explaining each response: remaining freshness of a hit, whether
  a miss was stored or shared, and why a request skipped the cache.
- `304 Not Modified` for conditional requests (`If-None-Match`, `If-Modified-Since`) on hits and
  misses.
- `--stale-if-error SECONDS`: serve an expired copy when the origin times out, can't be reached or
  answers `5xx`. Off by default.
- `GET /__proxy/cache` lists cached entries; `DELETE /__proxy/cache?prefix=` purges a subtree.
- `GET /__proxy/metrics` in Prometheus text format.
- The access log shows the `X-Cache` result and time taken for each request.
- `--no-follow-redirects` to pass origin redirects back unchanged.
- A test suite that checks each roadmap.sh requirement.

### Fixed

- Origin redirects are followed again, so an `http://` origin that redirects to `https://` (as in
  the brief's `--origin http://dummyjson.com` example) is proxied and cached instead of sending
  the client away.
- `--clear-cache` now also empties a proxy that is already running, not just the cache file.

## [1.0.0] - 2024-11-13

A rewrite of the original script into a tested, installable package. The original
`proxy_server.py` and `proxy_client.py` commands still work.

### Added

- `X-Cache: HIT`, `MISS` or `BYPASS` on every response, plus `Age` and `Via`.
- LRU eviction (`--max-entries`) and per-entry expiry (`--ttl`).
- `Cache-Control`, `Set-Cookie` and `Vary` handling; credentialed requests are never cached.
- Request coalescing, so concurrent misses for one URL make a single origin request.
- Forwarding of every HTTP method, with `X-Forwarded-For`, `X-Forwarded-Host` and
  `X-Forwarded-Proto`.
- `/__proxy/health`, `/__proxy/stats` and `DELETE /__proxy/cache` admin endpoints.
- `caching-proxy` and `caching-proxy-client` commands, with `CACHING_PROXY_*` environment
  variables for every option.
- Unit and end-to-end tests, Ruff, strict mypy, GitHub Actions CI, a Docker image, a Makefile and
  pre-commit hooks.

### Fixed

- Query strings are now part of the cache key, so `/products?page=2` is no longer served page 1.
- `Content-Encoding` is no longer forwarded with an already-decompressed body.
- Binary responses are relayed and stored byte for byte instead of being decoded as text.
- `--clear-cache` no longer requires `--port` and `--origin`.
- The cache file is written atomically and in the background, instead of on every request.
- Origin failures return `502` or `504` instead of a `500` that exposed the exception text.
- The client verifies TLS certificates again.

### Removed

- Runtime artifacts (`proxy_server.log`, `cache_data.json`, a `.pyc` file) from version control.

## [0.1.0] - 2024-09-25

- First version: an aiohttp proxy that cached `200` responses by path in a JSON file, and a
  client that requested six fixed endpoints.

