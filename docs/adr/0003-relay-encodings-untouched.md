# ADR 0003: Relay content encodings untouched and cache one variant per encoding

- Status: accepted (supersedes decompressing responses, used up to 1.1.0)
- Date: 2026-12-20

## Context

aiohttp's client decompresses responses by default. Up to 1.1.0 the proxy relied on that, dropped
`Content-Encoding` and forwarded the plain body. That broke `Cache-Control: no-transform`, stored
compressed responses several times larger than necessary, and sent them to clients uncompressed.

## Decision

Turn automatic decompression off and relay bodies exactly as the origin encoded them. Because the
encoding depends on the client's `Accept-Encoding`, key the cache by URL plus the normalised set of
known codings the client accepts, and send that normalised value upstream so every stored body
matches its key.

## Reasons

- The proxy never transforms a representation, so `no-transform` holds by construction.
- Compressed bodies stay compressed in memory, on disk and on the wire.
- Normalising (`gzip, deflate` = `deflate;q=0.8, gzip`; unknown codings dropped) keeps the number of
  variants per URL small, typically one or two.

## Consequences

- A URL can have several entries; invalidation removes them all, and listings show each with its
  encoding.
- A client that accepts no compression is served the identity variant, fetched separately.
- Cache files from 1.x hold decompressed bodies keyed by bare URL, which is exactly the identity
  variant, so they keep working.
