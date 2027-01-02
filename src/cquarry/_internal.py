"""Private cross-module helpers for the v2.22-v3.4 module wave (#366).

The one canonical-JSON serializer and the one streamed file digest behind
every digest in the package, plus small checks that several modules share.
This module imports nothing from cquarry, so both read-side and write-side modules route through it and the read/write
fence stays untouched.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any


def canonical_json(value: Any, *, ensure_ascii: bool = False) -> str:
    """Deterministic JSON: sorted keys, tight separators, no NaN/Infinity.

    ``ensure_ascii=True`` preserves the catalogue v1 snapshot digest
    form; every other digest in the package speaks the UTF-8 form.
    """
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=ensure_ascii,
        allow_nan=False,
    )


def text_sha256(text: str, *, field: str = "text") -> str:
    """The SHA-256 of a text's UTF-8 form.

    A lone surrogate has none, and raises ``ValueError`` naming ``field``
    instead of a raw codec error (#385, #413, #582).
    """
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    except UnicodeEncodeError as error:
        raise ValueError(f"{field} is not encodable as UTF-8: {error}") from error


def require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    """Return ``value`` if it is an integer, and refuse a boolean."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}")
    return value


def annotation_cfis(kind: str, data: Any) -> tuple[str, ...]:
    """The CFI strings a decoded ``annot_data`` payload anchors to."""
    if not isinstance(data, dict):
        return ()
    keys = {"highlight": ("start_cfi", "end_cfi"), "bookmark": ("pos",)}.get(
        kind, ("start_cfi", "end_cfi", "pos", "cfi")
    )
    return tuple(
        data[key] for key in keys if isinstance(data.get(key), str) and data[key]
    )


def file_sha256(path: str | os.PathLike[str]) -> str:
    """The SHA-256 of a file's bytes, streamed.

    ``hashlib.file_digest`` reads in chunks internally, so hand-rolled
    1 MiB loops behave identically. Errors (a missing or unreadable
    path) raise.
    """
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_sha256_or_none(path: str | os.PathLike[str]) -> str | None:
    """Stream a file digest, returning None when the file cannot be read."""
    try:
        return file_sha256(path)
    except OSError:
        return None


def is_iso_datetime(value: str) -> bool:
    """Whether ``value`` is an ISO 8601 date or datetime."""
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def remove_empty_directory(path: Path) -> None:
    """Remove ``path`` if it is an empty directory, and ignore it otherwise."""
    with contextlib.suppress(OSError):
        path.rmdir()
