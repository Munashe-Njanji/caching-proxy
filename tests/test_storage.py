import json
import logging
from pathlib import Path

import pytest

from caching_proxy.cache import CachedResponse
from caching_proxy.storage import (
    FORMAT_VERSION,
    LEGACY_FORMAT_VERSION,
    JsonFileStore,
    decode_entry,
    encode_entry,
)

ENTRY = CachedResponse(
    status=200,
    headers=(("Content-Type", "image/png"), ("Set-Thing", "a"), ("Set-Thing", "b")),
    body=bytes(range(256)),
    stored_at=100.0,
    expires_at=400.0,
)


def test_entry_round_trip_preserves_binary_and_repeated_headers() -> None:
    assert decode_entry(encode_entry(ENTRY)) == ENTRY


def test_allow_stale_round_trips() -> None:
    strict = CachedResponse(200, (), b"", stored_at=1, expires_at=2, allow_stale=False)
    assert decode_entry(encode_entry(strict)).allow_stale is False
    assert decode_entry(encode_entry(ENTRY)).allow_stale is True


@pytest.mark.parametrize(
    ("cache_control", "allow_stale"),
    [
        (None, True),
        ("max-age=60", True),
        ("s-maxage=60, must-revalidate", False),
        ("max-age=60, proxy-revalidate", False),
        ("s-maxage=60", False),
    ],
)
def test_entries_from_older_files_derive_allow_stale_from_their_headers(
    cache_control: str | None, allow_stale: bool
) -> None:
    headers = [["Content-Type", "application/json"]]
    if cache_control is not None:
        headers.append(["Cache-Control", cache_control])
    legacy = {  # the 1.x entry format, which had no allow_stale field
        "status": 200,
        "headers": headers,
        "body": "e30=",
        "stored_at": 100.0,
        "expires_at": 160.0,
    }
    assert decode_entry(legacy).allow_stale is allow_stale


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"status": 200, "headers": [], "body": "!!not base64!!", "stored_at": 1, "expires_at": 2},
        {"status": 200, "headers": None, "body": "", "stored_at": 1, "expires_at": 2},
    ],
)
def test_decode_rejects_malformed_entries(data: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="malformed"):
        decode_entry(data)


def test_save_then_load(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "nested" / "cache.json")

    store.save({"/img": ENTRY})

    assert store.load() == {"/img": ENTRY}
    assert not list(store.path.parent.glob("*.tmp")), "temporary file was left behind"


def test_missing_file_loads_as_empty(tmp_path: Path) -> None:
    assert JsonFileStore(tmp_path / "absent.json").load() == {}


@pytest.mark.parametrize(
    "contents",
    [
        "{not json",
        json.dumps({"/products": {"headers": {}, "content": "legacy format"}}),
        json.dumps({"version": LEGACY_FORMAT_VERSION, "entries": []}),
        json.dumps({"version": 99, "entries": {}}),
        '{"version": 99}\n',
        '{"version": "2"}\n',
    ],
)
def test_unusable_files_load_as_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, contents: str
) -> None:
    path = tmp_path / "cache.json"
    path.write_text(contents, encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert JsonFileStore(path).load() == {}
    assert "Ignoring" in caplog.text


def test_bad_entries_are_skipped_but_good_ones_load(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    path.write_text(
        json.dumps(
            {
                "version": LEGACY_FORMAT_VERSION,
                "entries": {"/good": encode_entry(ENTRY), "/bad": {"status": 200}},
            }
        ),
        encoding="utf-8",
    )

    assert JsonFileStore(path).load() == {"/good": ENTRY}


def test_clear_reports_how_many_entries_were_removed(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "cache.json")
    store.save({"/a": ENTRY, "/b": ENTRY})

    assert store.clear() == 2
    assert store.load() == {}


def test_files_are_json_lines_with_one_entry_per_line(tmp_path: Path) -> None:
    store = JsonFileStore(tmp_path / "cache.json")
    store.save({"/a": ENTRY, "/b ae=gzip": ENTRY})

    lines = store.path.read_text(encoding="utf-8").splitlines()

    assert json.loads(lines[0]) == {"version": FORMAT_VERSION}
    assert [json.loads(line)["key"] for line in lines[1:]] == ["/a", "/b ae=gzip"]


def test_files_from_older_versions_still_load(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    legacy = {"version": LEGACY_FORMAT_VERSION, "entries": {"/img": encode_entry(ENTRY)}}
    path.write_text(json.dumps(legacy, separators=(",", ":")), encoding="utf-8")
    store = JsonFileStore(path)

    assert store.load() == {"/img": ENTRY}
    store.save(store.load())  # the next save upgrades the file
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[0])["version"] == 2


def test_damaged_lines_are_skipped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    store = JsonFileStore(tmp_path / "cache.json")
    store.save({"/a": ENTRY, "/b": ENTRY})
    lines = store.path.read_text(encoding="utf-8").splitlines()
    lines.insert(2, '{"key": "/broken", "status": 200')  # cut off mid-write
    lines.insert(3, "[]")
    store.path.write_text("\n".join(lines) + "\n\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert store.load() == {"/a": ENTRY, "/b": ENTRY}
    assert "Skipping line 3" in caplog.text
