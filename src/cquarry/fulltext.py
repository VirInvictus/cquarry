"""Content search that says how far its answer can be trusted (issue #305).

:meth:`CalibreDB.search_book_text` searches whatever text Calibre has
extracted. It cannot say whether a book was missing from the index or indexed
from an older file. The functions here check each catalogued format in an
explicit scope against the file on disk, and report "no matches" only when
every one of them was checked.

Calibre records the SHA-1 and size of the file it extracted, and the SHA-1 of
the text. It records no extractor name or version, so none is reported.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Collection, Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, get_args

from cquarry._db_annotations import _extract_folded_snippet
from cquarry._db_hydration import (
    _is_schema_error,
    _require_book_id,
    _usable_format_code,
)
from cquarry._db_snapshot import _close_ro_handle, _open_ro_with_snapshot
from cquarry.helpers import _book_directory, _contained_path, _format_file_path
from cquarry.search import _fold

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "FormatTextEvidence",
    "TextCoverage",
    "TextMatch",
    "TextSearchReport",
    "search_text_evidence",
    "text_coverage",
]

TextStatus = Literal[
    "verified",
    "dirty",
    "stale",
    "failed",
    "absent",
    "unreadable",
    "unsupported",
    "unknown",
]

# Calibre extracts no text from its comic formats.
_IMAGE_FORMATS = frozenset({"CB7", "CBC", "CBR", "CBZ"})
_SHA1 = re.compile(r"[0-9a-f]{40}", re.IGNORECASE)
_MAX_SNIPPET_CHARS = 4000


@dataclass(frozen=True)
class FormatTextEvidence:
    """What is known about one format's extracted text.

    ``"verified"`` means the text was extracted from the bytes now on disk and
    is intact. ``source_*`` fields describe the current file and are None when
    it was not read.
    """

    book_id: int
    book_uuid: str
    format: str
    status: TextStatus
    reason: str
    indexed_sha1: str | None = None
    indexed_size: int | None = None
    indexed_at: float | None = None
    text_sha1: str | None = None
    source_sha1: str | None = None
    source_sha256: str | None = None
    source_size: int | None = None


@dataclass(frozen=True)
class TextCoverage:
    """Extraction evidence for every catalogued format in a scope.

    ``formats`` is the requested filter, or None. ``uncovered_ids`` are scoped
    books with no format to check.
    """

    library_uuid: str | None
    sidecar: Literal["available", "missing", "unreadable"]
    scope: tuple[int, ...]
    formats: tuple[str, ...] | None
    entries: tuple[FormatTextEvidence, ...]
    uncovered_ids: tuple[int, ...]

    @property
    def counts(self) -> dict[str, int]:
        """Number of formats per status, including the zeros."""
        out = dict.fromkeys(get_args(TextStatus), 0)
        for entry in self.entries:
            out[entry.status] += 1
        return out

    @property
    def complete(self) -> bool:
        """Whether every scoped book was checked and every format is verified."""
        return not self.uncovered_ids and all(
            entry.status == "verified" for entry in self.entries
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the evidence as JSON-compatible data."""
        return {**asdict(self), "counts": self.counts, "complete": self.complete}


@dataclass(frozen=True)
class TextMatch:
    """One format whose extracted text contains the query.

    Only a ``"verified"`` match describes the current file.
    """

    book_id: int
    format: str
    status: TextStatus
    snippet: str


@dataclass(frozen=True)
class TextSearchReport:
    """One page of matches with the coverage behind the whole search.

    ``"found"`` needs a verified match. ``"no_matches"`` needs complete
    coverage. Everything else is ``"inconclusive"``, including matches seen
    only in text that is not verified.
    """

    query: str
    outcome: Literal["found", "no_matches", "inconclusive"]
    total_matches: int
    verified_matches: int
    offset: int
    limit: int
    matches: tuple[TextMatch, ...]
    coverage: TextCoverage

    def to_dict(self) -> dict[str, Any]:
        """Return the report as JSON-compatible data."""
        return {**asdict(self), "coverage": self.coverage.to_dict()}


