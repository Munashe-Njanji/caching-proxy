"""Persisting the cache to a JSON file between restarts."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from caching_proxy.cache import CachedResponse
from caching_proxy.headers import stale_allowed

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1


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


class JsonFileStore:
    """Reads and writes cache entries to a single JSON file.

    Writes are atomic: the data goes to a temporary file in the same
    directory, which then replaces the real file in one step. A crash
    mid-write leaves the previous file intact instead of a truncated one.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, CachedResponse]:
        """Return the saved entries, or an empty dict if there is nothing usable.

        A missing, unreadable or corrupt file is logged and treated as empty,
        so a bad cache file never stops the proxy from starting.
        """
        if not self.path.exists():
            logger.info("No cache file at %s, starting with an empty cache", self.path)
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring unreadable cache file %s: %s", self.path, exc)
            return {}

        if not isinstance(raw, dict) or raw.get("version") != FORMAT_VERSION:
            logger.warning(
                "Ignoring cache file %s: unknown format (expected version %d)",
                self.path,
                FORMAT_VERSION,
            )
            return {}

        entries: dict[str, CachedResponse] = {}
        stored = raw.get("entries")
        if not isinstance(stored, dict):
            logger.warning("Ignoring cache file %s: 'entries' is not an object", self.path)
            return {}
        for key, data in stored.items():
            try:
                entries[str(key)] = decode_entry(data)
            except ValueError as exc:
                logger.warning("Skipping cache entry %r: %s", key, exc)
        return entries

    def save(self, entries: Mapping[str, CachedResponse]) -> None:
        """Atomically replace the file with ``entries``."""
        payload = {
            "version": FORMAT_VERSION,
            "entries": {key: encode_entry(entry) for key, entry in entries.items()},
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp:
                json.dump(payload, tmp, separators=(",", ":"))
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
