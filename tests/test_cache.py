import pytest

from caching_proxy.cache import (
    CachedResponse,
    CacheStats,
    ResponseCache,
    base_key,
    under_path,
    variant_key,
)


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


HEADERS = (("Content-Type", "application/json"),)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def cache(clock: FakeClock) -> ResponseCache:
    return ResponseCache(max_entries=3, default_ttl=60, clock=clock)


def put(cache: ResponseCache, key: str, body: bytes = b"{}", ttl: float | None = None) -> None:
    cache.store(key, status=200, headers=HEADERS, body=body, ttl=ttl)


def test_miss_then_hit(cache: ResponseCache) -> None:
    assert cache.get("/products") is None
    put(cache, "/products", b"[1, 2]")

    entry = cache.get("/products")

    assert entry is not None
    assert entry.body == b"[1, 2]"
    assert entry.headers == HEADERS
    assert cache.stats.as_dict() == {
        "hits": 1,
        "misses": 1,
        "stores": 1,
        "evictions": 0,
        "expirations": 0,
        "stale_hits": 0,
        "invalidations": 0,
        "discarded_stores": 0,
        "hit_ratio": 0.5,
    }


def test_client_max_age_turns_old_hits_into_misses(cache: ResponseCache, clock: FakeClock) -> None:
    put(cache, "/a")
    clock.advance(20)

    assert cache.get("/a", max_age=30) is not None
    assert cache.get("/a", max_age=10) is None
    assert "/a" in cache  # still stored for other clients


def test_client_min_fresh_skips_entries_about_to_expire(
    cache: ResponseCache, clock: FakeClock
) -> None:
    cache.store("/a", status=200, headers=(), body=b"a", ttl=60)
    clock.advance(50)  # 10 seconds of freshness left

    assert cache.get("/a", min_fresh=5) is not None
    assert cache.get("/a", min_fresh=10) is not None
    assert cache.get("/a", min_fresh=11) is None
    assert "/a" in cache  # still stored for clients that ask less
    assert cache.stats.misses == 1


def test_entries_expire_after_their_ttl(cache: ResponseCache, clock: FakeClock) -> None:
    put(cache, "/short", ttl=5)
    put(cache, "/default")

    clock.advance(10)

    assert cache.get("/short") is None
    assert cache.get("/default") is not None
    assert cache.stats.expirations == 1
    assert "/short" not in cache


def test_least_recently_used_entry_is_evicted(cache: ResponseCache) -> None:
    for key in ("/a", "/b", "/c"):
        put(cache, key)
    cache.get("/a")  # /a is now the most recently used

    put(cache, "/d")

    assert "/b" not in cache
    assert set(cache.keys()) == {"/a", "/c", "/d"}
    assert cache.stats.evictions == 1


def test_lru_order_is_exact(cache: ResponseCache) -> None:
    for key in ("/a", "/b", "/c"):
        put(cache, key)
    cache.get("/a")
    put(cache, "/d")
    assert list(cache.keys()) == ["/c", "/a", "/d"]


def test_total_bytes_are_bounded(clock: FakeClock) -> None:
    cache = ResponseCache(max_entries=100, max_bytes=250, default_ttl=60, clock=clock)
    for key in ("/a", "/b", "/c"):
        cache.store(key, status=200, headers=(), body=b"x" * 100)

    assert list(cache.keys()) == ["/b", "/c"]
    assert cache.size_bytes == 200
    assert cache.stats.evictions == 1


def test_a_response_bigger_than_the_whole_cache_is_not_stored(clock: FakeClock) -> None:
    cache = ResponseCache(max_bytes=50, default_ttl=60, clock=clock)
    put(cache, "/big", b"small")

    assert cache.store("/big", status=200, headers=(), body=b"x" * 51) is None
    assert "/big" not in cache  # the old, smaller copy is gone too: it is outdated
    assert cache.size_bytes == 0