@contextmanager
def _sidecar(db: CalibreDB):
    """Yield ``(connection, state)`` for a private read-only sidecar handle."""
    library = os.path.dirname(db.db_path)
    try:
        path = _contained_path(library, "full-text-search.db")
        os.stat(path)
    except FileNotFoundError:
        yield None, "missing"
        return
    except OSError, ValueError:
        yield None, "unreadable"
        return
    conn = snapshot = None
    try:
        conn, snapshot = _open_ro_with_snapshot(
            path,
            "SELECT 1 FROM books_text, dirtied_formats LIMIT 1",
            prefix="cquarry_fts_",
            leash=db.SNAPSHOT_LEASH,
        )
    except OSError, sqlite3.DatabaseError:
        yield None, "unreadable"
        return
    try:
        yield conn, "available"
    finally:
        _close_ro_handle(conn, snapshot)


def _digests(path: str) -> tuple[str, str, int]:
    sha1 = hashlib.sha1(usedforsecurity=False)
    sha256 = hashlib.sha256()
    size = 0
    with open(path, "rb") as stream:
        while chunk := stream.read(1024 * 1024):
            sha1.update(chunk)
            sha256.update(chunk)
            size += len(chunk)
    return sha1.hexdigest(), sha256.hexdigest(), size


def _assess(
    entry: FormatTextEvidence,
    row: sqlite3.Row | None,
    dirty: bool,
    root: str,
    sources: dict[tuple[int, str], tuple[str, str]],
) -> FormatTextEvidence:
    if row is not None:
        entry = replace(
            entry,
            indexed_sha1=row["format_hash"] or None,
            indexed_size=row["format_size"],
            indexed_at=row["timestamp"],
            text_sha1=row["text_hash"] or None,
        )
    if dirty:
        return replace(entry, status="dirty", reason="queued for extraction")
    if row is None:
        if entry.format in _IMAGE_FORMATS:
            return replace(
                entry, status="unsupported", reason="Calibre extracts no comic text"
            )
        return replace(entry, status="absent", reason="no extraction is recorded")
    if (row["err_msg"] or "").strip():
        return replace(entry, status="failed", reason="Calibre recorded an error")
    try:
        directory, name = sources[entry.book_id, entry.format]
        path = _format_file_path(_book_directory(root, directory), name, entry.format)
        sha1, sha256, size = _digests(path)
    except KeyError, OSError, ValueError:
        return replace(
            entry, status="unreadable", reason="the format file could not be read"
        )
    entry = replace(entry, source_sha1=sha1, source_sha256=sha256, source_size=size)
    if not _SHA1.fullmatch(entry.indexed_sha1 or ""):
        return replace(
            entry, status="unknown", reason="the recorded file hash is not a SHA-1"
        )
    if entry.indexed_sha1.lower() != sha1 or entry.indexed_size != size:
        return replace(
            entry, status="stale", reason="the file changed after extraction"
        )
    return replace(entry, status="verified", reason="extracted from the current file")


def _read_text(
    conn: sqlite3.Connection, entry: FormatTextEvidence
) -> tuple[FormatTextEvidence, str]:
    """Read one text and withdraw ``verified`` when it does not check out."""
    try:
        row = conn.execute(
            "SELECT format_hash, text_hash, CAST(searchable_text AS BLOB) AS body "
            "FROM books_text WHERE book = ? AND upper(format) = ?",
            (entry.book_id, entry.format),
        ).fetchone()
    except sqlite3.DatabaseError:
        return replace(
            entry, status="unknown", reason="the extracted text could not be read"
        ), ""
    if row is None or (
        (row["format_hash"] or None, row["text_hash"] or None)
        != (entry.indexed_sha1, entry.text_sha1)
    ):
        return replace(
            entry, status="unknown", reason="the index changed during the read"
        ), ""
    body = row["body"] or b""
    text = body.decode("utf-8", "replace")
    if entry.status == "verified" and (
        not body
        or hashlib.sha1(body, usedforsecurity=False).hexdigest()
        != (entry.text_sha1 or "").lower()
    ):
        entry = replace(
            entry,
            status="unknown",
            reason="the extracted text does not match its recorded hash",
        )
    return entry, text


