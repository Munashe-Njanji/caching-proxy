import pytest

from caching_proxy.headers import (
    CacheControl,
    accepts_identity,
    filter_request_headers,
    filter_response_headers,
    format_cache_status,
    get_header,
    is_not_modified,
    merge_not_modified,
    normalise_accept_encoding,
    parse_cache_control,
    parse_entity_tags,
    request_allows_cache,
    request_wants_fresh,
    response_freshness,
    response_ttl,
    stale_allowed,
)


def test_response_filter_drops_hop_by_hop_headers_but_keeps_the_encoding() -> None:
    headers = [
        ("Content-Type", "application/json"),
        ("Content-Encoding", "gzip"),
        ("Content-Length", "123"),
        ("Transfer-Encoding", "chunked"),
        ("Connection", "keep-alive, X-Internal"),
        ("X-Internal", "secret"),
        ("Keep-Alive", "timeout=5"),
        ("Set-Cookie", "a=1"),
        ("Set-Cookie", "b=2"),
    ]

    assert filter_response_headers(headers) == [
        ("Content-Type", "application/json"),
        ("Content-Encoding", "gzip"),
        ("Set-Cookie", "a=1"),
        ("Set-Cookie", "b=2"),
    ]


def test_request_filter_drops_host_and_accept_encoding() -> None:
    headers = [
        ("Host", "localhost:3000"),
        ("Accept", "application/json"),
        ("Accept-Encoding", "br"),
        ("Proxy-Authorization", "Basic abc"),
        ("User-Agent", "curl/8"),
    ]

    assert filter_request_headers(headers) == [
        ("Accept", "application/json"),
        ("User-Agent", "curl/8"),
    ]


def test_get_header_is_case_insensitive_and_joins_repeats() -> None:
    headers = [("vary", "Accept"), ("VARY", "Origin")]
    assert get_header(headers, "Vary") == "Accept, Origin"
    assert get_header(headers, "missing") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, CacheControl()),
        ("", CacheControl()),
        ("no-store", CacheControl(no_store=True)),
        ("public, max-age=60", CacheControl(max_age=60)),
        ("Private, MAX-AGE=10, s-maxage=30", CacheControl(private=True, max_age=10, s_maxage=30)),
        ('max-age="15"', CacheControl(max_age=15)),
        ("min-fresh=30, max-stale", CacheControl(min_fresh=30)),
        ("min-fresh=-1", CacheControl()),
        ("max-age=-1, no-cache", CacheControl(no_cache=True)),
        ("max-age=abc", CacheControl()),
    ],
)
def test_parse_cache_control(value: str | None, expected: CacheControl) -> None:
    assert parse_cache_control(value) == expected


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (200, [], 300.0),
        (404, [], None),
        (301, [], None),
        (200, [("Cache-Control", "max-age=60")], 60.0),
        (200, [("Cache-Control", "max-age=60, s-maxage=120")], 120.0),
        (200, [("Cache-Control", "max-age=0")], None),
        (200, [("Cache-Control", "no-store")], None),
        (200, [("Cache-Control", "no-cache")], None),
        (200, [("Cache-Control", "private, max-age=60")], None),
        (200, [("Set-Cookie", "session=1")], None),
        (200, [("Vary", "Accept-Encoding")], 300.0),
        (200, [("Vary", "Accept-Encoding, Authorization")], None),
        (200, [("Vary", "*")], None),
    ],
)
def test_response_ttl(status: int, headers: list[tuple[str, str]], expected: float | None) -> None:
    assert response_ttl(status, headers, default_ttl=300.0) == expected


@pytest.mark.parametrize(
    "cache_control", ["no-cache", "max-age=0", "max-age=5", "s-maxage=0, max-age=900"]
)
def test_ignoring_cache_control_overrides_freshness_directives(cache_control: str) -> None:
    headers = [("Cache-Control", cache_control)]
    assert response_ttl(200, headers, default_ttl=42.0, respect_cache_control=False) == 42.0


@pytest.mark.parametrize(
    "headers",
    [
        [("Cache-Control", "no-store")],
        [("Cache-Control", "private, max-age=60")],
        [("Set-Cookie", "session=1")],
        [("Vary", "Authorization")],
    ],
)
def test_ignoring_cache_control_never_overrides_safety_rules(
    headers: list[tuple[str, str]],
) -> None:
    assert response_ttl(200, headers, default_ttl=42.0, respect_cache_control=False) is None
    assert response_ttl(500, [], default_ttl=42.0, respect_cache_control=False) is None


