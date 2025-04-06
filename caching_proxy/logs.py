"""Logging: request IDs, a JSON formatter and the setup used by the CLI.

Every proxied request gets an ID, taken from the client's ``X-Request-ID``
when it sends a sensible one and generated otherwise. The ID is returned to
the client, forwarded to the origin and attached to every log line written
while the request is handled, so one request can be followed from the
client, through the proxy, to the origin's own logs.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")

#: The ID of the request being handled, for log lines written while handling it.
current_request_id: ContextVar[str] = ContextVar("current_request_id", default="-")

TEXT_FORMAT = "%(asctime)s %(levelname)-7s %(name)s [%(request_id)s] %(message)s"

#: Extra attributes a log call may attach (``extra={...}``) that the JSON
#: formatter writes out as fields. Anything else stays out of the output, so
#: arbitrary objects can't leak into logs by accident.
STRUCTURED_FIELDS = (
    "client",
    "method",
    "path",
    "status",
    "bytes",
    "cache",
    "stream",
    "duration_ms",
)


def choose_request_id(supplied: str | None) -> str:
    """Use the client's request ID if it is safe to log and forward, else make one.

    >>> choose_request_id("abc-123")
    'abc-123'
    >>> len(choose_request_id("not ok\\n")) == 32
    True
    """
    if supplied and _VALID_REQUEST_ID.fullmatch(supplied):
        return supplied
    return uuid.uuid4().hex


class RequestIdFilter(logging.Filter):
    """Adds ``request_id`` to every record, from the record or the current request."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = current_request_id.get()
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for log pipelines (Loki, OpenObserve, ELK...)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", current_request_id.get()),
        }
        for name in STRUCTURED_FIELDS:
            value = getattr(record, name, None)
            if value is not None:
                payload[name] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str, log_file: str | None = None, fmt: str = "text") -> None:
    """Log to stderr (and ``log_file``), as readable text or as JSON lines."""
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    formatter: logging.Formatter = (
        JsonFormatter() if fmt == "json" else logging.Formatter(TEXT_FORMAT)
    )
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(RequestIdFilter())
    logging.basicConfig(level=level, handlers=handlers, force=True)
