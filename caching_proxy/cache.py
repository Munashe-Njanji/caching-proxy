"""In-memory response cache with LRU eviction and per-entry expiry."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

Clock = Callable[[], float]

#: An opaque value identifying the state of one key. A fetch records it before
#: going to the origin and passes it back to :meth:`ResponseCache.store`, which
#: refuses the write if the key was invalidated in the meantime.
Token = tuple[int, int, int]

#: Invalidated keys whose generation is remembered before the table is reset.
_MAX_TRACKED_GENERATIONS = 10_000

#: Prefix purges remembered before the list is reset.
_MAX_TRACKED_PURGES = 1_000

#: Separates a URL from its content-coding variant in a cache key. A raw
#: request target can never contain a space, so the two cannot be confused.
VARIANT_SEPARATOR = " ae="


def variant_key(target: str, encoding: str) -> str:
    """The cache key for ``target`` as stored for clients accepting ``encoding``.

    The uncompressed (identity) variant is keyed by the bare target.
    """
    return f"{target}{VARIANT_SEPARATOR}{encoding}" if encoding else target


def base_key(key: str) -> str:
    """The URL part of a cache key, shared by all of its encoding variants."""
    return key.partition(VARIANT_SEPARATOR)[0]


def under_path(key: str, prefix: str) -> bool:
    """Whether ``key`` is ``prefix`` itself or lies beneath it as a path.

    ``/products`` matches ``/products``, ``/products?page=2`` and
    ``/products/42``, but not ``/products-old`` or ``/products2``. A prefix
    ending in ``/`` matches only what is beneath it.

    >>> [under_path(k, "/products") for k in ("/products/42", "/products2")]
    [True, False]
    """
    url = base_key(key)
    if prefix.endswith("/"):
        return url.startswith(prefix)
    path = url.partition("?")[0]
    return path == prefix or path.startswith(prefix + "/")


@dataclass(frozen=True)
class CachedResponse:
    """A stored origin response.

    ``headers`` is a list of pairs rather than a dict because HTTP allows a
    header to appear more than once.
    """

    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes
    #: When the response was generated, as best we can tell: the time it was
    #: stored minus the age it already had on arrival.
    stored_at: float
    expires_at: float
    #: False when the origin forbade serving the response stale
    #: (``must-revalidate``, ``proxy-revalidate`` or ``s-maxage``).
    allow_stale: bool = True

    @property
    def size(self) -> int:
        """Approximate memory held by the entry: its body plus its headers."""
        return len(self.body) + sum(len(name) + len(value) for name, value in self.headers)

    def is_fresh(self, now: float) -> bool:
        return now < self.expires_at

    @property
    def validators(self) -> dict[str, str]:
        """``ETag`` and ``Last-Modified`` values, for revalidating with the origin."""
        found: dict[str, str] = {}
        for name, value in self.headers:
            lowered = name.lower()
            if lowered in {"etag", "last-modified"} and lowered not in found:
                found[lowered] = value
        return found

    def age(self, now: float) -> int:
        """Whole seconds since the response was stored, for the ``Age`` header."""
        return max(0, int(now - self.stored_at))

    def ttl_remaining(self, now: float) -> int:
        """Whole seconds until the response goes stale (0 once it has)."""
        return max(0, int(self.expires_at - now))


@dataclass
class CacheStats:
    """Counters describing how well the cache is doing."""

    hits: int = 0
    misses: int = 0
    stores: int = 0
    evictions: int = 0
    expirations: int = 0
    stale_hits: int = 0
    invalidations: int = 0
    discarded_stores: int = 0

    @property
    def hit_ratio(self) -> float:
        lookups = self.hits + self.misses
        return self.hits / lookups if lookups else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "stores": self.stores,
            "evictions": self.evictions,
            "expirations": self.expirations,
            "stale_hits": self.stale_hits,
            "invalidations": self.invalidations,
            "discarded_stores": self.discarded_stores,
            "hit_ratio": round(self.hit_ratio, 4),
        }


@dataclass
class ResponseCache:
    """A bounded least-recently-used cache of :class:`CachedResponse` objects.

    The cache is not thread-safe. It is designed to be used from a single
    asyncio event loop, where no two coroutines can touch it at once.

    Args:
        max_entries: Most responses kept before the least recently used one
            is evicted.
        max_bytes: Most bytes of bodies and headers kept, across all entries.
            The least recently used entries are evicted until both limits
            hold, and a single response larger than this is not stored.
        default_ttl: Freshness lifetime used by :meth:`store` when the caller
            does not pass one.
        clock: Returns the current time in seconds. Injected so tests can
            move time forward without sleeping.
        stale_window: Seconds a response is kept after it goes stale, so it
            can still be served by :meth:`get_stale` if the origin fails.
        revalidate_window: Seconds an expired response that has an ``ETag``
            or ``Last-Modified`` is kept, so the next request can revalidate
            it with the origin instead of downloading it again. Least recently
            used eviction still applies.
    """

    max_entries: int = 1024
    max_bytes: int = 256 * 1024 * 1024
    default_ttl: float = 300.0
    clock: Clock = time.time
    stale_window: float = 0.0
    revalidate_window: float = 86_400.0
    stats: CacheStats = field(default_factory=CacheStats)
    _entries: OrderedDict[str, CachedResponse] = field(default_factory=OrderedDict, repr=False)
    _bytes: int = field(default=0, repr=False)
    _version: int = field(default=0, repr=False)
    _generations: dict[str, int] = field(default_factory=dict, repr=False)
    _epoch: int = field(default=0, repr=False)
    #: (sequence number, prefix) of each prefix purge since the epoch began.
    _purges: list[tuple[int, str]] = field(default_factory=list, repr=False)
    _purge_seq: int = field(default=0, repr=False)
    _saved_version: int = field(default=0, repr=False)

    def __post_init__(self) -> None:
        if self.max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        if self.max_bytes < 1:
            raise ValueError("max_bytes must be at least 1")
        if self.default_ttl <= 0:
            raise ValueError("default_ttl must be positive")
        if self.stale_window < 0:
            raise ValueError("stale_window must not be negative")

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: object) -> bool:
        return key in self._entries

    def keys(self) -> Iterator[str]:
        return iter(list(self._entries))

    @property
    def size_bytes(self) -> int:
        """Bytes currently held across all entries."""
        return self._bytes

    def _put(self, key: str, entry: CachedResponse) -> None:
        old = self._entries.pop(key, None)
        if old is not None:
            self._bytes -= old.size
        self._entries[key] = entry
        self._bytes += entry.size

    def _remove(self, key: str) -> None:
        entry = self._entries.pop(key)
        self._bytes -= entry.size

    def _retained(self, entry: CachedResponse, now: float) -> bool:
        """Whether ``entry`` is still worth keeping: fresh, inside the stale
        window, or revalidatable and inside the revalidation window."""
        window = self.stale_window
        if entry.validators:
            window = max(window, self.revalidate_window)
        return now < entry.expires_at + window

    def peek(self, key: str) -> CachedResponse | None:
        """Return what is stored under ``key``, fresh or not, without touching stats or order."""
        return self._entries.get(key)

    def get(
        self, key: str, *, max_age: float | None = None, min_fresh: float | None = None
    ) -> CachedResponse | None:
        """Return the fresh response stored under ``key`` and mark it as recently used.

        A stale entry counts as a miss. It is kept for :meth:`get_stale` while
        it is inside the stale window, and removed after that. ``max_age`` is
        the client's ``Cache-Control: max-age``: a fresh entry older than that
        is a miss for this request but stays stored. ``min_fresh`` is the
        client's ``Cache-Control: min-fresh``: an entry that will stay fresh
        for less than that is likewise a miss for this request only.
        """
        entry = self._entries.get(key)
        if entry is None:
            self.stats.misses += 1
            return None
        now = self.clock()
        if not entry.is_fresh(now):
            self.stats.misses += 1
            if not self._retained(entry, now):
                self._remove(key)
                self._touch()
                self.stats.expirations += 1
            return None
        if max_age is not None and entry.age(now) > max_age:
            self.stats.misses += 1
            return None
        if min_fresh is not None and entry.expires_at - now < min_fresh:
            self.stats.misses += 1
            return None
        self._entries.move_to_end(key)
        self.stats.hits += 1
        return entry

    def get_stale(self, key: str) -> CachedResponse | None:
        """Return a stale response still inside the stale window, for use when the origin fails."""
        entry = self._entries.get(key)
        now = self.clock()
        if entry is None or entry.is_fresh(now) or not entry.allow_stale:
            return None
        if now >= entry.expires_at + self.stale_window:
            return None
        self.stats.stale_hits += 1
        return entry

    def store(
        self,
        key: str,
        *,
        status: int,
        headers: tuple[tuple[str, str], ...],
        body: bytes,
        ttl: float | None = None,
        age: float = 0.0,
        token: Token | None = None,
        allow_stale: bool = True,
    ) -> CachedResponse | None:
        """Store a response under ``key`` for ``ttl`` seconds and return the entry.

        If ``token`` is given and ``key`` has been invalidated since it was
        taken (see :meth:`token`), nothing is stored and ``None`` is returned.
        This stops a fetch that started before a purge or an update from
        putting the old representation back.

        ``age`` is how old the response already was when it arrived (from its
        ``Age`` and ``Date`` headers). It is subtracted from the lifetime and
        included in the ``Age`` reported on hits.
        """
        lifetime = self.default_ttl if ttl is None else ttl
        if lifetime <= 0:
            raise ValueError("ttl must be positive")
        if token is not None and not self._token_valid(key, token):
            self.stats.discarded_stores += 1
            return None
        born = self.clock() - max(0.0, age)
        entry = CachedResponse(
            status=status,
            headers=tuple(headers),
            body=body,
            stored_at=born,
            expires_at=born + lifetime,
            allow_stale=allow_stale,
        )
        if entry.size > self.max_bytes:
            self.stats.discarded_stores += 1
            if key in self._entries:
                self._remove(key)
                self._touch()
            return None
        self._put(key, entry)
        self.stats.stores += 1
        self._evict_overflow()
        self._touch()
        return entry

    def token(self, key: str) -> Token:
        """Capture the current state of ``key``, to hand back to :meth:`store`.

        Tokens are per URL, so invalidating a URL cancels in-flight stores of
        every encoding variant.
        """
        return (self._epoch, self._generations.get(base_key(key), 0), self._purge_seq)

    def _token_valid(self, key: str, token: Token) -> bool:
        """Whether nothing has invalidated ``key`` since ``token`` was taken.

        A prefix purge only cancels stores for keys beneath its prefix, so
        purging ``/products`` does not stop an in-flight fetch of
        ``/users/42`` from being cached.
        """
        epoch, generation, purge_seq = token
        if epoch != self._epoch or generation != self._generations.get(base_key(key), 0):
            return False
        return not any(seq > purge_seq and under_path(key, prefix) for seq, prefix in self._purges)

    def _new_epoch(self) -> None:
        """Invalidate every outstanding token and forget per-key history."""
        self._epoch += 1
        self._generations.clear()
        self._purges.clear()

    def _bump(self, key: str) -> None:
        if len(self._generations) >= _MAX_TRACKED_GENERATIONS:
            # Forgetting individual generations is safe as long as every
            # outstanding token is invalidated too.
            self._new_epoch()
        self._generations[key] = self._generations.get(key, 0) + 1

    def delete(self, key: str) -> bool:
        """Invalidate the URL of ``key``: remove every encoding variant of it, and
        refuse stores from fetches already in flight.

        Returns whether any entry was present.
        """
        url = base_key(key)
        self._bump(url)
        self.stats.invalidations += 1
        doomed = [k for k in self._entries if base_key(k) == url]
        for k in doomed:
            self._remove(k)
        if not doomed:
            return False
        self._touch()
        return True

    def delete_prefix(self, prefix: str) -> int:
        """Remove every entry at or beneath the path ``prefix`` (see :func:`under_path`).

        Returns how many entries were removed.
        """
        doomed = [key for key in self._entries if under_path(key, prefix)]
        for key in doomed:
            self._remove(key)
        # Cancel in-flight stores beneath the prefix, and only those.
        if len(self._purges) >= _MAX_TRACKED_PURGES:
            self._new_epoch()
        self._purge_seq += 1
        self._purges.append((self._purge_seq, prefix))
        self.stats.invalidations += 1
        if doomed:
            self._touch()
        return len(doomed)

    def describe(self) -> list[dict[str, Any]]:
        """Summarise every entry, most recently used first, for the admin endpoint."""
        now = self.clock()
        return [
            {
                "key": key,
                "url": base_key(key),
                "encoding": key.partition(VARIANT_SEPARATOR)[2] or "identity",
                "status": entry.status,
                "size_bytes": len(entry.body),
                "age_seconds": entry.age(now),
                "ttl_seconds": entry.ttl_remaining(now),
                "stale": not entry.is_fresh(now),
            }
            for key, entry in reversed(self._entries.items())
        ]

    def clear(self) -> int:
        """Remove every entry and return how many there were."""
        count = len(self._entries)
        self._entries.clear()
        self._bytes = 0
        self._new_epoch()
        self.stats.invalidations += 1
        self._touch()
        return count

    def prune_expired(self) -> int:
        """Drop every entry past its stale window and return how many were removed."""
        now = self.clock()
        stale = [key for key, entry in self._entries.items() if not self._retained(entry, now)]
        for key in stale:
            self._remove(key)
        if stale:
            self.stats.expirations += len(stale)
            self._touch()
        return len(stale)

    def _evict_overflow(self) -> None:
        while self._entries and (
            len(self._entries) > self.max_entries or self._bytes > self.max_bytes
        ):
            self._remove(next(iter(self._entries)))
            self.stats.evictions += 1

    # Persistence support ---------------------------------------------------

    def _touch(self) -> None:
        self._version += 1

    @property
    def version(self) -> int:
        """A counter that changes whenever the stored entries change."""
        return self._version

    @property
    def dirty(self) -> bool:
        """Whether entries changed since :meth:`mark_saved` was last called."""
        return self._version != self._saved_version

    def mark_saved(self, version: int) -> None:
        """Record that the entries as of ``version`` have been persisted.

        Passing the version captured *before* saving means changes made while
        the save was running still count as unsaved.
        """
        self._saved_version = version

    def snapshot(self) -> dict[str, CachedResponse]:
        """Return the entries worth keeping, least recently used first."""
        now = self.clock()
        return {key: entry for key, entry in self._entries.items() if self._retained(entry, now)}

    def restore(self, entries: Mapping[str, CachedResponse]) -> int:
        """Load previously saved entries, skipping those past their stale window.

        If there are more than ``max_entries``, the most recently stored are
        kept. Returns how many entries were loaded. Restoring does not make
        the cache dirty, since the entries came from disk.
        """
        now = self.clock()
        fresh = sorted(
            ((key, entry) for key, entry in entries.items() if self._retained(entry, now)),
            key=lambda item: item[1].stored_at,
        )
        for key, entry in fresh[-self.max_entries :]:
            if entry.size <= self.max_bytes:
                self._put(key, entry)
        self._evict_overflow()
        self._touch()
        self.mark_saved(self._version)
        return len(self._entries)