@pytest.mark.parametrize(
    ("method", "headers", "expected"),
    [
        ("GET", [], True),
        ("head", [], True),
        ("POST", [], False),
        ("DELETE", [], False),
        ("GET", [("Authorization", "Bearer x")], False),
        ("GET", [("Cookie", "session=1")], False),
        ("GET", [("Cache-Control", "no-store")], False),
        ("GET", [("Cache-Control", "max-age=0")], True),
        ("GET", [("Range", "bytes=0-99")], False),
        ("GET", [("If-Range", '"v1"')], False),
        ("GET", [("If-Match", '"v1"')], False),
        ("GET", [("If-Unmodified-Since", "Wed, 21 Oct 2026 07:28:00 GMT")], False),
        ("GET", [("If-None-Match", '"v1"')], True),
    ],
)
def test_request_allows_cache(method: str, headers: list[tuple[str, str]], expected: bool) -> None:
    assert request_allows_cache(method, headers) is expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([], False),
        ([("Cache-Control", "max-age=0")], False),
        ([("Cache-Control", "no-cache")], True),
        ([("Cache-Control", "no-store")], False),
        ([("Pragma", "no-cache")], True),
    ],
)
def test_request_wants_fresh(headers: list[tuple[str, str]], expected: bool) -> None:
    assert request_wants_fresh(headers) is expected


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"hit": True, "ttl": 42}, "caching-proxy; hit; ttl=42"),
        ({"fwd": "miss", "stored": True}, "caching-proxy; fwd=miss; stored"),
        (
            {"fwd": "miss", "stored": True, "collapsed": True},
            "caching-proxy; fwd=miss; stored; collapsed",
        ),
        ({"fwd": "method"}, "caching-proxy; fwd=method"),
        ({"hit": True, "fwd": "stale", "ttl": 0}, "caching-proxy; hit; fwd=stale; ttl=0"),
        (
            {"hit": True, "fwd": "stale", "fwd_status": 304, "ttl": 60, "stored": True},
            "caching-proxy; hit; fwd=stale; fwd-status=304; ttl=60; stored",
        ),
        ({"detail": "only-if-cached"}, "caching-proxy; detail=only-if-cached"),
    ],
)
def test_format_cache_status(kwargs: dict[str, object], expected: str) -> None:
    assert format_cache_status(**kwargs) == expected  # type: ignore[arg-type]


LAST_MODIFIED = "Wed, 21 Oct 2026 07:28:00 GMT"
VALIDATORS = [("ETag", 'W/"v1"'), ("Last-Modified", LAST_MODIFIED)]


@pytest.mark.parametrize(
    ("request_headers", "expected"),
    [
        ([], False),
        ([("If-None-Match", '"v1"')], True),
        ([("If-None-Match", 'W/"v1"')], True),
        ([("If-None-Match", '"v0", "v1"')], True),
        ([("If-None-Match", "*")], True),
        ([("If-None-Match", '"v2"')], False),
        # If-None-Match wins even when If-Modified-Since would match.
        ([("If-None-Match", '"v2"'), ("If-Modified-Since", LAST_MODIFIED)], False),
        ([("If-Modified-Since", LAST_MODIFIED)], True),
        ([("If-Modified-Since", "Thu, 22 Oct 2026 07:28:00 GMT")], True),
        ([("If-Modified-Since", "Tue, 20 Oct 2026 07:28:00 GMT")], False),
        ([("If-Modified-Since", "not a date")], False),
    ],
)
def test_is_not_modified(request_headers: list[tuple[str, str]], expected: bool) -> None:
    assert is_not_modified(request_headers, VALIDATORS) is expected


def test_if_modified_since_needs_last_modified_on_the_response() -> None:
    assert is_not_modified([("If-Modified-Since", LAST_MODIFIED)], []) is False


def test_if_none_match_wildcard_matches_a_response_without_an_etag() -> None:
    # "*" means "any current representation", which a 200 response is.
    assert is_not_modified([("If-None-Match", "*")], []) is True
    assert is_not_modified([("If-None-Match", " * ")], [("Content-Type", "text/plain")]) is True


