# ADR 0002: Coalesce concurrent misses with a shielded shared task

- Status: accepted
- Date: 2026-12-20

## Context

When a popular entry expires, every client that asks for it before it is refetched misses at the
same moment. Without coordination each of them goes to the origin (a cache stampede), which is
exactly when the origin can least afford it.

## Decision

The first miss for a key starts the origin fetch as its own `asyncio.Task`, registered in an
in-flight table. Later misses for the same key await that task through `asyncio.shield`. The task
fetches, decides cacheability and stores the result once.

## Reasons

- **One origin request per key**, however many clients wait. The benchmark sends 100 simultaneous
  requests for one uncached URL and the origin sees one.
- **A separate task, not the first client's coroutine.** If the fetch ran inside the first client's
  handler, that client disconnecting would cancel it for everyone. As its own task, shielded from
  each waiter's cancellation, it finishes regardless.
- **Storing inside the task** means the response is stored once, not once per waiter.

## Consequences

- Waiters share one response, so it must be shareable. If the response turns out not to be
  storable (it sets a cookie, varies on a header, is too large to buffer and fan out), each waiter
  fetches its own copy instead of receiving someone else's.
- An invalidation removes the key from the in-flight table: later requests start a fresh fetch,
  and a generation check stops the old one from storing its result.
- A response too large to buffer comes back as an open stream meant for the first client only; if
  that client has gone, the stream is closed rather than leaked.
