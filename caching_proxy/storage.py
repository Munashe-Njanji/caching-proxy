"""Persisting the cache to a file between restarts.

The file is JSON Lines: a header line ``{"version": 2}``, then one JSON
object per entry. Writing and reading one entry at a time keeps the extra
memory a save or a load needs to about one entry, rather than a second,
base64-encoded copy of the whole cache. Files in the 1.x and 2.x format (a
single JSON object, version 1) are still read.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from caching_proxy.cache import CachedResponse
from caching_proxy.headers import stale_allowed

logger = logging.getLogger(__name__)

FORMAT_VERSION = 2

#: The single-object format written up to 2.x, still accepted on load.
LEGACY_FORMAT_VERSION = 1


def encode_entry(entry: CachedResponse) -> dict[str, Any]:
    """Turn an entry into JSON-safe data. Bodies are base64 so binary survives."""
    return {
        "status": entry.status,
        "headers": [list(pair) for pair in entry.headers],
        "body": base64.b64encode(entry.body).decode("ascii"),
        "stored_at": entry.stored_at,
        "expires_at": entry.expires_at,
        "allow_stale": entry.allow_stale,
    }


def decode_entry(data: Mapping[str, Any]) -> CachedResponse:
    """Inverse of :func:`encode_entry`. Raises ``ValueError`` on malformed data."""
    try:
        headers = tuple((str(name), str(value)) for name, value in data["headers"])
        # Files written before 2.0 have no allow_stale field. Defaulting it to
        # True would let --stale-if-error serve an old entry that said
        # must-revalidate, so it is worked out from the stored headers instead.
        allow_stale = bool(data["allow_stale"]) if "allow_stale" in data else stale_allowed(headers)
        return CachedResponse(
            status=int(data["status"]),
            headers=headers,
            body=base64.b64decode(data["body"], validate=True),
            stored_at=float(data["stored_at"]),
            expires_at=float(data["expires_at"]),
            allow_stale=allow_stale,
        )
    except (KeyError, TypeError, binascii.Error) as exc:
        raise ValueError(f"malformed cache entry: {exc}") from exc


def _parse_header(line: str) -> int | None:
    """The version in a version 2 header line, or ``None`` if the line isn't one."""
    if len(line) > 256:  # a whole version 1 file on one line, not a header
        return None
    try:
        header = json.loads(line)
    except json.JSONDecodeError:
        return None
    if isinstance(header, dict) and set(header) == {"version"}:
        version = header["version"]
        return version if isinstance(version, int) else -1
    return None


class JsonFileStore:
    """Reads and writes cache entries to a JSON Lines file.

    Writes are atomic: the data goes to a temporary file in the same
    directory, which then replaces the real file in one step. A crash
    mid-write leaves the previous file intact instead of a truncated one.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, CachedResponse]:
        """Return the saved entries, or an empty dict if there is nothing usable.

        A missing, unreadable or corrupt file is logged and treated as empty,
        so a bad cache file never stops the proxy from starting. A damaged
        entry is skipped; the rest still load.
        """
        if not self.path.exists():
            logger.info("No cache file at %s, starting with an empty cache", self.path)
            return {}
        try:
            with self.path.open(encoding="utf-8") as file:
                first = file.readline()
                header = _parse_header(first)
                if header == FORMAT_VERSION:
                    return self._load_lines(file)
                if header is None:
                    # Not a version 2 header: maybe a whole-file version 1 cache.
                    return self._load_legacy(first + file.read())
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("Ignoring unreadable cache file %s: %s", self.path, exc)
            return {}
        self._unknown_format()
        return {}

    def _unknown_format(self) -> None:
        logger.warning(
            "Ignoring cache file %s: unknown format (expected version %d)",
            self.path,
            FORMAT_VERSION,
        )

    def _load_lines(self, lines: Iterable[str]) -> dict[str, CachedResponse]:
        entries: dict[str, CachedResponse] = {}
        for number, line in enumerate(lines, start=2):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                if not isinstance(data, dict):
                    raise ValueError("not an object")
                entries[str(data["key"])] = decode_entry(data)
            except (json.JSONDecodeError, KeyError, ValueError) as exc:
                logger.warning("Skipping line %d of %s: %s", number, self.path, exc)
        return entries

    def _load_legacy(self, text: str) -> dict[str, CachedResponse]:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            logger.warning("Ignoring unreadable cache file %s: %s", self.path, exc)
            return {}
        if not isinstance(raw, dict) or raw.get("version") != LEGACY_FORMAT_VERSION:
            self._unknown_format()
            return {}
        stored = raw.get("entries")
        if not isinstance(stored, dict):
            logger.warning("Ignoring cache file %s: 'entries' is not an object", self.path)
            return {}
        entries: dict[str, CachedResponse] = {}
        for key, data in stored.items():
            try:
                entries[str(key)] = decode_entry(data)
            except ValueError as exc:
                logger.warning("Skipping cache entry %r: %s", key, exc)
        return entries

    def save(self, entries: Mapping[str, CachedResponse]) -> None:
        """Atomically replace the file with ``entries``, writing one entry at a time."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                tmp.write(json.dumps({"version": FORMAT_VERSION}) + "\n")
                for key, entry in entries.items():
                    line = {"key": key, **encode_entry(entry)}
                    tmp.write(json.dumps(line, separators=(",", ":")) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def clear(self) -> int:
        """Empty the file and return how many entries it held."""
        count = len(self.load())
        self.save({})
        return count
