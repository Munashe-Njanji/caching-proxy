"""HTTP header rules: what a proxy must not forward, and what it may cache.

Everything here works on plain ``(name, value)`` pairs so it can be tested
without a running server.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

Headers = Iterable[tuple[str, str]]

#: Headers that describe a single connection and must not be forwarded by a
#: proxy (RFC 9110, section 7.6.1).
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

#: Response headers dropped in addition to hop-by-hop ones. Bodies are relayed
#: byte for byte, so ``Content-Encoding`` stays; the length is recomputed by the
#: server from the body it actually sends.
_STRIPPED_RESPONSE = HOP_BY_HOP | {"content-length"}

#: Request headers dropped in addition to hop-by-hop ones. ``Host`` is set
#: from the origin URL, and ``Accept-Encoding`` is replaced by its normalised
#: form (see :func:`normalise_accept_encoding`) so it matches the cache key.
_STRIPPED_REQUEST = HOP_BY_HOP | {"host", "accept-encoding", "content-length"}

#: Content codings the cache keeps separate variants for.
KNOWN_CODINGS = ("br", "deflate", "gzip", "zstd")


def _connection_tokens(headers: list[tuple[str, str]]) -> set[str]:
    """Extra hop-by-hop header names listed in the ``Connection`` header."""
    tokens: set[str] = set()
    for name, value in headers:
        if name.lower() == "connection":
            tokens.update(t.strip().lower() for t in value.split(",") if t.strip())
    return tokens


def _filter(headers: Headers, stripped: frozenset[str]) -> list[tuple[str, str]]:
    pairs = list(headers)
    drop = stripped | _connection_tokens(pairs)
    return [(name, value) for name, value in pairs if name.lower() not in drop]


def filter_request_headers(headers: Headers) -> list[tuple[str, str]]:
    """Request headers that are safe to forward to the origin."""
    return _filter(headers, _STRIPPED_REQUEST)


def filter_response_headers(headers: Headers) -> list[tuple[str, str]]:
    """Response headers that are safe to send back to the client and to cache."""
    return _filter(headers, _STRIPPED_RESPONSE)


def _parse_quality(params: str) -> float | None:
    """The ``q`` weight in ``;``-separated parameters: 1 if absent, None if invalid.

    RFC 9110 12.4.2 allows 0 to 1 with up to three decimals. An element with
    any other weight is malformed and is ignored rather than guessed at.
    """
    for param in params.split(";"):
        name, _, raw = param.strip().partition("=")
        if name.strip().lower() != "q":
            continue
        raw = raw.strip()
        try:
            quality = float(raw)
        except ValueError:
            return None
        if not 0.0 <= quality <= 1.0 or len(raw.partition(".")[2]) > 3:
            return None
        return quality
    return 1.0


def _parse_accept_encoding(value: str) -> tuple[set[str], set[str], float | None]:
    """The codings a client accepts, those it refuses, and the weight of ``*`` if given.

    ``identity`` is a coding like any other here. When a coding is listed
    more than once with conflicting weights, refusing it wins.
    """
    accepted: set[str] = set()
    refused: set[str] = set()
    wildcard: float | None = None
    for part in value.split(","):
        coding, _, params = part.strip().partition(";")
        coding = coding.strip().lower()
        if not coding:
            continue
        if coding == "x-gzip":
            coding = "gzip"
        quality = _parse_quality(params)
        if quality is None:
            continue
        if coding == "*":
            wildcard = quality if wildcard is None else min(wildcard, quality)
        else:
            (accepted if quality > 0 else refused).add(coding)
    return accepted - refused, refused, wildcard


def accepts_identity(value: str | None) -> bool:
    """Whether a client accepts a response with no content coding (RFC 9110 12.5.3).

    It does unless it sends ``identity;q=0``, or ``*;q=0`` without listing
    ``identity`` itself.

    >>> accepts_identity("gzip, identity;q=0"), accepts_identity("*;q=0, identity")
    (False, True)
    """
    if value is None:
        return True
    accepted, refused, wildcard = _parse_accept_encoding(value)
    if "identity" in refused:
        return False
    return "identity" in accepted or wildcard is None or wildcard > 0


def normalise_accept_encoding(value: str | None) -> str:
    """Reduce an ``Accept-Encoding`` header to a canonical list of codings.

    Clients phrase the same preference many ways (``gzip, deflate``,
    ``deflate;q=0.9, gzip``, ``*``). The cache stores one copy per distinct
    set of acceptable codings, so normalising keeps that number small:
    unknown codings are dropped, ``q=0`` refuses a coding, ``*`` accepts
    every known coding not explicitly refused, elements with a malformed
    weight are ignored, and the result is sorted. An empty string means
    only the uncompressed (identity) form is acceptable; whether identity
    itself is acceptable is :func:`accepts_identity`'s question.

    >>> normalise_accept_encoding("gzip, deflate, br")
    'br,deflate,gzip'
    >>> normalise_accept_encoding("gzip;q=0, *")
    'br,deflate,zstd'
    """
    if not value:
        return ""
    accepted, refused, wildcard = _parse_accept_encoding(value)
    known = {coding for coding in accepted if coding in KNOWN_CODINGS}
    if wildcard is not None and wildcard > 0:
        known |= set(KNOWN_CODINGS) - refused
    return ",".join(sorted(known))


def get_header(headers: Headers, name: str) -> str | None:
    """Return every value of ``name`` joined with commas, or ``None``."""
    wanted = name.lower()
    values = [value for key, value in headers if key.lower() == wanted]
    return ", ".join(values) if values else None


@dataclass(frozen=True)
class CacheControl:
    """The parts of a ``Cache-Control`` header this proxy acts on."""

    no_store: bool = False
    no_cache: bool = False
    private: bool = False
    max_age: int | None = None
    s_maxage: int | None = None
    #: Request only: the client wants at least this many seconds of freshness left.
    min_fresh: int | None = None
    must_revalidate: bool = False
    proxy_revalidate: bool = False
    only_if_cached: bool = False


def _parse_seconds(value: str) -> int | None:
    try:
        seconds = int(value.strip().strip('"'))
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def parse_cache_control(value: str | None) -> CacheControl:
    """Parse a ``Cache-Control`` header value. Unknown directives are ignored."""
    if not value:
        return CacheControl()
    flags: set[str] = set()
    max_age: int | None = None
    s_maxage: int | None = None
    min_fresh: int | None = None
    for part in value.split(","):
        directive, _, argument = part.strip().partition("=")
        directive = directive.lower()
        if directive == "max-age":
            max_age = _parse_seconds(argument)
        elif directive == "s-maxage":
            s_maxage = _parse_seconds(argument)
        elif directive == "min-fresh":
            min_fresh = _parse_seconds(argument)
        elif directive:
            flags.add(directive)
    return CacheControl(
        no_store="no-store" in flags,
        no_cache="no-cache" in flags,
        private="private" in flags,
        max_age=max_age,
        s_maxage=s_maxage,
        min_fresh=min_fresh,
        must_revalidate="must-revalidate" in flags,
        proxy_revalidate="proxy-revalidate" in flags,
        only_if_cached="only-if-cached" in flags,
    )


def response_ttl(
    status: int,
    headers: Headers,
    *,
    default_ttl: float,
    respect_cache_control: bool = True,
    now: float | None = None,
) -> float | None:
    """How long a response may be cached, or ``None`` if it must not be.

    Only ``200 OK`` responses are cached, and some rules always apply because
    they keep one user's data from reaching another: responses marked
    ``no-store`` or ``private``, responses that set cookies, and responses
    that vary on request headers other than ``Accept-Encoding`` are never
    stored.

    The origin's *freshness* directives (``no-cache``, ``max-age``,
    ``s-maxage``) are honoured when ``respect_cache_control`` is on. Turning
    it off replaces them with ``default_ttl``, which is useful against an
    origin that marks everything uncacheable, but it never overrides the
    safety rules above.

    Lifetime precedence follows RFC 9111 section 4.2.1: ``s-maxage``, then
    ``max-age``, then ``Expires`` minus ``Date`` (``now`` stands in for a
    missing ``Date``), then ``default_ttl``. An unparseable ``Expires``
    means "already expired".
    """
    if status != 200:
        return None

    pairs = list(headers)
    if get_header(pairs, "set-cookie") is not None:
        return None

    vary = get_header(pairs, "vary")
    if vary is not None:
        fields = {f.strip().lower() for f in vary.split(",") if f.strip()}
        if fields - {"accept-encoding"}:
            return None

    directives = parse_cache_control(get_header(pairs, "cache-control"))
    if directives.no_store or directives.private:
        return None
    if not respect_cache_control:
        return default_ttl
    if directives.no_cache:
        return None
    seconds = directives.s_maxage if directives.s_maxage is not None else directives.max_age
    if seconds is not None:
        return float(seconds) if seconds > 0 else None

    expires = get_header(pairs, "expires")
    if expires is not None:
        expires_at = _parse_http_date(expires)
        date = _parse_http_date(get_header(pairs, "date") or "")
        origin_now = date.timestamp() if date else (now if now is not None else time.time())
        lifetime = expires_at.timestamp() - origin_now if expires_at else 0.0
        return lifetime if lifetime > 0 else None
    return default_ttl


@dataclass(frozen=True)
class Freshness:
    """How long a response stays fresh and how old it already is on arrival."""

    lifetime: float
    initial_age: float

    @property
    def remaining(self) -> float:
        return self.lifetime - self.initial_age


def _parse_age(value: str | None) -> float:
    if value is None:
        return 0.0
    try:
        age = int(value.split(",")[0].strip())
    except ValueError:
        return 0.0
    return float(age) if age >= 0 else 0.0


def response_freshness(
    status: int,
    headers: Headers,
    *,
    default_ttl: float,
    respect_cache_control: bool = True,
    request_time: float,
    response_time: float,
) -> Freshness | None:
    """Freshness lifetime and initial age of a response, or ``None`` if it can't be cached.

    The initial age follows RFC 9111 section 4.2.3, so time a response has
    already spent in other caches (its ``Age`` header), its age by the
    origin's clock (``Date``) and the time the request took all count
    against its lifetime. A response with ``max-age=60`` that arrives with
    ``Age: 50`` is fresh for about 10 more seconds, not 60. A response that
    is already stale on arrival is not cached.
    """
    pairs = list(headers)
    lifetime = response_ttl(
        status,
        pairs,
        default_ttl=default_ttl,
        respect_cache_control=respect_cache_control,
        now=response_time,
    )
    if lifetime is None:
        return None
    date = _parse_http_date(get_header(pairs, "date") or "")
    apparent_age = max(0.0, response_time - date.timestamp()) if date else 0.0
    response_delay = max(0.0, response_time - request_time)
    corrected_age_value = _parse_age(get_header(pairs, "age")) + response_delay
    freshness = Freshness(lifetime=lifetime, initial_age=max(apparent_age, corrected_age_value))
    return freshness if freshness.remaining > 0 else None


#: Headers a 304 response may not change on the stored response, because they
#: describe the stored body itself.
_NOT_UPDATED_BY_304 = frozenset(
    {"content-encoding", "content-length", "content-range", "content-type", "transfer-encoding"}
)


def merge_not_modified(stored: Headers, update: Headers) -> list[tuple[str, str]]:
    """Update a stored response's headers from a ``304 Not Modified`` (RFC 9111, 4.3.4).

    Every header the 304 carries replaces all stored values of that header,
    except the ones that describe the body, which the 304 did not resend.
    """
    replacements = [(n, v) for n, v in update if n.lower() not in _NOT_UPDATED_BY_304]
    replaced = {name.lower() for name, _ in replacements}
    kept = [(n, v) for n, v in stored if n.lower() not in replaced]
    return kept + replacements


def stale_allowed(headers: Headers) -> bool:
    """Whether a shared cache may ever serve this response once it is stale.

    ``must-revalidate`` and ``proxy-revalidate`` forbid it, and so does
    ``s-maxage``, which implies ``proxy-revalidate`` for shared caches
    (RFC 9111, section 5.2.2.10). When this is false, ``--stale-if-error``
    does not apply to the response.
    """
    directives = parse_cache_control(get_header(list(headers), "cache-control"))
    return not (
        directives.must_revalidate or directives.proxy_revalidate or directives.s_maxage is not None
    )


#: Request headers that make a GET conditional (RFC 9110, section 13).
CONDITIONAL_REQUEST_HEADERS = frozenset({"if-none-match", "if-modified-since"})


def _opaque_tag(tag: str) -> str:
    """An entity tag without its weak marker, for weak comparison."""
    tag = tag.strip()
    return tag[2:] if tag.startswith("W/") else tag


def parse_entity_tags(value: str) -> list[str]:
    """Split an ``If-None-Match`` list into entity tags, each without its weak marker.

    A quoted tag may contain commas (``"a,b"`` is one valid tag), so the list
    is read tag by tag rather than split on commas. Unquoted values, which
    some servers send, are accepted as they are.

    >>> parse_entity_tags('"v1", W/"a,b" ,"v2"')
    ['"v1"', '"a,b"', '"v2"']
    """
    tags: list[str] = []
    i, length = 0, len(value)
    while i < length:
        while i < length and value[i] in " \t,":
            i += 1
        if i >= length:
            break
        start = i
        if value.startswith("W/", i):
            i += 2
        if i < length and value[i] == '"':
            end = value.find('"', i + 1)
            i = length if end == -1 else end + 1
        else:
            while i < length and value[i] != ",":
                i += 1
        tag = _opaque_tag(value[start:i])
        if tag:
            tags.append(tag)
    return tags


def _parse_http_date(value: str) -> datetime | None:
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_not_modified(request_headers: Headers, response_headers: Headers) -> bool:
    """Whether a client's conditional GET is satisfied by a response it already has.

    ``If-None-Match`` is checked against the response's ``ETag`` using weak
    comparison, and takes precedence; otherwise ``If-Modified-Since`` is
    compared with ``Last-Modified``. When this returns ``True`` the client
    can be sent ``304 Not Modified`` instead of the body.
    """
    request_pairs = list(request_headers)
    response_pairs = list(response_headers)

    if_none_match = get_header(request_pairs, "if-none-match")
    if if_none_match is not None:
        # "*" asks whether any current representation exists. The caller only
        # asks about a 200 response, so it matches with or without an ETag.
        if if_none_match.strip() == "*":
            return True
        etag = get_header(response_pairs, "etag")
        if etag is None:
            return False
        return _opaque_tag(etag) in parse_entity_tags(if_none_match)

    if_modified_since = get_header(request_pairs, "if-modified-since")
    last_modified = get_header(response_pairs, "last-modified")
    if not if_modified_since or not last_modified:
        return False
    since = _parse_http_date(if_modified_since)
    modified = _parse_http_date(last_modified)
    return since is not None and modified is not None and modified <= since


#: Request headers whose semantics this cache does not implement. Requests
#: carrying them are forwarded untouched instead of being answered from a
#: stored full response, which would ignore what they ask for.
UNSUPPORTED_REQUEST_HEADERS = frozenset({"range", "if-range", "if-match", "if-unmodified-since"})

#: The cache's name in the ``Cache-Status`` header (RFC 9211).
CACHE_STATUS_NAME = "caching-proxy"


def format_cache_status(
    *,
    hit: bool = False,
    fwd: str | None = None,
    ttl: int | None = None,
    stored: bool = False,
    collapsed: bool = False,
    fwd_status: int | None = None,
    detail: str | None = None,
) -> str:
    """Build a ``Cache-Status`` header value as defined by RFC 9211.

    ``X-Cache`` only says hit or miss. ``Cache-Status`` is the standard way to
    say *why*: ``fwd`` names the reason the request went to the origin
    (``miss``, ``request``, ``method``, ``bypass``, ``stale``), ``ttl`` is
    the remaining freshness of a hit, ``stored`` says the response was
    cached, ``collapsed`` says it was shared with another request,
    ``fwd_status`` is the status the origin answered with (304 after a
    revalidation), and ``detail`` is a free-form token.
    """
    parts = [CACHE_STATUS_NAME]
    if hit:
        parts.append("hit")
    if fwd:
        parts.append(f"fwd={fwd}")
    if fwd_status is not None:
        parts.append(f"fwd-status={fwd_status}")
    if ttl is not None:
        parts.append(f"ttl={ttl}")
    if stored:
        parts.append("stored")
    if collapsed:
        parts.append("collapsed")
    if detail:
        parts.append(f"detail={detail}")
    return "; ".join(parts)


def request_allows_cache(method: str, headers: Headers) -> bool:
    """Whether a client request may be answered from, or stored in, the shared cache.

    Only ``GET`` and ``HEAD`` are cacheable. Requests that carry credentials
    are passed straight through so one user's response is never served to
    another, and so are requests that send ``Cache-Control: no-store`` or a
    header in :data:`UNSUPPORTED_REQUEST_HEADERS` (byte ranges and the
    ``If-Match`` family of preconditions).
    """
    if method.upper() not in {"GET", "HEAD"}:
        return False
    pairs = list(headers)
    if any(name.lower() in UNSUPPORTED_REQUEST_HEADERS for name, _ in pairs):
        return False
    if get_header(pairs, "authorization") is not None or get_header(pairs, "cookie") is not None:
        return False
    return not parse_cache_control(get_header(pairs, "cache-control")).no_store


def request_wants_fresh(headers: Headers) -> bool:
    """Whether the client asked for a fresh copy instead of a stored one.

    ``Cache-Control: no-cache`` and the older ``Pragma: no-cache`` both mean
    "go to the origin"; the new response may still be stored for others.
    """
    pairs = list(headers)
    directives = parse_cache_control(get_header(pairs, "cache-control"))
    pragma = (get_header(pairs, "pragma") or "").lower()
    return directives.no_cache or "no-cache" in pragma
