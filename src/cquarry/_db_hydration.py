"""Book hydration, entity/format/cover/data-file reads, and composed queries mixin."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import stat
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

from cquarry._atomic_files import _atomic_output
from cquarry._internal import file_sha256
from cquarry.helpers import (
    DEFAULT_HIERARCHY_SEPARATOR,
    SENTINEL_DATE_PREFIXES,
    _book_directory,
    _book_file,
    _contained_path,
    _data_directory,
    _format_file_path,
    _tag_prefixes,
    hierarchy_components,
    is_safe_book_path,
    is_safe_file_name,
    isbn_normalize,
    koreader_partial_md5,
    safe_data_relpath,
    strip_html,
    title_sort,
    unpipe_author,
)
from cquarry.opf import parse_opf
from cquarry.search import _fold

_TRASH_DIR_NAME = ".caltrash"
_TRASH_CATEGORIES = ("b", "f")
_TRASH_NON_FORMAT_FILES = frozenset(
    {"metadata.opf", "metadata.json", "cover.jpg", "cover.png"}
)


def _trash_opf_summary(opf_path: str) -> tuple[str | None, str | None]:
    """Read (title, author_display) from a trashed metadata.opf without raising.

    A thin wrapper over :func:`cquarry.opf.parse_opf` (issue #259): the
    hand-rolled ElementTree walk this used to duplicate drifted from the
    parser's own rules -- the wrapper inherits parse_opf's role
    handling, sanitization, and every future fix in one place.
    """
    try:
        with open(opf_path, "rb") as stream:
            meta = parse_opf(stream.read())
    except OSError, ValueError:
        return None, None
    authors = [unpipe_author(a).strip() for a in meta["authors"]]
    title = (meta["title"] or "").strip() or None
    return title, (" & ".join(a for a in authors if a) or None)


def _trash_json_summary(json_path: str) -> tuple[str | None, str | None]:
    """Read (title, author_display) from a trashed metadata.json without raising."""
    try:
        with open(json_path, encoding="utf-8") as f:
            payload = json.load(f)
    except OSError, ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    raw_title = payload.get("title")
    title = (
        str(raw_title).strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )
    raw_authors = payload.get("authors")
    author: str | None = None
    if isinstance(raw_authors, list):
        cleaned = [
            unpipe_author(str(a).strip())
            for a in raw_authors
            if isinstance(a, str) and a.strip()
        ]
        author = " & ".join(cleaned) if cleaned else None
    elif isinstance(raw_authors, str) and raw_authors.strip():
        author = unpipe_author(raw_authors.strip())
    return title, author


def _usable_format_code(fmt: object) -> bool:
    return (
        isinstance(fmt, str)
        and bool(fmt.strip())
        and not fmt.rstrip().endswith(".")
        and is_safe_file_name(fmt)
    )


def _reject_boolean_book_id(book_id: object) -> None:
    if isinstance(book_id, bool):
        raise TypeError("book_id must be an integer, got bool")


def _checked_book_ids(
    book_ids: Iterable[int] | None, *, require_int: bool = False
) -> Sequence[int] | set[int] | frozenset[int] | None:
    if book_ids is None:
        return None
    _reject_boolean_book_id(book_ids)
    ids = (
        book_ids
        if isinstance(book_ids, (list, tuple, range, set, frozenset))
        else tuple(book_ids)
    )
    for book_id in ids:
        _reject_boolean_book_id(book_id)
        if require_int and not isinstance(book_id, int):
            raise TypeError(
                f"book_ids must hold integers, got {type(book_id).__name__}"
            )
    return ids


def _coerce_book_id(book_id: int | str) -> int | None:
    _reject_boolean_book_id(book_id)
    if isinstance(book_id, int):
        return book_id
    if not isinstance(book_id, str):
        raise TypeError(f"book_id must be an integer, got {type(book_id).__name__}")
    try:
        return int(book_id)
    except ValueError:
        return None


class _FormatLookupError(ValueError):
    """The requested book or format is absent from the catalogue."""


def _is_schema_error(exc: sqlite3.OperationalError) -> bool:
    """True when an OperationalError is the documented degrade shape: the
    statement hit a schema that predates the table or column it names.

    The degrade arms exist for ancient schemas only (spec section 3.1:
    reads never crash on them). A locked or I/O error is NOT a schema
    shape -- swallowing it silently cached empty uuids and identifiers
    for every book (issue #190) -- so anything else propagates."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code == sqlite3.SQLITE_ERROR
    message = str(exc).lower()
    return "no such table" in message or "no such column" in message


def _list_trash_entries(db_path: str, conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Shared read-only inventory of ``.caltrash/b`` and ``.caltrash/f``.

    Returns rich entries sorted newest-first (``-mtime``):
    ``{category, book_id, mtime, files, title, author, formats, restorable}``.
    """
    library_dir = os.path.dirname(os.path.abspath(db_path))
    trash_root = os.path.join(library_dir, _TRASH_DIR_NAME)
    if not os.path.isdir(trash_root):
        return []
    # Refuse a symlinked root or category exactly like the write verbs
    # (#170/#185): os.path.isdir() follows links, so without the
    # containment check the inventory would walk whatever the link
    # points at outside the library.
    _contained_path(library_dir, _TRASH_DIR_NAME)

    live_books: dict[int, tuple[str | None, str | None]] = {}
    try:
        for row in conn.execute("SELECT id, title FROM books"):
            live_books[int(row[0])] = (row[1], None)
        authors_by_book: dict[int, list[str]] = {}
        for row in conn.execute(
            "SELECT bal.book, a.name FROM books_authors_link bal "
            "JOIN authors a ON a.id = bal.author ORDER BY bal.id"
        ):
            authors_by_book.setdefault(int(row[0]), []).append(unpipe_author(row[1]))
        for bid, (title, _) in list(live_books.items()):
            alist = authors_by_book.get(bid)
            live_books[bid] = (title, " & ".join(alist) if alist else None)
    except sqlite3.OperationalError as exc:
        if not _is_schema_error(exc):
            raise
        live_books = {}
    except sqlite3.ProgrammingError:
        live_books = {}

    out: list[dict[str, Any]] = []
    for category, label in zip(_TRASH_CATEGORIES, ("book", "format")):
        base = _contained_path(library_dir, _TRASH_DIR_NAME, category)
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            entry_path = os.path.join(base, name)
            if not os.path.isdir(entry_path) or os.path.islink(entry_path):
                continue
            try:
                mtime = os.stat(entry_path).st_mtime
            except OSError:
                mtime = 0.0
            files: list[str] = []
            for _root, _dirs, names in os.walk(entry_path):
                files.extend(names)
            try:
                top_files = [
                    fn
                    for fn in os.listdir(entry_path)
                    if os.path.isfile(os.path.join(entry_path, fn))
                    and not os.path.islink(os.path.join(entry_path, fn))
                ]
            except OSError:
                top_files = []

            book_id: int | str = int(name) if name.isdigit() else name
            title: str | None = None
            author: str | None = None
            formats: list[str] = []
            if label == "book":
                opf_path = os.path.join(entry_path, "metadata.opf")
                if "metadata.opf" in top_files:
                    title, author = _trash_opf_summary(opf_path)
                if title is None and author is None:
                    meta_json = os.path.join(entry_path, "metadata.json")
                    if "metadata.json" in top_files:
                        title, author = _trash_json_summary(meta_json)
                fmt_set: set[str] = set()
                for fn in top_files:
                    low = fn.lower()
                    if low in _TRASH_NON_FORMAT_FILES:
                        continue
                    _stem, ext = os.path.splitext(fn)
                    if ext and len(ext) > 1:
                        fmt_set.add(ext[1:].upper())
                formats = sorted(fmt_set)
                restorable = (
                    isinstance(book_id, int)
                    and book_id not in live_books
                    and "metadata.opf" in top_files
                )
            else:
                meta_json = os.path.join(entry_path, "metadata.json")
                if "metadata.json" in top_files:
                    title, author = _trash_json_summary(meta_json)
                if (
                    isinstance(book_id, int)
                    and book_id in live_books
                    and (title is None or author is None)
                ):
                    live_title, live_author = live_books[book_id]
                    if title is None:
                        title = live_title
                    if author is None:
                        author = live_author
                formats = sorted(
                    {
                        fn.upper()
                        for fn in top_files
                        if fn.lower() != "metadata.json" and fn.strip()
                    }
                )
                restorable = (
                    isinstance(book_id, int) and book_id in live_books and bool(formats)
                )

            out.append(
                {
                    "category": label,
                    "book_id": book_id,
                    "mtime": mtime,
                    "files": sorted(files),
                    "title": title,
                    "author": author,
                    "formats": formats,
                    "restorable": restorable,
                }
            )
    out.sort(key=lambda e: (-e["mtime"], e["category"], str(e["book_id"])))
    return out


_DUPLICATE_ARTICLE_RE = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)


def _duplicate_title_key(title: str) -> str:
    """Folded title key for duplicate screening: subtitle scrubbed (the
    segment before a colon), leading article dropped, whitespace collapsed."""
    text = _fold(title or "")
    text = text.split(":", 1)[0].strip()
    text = _DUPLICATE_ARTICLE_RE.sub("", text).strip()
    return re.sub(r"\s+", " ", text)


def _require_book_id(book_id: int) -> int:
    """Check before SQLite can coerce strings or a dict can alias True to 1."""
    if type(book_id) is not int:
        raise TypeError("Book IDs must be integers")
    return book_id


def _known_book_ids(db: Any, book_ids: Iterable[int]) -> tuple[int, ...]:
    """Sorted distinct IDs, refusing any that this library does not hold."""
    selected = {_require_book_id(book_id) for book_id in book_ids}
    missing = selected - set(db._get_all_book_ids())
    if missing:
        shown = ", ".join(map(str, sorted(missing)[:10]))
        raise ValueError(f"No such book IDs ({len(missing)}): {shown}")
    return tuple(sorted(selected))


# The hydrated book-row contract (spec §3.1): get_all_books() and get_book()
# MUST select the identical column set so row shapes stay identical. They
# drifted once — get_book() silently lacked `size` — hence the shared
# constant; append new fields here, never to one call site.
_BOOK_SELECT = """
    SELECT
        b.id, b.title, b.sort as title_sort, b.author_sort,
        b.timestamp, b.pubdate, b.has_cover, b.last_modified,
        b.series_index, b.path,
        s.name as series,
        r.rating,
        p.name as publisher
    FROM books b
    LEFT JOIN books_series_link bsl ON bsl.book = b.id
    LEFT JOIN series s ON s.id = bsl.series
    LEFT JOIN books_ratings_link brl ON brl.book = b.id
    LEFT JOIN ratings r ON r.id = brl.rating
    LEFT JOIN books_publishers_link bpl ON bpl.book = b.id
    LEFT JOIN publishers p ON p.id = bpl.publisher
"""


class _HydrationMixin:
    def get_all_books(self) -> list[dict[str, Any]]:
        """Fetch all books with full metadata via joins. Results are cached.

        Rows deliberately omit comment text (it can be huge); the sanctioned
        reads are :meth:`get_comments` and ``get_book(include_comments=True)``.
        """
        if self._books_cache is not None:
            # A shallow COPY (1.31.0, issue #36): the cached list itself
            # never escapes, so a caller mutating the returned list (append,
            # sort, remove) cannot corrupt the cache for every other reader.
            # The row DICTS are still shared -- mutating a row's fields was
            # always caller-owned data loss, documented; the list is what
            # the issue names.
            return list(self._books_cache)
        cur = self.conn.cursor()
        cur.execute(_BOOK_SELECT + " ORDER BY b.author_sort, b.sort")
        # First row wins per book: odd schemas carry duplicate
        # books_ratings_link rows, and the LEFT JOIN would fan a book out
        # into one row per duplicate link.
        books: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for row in cur.fetchall():
            if row["id"] in seen_ids:
                continue
            seen_ids.add(row["id"])
            books.append(dict(row))

        # Book UUIDs (per-book; the library-level UUID lives in library_id).
        # Ancient schemas without the column degrade to empty strings.
        uuidmap: dict[int, str] = {}
        try:
            for row in self.conn.execute("SELECT id, uuid FROM books"):
                uuidmap[row["id"]] = row["uuid"] or ""
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                # A locked or I/O error must surface, not silently cache
                # empty uuids for every book (issue #190).
                raise
        # Schema predates the uuid column.
        # Identifiers (EAV store: one value per type per book).
        imap: dict[int, dict[str, str]] = {}
        try:
            for row in self.conn.execute("SELECT book, type, val FROM identifiers"):
                imap.setdefault(row["book"], {})[row["type"]] = row["val"]
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                # Same narrowing as the uuid arm (issue #190).
                raise
        # Schema predates the identifiers table: reads degrade to {}.

        # Authors with their secondary columns (true sort key, link URL) as
        # arrays parallel to `authors` — link-table order throughout. Ancient
        # schemas without authors.sort/link degrade to empty strings.
        amap: dict[int, list[str]] = {}
        asortmap: dict[int, list[str]] = {}
        alinkmap: dict[int, list[str]] = {}
        try:
            rows = self.conn.execute(
                "SELECT bal.book, a.name, a.sort, a.link "
                "FROM books_authors_link bal JOIN authors a ON a.id = bal.author "
                "ORDER BY bal.id"
            )
            for row in rows:
                bid = row["book"]
                amap.setdefault(bid, []).append(row["name"])
                asortmap.setdefault(bid, []).append(row["sort"] or "")
                alinkmap.setdefault(bid, []).append(row["link"] or "")
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            for row in self.conn.execute(
                "SELECT bal.book, a.name FROM books_authors_link bal "
                "JOIN authors a ON a.id = bal.author ORDER BY bal.id"
            ):
                bid = row["book"]
                amap.setdefault(bid, []).append(row["name"])
                asortmap.setdefault(bid, []).append("")
                alinkmap.setdefault(bid, []).append("")
        # Tags
        tmap = {}
        for row in self.conn.execute(
            "SELECT btl.book, t.name FROM books_tags_link btl JOIN tags t ON t.id = btl.tag ORDER BY t.name"
        ):
            tmap.setdefault(row["book"], []).append(row["name"])
        # Languages: Calibre orders a book's languages by the link table's
        # item_order column (link id as tiebreaker); schemas predating
        # item_order keep plain insertion order.
        lmap: dict[int, list[str]] = {}
        try:
            lang_rows = list(
                self.conn.execute(
                    "SELECT bll.book, l.lang_code FROM books_languages_link bll "
                    "JOIN languages l ON l.id = bll.lang_code "
                    "ORDER BY bll.book, bll.item_order, bll.id"
                )
            )
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            lang_rows = self.conn.execute(
                "SELECT bll.book, l.lang_code FROM books_languages_link bll "
                "JOIN languages l ON l.id = bll.lang_code ORDER BY bll.book, bll.id"
            )
        for row in lang_rows:
            lmap.setdefault(row["book"], []).append(row["lang_code"])
        # Older schemas carry formats without uncompressed sizes.
        fmap = {}
        smap = {}
        try:
            format_rows = self.conn.execute(
                "SELECT book, format, uncompressed_size + 0 AS size FROM data"
            )
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            format_rows = self.conn.execute(
                "SELECT book, format, NULL AS size FROM data"
            )
        for book_id, form, size in format_rows:
            # A format value that cannot resolve to a single file component
            # inside its book directory only comes from a damaged or
            # malicious metadata.db (upstream 9.21's data-table guard,
            # 934dbc1af3): skip the row instead of exposing the escape.
            # An empty value is not a safe file name either (issue #189):
            # the old falsy carve-out let a hand-written '' row into
            # formats and its size into the sum, hiding the book from
            # find_formatless().
            if not _usable_format_code(form):
                continue
            fmap.setdefault(book_id, []).append(form)
            if size is not None:
                smap[book_id] = smap.get(book_id, 0) + size

        # Page counts: Calibre now manages them natively in books_pages_link;
        # older conventions put them in an int custom column labelled 'pages'.
        pmap = self._page_counts()

        for b in books:
            # A catalogued book directory that would escape the library
            # folder is blanked exactly like upstream's PathTable guard
            # (934dbc1af3): the cache never hands the escape spelling to
            # consumers, and the book reads as pathless (#143).
            if b["path"] and not is_safe_book_path(b["path"]):
                b["path"] = ""
            b["authors"] = amap.get(b["id"], [])
            b["author_sorts"] = asortmap.get(b["id"], [])
            b["author_links"] = alinkmap.get(b["id"], [])
            b["tags"] = tmap.get(b["id"], [])
            b["languages"] = lmap.get(b["id"], [])
            b["formats"] = fmap.get(b["id"], [])
            b["size"] = smap.get(b["id"])
            b["pages"] = pmap.get(b["id"])
            b["uuid"] = uuidmap.get(b["id"], "")
            b["identifiers"] = imap.get(b["id"], {})

        self._books_cache = books
        self._books_by_id = {b["id"]: b for b in books}
        # Same shallow-copy contract as the cached return above (issue #36).
        return list(self._books_cache)

    def _bulk_read_pays(self, selected: int) -> bool:
        """Whether one whole-library read beats a few reads per selected book.

        Measured on 20,000 books, the two cost the same when about a tenth of
        the library is selected (#592). Below that, a full read is the slow one.
        """
        if self._books_cache is not None:
            return True
        total = self.conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
        return selected * 10 >= total

    def _page_counts(self) -> dict[int, int]:
        """Book-id -> page-count map, native table first, custom column second.

        ``books_pages_link`` is upstream-managed (cache.py maintains it and
        ships the CountPages plugin results there); when absent, fall back to
        an int/float custom column labelled 'pages'. Both lookups are cached.
        """
        if self._pages_cache is not None:
            return self._pages_cache
        pages: dict[int, int] = {}
        cur = self.conn.cursor()
        try:
            for row in cur.execute(
                "SELECT book, pages FROM books_pages_link WHERE pages IS NOT NULL"
            ):
                pages[row["book"]] = int(row["pages"])
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            # schema predates the native table
        if not pages:
            col = self._pages_column()
            if col is not None:
                for bid, val in self.load_custom_column(col["name"]).items():
                    if isinstance(val, (int, float)):
                        pages[bid] = int(val)
        self._pages_cache = pages
        return self._pages_cache

    def get_page_metadata(
        self, book_id: int | None = None
    ) -> dict[int, dict[str, Any]]:
        """The full ``books_pages_link`` row per book: provenance for the
        displayed page count.

        ``pages`` alone comes through :meth:`get_all_books` /
        :meth:`get_book` / ``field()``; this surfaces the auxiliary columns
        Calibre maintains beside the count: ``algorithm`` (the CountPages
        profile that produced it), ``format`` (the format it was computed
        from), ``format_size``, ``timestamp``, and ``needs_scan`` (True =
        Calibre has queued a recount, so the stored count is stale until
        that runs). ``needs_scan`` is surfaced as a bool. Returns
        ``{book_id: {...}}`` in ascending id order, or an empty dict on
        schemas predating the native table (the ``#pages`` custom-column
        fallback is invisible here, exactly as it is to the native rows).
        """
        _reject_boolean_book_id(book_id)
        sql = (
            "SELECT book, pages, algorithm, format, format_size, "
            "timestamp, needs_scan FROM books_pages_link"
        )
        params: tuple = ()
        if book_id is not None:
            sql += " WHERE book = ?"
            params = (book_id,)
        sql += " ORDER BY book"
        try:
            rows = self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}  # schema predates the native table
        out: dict[int, dict[str, Any]] = {}
        for row in rows:
            rec = dict(row)
            rec["needs_scan"] = bool(rec["needs_scan"])
            out[row["book"]] = rec
        return out

    def get_identifiers(self, book_id: int) -> dict[str, str]:
        _reject_boolean_book_id(book_id)
        cur = self.conn.cursor()
        try:
            cur.execute("SELECT type, val FROM identifiers WHERE book = ?", (book_id,))
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}  # schema predates the identifiers table
        return {row["type"]: row["val"] for row in cur.fetchall()}

    def get_book(
        self, book_id: int | str, include_comments: bool = False
    ) -> dict[str, Any] | None:
        """Fetch a single hydrated book record without scanning the library.

        Returns the same shape as one ``get_all_books()`` row — including
        ``size``, ``uuid``, and ``identifiers`` — or None when the id does
        not exist. Rows deliberately omit comment text (it can be huge);
        pass ``include_comments=True`` to add a ``comments`` key with the
        raw stored HTML, or use :meth:`get_comments` for bulk reads.

        When ``get_all_books()`` has already hydrated the library, this is
        a zero-query fast path (#365): the cached row answers directly as
        a defensive COPY (caller mutation cannot reach the cache), and
        only ``include_comments=True`` touches SQLite, for its one lazy
        comment read. The cold single-book SQL path is unchanged, so a
        one-book fetch on a cold handle still never hydrates the library.

        Since #386 the id check is one gate over both paths: ``bool`` is
        refused (True aliasing book 1), and digit strings coerce exactly
        like the cold path's INTEGER affinity always did, so a warm cache
        answers the same row instead of None.
        """
        book_id = _coerce_book_id(book_id)
        if book_id is None:
            return None
        if self._books_cache is not None:
            if self._books_by_id is None:
                self._books_by_id = {b["id"]: b for b in self._books_cache}
            row = self._books_by_id.get(book_id)
            if row is None:
                return None
            # A two-level copy, not dict(row): the cached row's list and
            # dict payloads (tags, authors, identifiers, ...) would
            # otherwise stay shared, and a caller mutating a returned
            # list would corrupt the cache for every later reader (#365).
            b = {
                k: (
                    dict(v)
                    if isinstance(v, dict)
                    else list(v)
                    if isinstance(v, list)
                    else v
                )
                for k, v in row.items()
            }
            if include_comments:
                # The lazy single-book read, not field(): field() bulk-loads
                # the whole comments table for the search sweeps (issue #21).
                b["comments"] = self.get_comments(book_id).get(book_id, "")
            return b
        cur = self.conn.cursor()
        cur.execute(_BOOK_SELECT + " WHERE b.id = ?", (book_id,))
        row = cur.fetchone()
        if row is None:
            return None
        b = dict(row)
        # The cache's escape guard (#143): a book directory that would
        # leave the library folder reads as pathless here too.
        if b["path"] and not is_safe_book_path(b["path"]):
            b["path"] = ""
        try:
            cur.execute(
                "SELECT a.name, a.sort, a.link FROM books_authors_link bal "
                "JOIN authors a ON a.id = bal.author WHERE bal.book = ? "
                "ORDER BY bal.id",
                (book_id,),
            )
            rows = cur.fetchall()
            b["authors"] = [r["name"] for r in rows]
            b["author_sorts"] = [r["sort"] or "" for r in rows]
            b["author_links"] = [r["link"] or "" for r in rows]
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            cur.execute(
                "SELECT a.name FROM books_authors_link bal "
                "JOIN authors a ON a.id = bal.author WHERE bal.book = ? "
                "ORDER BY bal.id",
                (book_id,),
            )
            rows = cur.fetchall()
            b["authors"] = [r["name"] for r in rows]
            b["author_sorts"] = [""] * len(rows)
            b["author_links"] = [""] * len(rows)
        cur.execute(
            "SELECT t.name FROM books_tags_link btl "
            "JOIN tags t ON t.id = btl.tag WHERE btl.book = ? ORDER BY t.name",
            (book_id,),
        )
        b["tags"] = [r["name"] for r in cur.fetchall()]
        # Languages follow the link table's item_order (see get_all_books).
        try:
            lang_rows = list(
                cur.execute(
                    "SELECT l.lang_code FROM books_languages_link bll "
                    "JOIN languages l ON l.id = bll.lang_code WHERE bll.book = ? "
                    "ORDER BY bll.item_order, bll.id",
                    (book_id,),
                )
            )
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            lang_rows = cur.execute(
                "SELECT l.lang_code FROM books_languages_link bll "
                "JOIN languages l ON l.id = bll.lang_code WHERE bll.book = ? "
                "ORDER BY bll.id",
                (book_id,),
            ).fetchall()
        b["languages"] = [r["lang_code"] for r in lang_rows]
        # The cache's format guard (#143): the same skip get_all_books
        # applies, so both row shapes agree on poisoned libraries, and the
        # size sums only the kept rows.
        try:
            fmt_rows = cur.execute(
                "SELECT format, uncompressed_size + 0 AS uncompressed_size FROM data WHERE book = ?",
                (book_id,),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            fmt_rows = [
                {"format": r["format"], "uncompressed_size": None}
                for r in cur.execute(
                    "SELECT format FROM data WHERE book = ?", (book_id,)
                ).fetchall()
            ]

        kept_formats = [r for r in fmt_rows if _usable_format_code(r["format"])]
        b["formats"] = [r["format"] for r in kept_formats]
        kept_sizes = [
            r["uncompressed_size"]
            for r in kept_formats
            if r["uncompressed_size"] is not None
        ]
        b["size"] = sum(kept_sizes) if kept_sizes else None
        try:
            urow = cur.execute(
                "SELECT uuid FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            b["uuid"] = (urow["uuid"] or "") if urow is not None else ""
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise  # a locked or I/O error surfaces (issue #190)
            b["uuid"] = ""  # schema predates the uuid column
        b["identifiers"] = self.get_identifiers(book_id)
        b["pages"] = self._page_counts().get(book_id)
        if include_comments:
            # The lazy single-book read, not field(): field() bulk-loads
            # the whole comments table for the search sweeps, and a
            # one-book fetch must not pay that (issue #21).
            b["comments"] = self.get_comments(book_id).get(book_id, "")
        return b

    def _book_uuids(self, book_ids: Iterable[int]) -> list[Any]:
        """The stored UUIDs of these books, in one query."""
        try:
            rows = self.conn.execute(
                "SELECT uuid FROM books WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(list(book_ids)),),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []  # schema predates the uuid column
        return [row["uuid"] for row in rows if row["uuid"]]

    def get_book_by_uuid(self, uuid: str) -> dict[str, Any] | None:
        """Fetch one hydrated book by its per-book ``uuid`` (1.24).

        The Calibre-Companion endpoint dependency (upstream
        ``lookup_by_uuid``): mobile clients cache libraries by book uuid and
        come back asking for the row. Matching is case-insensitive (uuids
        are stored lowercase, but hand-built rows may not be); an unknown
        uuid is None, never an error. The row is the standard
        :meth:`get_book` shape. Since 1.30.0 (issue #36) the lookup rides a
        lazy ``{uuid.lower(): id}`` map off the cached rows -- Calibre's
        schema carries no uuid index, so the old per-call
        ``WHERE uuid = ? COLLATE NOCASE`` scanned ``books`` linearly.
        """
        if not uuid or not str(uuid).strip():
            return None
        if self._uuid_map is None:
            # First-wins (review pass): deterministic on duplicate-uuid
            # rows (corrupt/hand-built tables only). The old SQL fetchone
            # returned the first row in table order; this map's first is
            # the first in get_all_books' sort order, which can differ in
            # that corner -- unreachable for spec'd behavior.
            self._uuid_map = {}
            for b in self.get_all_books():
                if b["uuid"]:
                    self._uuid_map.setdefault(b["uuid"].lower(), b["id"])
        book_id = self._uuid_map.get(str(uuid).strip().lower())
        if book_id is None:
            return None
        return self.get_book(book_id)

    def get_comments(self, book_id: int | None = None) -> dict[int, str]:
        """Raw comments HTML keyed by book id.

        Only books that actually have a comments row appear; pass
        ``book_id`` to scope the read. Rows from ``get_book()`` /
        ``get_all_books()`` deliberately omit comment text (it can be
        huge) — this and ``get_book(include_comments=True)`` are the
        sanctioned reads. Pass results through
        :func:`cquarry.helpers.strip_html` before rendering.
        """
        _reject_boolean_book_id(book_id)
        try:
            if book_id is not None:
                row = self.conn.execute(
                    "SELECT text FROM comments WHERE book = ?", (book_id,)
                ).fetchone()
                return {book_id: row["text"] or ""} if row else {}
            return {
                row["book"]: row["text"] or ""
                for row in self.conn.execute("SELECT book, text FROM comments")
            }
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}  # schema predates the comments table

    def search_books(self, query: str) -> list[dict[str, Any]]:
        """Search with Calibre grammar and return the hydrated matching books."""
        ids = self.search(query)
        return [b for b in self.get_all_books() if b["id"] in ids]

    def get_format_path(self, book_id: int, fmt: str, verify: bool = True) -> str:
        """Resolve the absolute filesystem path of a book's format file.

        Builds ``<library root>/<books.path>/<data.name>.<lower(fmt)>`` per
        Calibre's storage layout. The library root is derived from the original
        database location (not a lock-escape snapshot). Raises ValueError when
        the book or format is unknown and FileNotFoundError when ``verify`` is
        set and the file is missing on disk.
        """
        _reject_boolean_book_id(book_id)
        cur = self.conn.cursor()
        cur.execute("SELECT path FROM books WHERE id = ?", (book_id,))
        brow = cur.fetchone()
        if brow is None:
            raise _FormatLookupError(f"Book {book_id} not found")
        cur.execute(
            "SELECT name FROM data WHERE book = ? AND upper(format) = upper(?)",
            (book_id, fmt),
        )
        drow = cur.fetchone()
        if drow is None:
            avail = [
                r["format"]
                for r in cur.execute(
                    "SELECT format FROM data WHERE book = ?", (book_id,)
                )
            ]
            raise _FormatLookupError(
                f"Book {book_id} has no {fmt.upper()} format. Available: "
                f"{', '.join(avail) or 'none'}"
            )
        root = os.path.dirname(os.path.abspath(self.db_path))
        path = _format_file_path(_book_directory(root, brow["path"]), drow["name"], fmt)
        if verify and not os.path.exists(path):
            raise FileNotFoundError(f"Format file missing on disk: {path}")
        return path

    def has_format(self, book_id: int, fmt: str) -> bool:
        """Whether the book carries one format, case-insensitively
        (issue #35): a cheap existence answer over :meth:`get_formats`'
        map without building its per-format dicts. The size-syncing twin
        is the write module's :meth:`refresh_format_sizes` (this class
        never writes)."""
        _reject_boolean_book_id(book_id)
        fmt = (fmt or "").strip().upper()
        return bool(fmt) and fmt in self.get_formats(book_id)

    def get_formats(self, book_id: int) -> dict[str, dict[str, Any]]:
        """Per-format detail for a book: ``{fmt: {path, size_bytes, name}}``.

        ``path`` follows Calibre's storage layout from the original DB location
        (not verified against disk — pair with ``os.path.exists`` or use
        :meth:`get_format_path` for verification). ``size_bytes`` is the
        catalogued uncompressed size (None on schemas lacking the column);
        ``name`` is the filename stem Calibre stores in ``data.name``.
        Returns ``{}`` for unknown books.
        """
        _reject_boolean_book_id(book_id)
        cur = self.conn.cursor()
        brow = cur.execute("SELECT path FROM books WHERE id = ?", (book_id,)).fetchone()
        if brow is None:
            return {}
        root = os.path.dirname(os.path.abspath(self.db_path))
        out: dict[str, dict[str, Any]] = {}
        try:
            rows = cur.execute(
                "SELECT format, name, uncompressed_size FROM data WHERE book = ?",
                (book_id,),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            rows = cur.execute(
                "SELECT format, name, NULL as uncompressed_size FROM data WHERE book = ?",
                (book_id,),
            ).fetchall()
        for row in rows:
            fmt = row["format"]
            if not _usable_format_code(fmt) and (
                not isinstance(fmt, str) or not fmt.strip() or is_safe_file_name(fmt)
            ):
                # Blank and trailing-dot codes name no file, so every reader
                # skips them (issue #335). An unsafe code still raises below.
                continue
            out[fmt.upper()] = {
                "path": _format_file_path(
                    _book_directory(root, brow["path"]), row["name"], fmt
                ),
                "size_bytes": row["uncompressed_size"],
                "name": row["name"],
            }
        return out

    def get_formats_bulk(
        self, book_ids: Sequence[int] | None = None
    ) -> dict[int, dict[str, dict[str, Any]]]:
        """Stored per-format rows for many books in one map (issue #139):
        ``{book_id: {FMT: {path, size_bytes, name}}}``.

        The bulk shape of :meth:`get_formats`: each per-book value is
        what the per-book reader returns for that book, so a consumer's
        existing checks port verbatim (CalibreQuarry's audit size
        comparison). ``size_bytes`` is the STORED
        ``data.uncompressed_size`` -- never the file's real size (pair
        with :meth:`format_metadata` when the on-disk byte count is
        wanted). ``path`` follows Calibre's storage layout from the
        original DB location; rows whose catalogued path cannot be
        resolved (empty name, unsafe book directory) are skipped, as
        :meth:`format_path_index` skips them -- the one divergence from
        the per-book reader, which raises for its own book's invalid row,
        because a bulk pass answers with every resolvable row ("where
        available") instead of failing a whole selection over one legacy
        row. Rows with an empty format value are skipped too, and books
        left with no rows, unknown book IDs included, are absent (no
        empty inner maps). ``book_ids=None`` means the whole library; a
        sequence scopes the result, and an empty sequence answers ``{}``.
        One SQL read feeds every call shape, cached like
        :meth:`format_path_index` (the database is read-only and the
        connection short-lived); the outer map is copied on return, the
        inner per-book maps shared with later reads, as
        :meth:`get_all_books` shares its rows. ``refresh()`` clears the
        cache.
        """
        book_ids = _checked_book_ids(book_ids)
        if self._format_rows_cache is None:
            root = os.path.dirname(os.path.abspath(self.db_path))
            try:
                rows = self.conn.execute(
                    "SELECT d.book AS book, b.path AS book_path, d.format AS fmt,"
                    " d.name AS name, d.uncompressed_size AS size"
                    " FROM data d JOIN books b ON b.id = d.book"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                rows = self.conn.execute(
                    "SELECT d.book AS book, b.path AS book_path, d.format AS fmt,"
                    " d.name AS name, NULL AS size"
                    " FROM data d JOIN books b ON b.id = d.book"
                ).fetchall()
            built: dict[int, dict[str, dict[str, Any]]] = {}
            unresolved: set[int] = set()
            dir_memo: dict[str, str] = {}
            for row in rows:
                fmt = row["fmt"]
                if not _usable_format_code(fmt):
                    if isinstance(fmt, str) and fmt.strip():
                        unresolved.add(row["book"])
                    continue
                try:
                    memo = dir_memo.get(row["book_path"])
                    if memo is None:
                        memo = dir_memo[row["book_path"]] = _book_directory(
                            root, row["book_path"]
                        )
                    path = _format_file_path(memo, row["name"], fmt)
                except ValueError:
                    unresolved.add(row["book"])
                    continue
                built.setdefault(row["book"], {})[fmt.upper()] = {
                    "path": path,
                    "size_bytes": row["size"],
                    "name": row["name"],
                }
            self._format_rows_cache = built
            self._unresolved_format_books = unresolved
        if book_ids is None:
            return dict(self._format_rows_cache)
        wanted = set(book_ids)
        return {
            book: rows
            for book, rows in self._format_rows_cache.items()
            if book in wanted
        }

    def get_cover_path(self, book_id: int, verify: bool = True) -> str | None:
        """Resolve a book's cover image path (``cover.jpg`` only).

        Builds ``<library root>/<books.path>/cover.jpg`` per Calibre's storage
        layout from the original DB location (snapshot-safe). Upstream reads
        ONLY ``COVER_FILE_NAME`` -- a ``cover.png`` is invisible to Calibre's
        GUI, devices, and cover queries (issue #10) -- so the pre-1.28.3
        ``cover.png`` fallback is gone: a legacy png-only book resolves None,
        the GUI's own answer (heal it with one ``set_cover`` call, which
        rewrites the bytes at ``cover.jpg``). With ``verify`` set (default),
        returns None instead of a path when no cover file exists on disk;
        without it, a book with a valid directory gets the .jpg path even
        when the file is missing. A pathless book returns None. Raises
        ValueError for unknown books and invalid catalogue paths.
        """
        _reject_boolean_book_id(book_id)
        cur = self.conn.cursor()
        brow = cur.execute(
            "SELECT path, has_cover FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if brow is None:
            raise ValueError(f"Book {book_id} not found")
        root = os.path.dirname(os.path.abspath(self.db_path))
        if not brow["path"]:
            return None
        jpg = _book_file(root, brow["path"], "cover.jpg")
        if not verify:
            return jpg
        if os.path.exists(jpg):
            return jpg
        return None

    def get_cover_bytes(self, book_id: int) -> bytes | None:
        """A book's raw cover image bytes (``cover.jpg`` only), or None when
        no cover file exists on disk.

        The bytes half of :meth:`get_cover_path` (upstream ``Cache.cover()``,
        the bytestring mode web frontends serve and thumbnailers consume);
        resolution and the unknown-book ValueError are exactly
        :meth:`get_cover_path`'s -- ``cover.jpg`` only, so a legacy
        png-only book (pre-1.28.3 ``set_cover``) reads as None, the
        GUI's own answer. The catalogued ``has_cover`` flag is not
        consulted: the file's presence is the answer, so a catalogued-but-
        missing cover reads as None the same way the verified path read does.
        """
        path = self.get_cover_path(book_id)
        if path is None:
            return None
        with open(path, "rb") as f:
            return f.read()

    def get_cover_last_modified(self, book_id: int) -> datetime | None:
        """The cover file's mtime as a UTC datetime, or None without a file.

        The conditional-GET half (upstream ``cover_last_modified``): a web
        frontend compares this against its cached copy's timestamp instead of
        re-serving bytes that have not changed. Resolution follows
        :meth:`get_cover_path`; the datetime is timezone-aware UTC (upstream
        surfaces a naive UTC stamp).
        """
        _reject_boolean_book_id(book_id)
        path = self.get_cover_path(book_id)
        if path is None:
            return None
        return datetime.fromtimestamp(os.stat(path).st_mtime, tz=UTC)

    def format_hash(self, book_id: int, fmt: str) -> str:
        """A format file's SHA-256 hex digest (upstream ``Cache.format_hash``).

        Compare two of these digests to detect a file change. The FTS
        sidecar's ``format_hash`` is a SHA-1, so it never equals this value;
        :func:`cquarry.fulltext.text_coverage` makes that comparison.
        Resolution rides
        :meth:`get_format_path` (verified against disk), so its errors are
        this API's: ``ValueError`` for an unknown book or format,
        ``FileNotFoundError`` when the catalogued file is absent.
        """
        path = self.get_format_path(book_id, fmt)
        return file_sha256(str(path))

    def format_partial_md5(self, book_id: int, fmt: str) -> str:
        """Return the KOReader lookup fingerprint of a verified format path."""
        return koreader_partial_md5(self.get_format_path(book_id, fmt))

    def format_metadata(self, book_id: int, fmt: str) -> dict[str, Any]:
        """A format file's on-disk facts (upstream ``Cache.format_metadata``):
        ``{"path", "size", "mtime"}``.

        ``path`` is the verified resolution (:meth:`get_format_path`'s
        errors apply), ``size`` the file's real byte count -- which can
        drift from the catalogued ``uncompressed_size`` until Calibre
        rescans -- and ``mtime`` a timezone-aware UTC ``datetime``. Empty
        dict is never returned: an unresolvable pair raises.
        """
        path = self.get_format_path(book_id, fmt)
        st = os.stat(path)
        return {
            "path": path,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, tz=UTC),
        }

    def read_backup(self, book_id: int) -> bytes | None:
        """Calibre's stored sidecar ``metadata.opf`` for a book, as bytes.

        Upstream ``Cache.read_backup``: the backup Calibre's own thread
        writes after every metadata change, readable so a caller can diff
        Calibre's last write against the rows (a sync auditor's ground
        truth). This READS what Calibre wrote and never generates an OPF;
        the generation family stays declined. None when the book has no
        directory or no backup file yet (upstream's missing-file answer);
        ``ValueError`` for an unknown book, like every path-riding read.
        """
        _reject_boolean_book_id(book_id)
        cur = self.conn.cursor()
        brow = cur.execute("SELECT path FROM books WHERE id = ?", (book_id,)).fetchone()
        if brow is None:
            raise ValueError(f"Book {book_id} not found")
        if not brow["path"]:
            return None  # nowhere to look, the empty-path rule
        root = os.path.dirname(self.db_path)
        path = _book_file(root, brow["path"], "metadata.opf")
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def backup_path_index(
        self, book_ids: Sequence[int] | None = None
    ) -> dict[int, str]:
        """Map book id to its stored sidecar ``metadata.opf`` path, one
        ``books`` query (issue #152): ``{book_id: absolute path}``.

        The bulk half of :meth:`read_backup`: the index answers where each
        sidecar lives and the caller streams the file reads, so a
        whole-library audit (CalibreQuarry's sidecar-drift lane) pays one
        catalogue query instead of one per book and never holds every
        sidecar's bytes at once. Every path rides the containment rules the
        per-book reader rides (``_book_file``: the library root at the
        original DB location, a safe book directory, ``metadata.opf``), and
        a book is absent from the result, never an error, when its
        catalogued path is empty (the per-book reader's ``None``),
        unresolvable (where the per-book reader raises for its own book's
        invalid row, as :meth:`get_formats_bulk` records for its own
        rows), or has no sidecar file yet; unknown book IDs are absent
        too, all because a bulk pass answers with every present sidecar
        instead of failing a whole selection over one row. Existence is
        stat-gated (``os.path.isfile``, the readable-file answer
        :meth:`read_backup` itself delivers), so the mapped paths are
        exactly the ones the per-book reader reads bytes from.

        ``book_ids=None`` means the whole library; a sequence scopes the
        result, and an empty sequence answers ``{}``. One SQL read feeds
        every call shape, cached like :meth:`format_path_index` (the
        database is read-only and the connection short-lived); the
        file-side stats ride the cache build, not the query count.
        ``refresh()`` clears the cache, and a sidecar written after the
        cache was built stays unmapped until the next ``refresh()``.
        """
        book_ids = _checked_book_ids(book_ids)
        if self._backup_path_index is None:
            root = os.path.dirname(os.path.abspath(self.db_path))
            built: dict[int, str] = {}
            for row in self.conn.execute("SELECT id, path FROM books"):
                book_path = row["path"]
                if not book_path:
                    continue  # nowhere to look, the empty-path rule
                try:
                    opf = _book_file(root, book_path, "metadata.opf")
                except ValueError:
                    continue  # unresolvable catalogued path
                if os.path.isfile(opf):
                    built[row["id"]] = opf
            self._backup_path_index = built
        if book_ids is None:
            return dict(self._backup_path_index)
        wanted = set(book_ids)
        return {
            book: path
            for book, path in self._backup_path_index.items()
            if book in wanted
        }

    def get_size_stats(self) -> dict[str, int]:
        """File sizes in bytes for metadata, full text, and entity notes.

        The ``main``, ``fts``, and ``notes`` fields are 0 for absent
        or unreadable files.
        """
        root = os.path.dirname(self.db_path)
        paths = {
            "main": self.db_path,
            "fts": os.path.join(root, "full-text-search.db"),
            "notes": os.path.join(root, ".calnotes", "notes.db"),
        }
        sizes = dict.fromkeys(paths, 0)
        for name, path in paths.items():
            with contextlib.suppress(OSError):
                sizes[name] = os.path.getsize(path)
        return sizes

    def is_fts_enabled(self) -> bool:
        """Whether Calibre's FTS indexing is switched on for this library
        (upstream ``Cache.is_fts_enabled``, database-side).

        Reads the ``fts_enabled`` preference (upstream's default False);
        the in-process extraction-pool state the property form answers is
        GUI/process state metadata.db cannot carry. The sidecar's presence
        is a separate question: the sidecar reads degrade to empty when
        ``full-text-search.db`` is missing regardless of this flag.
        """
        return bool(self.get_preference("fts_enabled", False))

    def get_all_link_maps_for_book(self, book_id: int) -> dict[str, dict[str, str]]:
        """All of one book's entity links in one map (upstream
        ``Cache.get_all_link_maps_for_book``):
        ``{field: {value: link_url}}``.

        Builtin fields first -- authors, publisher, series, tags, the four
        upstream maps -- then every normalized custom column whose values
        carry a link for this book, keyed by ``#label``. Links are
        per-value (issue #22): each value maps to its own stored URL, and
        a value whose row carries no link is omitted. Empty fields are
        omitted, so an unlinked book answers ``{}``; unknown books answer
        ``{}`` too (upstream's ``_has_id`` rule). Schemas whose entity
        tables predate the ``link`` column degrade field by field.
        """
        _reject_boolean_book_id(book_id)
        out: dict[str, dict[str, str]] = {}
        for field, etable, ltable, fk in (
            ("authors", "authors", "books_authors_link", "author"),
            ("publisher", "publishers", "books_publishers_link", "publisher"),
            ("series", "series", "books_series_link", "series"),
            ("tags", "tags", "books_tags_link", "tag"),
        ):
            try:
                rows = self.conn.execute(
                    f"SELECT e.name AS name, e.link AS link FROM {ltable} l "
                    f"JOIN {etable} e ON e.id = l.{fk} WHERE l.book = ?",
                    (book_id,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                continue  # table or link column predates this schema
            if field == "authors":
                # Display-form keys, matching the custom-column values and
                # the search view (issue #23); the other entities have no
                # piped storage.
                links = {unpipe_author(r["name"]): r["link"] for r in rows if r["link"]}
            else:
                links = {r["name"]: r["link"] for r in rows if r["link"]}
            if links:
                out[field] = links
        for col in self.get_custom_columns().values():
            if (col.get("datatype") or "").lower() == "composite":
                continue  # computed, not stored
            # Per-value links straight from the storage tables, mirroring
            # the builtin loop above: the old path read load_custom_column's
            # collapsed {book: url} map and stamped one URL on EVERY value
            # the book holds, so a multi-valued column's links all landed on
            # the last-seen URL and unlinked values sprouted phantom links
            # (issue #22).
            cid = int(col["id"])  # f-string SQL below; never interpolate raw ids
            try:
                rows = self.conn.execute(
                    f"SELECT c.value AS value, c.link AS link "
                    f"FROM books_custom_column_{cid}_link l "
                    f"JOIN custom_column_{cid} c ON c.id = l.value "
                    f"WHERE l.book = ? AND c.link != ''",
                    (book_id,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                # Direct-storage column (no link table), or the value
                # table predates the link column.
                continue
            links = {str(r["value"]): r["link"] for r in rows if r["link"]}
            if links:
                out["#" + col["label"]] = links
        return out

    def list_data_files(self, book_id: int) -> list[dict[str, Any]]:
        """Every regular file under the book's ``data/`` directory (upstream's
        extra-files family, the ``DATA_FILE_PATTERN`` half the content
        server serves): ``[{relpath, path, size, mtime}]``.

        ``relpath`` is the forward-slash path under ``data/`` (the portable
        spelling every other verb takes); ``path`` the absolute location;
        ``size``/``mtime`` from ``os.stat``. Calibre's own book-directory
        residents (formats, covers, ``metadata.opf``) live outside ``data/``
        and never appear here. Sorted by ``relpath``; empty list when the
        book has no ``data/`` directory; ``ValueError`` for unknown books.
        """
        _reject_boolean_book_id(book_id)
        data_dir = self._book_data_dir(book_id)
        if data_dir is None:
            return []
        data_dir_real = os.path.realpath(data_dir)
        out: list[dict[str, Any]] = []
        for dirpath, dirnames, filenames in os.walk(data_dir):
            dirnames[:] = [
                name
                for name in dirnames
                if not os.path.islink(os.path.join(dirpath, name))
                and not os.path.isjunction(os.path.join(dirpath, name))
            ]
            for name in filenames:
                path = os.path.join(dirpath, name)
                relpath = os.path.relpath(path, data_dir).replace(os.sep, "/")
                try:
                    st = os.stat(path, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                try:
                    if (
                        os.path.commonpath([data_dir_real, os.path.realpath(path)])
                        != data_dir_real
                    ):
                        continue
                except ValueError:
                    continue
                out.append(
                    {
                        "relpath": relpath,
                        "path": path,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                    }
                )
        out.sort(key=lambda entry: entry["relpath"])
        return out

    def copy_data_file_to(
        self,
        book_id: int,
        relpath: str,
        dest: str | os.PathLike[str] | Any,
        *,
        replace: bool = False,
    ) -> str | int:
        """Stream one extra file from ``data/`` to a path or binary stream.

        Reads in chunks via :func:`shutil.copyfileobj` without buffering the
        whole file in memory. Rejects unsafe/linked paths and non-regular files.
        When ``dest`` is a path-like object, raises :class:`FileExistsError`
        if it exists and ``replace=False``, writes atomically, and returns its
        absolute path. When ``dest`` is a writable binary stream, copies into
        it and returns the number of bytes written.
        """
        _reject_boolean_book_id(book_id)
        path = self._resolve_data_file(book_id, relpath)
        if path is None:
            raise FileNotFoundError(f"Data file not found: {relpath!r}")
        st = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Data file is not a regular file: {relpath!r}")
        if not isinstance(dest, (str, bytes, os.PathLike)) and callable(
            getattr(dest, "write", None)
        ):
            total = 0
            with open(path, "rb") as src_f:
                while chunk := src_f.read(65536):
                    dest.write(chunk)
                    total += len(chunk)
            return total
        dest_path = os.path.abspath(os.path.expanduser(os.fspath(dest)))
        if os.path.isdir(dest_path):
            raise IsADirectoryError(f"Destination is a directory: {dest_path!r}")
        if os.path.lexists(dest_path) and not replace:
            raise FileExistsError(f"Destination already exists: {dest_path!r}")
        parent = os.path.dirname(dest_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with (
            _atomic_output(dest_path) as tmp,
            open(path, "rb") as src_f,
            open(tmp, "wb") as dst_f,
        ):
            shutil.copyfileobj(src_f, dst_f)
        return dest_path

    def list_trash(self) -> list[dict[str, Any]]:
        """Read-only inventory of ``.caltrash`` sorted newest-first.

        Returns one dict per entry: ``{category, book_id, mtime, files,
        title, author, formats, restorable}``. ``restorable`` is True for a
        trashed book whose id is not live and carries ``metadata.opf``, or for
        a trashed format whose owning book still exists in ``books``.
        """
        return _list_trash_entries(self.db_path, self.conn)

    def _format_size_groups(self) -> dict[tuple[str, int], list[int]]:
        """Return ``{(FORMAT_UPPER, uncompressed_size): [book_ids]}`` for
        size-prefiltered format-hash duplicate grouping."""
        groups: dict[tuple[str, int], list[int]] = {}
        try:
            rows = self.conn.execute(
                "SELECT book, upper(format) AS fmt, uncompressed_size FROM data"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return groups
        for row in rows:
            fmt = row["fmt"]
            size = row["uncompressed_size"]
            if not fmt or not isinstance(size, int) or size <= 0:
                continue
            groups.setdefault((fmt, size), []).append(int(row["book"]))
        return groups

    def get_data_file(self, book_id: int, relpath: str) -> bytes | None:
        """One extra file's bytes from the book's ``data/`` directory, or
        None when absent.

        ``relpath`` is the forward-slash path under ``data/``; traversal
        guards raise ``ValueError`` for unsafe paths or linked components. The bytes sibling of
        :meth:`read_backup`, for the files upstream's content server
        serves under ``data/``.
        """
        _reject_boolean_book_id(book_id)
        path = self._resolve_data_file(book_id, relpath)
        if path is None:
            return None
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def _book_data_dir(self, book_id: int) -> str | None:
        """The book's ``data/`` path, even before the directory exists."""
        cur = self.conn.cursor()
        brow = cur.execute("SELECT path FROM books WHERE id = ?", (book_id,)).fetchone()
        if brow is None:
            raise ValueError(f"Book {book_id} not found")
        if not brow["path"]:
            return None
        library = os.path.dirname(os.path.abspath(self.db_path))
        return _data_directory(library, brow["path"])

    def _resolve_data_file(self, book_id: int, relpath: str) -> str | None:
        """Resolve one data-file relpath to an absolute path, safely.

        None when the book has no data dir or the file does not exist;
        ``ValueError`` for an unsafe relpath (the guard both sides share).
        """
        parts = safe_data_relpath(relpath)
        if parts is None:
            raise ValueError(f"Unsafe data-file path: {relpath!r}")
        data_dir = self._book_data_dir(book_id)
        if data_dir is None:
            return None
        path = _contained_path(data_dir, *parts)
        try:
            st = os.stat(path, follow_symlinks=False)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        return path

    def format_path_index(self) -> dict[str, int]:
        """Map every catalogued format file path to its book id.

        One ``data ⋈ books`` query; each path is built exactly as
        :meth:`get_format_path` builds it (library root from the original DB
        location), keyed ``normcase(normpath())``. Invalid catalogue paths
        are skipped. ``normcase`` is the identity on POSIX, so
        differently-CASED spellings do NOT resolve (callers needing caseless
        lookup re-normalize, as bindery does with ``resolve().lower()``).
        Cached like the row cache: the database is read-only and the
        connection short-lived. Bindery's id resolver was the seed consumer;
        anything reverse-looking-up a file belongs here.
        """
        if self._format_path_index is not None:
            return self._format_path_index
        root = os.path.dirname(os.path.abspath(self.db_path))
        idx: dict[str, int] = {}
        dir_memo: dict[str, str] = {}
        try:
            rows = self.conn.execute(
                "SELECT d.book AS book, d.format AS format, d.name AS name, "
                "b.path AS path FROM data d JOIN books b ON b.id = d.book"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            rows = []
        for row in rows:
            fmt = row["format"]
            if not _usable_format_code(fmt):
                continue
            try:
                # One validated resolution per distinct books.path (issue
                # #199): the memo lives only for this build, so a
                # directory that changes between calls re-validates.
                memo = dir_memo.get(row["path"])
                if memo is None:
                    memo = dir_memo[row["path"]] = _book_directory(root, row["path"])
                path = _format_file_path(memo, row["name"], fmt)
            except ValueError:
                continue
            idx[os.path.normcase(os.path.normpath(path))] = row["book"]
        self._format_path_index = idx
        return idx

    def find_book_by_path(self, path: str) -> int | None:
        """Reverse :meth:`format_path_index`: the book id owning this file.

        Accepts relative spellings and redundant separators/dot segments
        (``normcase``/``normpath`` on the lookup side); on POSIX ``normcase``
        is the identity, so differently-cased spellings do not resolve.
        Returns None when no catalogued format resolves there.
        """
        key = os.path.normcase(os.path.normpath(os.path.abspath(path)))
        return self.format_path_index().get(key)

    def find_candidate_duplicates(
        self, title: str, authors: list[str] | str, isbn: str | None = None
    ) -> list[dict[str, Any]]:
        """Library-side duplicate screening for the creation path: the
        search-parity complement of ``add_book``'s byte-identity floor.

        Rules, highest confidence first (mirroring the frontend screener
        that prompted this API): ISBN -- the book carries an ``isbn``
        identifier equal to the given one, separator- and case-insensitive;
        then title+author -- the normalized title (folded, subtitle and
        leading article scrubbed) AND the first author (folded) match
        exactly. Returns one ``{"id": ..., "matched_by": "isbn" |
        "title_author"}`` per matching book, sorted by id; a book matching
        both rules reports ``"isbn"``. Reads over the cached rows, so a
        caller screening a whole import batch should hold one connection.
        """
        if isinstance(authors, str):
            authors = [a.strip() for a in authors.split(",") if a.strip()]
        want_isbn = isbn_normalize(isbn) if isbn else ""
        # Display form on both sides (issue #23): stored rows keep the
        # piped create shape, so a comma-spelling probe missed them and
        # duplicate imports slipped past screening.
        want_author = _fold(unpipe_author(authors[0])) if authors else ""
        want_title = _duplicate_title_key(title)
        out: list[dict[str, Any]] = []
        for b in self.get_all_books():
            rule = None
            if (
                want_isbn
                and b["identifiers"].get("isbn")
                and (isbn_normalize(b["identifiers"]["isbn"]) == want_isbn)
            ):
                rule = "isbn"
            elif (
                want_title
                and want_author
                and b["authors"]
                and _duplicate_title_key(b["title"]) == want_title
                and _fold(unpipe_author(b["authors"][0])) == want_author
            ):
                rule = "title_author"
            if rule is not None:
                out.append({"id": b["id"], "matched_by": rule})
        return out

    def export_rows(
        self,
        *,
        ids: Iterable[int] | None = None,
        include_custom: bool = True,
        include_comments: bool = False,
        include_composites: bool = False,
        include_paths: bool = False,
    ) -> list[dict[str, Any]]:
        """Flat one-dict-per-book rows for exporters and CSV writers.

        Composes the hydrated rows with every custom column flattened in as
        a ``#label`` key (values exactly as :meth:`field` yields; ``None``
        when the book has no value, so the key set is uniform across rows).
        When ``include_custom=True``, custom series columns also emit
        ``#<label>_index`` keys (unless an explicit ``<label>_index`` column
        exists). Composite columns are included when ``include_composites=True``,
        raw comments HTML under ``comments`` when ``include_comments=True``,
        and resolved ``cover_path`` / ``format_paths`` when
        ``include_paths=True``. ``rating`` stays the raw internal 0-10 row
        value and ``pubdate`` the raw TEXT (sentinel included): conversion and
        formatting are the renderer's job. ``ids`` restricts the result;
        rows are ordered as ``get_all_books()`` orders them.
        """
        ids = _checked_book_ids(ids)
        all_custom = list(self.get_custom_columns().values())
        all_labels_lower = {(m.get("label") or "").lower() for m in all_custom}
        custom_cols = (
            [
                meta
                for meta in all_custom
                if (meta.get("datatype") or "").lower() != "composite"
            ]
            if include_custom
            else []
        )
        composite_cols = (
            [
                meta
                for meta in all_custom
                if (meta.get("datatype") or "").lower() == "composite"
            ]
            if include_composites
            else []
        )
        comments_map = self.get_comments() if include_comments else {}
        wanted = set(ids) if ids is not None else None
        rows = [
            row for row in self.get_all_books() if wanted is None or row["id"] in wanted
        ]
        formats = (
            self.get_formats_bulk([row["id"] for row in rows])
            if include_paths and rows
            else {}
        )
        root = os.path.dirname(os.path.abspath(self.db_path))
        out: list[dict[str, Any]] = []
        for b in rows:
            bid = b["id"]
            row = dict(b)
            if include_comments:
                row["comments"] = comments_map.get(bid, "")
            if include_custom:
                for meta in custom_cols:
                    label = meta.get("label") or ""
                    row["#" + label] = self.field(bid, "#" + label)
                    if (
                        (meta.get("datatype") or "").lower() == "series"
                        and f"{label.lower()}_index" not in all_labels_lower
                    ):
                        row[f"#{label}_index"] = self.field(bid, f"#{label}_index")
            if include_composites:
                for meta in composite_cols:
                    label = meta.get("label") or ""
                    row["#" + label] = self.field(bid, "#" + label)
            if include_paths:
                row["cover_path"] = None
                if b["path"]:
                    try:
                        cover = _book_file(root, b["path"], "cover.jpg")
                    except ValueError:
                        pass
                    else:
                        if os.path.exists(cover):
                            row["cover_path"] = cover
                row["format_paths"] = (
                    {}
                    if bid in self._unresolved_format_books
                    else {
                        fmt: info["path"] for fmt, info in formats.get(bid, {}).items()
                    }
                )
            out.append(row)
        return out

    def get_book_dossier(
        self,
        book_id: int | str,
        *,
        include_comments: bool = False,
        include_link_maps: bool = False,
        include_user_categories: bool = False,
    ) -> dict[str, Any] | None:
        """The composed deep fetch frontends hand-assemble today.

        One call returns everything a detail view renders: ``book`` (the
        standard :meth:`get_book` row), ``cover_path`` (:meth:`get_cover_path`
        with defaults — the row's ``has_cover`` distinguishes catalogued-but-
        missing from present), ``formats`` (:meth:`get_formats`),
        ``custom_columns`` keyed by ``#label`` with ``{name, datatype, value}``
        (values exactly as the search engine's ``field()`` yields;
        comments-typed columns stay raw HTML), ``annotations``,
        ``reading_positions``, ``plugin_data``, and ``conversion_overrides``.
        ``comments`` (``{html, plain}``, plain via :func:`strip_html`) is added
        when ``include_comments`` is set, ``link_maps`` when
        ``include_link_maps`` is set, and ``user_categories`` when
        ``include_user_categories`` is set. Returns None for unknown books.
        """
        book = self.get_book(book_id)
        if book is None:
            return None
        book_id = book["id"]
        # The composed read behaves like the cache/export surfaces it is
        # documented to compose (issue #188): a poisoned row renders the
        # metadata with no file section instead of aborting the whole
        # batch, exactly export_rows' guard shape. The per-book getters
        # keep their own documented ValueError (spec section 5.23).
        try:
            cover_path = self.get_cover_path(book_id)
        except ValueError:
            cover_path = None
        try:
            formats = self.get_formats(book_id)
        except ValueError:
            formats = {}
        dossier: dict[str, Any] = {
            "book": book,
            "cover_path": cover_path,
            "formats": formats,
            "custom_columns": {},
            "annotations": self.get_annotations(book_id),
            "reading_positions": self.get_last_read_positions(book_id),
            "plugin_data": self.get_plugin_data(book_id),
            "conversion_overrides": self.get_conversion_profiles(book_id),
        }
        with self._composite_seed(book):
            for meta in self.get_custom_columns().values():
                label = "#" + (meta.get("label") or "")
                if (meta.get("datatype") or "").lower() == "comments":
                    # Huge text: the lazy single-book read, not field()'s
                    # sweep-shape bulk load -- a one-book dossier must not
                    # pull the column's whole table (1.29.3 review; the
                    # values stay identical either way).
                    value = self._custom_comments_value_one(book_id, meta)
                else:
                    value = self.field(book_id, label)
                dossier["custom_columns"][label] = {
                    "name": meta.get("name", ""),
                    "datatype": meta.get("datatype", ""),
                    "value": value,
                }
        if include_comments:
            html = self.get_comments(book_id).get(book_id, "")
            dossier["comments"] = {"html": html, "plain": strip_html(html)}
        if include_link_maps:
            dossier["link_maps"] = self.get_all_link_maps_for_book(book_id)
        if include_user_categories:
            dossier["user_categories"] = self.user_categories_for_books([book_id]).get(
                book_id, {}
            )
        return dossier

    def book_to_opf(
        self,
        book_id: int | str,
        *,
        cover_href: str | None = "cover.jpg",
        include_annotations: bool = False,
    ) -> str:
        """Render the book's Calibre-compatible OPF without writing files."""
        from cquarry.opf import metadata_to_opf

        book = self.get_book(book_id, include_comments=True)
        if book is None:
            raise ValueError(f"No book with id {book_id}")
        book_id = book["id"]
        definitions = {
            "#" + col["label"]: col for col in self.get_custom_columns().values()
        }
        custom = {}
        for label, col in definitions.items():
            if col.get("mark_for_delete") or col["datatype"] == "composite":
                continue
            if col["datatype"] == "comments":
                value = self._custom_comments_value_one(book_id, col)
            else:
                value = self.field(book_id, label)
            extra = None
            if col["datatype"] == "series":
                link_table = f"books_custom_column_{int(col['id'])}_link"
                # The link table's `extra` column is optional on old
                # schemas: PRAGMA-probe like the search provider does so
                # a pre-extra layout degrades to NULL instead of an
                # OperationalError (#358).
                link_cols = {
                    r[1] for r in self.conn.execute(f"PRAGMA table_info({link_table})")
                }
                if "extra" in link_cols:
                    row = self.conn.execute(
                        f"SELECT extra FROM {link_table} WHERE book = ?", (book_id,)
                    ).fetchone()
                    extra = row["extra"] if row else None
            custom[label] = {"value": value, "extra": extra}
        bundled_annotations = None
        if include_annotations:
            bundled_annotations = [
                {
                    "format": row["format"],
                    "user_type": row["user_type"],
                    "user": row["user"],
                    "annotation": row["annot_data"],
                }
                for row in self.get_annotations(book_id)
                if isinstance(row["annot_data"], dict)
                and row["annot_type"] in ("highlight", "bookmark")
            ]
        return metadata_to_opf(
            {"book": book, "custom_columns": custom},
            custom_column_defs={label: definitions[label] for label in custom},
            cover_href=cover_href,
            link_maps=self.get_all_link_maps_for_book(book_id),
            user_categories=self.user_categories_for_books([book_id]).get(book_id),
            annotations=bundled_annotations,
        )

    def get_library_uuid(self) -> str | None:
        """The library's identity UUID from the ``library_id`` table.

        Book uuids are per-copy; this one identifies the library itself and
        survives moves/restores, making it the right key for consumers that
        cache state per library (a bundled copy of the same library yields a
        different UUID than the original). Returns None when the table or row
        is missing (very old schemas).
        """
        try:
            row = self.conn.execute("SELECT uuid FROM library_id LIMIT 1").fetchone()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return None
        return row["uuid"] if row else None

    def schema_version(self) -> int | None:
        """Read SQLite's schema version, or None if the file has no version."""
        try:
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return None
        return int(version) if version else None

    def get_format_stats(self) -> dict[str, dict[str, int]]:
        """Per-format aggregates across the library: ``{fmt: {count, bytes}}``.

        ``count`` is how many books carry the format and ``bytes`` the total
        catalogued uncompressed size — one query for disk-usage reports
        instead of N x :meth:`get_formats`. Formats lacking size data report
        ``bytes`` as 0. Returns ``{}`` on schemas without a ``data`` table.
        """
        try:
            rows = self.conn.execute(
                "SELECT upper(format) AS fmt, COUNT(*) AS count, "
                "COALESCE(SUM(uncompressed_size), 0) AS bytes "
                "FROM data GROUP BY upper(format) ORDER BY fmt"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}
        return {
            row["fmt"]: {"count": row["count"], "bytes": row["bytes"]}
            for row in rows
            if row["fmt"]
        }

    def get_all_tags(self) -> list[str]:
        """Every distinct tag name, sorted alphabetically."""
        cur = self.conn.cursor()
        cur.execute("SELECT DISTINCT name FROM tags ORDER BY name")
        return [row["name"] for row in cur.fetchall()]

    def get_tag_counts(self) -> list[tuple[str, int]]:
        """Return [(tag_name, book_count), ...] sorted by tag name."""
        cur = self.conn.cursor()
        cur.execute("""
            SELECT t.name as name, COUNT(btl.book) as count
            FROM tags t
            LEFT JOIN books_tags_link btl ON btl.tag = t.id
            GROUP BY t.id, t.name
            ORDER BY t.name
        """)
        return [(row["name"], row["count"]) for row in cur.fetchall()]

    def tag_rollup_ids(
        self, ids: Sequence[int] | None = None, sep: str = DEFAULT_HIERARCHY_SEPARATOR
    ) -> dict[str, frozenset[int]]:
        """The id-set sibling of :func:`cquarry.helpers.tag_rollup` (1.25):
        ``{tag_path: frozenset(book_ids)}`` for every node including implied
        ones.

        Only leaf tags may be assigned in a library; intermediate path
        levels are implied by the name, so every prefix of every tag becomes
        a browsable node and accumulates its descendants' books -- the same
        rule the engine applies for ``tags:Fic.Fantasy``, so a browser built
        on these sets agrees with search by construction. Counts come from
        ``len()`` of each set, which is where the counts-only
        :func:`helpers.tag_rollup` lands when fed ``get_tag_counts()``.
        ``ids`` restricts the books counted (the browse-over-a-subset shape;
        None means the whole library). ``sep`` (since 2.12.1, completing
        issue #147's rollup half) is the tags category's hierarchy
        separator, so a browser passes the same value the engine's
        anchored rule uses. Promoted from Carrel's private
        ``_rollup`` with that waiver: the private copy stays until a
        consumer wave.
        """
        ids = _checked_book_ids(ids)
        # One O(len(ids)) normalization instead of a list scan per book
        # (issue #200): a set/frozenset passes through as-is.
        wanted = (
            ids
            if isinstance(ids, (set, frozenset))
            else (set(ids) if ids is not None else None)
        )
        out: dict[str, set[int]] = {}
        for b in self.get_all_books():
            if wanted is not None and b["id"] not in wanted:
                continue
            for tag in b["tags"] or []:
                for prefix in _tag_prefixes(tag, sep):
                    out.setdefault(prefix, set()).add(b["id"])
        return {k: frozenset(v) for k, v in out.items()}

    def precedent_tags(self, authors: list[str], limit: int = 12) -> list[str]:
        """Tag-by-precedent: distinct tags across the named authors' books.

        The curation prompt's suggestion source (a fresh import carries no
        tags; the same author's catalogued books do). Authors match
        case-insensitively in either storage spelling (the display comma
        form or the piped create shape, issue #23); the result is capped
        at ``limit`` names, alphabetically ordered for stability. Promoted from
        CalibreQuarry's run.py (1.22): a four-table JOIN is an engine
        read, not frontend logic.
        """
        if not authors:
            return []
        # Stored author rows keep the piped create shape, so the display
        # (comma) spelling alone missed every piped row (issue #23); both
        # spellings go into the probe.
        needles: set[str] = set()
        for a in authors:
            a = (a or "").strip()
            if a:
                needles.update((a, a.replace(",", "|"), a.replace("|", ",")))
        if not needles:
            return []
        marks = ",".join("?" * len(needles))
        rows = self.conn.execute(
            f"SELECT DISTINCT t.name FROM books_tags_link l "
            f"JOIN tags t ON t.id = l.tag "
            f"JOIN books_authors_link al ON al.book = l.book "
            f"JOIN authors a ON a.id = al.author "
            f"WHERE a.name COLLATE NOCASE IN ({marks}) "
            f"ORDER BY t.name LIMIT ?",
            (*needles, limit),
        ).fetchall()
        return [row[0] for row in rows]

    _LIST_BOOKS_SORT_KEYS = (
        "sort",
        "title_sort",
        "title",
        "authors",
        "author_sort",
        "publisher",
        "tags",
        "timestamp",
        "pubdate",
        "last_modified",
        "rating",
        "series",
        "series_index",
        "size",
        "pages",
        "formats",
        "languages",
        "uuid",
        "cover",
        "comments",
        "identifiers",
        "id",
        "ids",
    )

    # Public API key -> hydrated-row field, where the two differ.
    _ROW_KEY_ALIASES = {
        "sort": "title_sort",
        "authors": "author_sort",
        "cover": "has_cover",
    }

    def list_books(
        self,
        *,
        ids: Iterable[int] | None = None,
        sort: str | Sequence[str] = "sort",
        descending: bool = False,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Paginated, sorted book listing over the cached rows (cquarry 1.10).

        The read-side answer to "page me this slice of the library": web
        frontends resolve a book-id set through the search engine, then page
        it. Pure over get_all_books()'s cache — no SQL of its own (except lazy
        comments or custom-column reads when sorting by those keys).

        ``ids`` restricts the listing (None = whole library; the listing's
        order comes from ``sort``). ``sort`` is one key or a sequence of
        keys (primary first); builtin keys include ``sort``/``title_sort``,
        ``title``, ``authors``/``author_sort``, ``publisher``, ``tags``,
        ``timestamp``, ``pubdate``, ``last_modified``, ``rating``, ``series``,
        ``series_index``, ``size``, ``pages``, ``formats``, ``languages``,
        ``uuid``, ``cover``, ``comments``, ``identifiers``, and ``id``, plus
        custom columns by ``#label`` and ``#<series>_index``. Sorting by
        ``series`` (or a custom series column ``#label``) automatically inserts
        ``series_index`` (or ``#label_index``) as a same-direction tie-breaker
        immediately after it unless already specified. Prefix a key with ``-``
        for descending or ``+`` for ascending. Unprefixed keys follow
        ``descending``. None and undefined publication dates sort last
        regardless of direction. The special key ``ids`` (since 1.21.0,
        requires ``ids``) replaces the sort with the caller's id sequence.
        Unknown keys raise ValueError.
        """
        ids = _checked_book_ids(ids, require_int=True)
        keys = (sort,) if isinstance(sort, str) else tuple(sort)
        if not keys:
            raise ValueError("sort must name at least one key")
        custom_by_label = self._custom_by_label()
        raw_specs: list[tuple[str, bool]] = []
        for criterion in keys:
            prefix = criterion[:1] if isinstance(criterion, str) else ""
            explicit_direction = prefix in ("+", "-")
            key = criterion[1:] if explicit_direction else criterion
            reverse = prefix == "-" if explicit_direction else descending
            if isinstance(key, str) and key.startswith("#"):
                low_label = key[1:].lower()
                is_known_custom = low_label in custom_by_label or (
                    low_label.endswith("_index")
                    and (base := custom_by_label.get(low_label[: -len("_index")]))
                    is not None
                    and base["datatype"] == "series"
                )
                if not is_known_custom:
                    raise ValueError(
                        f"Unknown sort key {criterion!r}. Available: "
                        + ", ".join(self._LIST_BOOKS_SORT_KEYS)
                        + "; custom columns by #label"
                    )
                raw_specs.append(("#" + low_label, reverse))
                continue
            if key not in self._LIST_BOOKS_SORT_KEYS or (
                key == "ids" and explicit_direction
            ):
                raise ValueError(
                    f"Unknown sort key {criterion!r}. Available: "
                    + ", ".join(self._LIST_BOOKS_SORT_KEYS)
                    + "; custom columns by #label"
                )
            raw_specs.append((self._ROW_KEY_ALIASES.get(key, key), reverse))

        # Auto-insert series_index / #<series>_index immediately after series
        # sorts unless already specified (Calibre Cache.multisort parity).
        specified_keys = {k for k, _ in raw_specs}
        specs: list[tuple[str, bool]] = []
        for row_key, reverse in raw_specs:
            specs.append((row_key, reverse))
            if row_key == "series" and "series_index" not in specified_keys:
                specs.append(("series_index", reverse))
                specified_keys.add("series_index")
            elif row_key.startswith("#"):
                label = row_key[1:]
                col = custom_by_label.get(label)
                idx_key = f"#{label}_index"
                if (
                    col is not None
                    and col["datatype"] == "series"
                    and idx_key not in specified_keys
                ):
                    specs.append((idx_key, reverse))
                    specified_keys.add(idx_key)

        if offset < 0:
            raise ValueError("offset must be >= 0")
        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")

        end = offset + limit if limit is not None else None
        if "ids" in keys:
            if len(keys) > 1:
                raise ValueError("sort='ids' must stand alone")
            if ids is None:
                raise ValueError("sort='ids' requires ids (the caller's id order)")
            rank: dict[int, int] = {}
            for n, bid in enumerate(ids):
                if bid not in rank:  # a duplicated id keeps its first slot
                    rank[bid] = n
            rows = [r for r in self.get_all_books() if r["id"] in rank]
            rows.sort(key=lambda r: rank[r["id"]], reverse=descending)
            return rows[offset:end]

        wanted = set(ids) if ids is not None else None
        rows = [r for r in self.get_all_books() if wanted is None or r["id"] in wanted]

        def _sort_value(row: dict[str, Any], row_key: str) -> Any:
            if row_key == "comments":
                val = self.field(row["id"], "comments")
                return val.lower() if isinstance(val, str) and val.strip() else None
            if row_key.startswith("#"):
                val = self.field(row["id"], row_key)
                if val is None:
                    return None
                if isinstance(val, list):
                    joined = ", ".join(str(x) for x in val if x is not None).strip()
                    return joined.lower() if joined else None
                if isinstance(val, str):
                    if not val.strip() or val.startswith(SENTINEL_DATE_PREFIXES):
                        return None
                    return val.lower()
                if isinstance(val, bool):
                    return int(val)
                return val
            if row_key in ("tags", "formats", "languages"):
                val = row.get(row_key) or []
                return ", ".join(str(x) for x in val).lower() if val else None
            if row_key == "identifiers":
                idents = row.get("identifiers") or {}
                if not idents:
                    return None
                return ", ".join(f"{k}:{v}" for k, v in sorted(idents.items())).lower()
            if row_key == "has_cover":
                return int(bool(row.get("has_cover")))
            val = row.get(row_key)
            # The undefined-date sentinel sorts as dateless (the search
            # engine already treats it that way), not as a real early date.
            if (
                row_key in ("pubdate", "timestamp", "last_modified", "uuid")
                and isinstance(val, str)
                and (
                    not val.strip()
                    or (row_key != "uuid" and val.startswith(SENTINEL_DATE_PREFIXES))
                )
            ):
                return None
            if row_key in ("title", "title_sort", "author_sort", "publisher", "series"):
                # One fold for every text key (issue #182: the other text
                # branches already folded), and a blank value is an absent
                # key like every other blank (issue #201): '' must not lead
                # the ascending pass from the builtin columns while blank
                # custom columns sort last.
                if not isinstance(val, str) or not val.strip():
                    return None
                return _fold(val)
            return val

        # Stable passes from the last key to the first preserve the
        # preceding order for ties and keep empty keys last in either direction.
        for row_key, reverse in reversed(specs):
            present = []
            missing = []
            for row in rows:
                value = _sort_value(row, row_key)
                if value is None:
                    missing.append(row)
                else:
                    present.append((value, row))
            present.sort(key=lambda pair: pair[0], reverse=reverse)
            rows = [row for _, row in present] + missing

        return rows[offset:end]

    def get_all_series(self) -> list[dict[str, Any]]:
        """Return per-series rollups, computed in Python from get_all_books().

        Computing this here (rather than via SQL GROUP_CONCAT(... ORDER BY ...))
        keeps cquarry working on SQLite older than 3.44, where the in-aggregate
        ORDER BY is a syntax error.
        """
        groups: dict[str, dict[str, Any]] = {}
        for b in self.get_all_books():
            name = b["series"]
            if not name:
                continue
            g = groups.setdefault(name, {"indices": [], "titles": []})
            g["indices"].append(b["series_index"])
            g["titles"].append((b["series_index"], b["title"]))

        out: list[dict[str, Any]] = []
        for name in sorted(groups):
            g = groups[name]
            present = [i for i in g["indices"] if i is not None]
            present.sort()
            titles_sorted = [
                t
                for _, t in sorted(g["titles"], key=lambda x: (x[0] is None, x[0] or 0))
                if t
            ]
            out.append(
                {
                    "name": name,
                    "book_count": len(g["indices"]),
                    "indices": ",".join(str(i) for i in present),
                    "max_index": max(present) if present else None,
                    "titles": ",".join(titles_sorted),
                }
            )
        return out

    def get_all_formats(self) -> dict[int, list[str]]:
        """Every book's format list in one map: ``{book_id: [FMT, ...]}`` (1.24).

        The bulk shape of :meth:`get_formats`'s keys (Carrel's residue trio):
        a web frontend rendering a whole shelf of format badges takes one
        cache pass instead of one call per book. Values are the same native
        uppercase format codes as the per-book API. The result is copied
        from a cache, which ``refresh()`` clears."""
        if self._all_formats_cache is None:
            self._all_formats_cache = {
                b["id"]: [fmt.upper() for fmt in b["formats"]]
                for b in self.get_all_books()
            }
        return {
            book_id: list(formats)
            for book_id, formats in self._all_formats_cache.items()
        }

    def get_entities(self, kind: str) -> list[dict[str, Any]]:
        """Entity rows with secondary columns and book counts.

        ``kind`` is one of ``authors``, ``series``, ``publishers``,
        ``tags``, ``languages``, ``ratings``. Returns
        ``[{id, name, sort, link, count}]`` sorted by name — the data behind
        author cards and browse facets. ``sort``/``link`` are ``""`` when the
        entity has none or the schema predates the column; languages key
        their name under ``lang_code`` but still surface it as ``name``;
        ratings have no name column, so ``name`` carries the half-star
        integer as text. Unknown kinds raise ValueError.
        """
        table_map = {
            "authors": ("authors", "books_authors_link", "author"),
            "series": ("series", "books_series_link", "series"),
            "publishers": ("publishers", "books_publishers_link", "publisher"),
            "tags": ("tags", "books_tags_link", "tag"),
            "languages": ("languages", "books_languages_link", "lang_code"),
            "ratings": ("ratings", "books_ratings_link", "rating"),
        }
        if kind not in table_map:
            raise ValueError(
                f"Unknown entity kind {kind!r}. Available: {', '.join(sorted(table_map))}"
            )
        table, link_table, fk = table_map[kind]
        if kind == "ratings":
            # ratings has no `name` column; surface the rating value itself.
            name_expr, order_expr = "CAST(e.rating AS TEXT)", "e.rating"
        else:
            name_col = "lang_code" if kind == "languages" else "name"
            name_expr, order_expr = f"e.{name_col}", f"e.{name_col}"

        # Which secondary columns does this entity table have?
        cols = {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
        sort_expr = "COALESCE(sort, '')" if "sort" in cols else "''"
        link_expr = "COALESCE(link, '')" if "link" in cols else "''"
        pk = "id"
        try:
            rows = self.conn.execute(
                f"SELECT e.{pk} AS id, {name_expr} AS name, "
                f"{sort_expr} AS sort, {link_expr} AS link, "
                f"COUNT(l.book) AS count "
                f"FROM {table} e LEFT JOIN {link_table} l ON l.{fk} = e.{pk} "
                f"GROUP BY e.{pk} ORDER BY {order_expr} COLLATE NOCASE"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        return [dict(row) for row in rows]

    def get_entity_book_ids(self, kind: str, name: str) -> set[int]:
        """The book ids carrying one entity value: the id-set half of
        :meth:`get_entities` (1.24, Carrel's residue trio).

        ``kind`` is one of ``authors``, ``series``, ``publishers``,
        ``tags``, ``languages`` (the named entities; ratings have no name
        to resolve, a rating slice is ``search("rating:...")`'s job).
        Names match case-insensitively and exactly. Tags are the engine's
        anchored rule (see spec §3.2): ``Foo`` resolves Foo AND its
        ``Foo.*`` subtree, so a browse tree node's id set covers its
        children -- the shape Carrel's category pages build privately
        today. Pure over the cached rows; unknown names are an empty set,
        like the search engine's unknown-location rule."""
        named = {"authors", "series", "publishers", "tags", "languages"}
        kind = (kind or "").strip().lower()
        if kind not in named:
            raise ValueError(
                f"Unknown entity kind {kind!r}. Available: {', '.join(sorted(named))}"
            )
        name = (name or "").strip()
        if not name:
            return set()
        # authors/tags/languages are native lists; series/publisher are
        # scalar strings on the hydrated rows -- and the publisher row key
        # is singular where the kind is plural (_BOOK_SELECT projects
        # ``p.name as publisher``), so the kind never indexes the row.
        row_key = "publisher" if kind == "publishers" else kind
        if kind == "authors":
            # Stored rows keep the piped create shape; both the display
            # (comma) and piped spellings resolve (issue #23).
            name = unpipe_author(name)
        # The engine's fold on BOTH sides (issue #194): an NFD spelling
        # that search() matches used to answer empty here because
        # str.lower() preserves the decomposition.
        low = _fold(name)
        out: set[int] = set()
        for b in self.get_all_books():
            values = b.get(row_key) or []
            if isinstance(values, str):
                values = [values]
            if kind == "authors":
                values = [unpipe_author(v) for v in values]
            if kind == "tags":
                # The anchored child boundary follows the tags category's
                # hierarchy separator, exactly like the engine's anchored
                # rule (issue #147).
                sep = self.get_hierarchy_separators().get(
                    "tags", DEFAULT_HIERARCHY_SEPARATOR
                )
                if any(
                    folded == low
                    or (
                        folded.startswith(low + sep)
                        and len(hierarchy_components(v, sep)) > 1
                    )
                    for v, folded in ((v, _fold(v)) for v in values)
                ):
                    out.add(b["id"])
            elif any(_fold(v) == low for v in values):
                out.add(b["id"])
        return out

    def count_books(self) -> int:
        """Total book count; the caches when populated, else a COUNT(*)."""
        if self._all_ids_cache is not None:
            return len(self._all_ids_cache)
        if self._books_cache is not None:
            return len(self._books_cache)
        cur = self.conn.cursor()
        cur.execute("SELECT COUNT(*) as c FROM books")
        return cur.fetchone()["c"]

    def tags_older_than(
        self, tag: str, days: float, now: float | None = None
    ) -> set[int]:
        """Books carrying ``tag`` whose timestamp is older than ``days``
        days (issue #35, upstream ``tags_older_than`` cache.py:3717+):
        the caller's housekeeping hook -- e.g. auto-clean a temporary tag
        whose members have held it longer than a grace period. ``now``
        overrides the comparison instant (epoch seconds; default the
        current time). Timestamps parse via ``datetime.fromisoformat``
        (Calibre's storage form); unparseable rows skip, as do the
        sentinel timestamps every other date consumer skips (#386) --
        ``0101-01-01`` parsed as year 101 AD and matched as ancient.
        Empty set when the tag names no books.
        """
        import time as _time

        cutoff = (now if now is not None else _time.time()) - days * 86400.0
        tag = tag.strip()
        out: set[int] = set()
        for b in self.get_all_books():
            if tag not in (b.get("tags") or []):
                continue
            ts = b.get("timestamp")
            if not ts or str(ts).startswith(SENTINEL_DATE_PREFIXES):
                continue
            try:
                parsed = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            if parsed.timestamp() < cutoff:
                out.add(b["id"])
        return out

    def find_identical_books(
        self,
        title: str,
        authors: list[str],
        *,
        language: str | None = None,
        fuzzy_title: bool = True,
    ) -> set[int]:
        """Books that look like the same work as (``title``, ``authors``,
        ``language``) (issue #35, upstream ``find_identical_books``
        cache.py:3764+): the title compared fuzzy (everything except
        letters/digits stripped, case-folded; when ``fuzzy_title``,
        leading English articles may differ),
        every query author present among the book's authors, and the
        book's language matching when ``language`` is given. Books with
        no authors never match. The duplicate *screening* tier above
        this is :meth:`find_candidate_duplicates` (ISBN rule first);
        this is the stricter identity test.
        """

        def _norm(s: str) -> str:
            return re.sub(r"[^\w]", "", unicodedata.normalize("NFC", s)).lower()

        def title_key(raw: str) -> str:
            if fuzzy_title:
                raw = re.sub(
                    r",\s*(?:the|an?)$", "", title_sort(raw), flags=re.IGNORECASE
                )
            return _norm(raw)

        q_authors = {_norm(a) for a in authors if a and a.strip()}
        q_authors.discard("")
        if not q_authors:
            return set()
        q_title = title_key(title)
        q_lang = (language or "").strip().lower() or None
        out: set[int] = set()
        for b in self.get_all_books():
            b_title = title_key(b.get("title") or "")
            if not b_title or b_title != q_title:
                continue
            b_authors = {_norm(a) for a in (b.get("authors") or [])}
            if not b_authors or not q_authors <= b_authors:
                continue
            if q_lang is not None:
                langs = {str(x).strip().lower() for x in (b.get("languages") or [])}
                if q_lang not in langs:
                    continue
            out.add(b["id"])
        return out

    def get_plugin_data_for_book(self, book_id: int) -> dict[str, Any]:
        """All of one book's ``books_plugin_data`` rows as
        ``{name: decoded payload}`` (issue #35's bulk helper; the single
        read is :meth:`get_plugin_data`). Payloads JSON-decode like the
        writer's dumps; rows whose payload does not decode are skipped.
        Empty dict on schemas predating the table."""
        _reject_boolean_book_id(book_id)
        try:
            rows = self.conn.execute(
                "SELECT name, val FROM books_plugin_data WHERE book = ?",
                (book_id,),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}
        out: dict[str, Any] = {}
        for r in rows:
            try:
                out[r["name"]] = json.loads(r["val"])
            except json.JSONDecodeError, TypeError:
                continue
        return out

    def get_dirtied_books(self) -> list[int]:
        """List book ids queued for OPF resync in ``metadata_dirtied``.

        Calibre regenerates a book's sidecar .opf (and re-pushes metadata to
        wireless readers) only for ids in this table, consuming it at startup.
        Consumers can use the returned ids to show what Calibre will resync —
        e.g. a "pending OPF sync" section in audit/doctor output. Returns an
        empty list on schemas predating the table. Read-only: clearing the
        queue remains Calibre's job (``mark_book_as_clean()``).
        """
        cur = self.conn.cursor()
        try:
            cur.execute("SELECT DISTINCT book FROM metadata_dirtied ORDER BY book")
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        return [row["book"] for row in cur.fetchall()]

    def get_annotations_dirtied_books(self) -> list[int]:
        """List book ids queued for annotation sync in ``annotations_dirtied``.

        The annotations sibling of :meth:`get_dirtied_books`: Calibre consumes
        this queue to push highlights/bookmarks to connected devices.
        Read-only observation — clearing entries is Calibre's job. Returns an
        empty list on schemas predating the table.
        """
        cur = self.conn.cursor()
        try:
            cur.execute("SELECT DISTINCT book FROM annotations_dirtied ORDER BY book")
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        return [row["book"] for row in cur.fetchall()]

    def get_dirtied_formats(self) -> list[tuple[int, str]]:
        """The FTS sidecar's extraction queue: ``(book_id, format)`` pairs.

        The formats sibling of :meth:`get_dirtied_books` (1.24): every pair
        the sidecar's ``dirtied_formats`` table holds for (re-)extraction and
        a pages rescan -- Calibre's extraction pool consumes it at startup
        and while running. Formats come back uppercase as stored; the list
        is sorted by book then format. Read-only observation: Calibre clears
        an entry when its extraction commits, and cquarry's own format verbs
        manage the pairs they are responsible for. Empty list when the
        sidecar is absent, unreadable, or predates the table.
        """
        conn = self._fts_connect()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT book, format FROM dirtied_formats ORDER BY book, format"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []  # sidecar lost its table mid-session: degrade
        return [(row["book"], (row["format"] or "").upper()) for row in rows]

    def get_feeds(self) -> list[dict[str, Any]]:
        """Registered news feeds: ``[{id, title, script}]``.

        The ``feeds`` table stores the recipe scripts behind Calibre's news
        download feature. Empty list when the schema predates the table or it
        is absent.
        """
        try:
            cur = self.conn.execute(
                "SELECT id, title, script FROM feeds ORDER BY title COLLATE NOCASE"
            )
            return [dict(row) for row in cur.fetchall()]
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
