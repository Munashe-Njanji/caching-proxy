import doctest
import json
import logging

import pytest

from caching_proxy import logs
from caching_proxy.logs import (
    JsonFormatter,
    RequestIdFilter,
    choose_request_id,
    configure_logging,
    current_request_id,
)


@pytest.mark.parametrize("supplied", ["abc-123", "trace:7f.1_2", "a" * 128])
def test_safe_client_request_ids_are_kept(supplied: str) -> None:
    assert choose_request_id(supplied) == supplied


@pytest.mark.parametrize("supplied", [None, "", "has space", "new\nline", "a" * 129, "x<script>"])
def test_unsafe_or_missing_request_ids_are_replaced(supplied: str | None) -> None:
    generated = choose_request_id(supplied)
    assert generated != supplied
    assert len(generated) == 32


def test_docstring_examples() -> None:
    assert doctest.testmod(logs).failed == 0


def make_record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        "caching_proxy.test", logging.INFO, __file__, 1, "hit %s", ("/a",), None
    )
    for name, value in extra.items():
        setattr(record, name, value)
    return record


def test_filter_attaches_the_current_request_id() -> None:
    token = current_request_id.set("req-42")
    try:
        record = make_record()
        RequestIdFilter().filter(record)
    finally:
        current_request_id.reset(token)
    assert record.request_id == "req-42"


def test_json_formatter_writes_known_fields_only() -> None:
    record = make_record(request_id="r1", status=200, cache="HIT", secret=object())

    payload = json.loads(JsonFormatter().format(record))

    assert payload["message"] == "hit /a"
    assert payload["level"] == "info"
    assert payload["request_id"] == "r1"
    assert payload["status"] == 200
    assert payload["cache"] == "HIT"
    assert "secret" not in payload
    assert payload["ts"].endswith("+00:00")


def test_configure_logging_json(capsys: pytest.CaptureFixture[str]) -> None:
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        configure_logging("INFO", fmt="json")
        logging.getLogger("caching_proxy.test").info("hello")
        line = capsys.readouterr().err.strip().splitlines()[-1]
        assert json.loads(line)["message"] == "hello"
    finally:
        root.handlers[:], root.level = saved[0], saved[1]