def test_if_none_match_needs_an_etag_for_a_specific_tag() -> None:
    assert is_not_modified([("If-None-Match", '"v1"')], [("Last-Modified", LAST_MODIFIED)]) is False


@pytest.mark.parametrize(
    ("if_none_match", "etag", "expected"),
    [
        # A comma inside a quoted tag is part of the tag.
        ('"a,b"', '"a,b"', True),
        ('"x", "a,b"', '"a,b"', True),
        ('"a,b"', '"a"', False),
        ('"a,b"', '"b"', False),
        # Weak comparison on both sides.
        ('W/"v1"', '"v1"', True),
        ('"v1"', 'W/"v1"', True),
        ('W/"a,b", W/"c"', 'W/"c"', True),
        # Extra spaces and empty list members are tolerated.
        (' ,  "v1" ,, ', '"v1"', True),
        # Unquoted tags from non-conforming clients still compare.
        ("v1, v2", "v2", True),
    ],
)
def test_if_none_match_lists(if_none_match: str, etag: str, expected: bool) -> None:
    assert is_not_modified([("If-None-Match", if_none_match)], [("ETag", etag)]) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('"v1"', ['"v1"']),
        ('"v1", W/"v2"', ['"v1"', '"v2"']),
        ('"a,b","c"', ['"a,b"', '"c"']),
        ('"unterminated', ['"unterminated']),
        ("", []),
        (" , ", []),
    ],
)
def test_parse_entity_tags(value: str, expected: list[str]) -> None:
    assert parse_entity_tags(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ""),
        ("", ""),
        ("identity", ""),
        ("gzip", "gzip"),
        ("gzip, deflate", "deflate,gzip"),
        ("deflate;q=0.5, GZIP", "deflate,gzip"),
        ("x-gzip", "gzip"),
        ("gzip;q=0", ""),
        ("*", "br,deflate,gzip,zstd"),
        ("*;q=0", ""),
        ("br;q=0, *", "deflate,gzip,zstd"),
        ("gzip;q=oops", ""),
        ("compress, gzip", "gzip"),
        # Malformed weights make the element invalid, so it is ignored.
        ("gzip;q=1.5, br", "br"),
        ("gzip;q=-1", ""),
        ("gzip;q=0.1234", ""),
        ("gzip;q=0.123", "gzip"),
        # A coding listed twice with conflicting weights is refused.
        ("gzip;q=0, gzip", ""),
        ("gzip, gzip;q=0", ""),
        ("gzip, gzip", "gzip"),
        # Wildcards combine with explicit refusals and acceptances.
        ("*;q=0, gzip", "gzip"),
        ("*;q=0.5, gzip;q=0, identity;q=0", "br,deflate,zstd"),
        (" , gzip ,, ", "gzip"),
    ],
)
def test_normalise_accept_encoding(value: str | None, expected: str) -> None:
    assert normalise_accept_encoding(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, True),
        ("", True),
        ("gzip", True),
        ("identity", True),
        ("identity;q=0", False),
        ("gzip, identity;q=0", False),
        ("IDENTITY;Q=0", False),
        ("identity;q=0.0", False),
        ("identity;q=0.001", True),
        ("*;q=0", False),
        ("gzip, *;q=0", False),
        ("*;q=0, identity", True),
        ("*;q=0, identity;q=0.5", True),
        ("*", True),
        ("identity;q=oops", True),  # malformed, so ignored
        ("identity, identity;q=0", False),
    ],
)
def test_accepts_identity(value: str | None, expected: bool) -> None:
    assert accepts_identity(value) is expected


def test_normalise_accept_encoding_examples() -> None:
    import doctest

    from caching_proxy import headers

    assert doctest.run_docstring_examples is not None
    finder = doctest.DocTestFinder()
    runner = doctest.DocTestRunner()
    for test in finder.find(headers.normalise_accept_encoding, globs=vars(headers)):
        runner.run(test)
    assert runner.failures == 0


DATE = "Sun, 20 Dec 2026 10:00:00 GMT"
DATE_TS = 1797760800.0  # the same instant as a Unix timestamp


