# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.0.0] - 2026-12-19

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

## [0.1.0] - 2024-09-12

- First version: an aiohttp proxy that cached `200` responses by path in a JSON file, and a
  client that requested six fixed endpoints.