def test_byte_count_stays_exact_through_every_operation(clock: FakeClock) -> None:
    cache = ResponseCache(max_entries=3, default_ttl=10, clock=clock)
    headers = (("Content-Type", "text/plain"),)

    def total() -> int:
        return sum(entry.size for entry in cache.snapshot().values())

    for key in ("/a", "/b", "/c", "/d"):  # one eviction
        cache.store(key, status=200, headers=headers, body=key.encode() * 10)
    cache.store("/b", status=200, headers=headers, body=b"replaced")
    cache.delete("/c")
    assert cache.size_bytes == total()

    clock.advance(20)
    cache.prune_expired()
    assert cache.size_bytes == 0

    cache.store("/e", status=200, headers=headers, body=b"e")
    cache.clear()
    assert cache.size_bytes == 0


def test_storing_an_existing_key_replaces_it(cache: ResponseCache, clock: FakeClock) -> None:
    put(cache, "/a", b"old", ttl=5)
    clock.advance(4)
    put(cache, "/a", b"new", ttl=5)
    clock.advance(4)

    entry = cache.get("/a")
    assert entry is not None
    assert entry.body == b"new"
    assert len(cache) == 1


def test_delete_and_clear(cache: ResponseCache) -> None:
    put(cache, "/a")
    put(cache, "/b")

    assert cache.delete("/a") is True
    assert cache.delete("/a") is False
    assert cache.clear() == 1
    assert len(cache) == 0


def test_store_is_refused_after_the_key_is_invalidated(cache: ResponseCache) -> None:
    token = cache.token("/a")  # a fetch for /a starts
    cache.delete("/a")  # ...and /a is purged or updated before it finishes

    assert cache.store("/a", status=200, headers=(), body=b"old", token=token) is None
    assert "/a" not in cache
    assert cache.stats.discarded_stores == 1

    fresh = cache.token("/a")
    assert cache.store("/a", status=200, headers=(), body=b"new", token=fresh) is not None


@pytest.mark.parametrize("purge", ["clear", "prefix"])
def test_clear_and_prefix_purges_cancel_in_flight_stores(cache: ResponseCache, purge: str) -> None:
    token = cache.token("/products/1")
    if purge == "clear":
        cache.clear()
    else:
        cache.delete_prefix("/products")

    assert cache.store("/products/1", status=200, headers=(), body=b"", token=token) is None


def test_prefix_purges_leave_unrelated_in_flight_stores_alone(cache: ResponseCache) -> None:
    users = cache.token("/users/42")
    products = cache.token("/products/1")
    product_list = cache.token("/products?page=2")
    lookalike = cache.token("/products-old")

    cache.delete_prefix("/products")

    assert cache.store("/users/42", status=200, headers=(), body=b"", token=users) is not None
    assert cache.store("/products-old", status=200, headers=(), body=b"", token=lookalike)
    assert cache.store("/products/1", status=200, headers=(), body=b"", token=products) is None
    assert (
        cache.store("/products?page=2", status=200, headers=(), body=b"", token=product_list)
        is None
    )


def test_tokens_taken_after_a_prefix_purge_are_valid(cache: ResponseCache) -> None:
    cache.delete_prefix("/products")
    token = cache.token("/products/1")

    assert cache.store("/products/1", status=200, headers=(), body=b"", token=token) is not None


def test_prefix_purge_history_is_bounded(cache: ResponseCache) -> None:
    import caching_proxy.cache as module

    token = cache.token("/unrelated")
    for index in range(module._MAX_TRACKED_PURGES + 1):
        cache.delete_prefix(f"/p{index}")

    assert len(cache._purges) <= module._MAX_TRACKED_PURGES
    # Forgetting history is only safe if old tokens are refused.
    assert cache.store("/unrelated", status=200, headers=(), body=b"", token=token) is None


def test_other_keys_are_unaffected_by_an_invalidation(cache: ResponseCache) -> None:
    token = cache.token("/b")
    cache.delete("/a")

    assert cache.store("/b", status=200, headers=(), body=b"", token=token) is not None