def test_date_constant_matches() -> None:
    from email.utils import parsedate_to_datetime

    assert parsedate_to_datetime(DATE).timestamp() == DATE_TS


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([("Date", DATE), ("Expires", "Sun, 20 Dec 2026 10:01:00 GMT")], 60.0),
        ([("Date", DATE), ("Expires", "Sun, 20 Dec 2026 09:59:00 GMT")], None),
        ([("Date", DATE), ("Expires", "0")], None),
        ([("Date", DATE), ("Expires", "garbage")], None),
        # max-age wins over Expires
        (
            [
                ("Date", DATE),
                ("Expires", "Sun, 20 Dec 2026 11:00:00 GMT"),
                ("Cache-Control", "max-age=5"),
            ],
            5.0,
        ),
    ],
)
def test_expires_sets_the_lifetime(headers: list[tuple[str, str]], expected: float | None) -> None:
    assert response_ttl(200, headers, default_ttl=300.0) == expected


def test_expires_without_date_uses_the_receive_time() -> None:
    headers = [("Expires", "Sun, 20 Dec 2026 10:02:00 GMT")]
    assert response_ttl(200, headers, default_ttl=300.0, now=DATE_TS) == 120.0


def test_upstream_age_counts_against_the_lifetime() -> None:
    freshness = response_freshness(
        200,
        [("Cache-Control", "max-age=60"), ("Age", "50")],
        default_ttl=300.0,
        request_time=DATE_TS,
        response_time=DATE_TS + 1,
    )

    assert freshness is not None
    assert freshness.lifetime == 60
    assert freshness.initial_age == 51  # 50 s upstream plus 1 s in flight
    assert freshness.remaining == 9


def test_apparent_age_from_date_is_used_when_larger() -> None:
    freshness = response_freshness(
        200,
        [("Cache-Control", "max-age=60"), ("Date", DATE)],
        default_ttl=300.0,
        request_time=DATE_TS + 19,
        response_time=DATE_TS + 20,
    )

    assert freshness is not None
    assert freshness.initial_age == 20


def test_a_response_already_stale_on_arrival_is_not_cached() -> None:
    assert (
        response_freshness(
            200,
            [("Cache-Control", "max-age=60"), ("Age", "90")],
            default_ttl=300.0,
            request_time=DATE_TS,
            response_time=DATE_TS,
        )
        is None
    )


@pytest.mark.parametrize("age", ["-5", "soon", "12, 99"])
def test_bad_or_repeated_age_headers(age: str) -> None:
    freshness = response_freshness(
        200, [("Age", age)], default_ttl=300.0, request_time=DATE_TS, response_time=DATE_TS
    )
    assert freshness is not None
    assert freshness.initial_age == (12.0 if age.startswith("12") else 0.0)


@pytest.mark.parametrize(
    ("cache_control", "allowed"),
    [
        (None, True),
        ("max-age=60", True),
        ("max-age=60, must-revalidate", False),
        ("max-age=60, proxy-revalidate", False),
        ("s-maxage=60", False),
    ],
)
def test_stale_allowed(cache_control: str | None, allowed: bool) -> None:
    headers = [("Cache-Control", cache_control)] if cache_control else []
    assert stale_allowed(headers) is allowed


def test_request_directives_are_parsed() -> None:
    directives = parse_cache_control("only-if-cached, max-age=0")
    assert directives.only_if_cached is True
    assert directives.max_age == 0


def test_merge_not_modified_updates_metadata_but_not_the_body_description() -> None:
    stored = [
        ("Content-Type", "application/json"),
        ("Content-Encoding", "gzip"),
        ("ETag", '"v1"'),
        ("Cache-Control", "max-age=60"),
        ("X-Thing", "a"),
        ("X-Thing", "b"),
    ]
    update = [
        ("Cache-Control", "max-age=600"),
        ("Content-Type", "text/plain"),
        ("X-Thing", "c"),
        ("Date", "Sun, 20 Dec 2026 10:00:00 GMT"),
    ]

    assert merge_not_modified(stored, update) == [
        ("Content-Type", "application/json"),
        ("Content-Encoding", "gzip"),
        ("ETag", '"v1"'),
        ("Cache-Control", "max-age=600"),
        ("X-Thing", "c"),
        ("Date", "Sun, 20 Dec 2026 10:00:00 GMT"),
    ]
