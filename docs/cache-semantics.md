# Cache semantics

This document says exactly what the proxy does with each part of HTTP caching: what it implements,
what it deliberately bypasses and what it does not support. References are to
[RFC 9111 (HTTP Caching)](https://www.rfc-editor.org/rfc/rfc9111) and
[RFC 9110 (HTTP Semantics)](https://www.rfc-editor.org/rfc/rfc9110). The behaviour described here is
covered by the tests in [`tests/`](../tests).

The proxy is a **shared cache** in RFC 9111 terms: one stored response can be served to many
clients, so it is stricter than a browser's private cache.

## The cache key

A stored response is identified by:

1. the request target exactly as the client sent it: path plus query string, byte for byte, so
   `/products?page=1` and `/products?page=2` are different entries; and
2. the client's `Accept-Encoding`, normalised to the set of known codings it accepts (`br`,
   `deflate`, `gzip`, `zstd`). `gzip, deflate` and `deflate;q=0.8, gzip` share an entry; a client
   that accepts no compression gets the identity entry. Elements with a malformed weight
   (`q=1.5`, `q=abc`) are ignored, and a coding listed twice with conflicting weights is refused.

A client that refuses the uncompressed form (`identity;q=0`, or `*;q=0` without listing
`identity`) can't be served from these variants, because the variant for "no known coding"
is the uncompressed one. Its request bypasses the cache and is forwarded with its own
`Accept-Encoding`, so the origin can negotiate (or answer `406`) itself.

Every encoding variant of a URL is invalidated together.

## Requests

| Request | What happens | `X-Cache` |
| --- | --- | --- |
| `GET` or `HEAD` with nothing below | Looked up; answered from the cache if fresh, otherwise fetched (and stored if allowed). `HEAD` uses the `GET` entry. | `HIT` / `MISS` |
| `POST`, `PUT`, `PATCH`, `DELETE`, ... | Forwarded with its body streamed. A 2xx or 3xx response invalidates the URL (see below). | `BYPASS` |
| `Authorization` or `Cookie` header | Forwarded, never cached, so one user's response is never served to another. | `BYPASS` |
| `Cache-Control: no-store` | Forwarded, not stored. | `BYPASS` |
| `Range`, `If-Range`, `If-Match`, `If-Unmodified-Since` | Forwarded untouched. Byte ranges and these preconditions are not evaluated against stored responses. | `BYPASS` |
| `GET` with a body | Forwarded with the body. A body is not part of the key, so caching would mix different requests. | `BYPASS` |
| `Cache-Control: no-cache` or `Pragma: no-cache` | The stored response is not used without the origin's confirmation: the proxy revalidates it (or fetches it). | `HIT` after a 304, else `MISS` |
| `Cache-Control: max-age=N` | A stored response older than N seconds is not used for this request; it stays stored for others. | `MISS` |
| `Cache-Control: min-fresh=N` | A stored response with less than N seconds of freshness left is not used for this request; the proxy fetches a new one. | `MISS` |
| `Cache-Control: only-if-cached` | Answered from the cache, or with `504` without contacting the origin (RFC 9111 5.2.1.7). This is checked before anything else, so a request that could never use the cache (credentials, a range, a body, another method) also gets `504`. | `HIT` / `MISS` |
| `If-None-Match`, `If-Modified-Since` | Evaluated by the proxy against the stored (or just fetched) response: a match gets `304 Not Modified` with no body. These headers are not forwarded on cacheable requests, so the cache always receives a full response. | `HIT` / `MISS` |

**Not supported:** `max-stale` is ignored. That is the safe direction: it would only allow the
proxy to serve something older than it otherwise would.

## Responses

### What may be stored

A response is stored only if all of these hold:

- the status is `200`;
- it does not carry `Cache-Control: no-store` or `private`;
- it does not set a cookie (`Set-Cookie`);
- it does not vary on any request header other than `Accept-Encoding` (`Vary: *` included);
- it is not already stale on arrival;
- its body fits in `--max-body-bytes`, and it fits in the whole cache (`--max-cache-bytes`);
- it could be read into memory within `--max-buffered-bytes`, the budget shared by all responses
  being read from the origin at that moment. A response that would exceed it is streamed to its
  client and not stored, so a burst of large misses can't take memory beyond the budget.

`--ignore-cache-control` replaces the origin's *freshness* directives with `--ttl`, but never
overrides the rules above: `no-store`, `private`, `Set-Cookie` and `Vary` always win.

Redirects (`301`, `302`, `303`, `307`, `308`) of `GET` and `HEAD` requests are followed when they
stay on the origin (same scheme, host and port, or the `http` to `https` upgrade of the same
host), and the final response is stored under the URL the client asked for. Redirects to hosts
listed with `--allow-redirect-host` are followed too, without the client's `Authorization`,
`Cookie` or other non-standard headers. Every other redirect, redirects of other methods, and the
last one after ten hops are passed back to the client. `--no-follow-redirects` passes them all
back. See [ADR 0004](adr/0004-same-origin-redirects.md).

### How long it stays fresh

The freshness lifetime is the first of (RFC 9111 4.2.1):

1. `s-maxage`
2. `max-age`
3. `Expires` minus `Date` (an invalid `Expires` means already expired)
4. `--ttl` (a heuristic default)

`Cache-Control: no-cache` on a response means it may not be reused without revalidation, so it is
not stored (unless `--ignore-cache-control` is set).

The response's **age** counts from when it was generated, not when the proxy received it
(RFC 9111 4.2.3): the larger of the age implied by `Date` and the `Age` header plus the request's
round trip. A `max-age=60` response that arrives with `Age: 50` is fresh for about 10 more seconds,
and the miss that stores it, and every hit after, reports that corrected age (`Age: 50` and up).
The age survives a restart because the cache file stores when the
response was generated.

### After it goes stale

| Situation | What happens |
| --- | --- |
| The stored response has an `ETag` or `Last-Modified` | Kept for up to a day (LRU eviction still applies). The next request revalidates it with `If-None-Match` / `If-Modified-Since`. On `304`, the stored body is reused, its headers are updated from the 304 (never the headers that describe the body), freshness is recalculated and the client gets a `200` with `X-Cache: HIT` and `Cache-Status: ...; fwd=stale; fwd-status=304`. On `200`, the new response replaces it. |
| No validators | Dropped, unless `--stale-if-error` keeps it. |
| `--stale-if-error N` and the origin times out, can't be reached or answers `5xx` | A response that went stale less than N seconds ago is served instead of the error (`X-Cache: HIT`, `Cache-Status: ...; fwd=stale`). Never for responses marked `must-revalidate`, `proxy-revalidate` or `s-maxage` (RFC 9111 4.2.4 and 5.2.2.10), and never to a client that sent `no-cache`. |

### Representations are never transformed

Bodies are relayed byte for byte, compressed or not, so `Cache-Control: no-transform` is always
respected. The origin's `Content-Length` is kept on streamed responses; for buffered ones the server
recomputes it from the same bytes.

### Streamed responses that fail partway

Once a streamed response's headers have gone out, its status can't change. If the origin stops
(times out or drops the connection) or the client leaves, the proxy closes the connection, so the
client sees a short body rather than one that looks complete, and records the cause in
`caching_proxy_incomplete_responses_total{reason}`, the JSON access log's `stream` field and the
request's trace span.

## Invalidation

| Event | Effect |
| --- | --- |
| A `2xx`/`3xx` response to `POST`, `PUT`, `PATCH`, `DELETE` or any other unsafe method | The target URL is invalidated, plus the `Location` and `Content-Location` of the response when they point at the same origin (RFC 9111 4.4). A `4xx`/`5xx` invalidates nothing. |
| A refresh (`no-cache`, or `max-age` too old) whose new response can't be stored | The old entry is removed, so the next client doesn't receive it as fresh. A `5xx` keeps it, as a failure rather than a new representation. |
| `DELETE /__proxy/cache?key=/path` | That URL, every encoding variant. |
| `DELETE /__proxy/cache?prefix=/path` | The path, its query variants and everything beneath it: `/products` matches `/products/42` but not `/products-old`. |
| `DELETE /__proxy/cache` or `caching-proxy --clear-cache` | Everything, in the running proxy and the cache file. |

Every invalidation increments a generation counter. A fetch records the counter before it goes to
the origin and may not store its result if the key was invalidated meanwhile, so a slow response
that started before an update or a purge can't put stale data back. Invalidation also detaches the
in-flight fetch, so later requests start a fresh one.

## Concurrency

Simultaneous misses for the same key share one origin fetch (request coalescing). The fetch runs as
its own task behind `asyncio.shield`: a waiting client that disconnects does not cancel it for the
others. If the shared response turns out not to be storable, or is too large to buffer, each waiting
client fetches its own copy. See [ADR 0002](adr/0002-request-coalescing-with-shared-tasks.md).

## Headers the proxy adds

| Header | Where | Meaning |
| --- | --- | --- |
| `X-Cache` | responses | `HIT`, `MISS` or `BYPASS`, as the roadmap.sh brief asks. |
| `Cache-Status` | responses | RFC 9211 detail: `hit`, `fwd=miss\|request\|stale\|method\|bypass`, `fwd-status=304`, `ttl=`, `stored`, `collapsed`, `detail=only-if-cached`. |
| `Age` | hits, and misses that were stored | Seconds since the response was generated, upstream age included. |
| `Via` | both directions | `1.1 caching-proxy/<version>`, appended to any existing value. |
| `X-Request-ID` | both directions | The client's ID if it sent a safe one, otherwise a new one. |
| `X-Forwarded-For`, `-Host`, `-Proto` | requests to the origin | The client address (appended), the host it asked for and the scheme. |
| `Accept-Encoding` | requests to the origin | The normalised value, `identity` when the client accepts no compression; the client's own value when it refuses identity. |

Hop-by-hop headers (`Connection` and anything it lists, `Keep-Alive`, `TE`, `Trailer`,
`Transfer-Encoding`, `Upgrade`, `Proxy-*`) are never forwarded in either direction, and the shared
upstream session keeps no cookies of its own.

## Not supported

- Serving byte ranges (`206 Partial Content`) from stored responses: range requests bypass the
  cache.
- The `max-stale` request directive, which is ignored (stale responses are only served under
  `--stale-if-error`).
- Varying on request headers other than `Accept-Encoding`: such responses are not stored.
- A cache shared between processes or machines: each process has its own (see
  [ADR 0001](adr/0001-process-local-cache.md)).
- WebSocket upgrades.