def test_generation_table_is_bounded(cache: ResponseCache) -> None:
    import caching_proxy.cache as module

    token = cache.token("/kept")
    for index in range(module._MAX_TRACKED_GENERATIONS + 1):
        cache.delete(f"/k{index}")

    assert len(cache._generations) <= module._MAX_TRACKED_GENERATIONS
    assert cache.store("/kept", status=200, headers=(), body=b"", token=token) is None


def test_variant_keys() -> None:
    assert variant_key("/p?q=1", "") == "/p?q=1"
    assert variant_key("/p?q=1", "gzip") == "/p?q=1 ae=gzip"
    assert base_key("/p?q=1 ae=gzip") == "/p?q=1"
    assert base_key("/p") == "/p"


def test_delete_removes_every_encoding_variant(cache: ResponseCache) -> None:
    put(cache, "/p")
    put(cache, variant_key("/p", "gzip"))
    put(cache, "/other")
    token = cache.token(variant_key("/p", "br"))  # a br fetch in flight

    assert cache.delete(variant_key("/p", "deflate")) is True

    assert list(cache.keys()) == ["/other"]
    assert (
        cache.store(variant_key("/p", "br"), status=200, headers=(), body=b"", token=token) is None
    )


@pytest.mark.parametrize(
    ("key", "prefix", "expected"),
    [
        ("/products", "/products", True),
        ("/products?page=2", "/products", True),
        ("/products/42", "/products", True),
        ("/products/42 ae=gzip", "/products", True),
        ("/products-old", "/products", False),
        ("/products2", "/products", False),
        ("/products", "/products/", False),
        ("/products/42", "/products/", True),
        ("/anything", "/", True),
    ],
)
def test_under_path(key: str, prefix: str, expected: bool) -> None:
    assert under_path(key, prefix) is expected


def test_delete_prefix_is_path_aware() -> None:
    cache = ResponseCache(max_entries=10)
    for key in ("/products?page=1", "/products/1", "/products-old", "/products2", "/users"):
        put(cache, key)

    assert cache.delete_prefix("/products") == 2
    assert list(cache.keys()) == ["/products-old", "/products2", "/users"]
    assert cache.delete_prefix("/nothing") == 0


def test_describe_lists_entries_most_recent_first(cache: ResponseCache, clock: FakeClock) -> None:
    put(cache, "/a", b"12345", ttl=100)
    clock.advance(10)
    put(cache, "/b", ttl=5)
    clock.advance(6)

    assert cache.describe() == [
        {
            "key": "/b",
            "url": "/b",
            "encoding": "identity",
            "status": 200,
            "size_bytes": 2,
            "age_seconds": 6,
            "ttl_seconds": 0,
            "stale": True,
        },
        {
            "key": "/a",
            "url": "/a",
            "encoding": "identity",
            "status": 200,
            "size_bytes": 5,
            "age_seconds": 16,
            "ttl_seconds": 84,
            "stale": False,
        },
    ]


def test_prune_expired(cache: ResponseCache, clock: FakeClock) -> None:
    put(cache, "/a", ttl=1)
    put(cache, "/b", ttl=100)
    clock.advance(2)

    assert cache.prune_expired() == 1
    assert list(cache.keys()) == ["/b"]


def test_age_is_whole_seconds_since_storage(clock: FakeClock) -> None:
    entry = CachedResponse(200, (), b"", stored_at=clock(), expires_at=clock() + 60)
    clock.advance(12.7)
    assert entry.age(clock()) == 12
    assert entry.ttl_remaining(clock()) == 47
    clock.advance(100)
    assert entry.ttl_remaining(clock()) == 0


def test_dirty_tracking_survives_concurrent_writes(cache: ResponseCache) -> None:
    assert not cache.dirty
    put(cache, "/a")
    assert cache.dirty

    version_being_saved = cache.version
    put(cache, "/b")  # written while the save is in progress
    cache.mark_saved(version_being_saved)

    assert cache.dirty
    cache.mark_saved(cache.version)
    assert not cache.dirty


