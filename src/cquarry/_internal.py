"""Private cross-module helpers for the v2.22-v3.4 module wave (#366).

The one canonical-JSON serializer and the one streamed file digest behind
every digest in the package. This module imports nothing from cquarry, so
both read-side and write-side modules route through it and the read/write
fence stays untouched.
"""

from __future__ import annotations

import hashlib
import json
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


def file_sha256(path: str) -> str:
    """The SHA-256 of a file's bytes, streamed.

    ``hashlib.file_digest`` reads in chunks internally, so hand-rolled
    1 MiB loops behave identically. Errors (a missing or unreadable
    path) raise.
    """
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_sha256_or_none(path: str) -> str | None:
    """Stream a file digest, returning None when the file cannot be read."""
    try:
        return file_sha256(path)
    except OSError:
        return None