def _scoped_books(db: CalibreDB, scope: tuple[int, ...]) -> dict[int, str]:
    """Read only the selected books' IDs and UUIDs before validating the scope."""
    if db._books_by_id is not None:
        return {
            book: row["uuid"] or ""
            for book in scope
            if (row := db._books_by_id.get(book)) is not None
        }
    tail = " FROM books WHERE id IN (SELECT value FROM json_each(?))"
    ids = (json.dumps(scope),)
    try:
        rows = db.conn.execute("SELECT id, uuid" + tail, ids)
    except sqlite3.OperationalError as exc:
        if not _is_schema_error(exc):
            raise
        # Ancient schemas without the book UUID column degrade like hydration.
        rows = db.conn.execute("SELECT id, NULL" + tail, ids)
    return {book: uuid or "" for book, uuid in rows}


def _scoped_formats(db: CalibreDB, scope: tuple[int, ...]) -> dict[int, set[str]]:
    """Read only the selected books' safe format codes, without hydrating rows."""
    if db._books_by_id is not None:
        return {
            book: {f.strip().upper() for f in db._books_by_id[book]["formats"]} - {""}
            for book in scope
        }
    formats: dict[int, set[str]] = {}
    for book, fmt in db.conn.execute(
        "SELECT book, format FROM data WHERE book IN (SELECT value FROM json_each(?))",
        (json.dumps(scope),),
    ):
        if _usable_format_code(fmt):
            formats.setdefault(book, set()).add(fmt.strip().upper())
    return formats


def _scan(
    db: CalibreDB,
    book_ids: Iterable[int],
    formats: Collection[str] | None,
    max_books: int,
    visit: Any = None,
) -> TextCoverage:
    scope = tuple(sorted({_require_book_id(book) for book in book_ids}))
    if not scope:
        raise ValueError("book_ids must name at least one book")
    books = _scoped_books(db, scope)
    missing = set(scope) - books.keys()
    if missing:
        shown = ", ".join(map(str, sorted(missing)[:10]))
        raise ValueError(f"No such book IDs ({len(missing)}): {shown}")
    if isinstance(max_books, bool) or not isinstance(max_books, int) or max_books < 1:
        # True is an int: it capped every scan at one book (#363).
        raise ValueError("max_books must be a positive integer")
    if len(scope) > max_books:
        raise ValueError(
            f"{len(scope)} books selected, more than max_books={max_books}"
        )
    wanted = None
    if formats is not None:
        if isinstance(formats, str):
            raise TypeError("formats must be a collection of names")
        wanted = tuple(sorted({f.strip().upper() for f in formats} - {""}))
        if not wanted:
            raise ValueError("formats must name at least one format")
    pending = []
    uncovered = []
    available = _scoped_formats(db, scope)
    for book, uuid in books.items():
        held = available.get(book, set())
        if wanted is not None:
            held &= set(wanted)
        if not held:
            uncovered.append(book)
        pending.extend(
            FormatTextEvidence(book, uuid, fmt, "unknown", "") for fmt in held
        )
    pending.sort(key=lambda e: (e.book_id, e.format))
    entries = []
    with _sidecar(db) as (conn, state):
        rows: dict[tuple[int, str], sqlite3.Row] = {}
        dirty: set[tuple[int, str]] = set()
        ids = json.dumps(scope)
        if conn is not None:
            try:
                for row in conn.execute(
                    "SELECT book, format, format_hash, format_size, text_hash, "
                    "err_msg, timestamp FROM books_text "
                    "WHERE book IN (SELECT value FROM json_each(?))",
                    (ids,),
                ):
                    rows[row["book"], row["format"].upper()] = row
                dirty = {
                    (row["book"], row["format"].upper())
                    for row in conn.execute(
                        "SELECT book, format FROM dirtied_formats "
                        "WHERE book IN (SELECT value FROM json_each(?))",
                        (ids,),
                    )
                }
            except sqlite3.DatabaseError:
                state = "unreadable"
        root = os.path.dirname(os.path.abspath(db.db_path))
        sources: dict[tuple[int, str], tuple[str, str]] = {}
        if state == "available" and rows and pending:
            # Fetch only this scope. Keep raw components so _assess still
            # checks the current path just before reading each indexed file.
            for book, fmt, directory, name in db.conn.execute(
                "SELECT d.book, upper(d.format), b.path, d.name "
                "FROM data d JOIN books b ON b.id = d.book "
                "WHERE d.book IN (SELECT value FROM json_each(?))",
                (ids,),
            ):
                sources.setdefault((book, fmt), (directory, name))
        for entry in pending:
            key = (entry.book_id, entry.format)
            if state == "unreadable":
                entries.append(replace(entry, reason="the index could not be read"))
                continue
            if state == "missing":
                entries.append(
                    replace(entry, status="absent", reason="the library has no index")
                )
                continue
            entry = _assess(entry, rows.get(key), key in dirty, root, sources)
            if key in rows and entry.status in (
                "verified",
                "dirty",
                "stale",
                "unknown",
            ):
                entry, text = _read_text(conn, entry)
                if visit is not None and text:
                    visit(entry, text)
            entries.append(entry)
    return TextCoverage(
        library_uuid=db.get_library_uuid(),
        sidecar=state,
        scope=scope,
        formats=wanted,
        entries=tuple(entries),
        uncovered_ids=tuple(sorted(uncovered)),
    )