def test_snapshot_and_restore_round_trip(clock: FakeClock) -> None:
    source = ResponseCache(max_entries=10, default_ttl=60, clock=clock)
    put(source, "/a", b"a")
    clock.advance(1)
    put(source, "/b", b"b", ttl=1)
    clock.advance(2)  # /b is now stale

    target = ResponseCache(max_entries=10, default_ttl=60, clock=clock)
    loaded = target.restore(source.snapshot())

    assert loaded == 1
    assert list(target.keys()) == ["/a"]
    assert not target.dirty


def test_restore_keeps_the_newest_entries_when_over_capacity(clock: FakeClock) -> None:
    source = ResponseCache(max_entries=10, default_ttl=60, clock=clock)
    for key in ("/1", "/2", "/3", "/4"):
        put(source, key)
        clock.advance(1)

    target = ResponseCache(max_entries=2, default_ttl=60, clock=clock)
    target.restore(source.snapshot())

    assert list(target.keys()) == ["/3", "/4"]


def test_stale_entries_are_kept_for_the_stale_window(clock: FakeClock) -> None:
    cache = ResponseCache(default_ttl=10, stale_window=30, clock=clock)
    put(cache, "/a", b"old")

    assert cache.get_stale("/a") is None  # still fresh, nothing stale to serve

    clock.advance(15)
    assert cache.get("/a") is None  # stale responses are never normal hits
    stale = cache.get_stale("/a")
    assert stale is not None
    assert stale.body == b"old"
    assert cache.stats.stale_hits == 1
    assert "/a" in cache.snapshot()

    clock.advance(30)
    assert cache.get_stale("/a") is None
    assert cache.get("/a") is None
    assert "/a" not in cache


def test_responses_that_forbid_staleness_are_never_served_stale(clock: FakeClock) -> None:
    cache = ResponseCache(default_ttl=10, stale_window=30, clock=clock)
    cache.store("/strict", status=200, headers=(), body=b"", allow_stale=False)
    clock.advance(15)

    assert cache.get_stale("/strict") is None


def test_expired_entries_with_validators_are_kept_for_revalidation(clock: FakeClock) -> None:
    cache = ResponseCache(default_ttl=10, stale_window=0, revalidate_window=100, clock=clock)
    cache.store("/tagged", status=200, headers=(("ETag", '"v1"'),), body=b"x")
    cache.store("/plain", status=200, headers=(), body=b"x")
    clock.advance(50)

    assert cache.get("/tagged") is None  # stale: never a normal hit
    assert cache.get("/plain") is None
    kept = cache.peek("/tagged")
    assert kept is not None
    assert kept.validators == {"etag": '"v1"'}
    assert cache.peek("/plain") is None
    assert cache.get_stale("/tagged") is None  # revalidation is not stale-if-error

    clock.advance(100)
    assert cache.prune_expired() == 1
    assert cache.peek("/tagged") is None


def test_prune_respects_the_stale_window(clock: FakeClock) -> None:
    cache = ResponseCache(default_ttl=10, stale_window=30, clock=clock)
    put(cache, "/a")
    clock.advance(20)
    assert cache.prune_expired() == 0
    clock.advance(20)
    assert cache.prune_expired() == 1


@pytest.mark.parametrize("kwargs", [{"max_entries": 0}, {"default_ttl": 0}, {"stale_window": -1}])
def test_invalid_construction(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="must"):
        ResponseCache(**kwargs)  # type: ignore[arg-type]


def test_non_positive_ttl_is_rejected(cache: ResponseCache) -> None:
    with pytest.raises(ValueError, match="ttl must be positive"):
        put(cache, "/a", ttl=0)


def test_hit_ratio_without_lookups_is_zero() -> None:
    assert CacheStats().hit_ratio == 0.0
