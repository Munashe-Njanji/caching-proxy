"""Keeping secrets out of logs.

Query strings often carry tokens (``?token=...``, ``?api_key=...``,
password-reset links), and request lines end up in log files that are
shipped, shared and kept far longer than the requests themselves. Everything
the proxy logs about a URL goes through :func:`redact_target` first: the path
and the parameter *names* stay, which is what debugging needs, and every
value is replaced.
"""

from __future__ import annotations

REDACTED = "*"


def redact_target(target: str) -> str:
    """Return ``target`` with every query-string value replaced by ``*``.

    >>> redact_target("/reset?token=abc123&user=7")
    '/reset?token=*&user=*'
    >>> redact_target("/products")
    '/products'
    """
    path, separator, query = target.partition("?")
    if not separator:
        return path
    if not query:
        return f"{path}?"
    redacted = []
    for part in query.split("&"):
        name, has_value, _ = part.partition("=")
        redacted.append(f"{name}={REDACTED}" if has_value else name)
    return f"{path}?{'&'.join(redacted)}"