def text_coverage(
    db: CalibreDB,
    *,
    book_ids: Iterable[int],
    formats: Collection[str] | None = None,
    max_books: int = 500,
) -> TextCoverage:
    """Check the extracted text of every catalogued format in a scope.

    This reads and hashes each indexed format file, so its cost follows the
    size of the files. An empty scope, an unknown ID, or more books than
    ``max_books`` raises ``ValueError``. Nothing is queued or re-indexed.
    """
    return _scan(db, book_ids, formats, max_books)


def search_text_evidence(
    db: CalibreDB,
    query: str,
    *,
    book_ids: Iterable[int],
    formats: Collection[str] | None = None,
    offset: int = 0,
    limit: int = 50,
    snippet_size: int = 32,
    max_books: int = 500,
) -> TextSearchReport:
    """Search extracted text and report whether the answer can be relied on.

    The query matches as a substring, ignoring case, accents, and differences in
    white space, so a phrase is found across a line break. Matches are ordered by book ID and format, and the totals
    cover every page. ``snippet_size`` is the excerpt length in words, from 1
    to 64. Every answer is about Calibre's extraction of the current file. The
    extraction can itself lose or garble text, and a match does not locate the
    passage in the book.
    """
    if not isinstance(query, str):
        # A non-string joined its repr into the search and crashed on
        # .split() (#363).
        raise TypeError("query must be a string")
    phrase = " ".join(query.split())
    needle = _fold(phrase)
    if not needle:
        raise ValueError("query must not be empty")
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a non-negative integer")
    if type(snippet_size) is not int or not 1 <= snippet_size <= 64:
        raise ValueError("snippet_size must be from 1 to 64")
    total = verified = 0
    matches: list[TextMatch] = []

    def visit(entry: FormatTextEvidence, text: str) -> None:
        nonlocal total, verified
        text = " ".join(text.split())
        if needle not in _fold(text):
            return
        if offset <= total < offset + limit:
            snippet = _extract_folded_snippet(text, phrase, snippet_size=snippet_size)
            matches.append(
                TextMatch(
                    entry.book_id,
                    entry.format,
                    entry.status,
                    (snippet or "")[:_MAX_SNIPPET_CHARS],
                )
            )
        total += 1
        verified += entry.status == "verified"

    coverage = _scan(db, book_ids, formats, max_books, visit)
    if verified:
        outcome = "found"
    elif coverage.complete:
        outcome = "no_matches"
    else:
        outcome = "inconclusive"
    return TextSearchReport(
        query=query,
        outcome=outcome,
        total_matches=total,
        verified_matches=verified,
        offset=offset,
        limit=limit,
        matches=tuple(matches),
        coverage=coverage,
    )
