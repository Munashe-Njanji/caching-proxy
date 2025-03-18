# ADR 0001: Keep the cache in process memory, persisted to one JSON file

- Status: accepted
- Date: 2026-12-20

## Context

The proxy needs somewhere to keep responses. The options were process memory, an embedded store
(SQLite), or a shared external store (Redis, Memcached).

## Decision

Keep responses in an in-process `OrderedDict` (LRU order) bounded by entry count and total bytes,
and persist it to a single JSON file, written atomically and in the background.

## Reasons

- **Latency.** A hit is a dictionary lookup on the event loop: no serialisation, no network round
  trip. The benchmark's warm 1 KiB median is about 2.4 ms end to end, most of it HTTP handling.
- **No locks.** Every cache operation is synchronous and runs on the one event loop, so coroutines
  can't interleave inside it. Correctness under concurrency comes from structure, not locking.
- **Operational simplicity.** One process, no extra service to run, secure or monitor.
- **Restarts are survivable.** The JSON file brings the cache back warm, with ages intact.

## Consequences

- Several proxy processes each keep their own cache: hit ratios drop and invalidation reaches only
  the process that saw the write. A shared store is the natural next step when that matters, and
  `ResponseCache` is the seam where it would go.
- Memory is the limit on cache size. `--max-cache-bytes` and streaming of large bodies keep it
  bounded.
- Only one process may use a given cache file; saves from two would overwrite each other.
- JSON with base64 bodies is larger and slower to load than a binary format, which is acceptable at
  the sizes a single process holds and keeps the file inspectable.
