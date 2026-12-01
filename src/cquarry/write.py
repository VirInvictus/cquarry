"""Opt-in write access to a Calibre ``metadata.db``.

cquarry's read path (:class:`cquarry.db.CalibreDB`) is read-only by contract.
This module is the explicitly separate write path anticipated by spec.md §2:
it is never reachable through ``CalibreDB`` and must be imported on purpose.

Safety contract:
  - Opens the database with a generous ``busy_timeout`` so Calibre holding the
    lock degrades to waiting instead of erroring out.
  - Registers the custom SQL functions Calibre's triggers call (``title_sort``,
    ``uuid4``) plus its ``PYNOCASE`` collation BEFORE any statement runs;
    without them ``books_insert_trg`` / ``books_update_trg`` abort writes.
  - Every row-level mutation bumps ``books.last_modified`` AND records the
    book id in the ``metadata_dirtied`` queue. Removals invert the rule:
    ``remove_book`` clears the queues instead (metadata, annotations, FTS),
    so Calibre never resyncs a deleted book; the trash lifecycle and the
    custom-column schema verbs touch no rows at all. Calibre only
    regenerates a book's sidecar .opf (and pushes it to wireless readers)
    for ids present in that table (backend.py ``dirtied_books()``), so
    skipping the insert would leave external edits invisible to Calibre's
    sync machinery forever. Databases from before the table existed keep
    working: the insert is guarded by an existence check.
  - Mutations run inside explicit ``BEGIN IMMEDIATE`` transactions.
  - Tag deletion cleans ``books_tags_link`` before ``tags`` to satisfy the
    ``fkc_delete_on_tags`` trigger ordering.

Example::

    from cquarry.write import WritableCalibreDB

    with WritableCalibreDB("~/Calibre Library/metadata.db") as wdb:
        wdb.add_tag(42, "Audited")
        wdb.set_identifier(42, "isbn", "9780123456789")
"""

import contextlib
import filecmp
import io
import json
import os
import re
import shutil
import sqlite3
import time
import uuid as _uuid
from collections.abc import Generator, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Self
from xml.etree import ElementTree

from cquarry.helpers import author_to_author_sort, sniff_image_format, title_sort
from cquarry.search import BOOL_FALSE_WORDS, BOOL_TRUE_WORDS

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = ["WritableCalibreDB", "register_udfs", "title_sort", "uuid4"]


def uuid4(_arg: Any = None) -> str:
    """SQL-callable UUID generator matching Calibre's ``uuid4()`` UDF."""
    return str(_uuid.uuid4())


def _pynocase(lhs: str, rhs: str) -> int:
    """Case-insensitive comparison collation used by Calibre."""
    left, right = lhs.lower(), rhs.lower()
    if left < right:
        return -1
    if left > right:
        return 1
    return 0


def register_udfs(conn: sqlite3.Connection) -> None:
    """Register the SQL functions/collations Calibre triggers depend on.

    Call this on any read-write connection before touching ``books``; the
    schema triggers invoke ``title_sort()`` and ``uuid4()`` on insert/update.
    """
    conn.create_function("title_sort", 1, title_sort)
    # deliberately NOT deterministic=True: SQLite may reuse a deterministic
    # function's result within one statement, and a UUID must be fresh on
    # every call. Today's triggers call uuid4() at most once per statement,
    # but the honest registration costs nothing and survives new callers.
    conn.create_function("uuid4", 0, uuid4)
    conn.create_collation("PYNOCASE", _pynocase)


# Calibre's undefined-date sentinel: what the GUI writes when a pubdate is
# cleared, and what the search engine's date matcher treats as absent.
_UNDEFINED_PUBDATE = "0101-01-01 00:00:00+00:00"


# Calibre's custom-column datatypes by storage pattern (upstream
# create_custom_column: normalized is everything except datetime, comments,
# int, bool, float, composite). The writers dispatch on these; anything
# else raises instead of being silently stringified into the column.
_PATTERN_A_DATATYPES = frozenset({"text", "enumeration", "series", "rating"})
_PATTERN_B_DATATYPES = frozenset({"int", "float", "bool", "datetime", "comments"})


def _normalize_pubdate(value: str | date | datetime | None) -> str:
    """Normalize a pubdate input to the TEXT form Calibre stores.

    The column is TEXT (``datetime.isoformat(' ')`` in UTC) — writing a raw
    unix integer surfaces downstream as 'sentinel pubdate' / 'unparseable
    pubdate' linter errors. Naive datetimes are taken as UTC.
    """
    if value is None:
        return _UNDEFINED_PUBDATE
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            raise ValueError(f"Unparseable pubdate: {value!r}") from None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat(" ")
    return datetime(value.year, value.month, value.day, tzinfo=UTC).isoformat(" ")


def _same_instant(current: str | None, new: str) -> bool:
    """True when the stored TEXT parses to the same instant as ``new``.

    Unparseable legacy values (and naive-vs-aware mismatches) never match,
    so they always rewrite.
    """
    if not current:
        return False
    try:
        return datetime.fromisoformat(current) == datetime.fromisoformat(new)
    except ValueError, TypeError:
        return False


# ---------------------------------------------------------------------------
# Calibre's sidecar metadata.opf parser (the restore-from-trash source).
# Calibre writes this backup into every book directory it manages; a trashed
# book directory carries the last one, and move_book_from_trash rebuilds the
# row from it. Reads what Calibre wrote -- it does not generate OPFs (that
# stays Calibre's own backup thread / the declined OPF-generation family).
# ---------------------------------------------------------------------------


def _opf_localname(tag: str) -> str:
    """Local name of an ElementTree tag, namespaces stripped."""
    return tag.rpartition("}")[2]


def _read_trash_opf(opf_path: str) -> dict[str, Any]:
    """Parse a Calibre sidecar ``metadata.opf`` into the core row fields.

    Stdlib ElementTree over Calibre's own OPF, matching elements by local
    name so namespaced and bare spellings both parse. Returns ``title``,
    ``title_sort``, ``authors`` (deduplicated, order preserved),
    ``author_sort``, ``tags``, ``identifiers`` (the uuid scheme becomes
    ``uuid`` instead), ``comments``, ``publisher``, ``languages``,
    ``pubdate``, ``timestamp``, ``series``, ``series_index``, and
    ``rating`` (the raw 0-10 internal value). Per-author file-as sort keys,
    custom-column values, and annotations in the OPF are deliberately not
    returned: the restore path rebuilds the core row.
    """
    root = ElementTree.parse(opf_path).getroot()
    metadata = None
    for el in root.iter():
        if _opf_localname(el.tag) == "metadata":
            metadata = el
            break
    if metadata is None:
        raise ValueError(f"No <metadata> element in {opf_path}")

    def _text_of(localname: str) -> str | None:
        for el in metadata:
            if _opf_localname(el.tag) == localname:
                text = "".join(el.itertext()).strip()
                return text or None
        return None

    def _meta_content(name: str) -> str | None:
        for el in metadata:
            if _opf_localname(el.tag) == "meta" and el.get("name") == name:
                content = (el.get("content") or "").strip()
                return content or None
        return None

    def _float_or_none(raw: str | None) -> float | None:
        if raw is None:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    out: dict[str, Any] = {
        "title": _text_of("title"),
        "title_sort": _meta_content("calibre:title_sort"),
        "authors": [],
        "author_sort": _meta_content("calibre:author_sort"),
        "tags": [],
        "identifiers": {},
        "uuid": None,
        "comments": _text_of("description"),
        "publisher": _text_of("publisher"),
        "languages": [],
        "pubdate": _text_of("date"),
        "timestamp": _meta_content("calibre:timestamp"),
        "series": _meta_content("calibre:series"),
        "series_index": _float_or_none(_meta_content("calibre:series_index")),
        "rating": None,
    }
    seen_authors: set[str] = set()
    for el in metadata:
        if _opf_localname(el.tag) != "creator":
            continue
        # Real Calibre sidecars qualify the role in the OPF namespace
        # (opf:role="edt"); ElementTree stores it under the Clark key,
        # so the bare probe alone defaulted every creator to "aut" and
        # promoted editors and translators to authors (issue #17). The
        # identifier scheme resolves the same pair of spellings below.
        role = (
            (el.get("role") or el.get("{http://www.idpf.org/2007/opf}role") or "aut")
            .strip()
            .lower()
        )
        if role not in ("aut", "author"):
            continue
        name = "".join(el.itertext()).strip()
        if name and name.lower() not in seen_authors:
            seen_authors.add(name.lower())
            out["authors"].append(name)
    for el in metadata:
        if _opf_localname(el.tag) != "subject":
            continue
        name = "".join(el.itertext()).strip()
        if name:
            out["tags"].append(name)
    for el in metadata:
        if _opf_localname(el.tag) != "identifier":
            continue
        scheme = (
            el.get("scheme") or el.get("{http://www.idpf.org/2007/opf}scheme") or ""
        ).strip()
        value = "".join(el.itertext()).strip()
        if not value:
            continue
        if scheme.lower() == "uuid":
            out["uuid"] = value
        elif scheme:
            out["identifiers"][scheme.lower()] = value
    for el in metadata:
        if _opf_localname(el.tag) != "language":
            continue
        code = "".join(el.itertext()).strip()
        if code:
            out["languages"].append(code)
    raw_rating = _meta_content("calibre:rating")
    if raw_rating is not None:
        try:
            out["rating"] = int(float(raw_rating))
        except ValueError:
            pass
    return out


# ---------------------------------------------------------------------------
# Calibre's book-path layout, reproduced stdlib-only for ``add_book``
# (backend.py ``construct_path_name`` / ``construct_file_name``). The ONE
# documented deviation (roadmap Phase 10): upstream runs an ICU user-codec
# before the ASCII fold; here the fold is a plain ``encode("ascii",
# "replace")`` — visible only if Calibre later re-derives the path on a
# rename. ``PATH_LIMIT`` pins the POSIX budget (backend.py: PATH_LIMIT = 40
# if iswindows else 100); the ecosystem targets POSIX.
# ---------------------------------------------------------------------------

_PATH_LIMIT = 100
_BOOK_ID_PATH_TEMPLATE = " ({})"  # backend.py BOOK_ID_PATH_TEMPLATE
_WINDOWS_RESERVED_NAMES = frozenset(
    [
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    ]
)
# backend.py: upstream's union of Windows/macOS/Linux-illegal characters
# plus control characters (calibre/__init__.py _filename_sanitize_unicode).
_FILENAME_ILLEGAL = frozenset('\\|?*<>":+/') | {chr(i) for i in range(32)}


def _unframe_conversion_blob(blob: bytes) -> bytes:
    """Strip upstream's protocol-2 BINSTRING frame from a stored
    conversion-options blob (b'\x80\x02T' + 4-byte LE length + payload +
    b'.'), returning the inner payload. A blob that does not carry a
    self-consistent frame returns verbatim -- pre-1.26 cquarry rows and
    hand-written payloads are stored raw."""
    if (
        len(blob) > 8
        and blob[:3] == b"\x80\x02T"
        and blob[-1:] == b"."
        and int.from_bytes(blob[3:7], "little") == len(blob) - 8
    ):
        return blob[7:-1]
    return blob


def _ascii_filename(text: str, substitute: str = "_") -> str:
    """Sanitize one path component the way upstream's ``ascii_filename`` +
    ``sanitize_file_name`` chain does, with the plain ASCII fold."""
    one = text.encode("ascii", "replace").decode("ascii").replace("?", substitute)
    one = "".join(substitute if ch in _FILENAME_ILLEGAL else ch for ch in one)
    one = re.sub(r"\s", " ", one).strip()
    bname, ext = os.path.splitext(one)
    one = re.sub(r"^\.+$", "_", bname)
    one = one.replace("..", substitute)
    one += ext
    # Windows dislikes components ending in a period or space, and Unix
    # hides leading periods; upstream applies both guards unconditionally.
    if one and one[-1] in (".", " "):
        one = one[:-1] + substitute
    if one.startswith("."):
        one = substitute + one[1:]
    return one


def _construct_path_name(book_id: int, title: str, author: str) -> str:
    """The relative ``Author/Title (id)`` directory (backend.py parity)."""
    id_part = _BOOK_ID_PATH_TEMPLATE.format(book_id)
    limit = _PATH_LIMIT - (len(id_part) // 2) - 2
    author = _ascii_filename(author)[:limit]
    title = _ascii_filename(title.lstrip())[:limit].rstrip()
    if not title:
        title = "Unknown"[:limit]
    while author and author[-1] in (" ", "."):
        author = author[:-1]
    if not author:
        author = _ascii_filename("Unknown")
    if author.upper() in _WINDOWS_RESERVED_NAMES:
        author += "w"
    return f"{author}/{title}{id_part}"


def _construct_file_name(title: str, author: str, extlen: int) -> str:
    """The ``Title - Author`` format-file stem (backend.py parity).

    ``extlen`` counts the dot plus the extension, floored like upstream so
    ``ORIGINAL_EPUB``-sized names always fit.
    """
    extlen = max(extlen, 14)  # 14 accounts for ORIGINAL_EPUB
    limit = (_PATH_LIMIT - extlen - 2) // 2
    author = _ascii_filename(author)[:limit]
    title = _ascii_filename(title.lstrip())[:limit].rstrip()
    if not title:
        title = "Unknown"[:limit]
    name = title + " - " + author
    while name.endswith("."):
        name = name[:-1]
    if not name:
        name = _ascii_filename("Unknown")
    return name


def _reject_extension_name(fmt: str, name: str) -> None:
    """Refuse a format-row ``name`` that carries the format's own extension.

    ``data.name`` is the filename stem: every consumer resolves the format
    file as ``<name>.<fmt.lower()>`` (``db.get_format_path``, Calibre's own
    ``format_abspath``), so a name passed whole ("Title.epub") stored a
    double-extended row and the book then read as missing on disk (issue
    #9, live case 11305). Legitimate dotted stems ("Anon.2023") pass; only
    the format's own extension is refused."""
    if name.lower().endswith("." + fmt.lower()):
        stem = name[: -len(fmt) - 1]
        raise ValueError(
            f"name must be the filename stem, not the filename: {name!r} "
            f"carries the .{fmt.lower()} extension; pass {stem!r} (the row "
            f"resolves its file as <name>.{fmt.lower()})"
        )


def _place_stream(src: str, dest: str) -> int:
    """Copy a file into place atomically; returns the bytes on disk.

    The bindery ``install_format`` precedent: temp name, fsync the file,
    ``os.replace``, then fsync the directory so the rename survives a crash.
    """
    tmp = dest + ".cquarry-tmp"
    with open(src, "rb") as fin, open(tmp, "wb") as fout:
        shutil.copyfileobj(fin, fout, length=1024 * 1024)
        fout.flush()
        os.fsync(fout.fileno())
    os.replace(tmp, dest)
    dfd = os.open(os.path.dirname(dest) or ".", os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return os.path.getsize(dest)


def _place_bytes(data: bytes, dest: str) -> None:
    """Write bytes into place atomically (the cover path)."""
    tmp = dest + ".cquarry-tmp"
    with open(tmp, "wb") as fout:
        fout.write(data)
        fout.flush()
        os.fsync(fout.fileno())
    os.replace(tmp, dest)
    dfd = os.open(os.path.dirname(dest) or ".", os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


# Breaking whitespace is everything str.split() treats as whitespace EXCEPT
# the three non-breaking spaces (NO-BREAK SPACE, FIGURE SPACE, NARROW
# NO-BREAK SPACE): 9.16's plain ' '.join(x.split()) collapse silently turned
# them into regular spaces, which upstream reverted as a regression in 9.17.
_BREAKING_WHITESPACE_PAT = re.compile(r"[^\S\xa0\u2007\u202f]+")


def _normalize_ws(value: str) -> str:
    """The composite every upstream text adapter applies: strip the ends,
    then collapse runs of breaking whitespace into one space, preserving the
    three non-breaking spaces (upstream 9.17 normalize_whitespace; every
    caller -- long_text-then-single_text, the multiple_text items -- strips
    the ends first, so the composite is mirrored here)."""
    x = value.strip()
    if x.isascii() or not any(c in x for c in ("\xa0", "\u2007", "\u202f")):
        return " ".join(x.split())
    return _BREAKING_WHITESPACE_PAT.sub(" ", x).strip(" ")


class WritableCalibreDB:
    """Explicitly opt-in read/write handle for metadata.db.

    This is intentionally a *different class* from cquarry.db.CalibreDB so no
    read-only code path can accidentally mutate a library.

    Transaction control is pinned to sqlite3's legacy mode so every mutating
    method can open ``BEGIN IMMEDIATE`` itself: take the write lock up front
    (``busy_timeout`` applies to acquisition), commit on success, roll back
    on any error. Nothing is written unless a method returns normally; the
    rollback paths catch ``BaseException`` so a ``KeyboardInterrupt`` mid-set
    unwinds instead of committing a torn edit, and the context manager's exit
    rolls back whenever an exception is in flight. A ``batch()`` block moves
    the commit boundary to the end of the block so a multi-book, multi-field
    pass commits exactly once; any failure inside rolls the whole pass back.
    """

    def __init__(self, db_path: str):
        db_path = os.path.abspath(os.path.expanduser(db_path))
        if not os.path.exists(db_path):
            raise FileNotFoundError(f"Database not found: {db_path}")
        self.db_path = db_path
        # Pinned explicitly: the write path needs `BEGIN IMMEDIATE` for
        # take-the-write-lock-upfront semantics (busy_timeout then applies to
        # lock acquisition). PEP 249 `autocommit=False` holds a transaction
        # open from the first statement, which makes a raw BEGIN impossible —
        # verified empirically (in_transaction is True on a fresh connection).
        self.conn = sqlite3.connect(
            db_path, timeout=30.0, autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 30000")
        register_udfs(self.conn)
        self._dirtied_supported: bool | None = None
        self._batch_depth = 0
        # Directories created by add_book inside the current outermost
        # batch(); a failed outermost exit removes them all so earlier
        # books in the pass cannot strand orphan directories behind.
        self._batch_dirs: list[str] = []
        # Set when any batch level exits with an exception and cleared at
        # the outermost exit: an inner failure caught by the caller must
        # still roll the whole pass back, never commit it.
        self._batch_poisoned = False
        # The ONE post-commit filesystem queue (1.29.5, issue #16): every
        # deferred disk mutation lands here in CAUSAL order -- ("removal",
        # (book_id, path, mode)) from remove_book, ("relayout", op_tuple)
        # from update_title/set_authors's path re-lays, ("fs_op", callable)
        # from set_cover/remove_cover and the original-format/trash verbs.
        # Flushed in list order after the outermost COMMIT (a rollback
        # drops everything queued); the old three type-grouped queues
        # flushed in a fixed removals->relayouts->fs_ops order that broke
        # causal chains mixing renames with covers/removals.
        self._pending_post_commit: list[tuple[str, Any]] = []
        # full-text-search.db attach state: None = not tried yet, True =
        # attached as fts_db, False = absent or unusable for this
        # connection. Tried lazily before the first format write (SQLite
        # builds before 3.21.0 forbid ATTACH inside a transaction, so never
        # after _begin()).
        self._fts_state: bool | None = None
        # Per-setter SAVEPOINT stack while inside a batch() (1.29.5, issue
        # #18): _begin opens one, _commit releases it, and a caught failure
        # rolls back to it -- this setter's partial writes vanish while the
        # pass stays usable. Each entry carries the _pending_post_commit
        # watermark at open (1.29.7, issue #28): rolling the savepoint back
        # also discards every fs op queued since it opened, exactly like
        # the SQL it rolls back -- without the watermark a caught setter
        # failure left its relayout/cover op queued and the batch's commit
        # executed it against resurrected rows.
        self._savepoint_stack: list[tuple[str, int]] = []
        # The duplicate-check candidate map (1.29.8, issue #26): one
        # snapshot of every data row keyed (format-upper, size) ->
        # [(book, name)], built on the first add_book probe and then
        # maintained incrementally by the bulk path's own inserts, so a
        # B-book import does not run one full `data` scan per input
        # (Calibre's real schema has NO index on data and the format
        # column's NOCASE collation does not help a scan). Drift net:
        # conn.total_changes covers this connection's unhooked mutations
        # (remove_book's trigger deletes, relayout renames, one-shot
        # setters) and PRAGMA data_version covers another process's
        # committed writes; either mismatch forces a full rebuild, so a
        # missed hook costs a scan, never a missed duplicate.
        self._dup_map: dict[tuple[str, int], list[tuple[int, str]]] | None = None
        self._dup_map_tc = -1
        self._dup_map_dv = -1
        # The sqlite_master existence cache (1.31.0, issue #36); see
        # _table_exists.
        self._table_cache: set[str] = set()

    # -- lifecycle --

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        try:
            if exc[0] is not None:
                # An exception is unwinding (KeyboardInterrupt and friends
                # included): nothing still uncommitted may survive. Committing
                # through the unwind is what turned a mid-write Ctrl-C into a
                # torn edit (a link row without its metadata_dirtied row).
                with contextlib.suppress(sqlite3.Error):
                    self._rollback()
            else:
                # A commit failure propagates, exactly as batch()'s exit does;
                # suppressing it used to discard the transaction silently.
                self._commit()
        finally:
            self.close()

    def _begin(self) -> None:
        """BEGIN IMMEDIATE unless inside a batch() — the batch opened it.

        Inside a batch() every setter still gets its own SAVEPOINT (issue
        #18): a failure the caller catches rolls back to the savepoint, so
        the setter's partial writes never ride the batch's commit, while a
        clean setter releases it and the pass continues."""
        if self._batch_depth:
            if not self.conn.in_transaction:
                # A raw commit mid-pass killed the batch transaction (the
                # caller's own escape hatch, a documented violation of
                # "batch() owns the commit"). Reopen, so the savepoint
                # below cannot auto-commit on release -- releasing the
                # outermost savepoint of a savepoint-started transaction
                # commits it -- and the batch exit still rolls the pass
                # back the way the no-op _commit always let it.
                self.conn.execute("BEGIN IMMEDIATE")
            name = f"cq_sp_{len(self._savepoint_stack) + 1}"
            self.conn.execute(f"SAVEPOINT {name}")
            self._savepoint_stack.append((name, len(self._pending_post_commit)))
            return
        self.conn.execute("BEGIN IMMEDIATE")

    @contextlib.contextmanager
    def batch(self) -> Generator[Self]:
        """Defer commits across a multi-book, multi-field pass.

        The outermost ``batch()`` takes the write lock immediately (BEGIN
        IMMEDIATE) and commits exactly once on clean exit; any exception
        inside rolls the whole pass back. Nesting is allowed: inner batches
        join the outer transaction. Individual setters keep their signatures
        and return values — only their commit boundary moves.

        An inner batch's exception poisons the pass for its lifetime: even
        if the caller catches it, the outermost exit rolls back instead of
        committing, because the failed inner segment may have left partial
        writes pending in the shared transaction.

        Filesystem compensation is batch-scoped too: directories created by
        ``add_book`` inside the pass are tracked on the instance, and a
        failed outermost exit removes every one of them (the SQL rollback
        alone would strand the earlier books' directories as orphans that
        look like real books no row points at). A committed batch clears the
        registry without touching the directories; adds made OUTSIDE any
        batch never register, so a later failed batch cannot touch them.
        """
        self._batch_depth += 1
        ok = False
        try:
            if self._batch_depth == 1:
                # Raw call on purpose: the batch is the transaction owner.
                self.conn.execute("BEGIN IMMEDIATE")
            yield self
            ok = True
        finally:
            self._batch_depth -= 1
            if self._batch_depth == 0:
                try:
                    if ok and not self._batch_poisoned:
                        try:
                            self.conn.commit()
                        except BaseException:
                            # A REJECTED commit (issue #24): SQLite commit is
                            # atomic, so a busy/IO rejection leaves the
                            # transaction open and uncommitted. The pass
                            # must end exactly like a failed one: undo the
                            # SQL, drop the queued fs work (its rows no
                            # longer exist), and compensate the directories
                            # add_book created -- then re-raise. Skipping
                            # this arm stranded copied files with no rows,
                            # and a caller that caught the error inside a
                            # writer context published the dead pass through
                            # the context exit's bare _commit().
                            #
                            # The in_transaction gate: an async exception
                            # (Ctrl-C) delivered after the commit's C call
                            # returned lands here with the rows ALREADY
                            # COMMITTED -- in_transaction False. Compensating
                            # then would delete committed books' directories
                            # and drop the committed pass's retry tail; such
                            # an exception propagates untouched instead,
                            # rows and files in agreement, the queue left for
                            # a retried flush (the 1.20.1 post-commit
                            # contract). The breadth is deliberate: a Ctrl-C
                            # BEFORE the commit ran (in_transaction True) is
                            # a failed pass and compensates, the same rule
                            # the setters' BaseException rollbacks follow.
                            if self.conn.in_transaction:
                                with contextlib.suppress(sqlite3.Error):
                                    self.conn.rollback()
                                self._pending_post_commit.clear()
                                self._dup_map = None
                                for orphan in self._batch_dirs:
                                    shutil.rmtree(orphan, ignore_errors=True)
                            raise
                        # CAUSAL order (issue #16): the queue is one FIFO
                        # list now, so a cover queued before a rename rides
                        # that rename's directory move, and a removal queued
                        # after it trashes the RENAMED directory.
                        self._flush_pending_post_commit()
                    else:
                        with contextlib.suppress(sqlite3.Error):
                            self.conn.rollback()
                        # The SQL is undone; directories created inside the
                        # batch would survive as orphans that look like real
                        # books no row points at. add_book's own failure path
                        # already removed its directory; rmtree of a missing
                        # path is a no-op (ignore_errors).
                        for orphan in self._batch_dirs:
                            shutil.rmtree(orphan, ignore_errors=True)
                        # The rollback resurrected whatever the queued ops
                        # were aimed at: the queue is dropped with the
                        # transaction, never flushed by a LATER batch against
                        # rows the rollback brought back. The duplicate map
                        # dies too: its appended entries reference rows the
                        # rollback undid (the drift net would also catch
                        # this, but a rollback is exactly when to not trust
                        # the snapshot).
                        self._pending_post_commit.clear()
                        self._dup_map = None
                finally:
                    # Reset BEFORE propagating: a flush failure after the
                    # COMMIT must not leave this batch's directories queued
                    # for a LATER failed exit to rmtree -- those directories
                    # hold committed books now. The savepoint stack clears
                    # here too (issue #24/#28): no entry may survive ANY
                    # outermost exit, or the next batch's watermarks and
                    # savepoint releases stack onto stale names.
                    self._batch_dirs.clear()
                    self._batch_poisoned = False
                    self._savepoint_stack.clear()
            elif not ok:
                # An inner batch's exception must stick even when the caller
                # catches it: the inner segment's partial writes are still
                # pending in the shared transaction, so letting the outer
                # block commit would land a half-finished pass.
                self._batch_poisoned = True

    def transaction(self) -> contextlib.AbstractContextManager[Self]:
        """Pre-1.7.0 name for :meth:`batch`, kept as an exact alias.

        A phase-3 import on 2026-08-29 called ``with wdb.transaction():`` and
        hit an AttributeError: 1.7.0 shipped the deferred-commit context as
        ``batch()`` with no ``transaction()``. The alias keeps the old call
        shape working; new code should use ``batch()``.
        """
        return self.batch()

    # -- Maintenance (1.24; the Phase 15 ring) --

    def maintain(
        self,
        *,
        vacuum: bool = True,
        analyze: bool = True,
        integrity_check: bool = False,
        include_fts: bool = True,
    ) -> dict[str, Any]:
        """Vacuum / analyze / integrity-check the library DB and its FTS
        sidecar (upstream ``backend.py`` ``vacuum``, extended with the two
        stdlib-free maintenance statements calibredb users run by hand).

        ``vacuum`` rebuilds both files (main first, then the sidecar, as
        upstream does; the notes DB stays out of scope -- it is a separate
        ``.calnotes`` database this library never opens), ``analyze``
        refreshes the query planner's statistics on both, and
        ``integrity_check`` reports the ``PRAGMA integrity_check`` rows
        (``["ok"]`` on a healthy file) instead of only compacting. With
        ``include_fts=False`` or no sidecar present, the sidecar is left
        alone.

        Returns ``{"vacuumed", "analyzed", "fts_attached",
        "integrity_check", "fts_integrity_check"}``: the flags record what
        actually ran, and the check keys are None when not requested.
        Raises RuntimeError inside a :meth:`batch` (VACUUM cannot run in a
        transaction, and maintenance is a standalone pass by definition) or
        when the connection is otherwise mid-transaction (commit first).
        """
        if self._batch_depth:
            raise RuntimeError(
                "maintain() runs its own transaction boundary; "
                "it cannot run inside batch()"
            )
        if self.conn.in_transaction:
            raise RuntimeError(
                "maintain() needs a clean transaction state; commit the "
                "pending writes first"
            )
        fts_attached = self._ensure_fts_attached() if include_fts else False
        out: dict[str, Any] = {
            "vacuumed": False,
            "analyzed": False,
            "fts_attached": fts_attached,
            "integrity_check": None,
            "fts_integrity_check": None,
        }
        if vacuum:
            self.conn.execute("VACUUM")
            if fts_attached:
                self.conn.execute("VACUUM fts_db")
            out["vacuumed"] = True
        if analyze:
            self.conn.execute("ANALYZE")
            if fts_attached:
                self.conn.execute("ANALYZE fts_db")
            out["analyzed"] = True
        if integrity_check:
            out["integrity_check"] = [
                row[0] for row in self.conn.execute("PRAGMA integrity_check")
            ]
            if fts_attached:
                out["fts_integrity_check"] = [
                    row[0] for row in self.conn.execute("PRAGMA fts_db.integrity_check")
                ]
        return out

    def _commit(self) -> None:
        """Commit unless inside a batch() — the batch owns that commit.

        Inside a batch() this releases the setter's savepoint instead
        (issue #18): the writes stay pending for the batch's one commit,
        and the savepoint slot is freed."""
        if self._batch_depth:
            if self._savepoint_stack:
                name, _mark = self._savepoint_stack.pop()
                self.conn.execute(f"RELEASE SAVEPOINT {name}")
            return
        self.conn.commit()

    def _rollback(self) -> None:
        """Roll back unless inside a batch() — the batch owns that rollback.

        Inside a batch() this rolls back to and releases the setter's
        savepoint (issue #18): exactly this call's partial writes are
        discarded and the batch keeps everything before them. Both the
        exception-unwind calls and the benign no-op early returns land
        here; an empty savepoint discards nothing, so the benign path is
        a harmless release. The queue is trimmed to the savepoint's
        watermark (issue #28): entries appended since it opened die with
        the rolled-back SQL, entries queued by earlier clean setters
        stay."""
        if self._batch_depth:
            if self._savepoint_stack:
                name, queue_mark = self._savepoint_stack.pop()
                del self._pending_post_commit[queue_mark:]
                self.conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
                self.conn.execute(f"RELEASE SAVEPOINT {name}")
            return
        self.conn.rollback()

    @contextlib.contextmanager
    def _write_tx(self, *, flush: bool = False) -> Iterator[None]:
        """The standard setter transaction (1.31.0, issue #36): _begin, a
        body, then _commit -- or _rollback plus the non-batch queue clear
        on any failure, and the non-batch flush after the commit when the
        body queues fs ops. Replaces the ~28 hand-rolled
        ``_begin()/try/_commit()/except: _rollback()`` blocks whose drift
        was the issue's whole point: some early no-op exits called
        _commit() while others called _rollback(), and only a subset
        cleared _pending_post_commit on failure. Inside a batch the
        commit/rollback land on the setter's savepoint (identical
        effect for a no-write body), and both the clear and the flush
        defer to the outermost exit exactly as before."""
        self._begin()
        try:
            yield
            self._commit()
            if flush and not self._batch_depth:
                # The queued ops are this call's own: apply them now that
                # the rows are committed (inside a batch the outermost
                # exit flushes them instead).
                self._flush_pending_post_commit()
        except BaseException:
            # A failed BODY or a failed COMMIT both land here (the old
            # hand-rolled blocks committed inside their try too): the
            # rollback undoes uncommitted SQL (a no-op after a landed
            # commit), and outside a batch the queue clears so a failed
            # pass never leaves its fs ops for a LATER flush against
            # resurrected rows.
            self._rollback()
            if not self._batch_depth:
                self._pending_post_commit.clear()
            raise

    @staticmethod
    def _now() -> str:
        # Calibre stores 'YYYY-MM-DD HH:MM:SS.SSSSSS+00:00' style UTC stamps.
        return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f") + "+00:00"

    def _require_book(self, book_id: int) -> None:
        row = self.conn.execute(
            "SELECT 1 FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"Book {book_id} not found")

    def _mark_dirty(self, book_id: int) -> None:
        """Queue the book for OPF regeneration in ``metadata_dirtied``.

        Calibre regenerates a book's sidecar .opf — and re-pushes metadata to
        wireless devices — ONLY for ids present in this table; it consumes and
        clears the queue at startup (backend.py ``dirty_books()`` /
        ``dirtied_books()``). Without this insert, external mutations bump
        ``last_modified`` but never reach OPF/wireless sync. The insert is
        skipped on schemas predating the table (existence check cached per
        connection).
        """
        if self._dirtied_supported is None:
            row = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'metadata_dirtied'"
            ).fetchone()
            self._dirtied_supported = row is not None
        if self._dirtied_supported:
            self.conn.execute(
                "INSERT OR IGNORE INTO metadata_dirtied(book) VALUES (?)",
                (book_id,),
            )

    def _touch_book(self, book_id: int) -> None:
        """Bump ``last_modified`` and queue OPF regeneration for the book."""
        self.conn.execute(
            "UPDATE books SET last_modified = ? WHERE id = ?", (self._now(), book_id)
        )
        self._mark_dirty(book_id)

    # -- Phase 3 write APIs --

    def update_title(self, book_id: int, new_title: str) -> None:
        """Rename a book, refreshing its sort key and last_modified stamp.

        Re-lays the on-disk layout to match: the ``Author/Title (id)``
        directory and every format file move to the new stems, and
        ``books.path``/``data.name`` follow (the fs half defers to the
        outermost commit inside a :meth:`batch`).
        """
        new_title = new_title.strip()
        if not new_title:
            raise ValueError("Title must not be empty")
        with self._write_tx(flush=True):
            self._require_book(book_id)
            self.conn.execute(
                "UPDATE books SET title = ?, sort = ?, last_modified = ? WHERE id = ?",
                (new_title, title_sort(new_title), self._now(), book_id),
            )
            self._mark_dirty(book_id)
            first_author = self._first_author_name(book_id)
            self._relayout_book_path(book_id, new_title, first_author)

    def _recompute_books_author_sort(self, book_id: int) -> None:
        """Recompute one book's ``books.author_sort`` from its surviving
        authors' sort keys, link order, the same computation
        :meth:`set_authors` performs (issue #36.3: this loop was pasted
        five times -- here, in set_authors, and in rename/remove/link-map
        paths -- with drift between them)."""
        sorts = [
            r["s"] or r["name"]
            for r in self.conn.execute(
                "SELECT a.sort AS s, a.name AS name "
                "FROM books_authors_link bal JOIN authors a "
                "ON a.id = bal.author WHERE bal.book = ? "
                "ORDER BY bal.id",
                (book_id,),
            )
        ]
        self.conn.execute(
            "UPDATE books SET author_sort = ? WHERE id = ?",
            (" & ".join(sorts), book_id),
        )

    def _first_author_name(self, book_id: int) -> str:
        """The book's first author (link order) in the DISPLAY form, ''
        when authorless -- the same input ``add_book`` uses for the path
        components. Upstream's path builders take display forms (their
        inputs are unserialized id-map entries, tables.py's authors-only
        pipe flip), so the stored pipe separator is flipped to the comma
        here; before 1.27 a piped first author laid out with the pipe
        mapped to an underscore. Schemas predating the link tables
        degrade to '' (the path's Unknown rule)."""
        try:
            row = self.conn.execute(
                "SELECT a.name FROM books_authors_link bal JOIN authors a "
                "ON a.id = bal.author WHERE bal.book = ? ORDER BY bal.id LIMIT 1",
                (book_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return ""  # schema predates the author link tables
        if row is None:
            return ""
        # Legacy: authors.name stores commas as pipes; the layout shows
        # the display form (authors-only flip, exactly upstream's).
        return row["name"].replace("|", ",")

    def add_tag(self, book_id: int, tag: str) -> bool:
        """Attach a tag to a book. Returns True if stored state changed.

        Follows Calibre's sequence: find-or-INSERT into ``tags``, link via
        ``books_tags_link``, bump ``last_modified``. Since 1.28 the tag row
        resolves NOCASE when the exact spelling is missing, and a
        case-different hit is re-cased to the requested spelling (upstream
        ``change_case``) with every linked book touched -- the old shape
        INSERTed a duplicate case-variant row instead, fragmenting the tag
        exactly like issue #6's publishers. True therefore also covers a
        re-case with the link already present.
        """
        tag = tag.strip()
        if not tag:
            raise ValueError("Tag must not be empty")
        cur = self.conn.cursor()
        with self._write_tx():
            self._require_book(book_id)
            row = cur.execute(
                "SELECT id, name FROM tags WHERE name = ?", (tag,)
            ).fetchone()
            recased = False
            if row is None:
                row = cur.execute(
                    "SELECT id, name FROM tags WHERE name = ? COLLATE NOCASE "
                    "ORDER BY id LIMIT 1",
                    (tag,),
                ).fetchone()
            if row is None:
                cur.execute("INSERT INTO tags(name) VALUES (?)", (tag,))
                tag_id = cur.execute(
                    "SELECT id FROM tags WHERE name = ?", (tag,)
                ).fetchone()["id"]
            else:
                tag_id = row["id"]
                if row["name"] != tag:
                    self.conn.execute(
                        "UPDATE tags SET name = ? WHERE id = ?", (tag, tag_id)
                    )
                    recased = True
                    for r in cur.execute(
                        "SELECT book FROM books_tags_link WHERE tag = ? ORDER BY book",
                        (tag_id,),
                    ).fetchall():
                        self._touch_book(r["book"])
            already = cur.execute(
                "SELECT 1 FROM books_tags_link WHERE book = ? AND tag = ?",
                (book_id, tag_id),
            ).fetchone()
            changed = already is None
            if changed:
                cur.execute(
                    "INSERT INTO books_tags_link(book, tag) VALUES (?, ?)",
                    (book_id, tag_id),
                )
            if changed or recased:
                self._touch_book(book_id)
            self._commit()
            return changed or recased

    def remove_tag(self, book_id: int, tag: str) -> bool:
        """Detach a tag from a book. Returns True if a link was removed.

        Cleans the link table first, then prunes an orphaned tag row — the
        order required by the fkc_delete_on_tags trigger. The exact
        spelling resolves first and the NOCASE lowest-id match is the
        fallback (1.28), so removing ``"roc"`` reaches a ``ROC`` row
        instead of failing honestly-but-uselessly against the case.
        """
        tag = tag.strip()
        cur = self.conn.cursor()
        with self._write_tx():
            row = cur.execute("SELECT id FROM tags WHERE name = ?", (tag,)).fetchone()
            if row is None:
                row = cur.execute(
                    "SELECT id FROM tags WHERE name = ? COLLATE NOCASE "
                    "ORDER BY id LIMIT 1",
                    (tag,),
                ).fetchone()
            if row is None:
                return False
            tag_id = row["id"]
            before = self.conn.total_changes
            cur.execute(
                "DELETE FROM books_tags_link WHERE book = ? AND tag = ?",
                (book_id, tag_id),
            )
            changed = self.conn.total_changes > before
            still_used = cur.execute(
                "SELECT 1 FROM books_tags_link WHERE tag = ? LIMIT 1", (tag_id,)
            ).fetchone()
            if still_used is None:
                cur.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
            if changed:
                self._touch_book(book_id)
            self._commit()
            return changed

    def clear_tags(self, book_id: int) -> int:
        """Detach every tag from a book. Returns how many links were removed.

        The caller no longer needs to know the tags first (per-name
        ``remove_tag`` does). Cleans the link table first, then prunes
        now-orphaned tag rows; the order the fkc_delete_on_tags trigger
        requires. An already-untagged book is an honest no-op: zero
        returned, no ``last_modified`` bump, nothing queued.
        """
        cur = self.conn.cursor()
        with self._write_tx():
            self._require_book(book_id)
            before = self.conn.total_changes
            cur.execute("DELETE FROM books_tags_link WHERE book = ?", (book_id,))
            removed = self.conn.total_changes - before
            if removed:
                self._prune_orphans("tags")
                self._touch_book(book_id)
            self._commit()
            return removed

    def set_identifier(self, book_id: int, id_type: str, val: str | None) -> bool:
        """Upsert one entry in the EAV ``identifiers`` table.

        ``val=None`` (or blank) deletes the pair. The table is UNIQUE(book,
        type), so an existing value of the same type is replaced. Returns
        True when stored state changed. Both halves are cleaned exactly
        like upstream's ``clean_identifier`` (db/write.py:118-121, 1.18):
        the type is stripped, lowercased, and stripped of ``:``/``,``; the
        value is stripped with ``,`` mapped to ``|`` -- Calibre's stored
        shape, since a comma in a value collides with the keypair query
        grammar downstream.
        """
        id_type = (id_type or "").strip().lower().replace(":", "").replace(",", "")
        if not id_type:
            raise ValueError("Identifier type must not be empty")
        clean_val = val.strip().replace(",", "|") if isinstance(val, str) else val
        cur = self.conn.cursor()
        with self._write_tx():
            self._require_book(book_id)
            row = cur.execute(
                "SELECT id, val FROM identifiers WHERE book = ? AND type = ?",
                (book_id, id_type),
            ).fetchone()
            changed = False
            if not clean_val:
                if row is not None:
                    cur.execute("DELETE FROM identifiers WHERE id = ?", (row["id"],))
                    changed = True
            elif row is None:
                cur.execute(
                    "INSERT INTO identifiers(book, type, val) VALUES (?, ?, ?)",
                    (book_id, id_type, clean_val),
                )
                changed = True
            elif row["val"] != clean_val:
                cur.execute(
                    "UPDATE identifiers SET val = ? WHERE id = ?",
                    (clean_val, row["id"]),
                )
                changed = True
            if changed:
                self._touch_book(book_id)
            self._commit()
            return changed

    def set_identifiers(self, book_id: int, pairs: dict[str, str | None]) -> int:
        """Batch-upsert identifiers. Returns how many entries changed."""
        changed = 0
        for id_type, val in pairs.items():
            if self.set_identifier(book_id, id_type, val):
                changed += 1
        return changed

    def clear_identifier(self, book_id: int, id_type: str) -> bool:
        """Delete one entry from the EAV ``identifiers`` table.

        The type is normalized exactly like :meth:`set_identifier`
        (stripped, lowercased, ``:``/`,` stripped; empty raises). Returns
        True when a row was deleted; a pair that is already absent is an
        honest no-op (False). Deletion queues the book for OPF
        regeneration via ``_touch_book()``.
        """
        id_type = (id_type or "").strip().lower().replace(":", "").replace(",", "")
        if not id_type:
            raise ValueError("Identifier type must not be empty")
        cur = self.conn.cursor()
        with self._write_tx():
            self._require_book(book_id)
            row = cur.execute(
                "SELECT id FROM identifiers WHERE book = ? AND type = ?",
                (book_id, id_type),
            ).fetchone()
            changed = False
            if row is not None:
                cur.execute("DELETE FROM identifiers WHERE id = ?", (row["id"],))
                self._touch_book(book_id)
                changed = True
            self._commit()
            return changed

    # -- Entity setters (Phase 6: write-side expansion) --

    _ENTITY_TABLES = {
        "authors": ("books_authors_link", "author"),
        "series": ("books_series_link", "series"),
        "publishers": ("books_publishers_link", "publisher"),
        "tags": ("books_tags_link", "tag"),
        "languages": ("books_languages_link", "lang_code"),
        "ratings": ("books_ratings_link", "rating"),
    }

    def _prune_orphans(self, table: str) -> None:
        """Delete entity rows no longer referenced by their link table.

        The fkc_delete_on_* triggers ABORT if links remain; callers must have
        cleaned the book's links first.
        """
        link_table, fk = self._ENTITY_TABLES[table]
        self.conn.execute(
            f"DELETE FROM {table} WHERE id NOT IN (SELECT {fk} FROM {link_table})"
        )

    # Entities whose tables carry a `sort` column (tags/languages do not).
    _HAS_SORT = {
        "authors": True,
        "series": True,
        "publishers": True,
        "tags": False,
        "languages": False,
    }

    def _author_row_for_name(self, name: str) -> sqlite3.Row | None:
        """The authors row an incoming display name resolves to, or None.

        The EXACT match wins before the NOCASE fallback, and the exact
        probes run across BOTH spellings (raw first -- rename_entity
        stores comma forms verbatim -- then the piped form the create
        path stores) before any NOCASE probe: on a doubly-fragmented
        table (a comma case-variant coexisting with the piped exact
        row) a per-candidate order resolved the comma variant's NOCASE
        hit and the re-case UPDATE then collided with the piped row's
        UNIQUE spelling, while the exact piped row is the row to reuse
        with no re-case at all (issue #19; the same exact-first shape
        add_tag, _write_pattern_a, and add_custom_column_values use --
        on Calibre-authored schemas the name columns declare COLLATE
        NOCASE and both probes coincide, so the distinction is real on
        binary-UNIQUE schemas, cquarry's fixtures included). Upstream
        resolves comma-name lookups against display-form keys
        (AuthorsTable unserializes stored pipes back to commas on load),
        so its comma inputs already reuse piped rows; direct SQL sees
        stored spellings, so both forms are tried here to match that for
        comma inputs (issue #5). Pipe-bearing inputs are handled at the
        set_authors/add_book boundary instead, which normalizes them to
        display forms exactly like upstream's authors write adapter
        (1.27).

        The row carries its stored ``name`` so the caller can detect a
        case-only hit (the 1.28 change_case re-case); NOCASE hits resolve
        lowest-id-first so a table holding several case variants (legacy
        fragmentation this library no longer creates) renames
        deterministically.
        """
        for candidate in dict.fromkeys((name, name.replace(",", "|"))):
            row = self.conn.execute(
                "SELECT id, sort, name FROM authors WHERE name = ?",
                (candidate,),
            ).fetchone()
            if row is not None:
                return row
        for candidate in dict.fromkeys((name, name.replace(",", "|"))):
            row = self.conn.execute(
                "SELECT id, sort, name FROM authors WHERE name = ? COLLATE NOCASE "
                "ORDER BY id LIMIT 1",
                (candidate,),
            ).fetchone()
            if row is not None:
                return row
        return None

    def _resolve_author_id(self, name: str) -> int | None:
        """The author row id for an incoming name, or None.

        The 1.19 resolution contract (exact spelling first, then that
        spelling NOCASE, lowest id) with 1.27's display-form stage
        appended: the piped spelling NOCASE. Upstream keys ALL author
        lookups by the display form, so the name-taking author verbs must
        reach a piped row from its comma spelling to match.
        """
        row = self.conn.execute(
            "SELECT id FROM authors WHERE name = ?", (name,)
        ).fetchone()
        if row is not None:
            return row["id"]
        row = self.conn.execute(
            "SELECT id FROM authors WHERE name = ? COLLATE NOCASE ORDER BY id LIMIT 1",
            (name,),
        ).fetchone()
        if row is not None:
            return row["id"]
        piped = name.replace(",", "|")
        if piped == name:
            return None
        row = self.conn.execute(
            "SELECT id FROM authors WHERE name = ? COLLATE NOCASE ORDER BY id LIMIT 1",
            (piped,),
        ).fetchone()
        return row["id"] if row is not None else None

    def _resolve_or_create(
        self, table: str, name_col: str, name: str, *, case_change: bool = True
    ) -> tuple[int, list[int]]:
        """Find an entity row by (case-insensitive) name, creating it if new.

        New rows default ``sort`` to the display value on tables that carry
        the column — Calibre's own starting point — leaving manual sort edits
        untouched on existing rows.

        Since 1.28 a NOCASE hit whose stored spelling differs only by case
        is re-cased to the requested spelling before reuse (upstream's
        ``change_case``, db/write.py: the ``allow_case_change=True`` default
        of the new-API write path), and the books linked to the renamed row
        are returned so the caller can touch them — every one of them shows
        the entity under the new spelling now. Resolution is exact-spelling
        first with the NOCASE fallback second (issue #19), and author rows
        are compared in the display form (stored pipes flip to commas)
        while the re-cased name stores in the piped create shape, Calibre's
        serialization invariant on both sides (issue #19); the row's
        ``sort`` is deliberately NOT recomputed, matching upstream's
        persisted shape (``change_case`` writes only the name column -- the
        recomputation it shows lives in session memory and reverts on
        reopen -- so a hand-tuned sort survives a case fix, and
        :meth:`set_author_sort_name` remains the way to re-key a row).
        ``case_change=False`` keeps the old reuse-as-is shape for entities
        whose names are canonical codes (languages), matching upstream's
        exact-keyed lookup for them.
        """
        renamed_books: list[int] = []
        if table == "authors":
            row = self._author_row_for_name(name)
        else:
            # Exact spelling first (issue #19, the add_tag shape): on a
            # table holding pre-existing case-variant rows the NOCASE-only
            # probe picked the lower-id variant and the re-case UPDATE
            # below then collided with the exact spelling's own row.
            row = self.conn.execute(
                f"SELECT id, {name_col} AS name FROM {table} WHERE {name_col} = ?",
                (name,),
            ).fetchone()
            if row is None:
                row = self.conn.execute(
                    f"SELECT id, {name_col} AS name FROM {table} "
                    f"WHERE {name_col} = ? COLLATE NOCASE ORDER BY id LIMIT 1",
                    (name,),
                ).fetchone()
        if row is not None:
            if case_change:
                stored = row["name"]
                if table == "authors":
                    # Compare in the display form (upstream's id_map holds
                    # unserialized names); the new spelling stores in the
                    # piped create shape (issue #19: the UPDATE wrote the
                    # raw comma, breaking the serialization invariant the
                    # INSERT path and upstream's AuthorsTable write keep).
                    stored_display = stored.replace("|", ",")
                    differs = stored_display != name and (
                        stored_display.lower() == name.lower()
                    )
                else:
                    differs = stored != name and stored.lower() == name.lower()
                if differs:
                    # Name only: the sort column is untouched, upstream's
                    # persisted shape (hand-tuned sorts survive; the
                    # asort_map recompute upstream shows is session memory
                    # that reverts on reopen).
                    new_stored = name.replace(",", "|") if table == "authors" else name
                    self.conn.execute(
                        f"UPDATE {table} SET {name_col} = ? WHERE id = ?",
                        (new_stored, row["id"]),
                    )
                    fk = next(
                        fk
                        for _kind, (t, _nc, fk) in self._ENTITY_NAME_TABLES.items()
                        if t == table
                    )
                    renamed_books = [
                        r["book"]
                        for r in self.conn.execute(
                            f"SELECT book FROM books_{table}_link WHERE {fk} = ? "
                            f"ORDER BY book",
                            (row["id"],),
                        )
                    ]
            return row["id"], renamed_books
        if table == "authors":
            # Upstream's creation path (db/write.py get_db_id): the name
            # stores with commas as the legacy | separator and the sort is
            # author_to_author_sort's flip. (1.26; the 1.25-and-earlier
            # verbatim defaults rested on the wrong claim that upstream's
            # flip runs only on GUI edits.)
            cur = self.conn.execute(
                f"INSERT INTO {table} ({name_col}, sort) VALUES (?, ?)",
                (name.replace(",", "|"), author_to_author_sort(name)),
            )
        elif self._HAS_SORT.get(table, False):
            cur = self.conn.execute(
                f"INSERT INTO {table} ({name_col}, sort) VALUES (?, ?)",
                (name, name),
            )
        else:
            cur = self.conn.execute(
                f"INSERT INTO {table} ({name_col}) VALUES (?)", (name,)
            )
        return cur.lastrowid, []

    def set_authors(self, book_id: int, names: list[str]) -> bool:
        """Replace the book's author list. Returns True when state changed.

        Creates missing author rows (``sort`` defaults to the display name,
        Calibre's starting point), relinks in the given order, recomputes
        ``books.author_sort`` from the authors' sort keys joined with " & "
        (upstream's ``authors_to_sort_string`` behavior) and prunes
        now-orphaned author rows. Since 1.27 incoming names are
        display-normalized first (pipes become commas, upstream's
        authors-only write adapter), so a piped spelling resolves and
        stores exactly like its comma form instead of duplicating rows.
        Since 1.28 a case-different spelling re-cases the shared author
        row (upstream ``change_case``; the row's own ``sort`` is
        untouched, so a hand-tuned sort survives the re-case): every book
        linked to the row is touched and re-laid, its ``author_sort``
        updated only when it matched the string recomputed from the
        stored sorts modulo case (upstream's strcmp rule), and the call
        reports True even when this book's own list did not change.
        """
        cleaned = [n.strip().replace("|", ",") for n in names if n and n.strip()]
        if not cleaned:
            raise ValueError("Author list must not be empty")
        with self._write_tx(flush=True):
            self._require_book(book_id)
            new_ids: list[int] = []
            sorts: list[str] = []
            recased_other_books: list[int] = []
            renamed_any = False
            for name in cleaned:
                aid, recased = self._resolve_or_create("authors", "name", name)
                for other in recased:
                    renamed_any = True
                    if other == book_id:
                        continue
                    recomputed = " & ".join(
                        r["s"] or r["name"]
                        for r in self.conn.execute(
                            "SELECT a.sort AS s, a.name AS name "
                            "FROM books_authors_link bal JOIN authors a "
                            "ON a.id = bal.author WHERE bal.book = ? "
                            "ORDER BY bal.id",
                            (other,),
                        )
                    )
                    cur_sort = self.conn.execute(
                        "SELECT author_sort FROM books WHERE id = ?", (other,)
                    ).fetchone()
                    if (
                        cur_sort is not None
                        and cur_sort["author_sort"] is not None
                        and cur_sort["author_sort"].lower() == recomputed.lower()
                    ):
                        self.conn.execute(
                            "UPDATE books SET author_sort = ? WHERE id = ?",
                            (recomputed, other),
                        )
                    recased_other_books.append(other)
                if aid in new_ids:
                    raise ValueError(f"Duplicate author: {name}")
                new_ids.append(aid)
                srow = self.conn.execute(
                    "SELECT COALESCE(sort, '') AS s FROM authors WHERE id = ?",
                    (aid,),
                ).fetchone()
                sorts.append(srow["s"] or name)
            current = [
                r["author"]
                for r in self.conn.execute(
                    "SELECT author FROM books_authors_link WHERE book = ? ORDER BY id",
                    (book_id,),
                )
            ]
            new_sort = " & ".join(sorts)
            old_sort_row = self.conn.execute(
                "SELECT author_sort FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if (
                current == new_ids
                and old_sort_row is not None
                and old_sort_row["author_sort"] == new_sort
                and not renamed_any
            ):
                return False
            self.conn.execute(
                "DELETE FROM books_authors_link WHERE book = ?", (book_id,)
            )
            for aid in new_ids:
                self.conn.execute(
                    "INSERT INTO books_authors_link (book, author) VALUES (?, ?)",
                    (book_id, aid),
                )
            self.conn.execute(
                "UPDATE books SET author_sort = ?, last_modified = ? WHERE id = ?",
                (new_sort, self._now(), book_id),
            )
            self._prune_orphans("authors")
            self._mark_dirty(book_id)
            # The path's author component follows the new first author.
            title_row = self.conn.execute(
                "SELECT title FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            self._relayout_book_path(
                book_id,
                title_row["title"] or "",
                self._first_author_name(book_id),
            )
            for other in recased_other_books:
                # The re-cased row's other books: same touch + re-lay as
                # this book, riding the same deferred-relayout machinery.
                self._touch_book(other)
                other_title = self.conn.execute(
                    "SELECT title FROM books WHERE id = ?", (other,)
                ).fetchone()
                self._relayout_book_path(
                    other,
                    other_title["title"] or "",
                    self._first_author_name(other),
                )
            return True

    # -- Entity-wide renames and removals (1.19; the approved C.2) --

    # The many-one/many-many entity kinds a rename/removal can address.
    # Ratings have no name to rename; languages are out of scope (no
    # consumer names them).
    _ENTITY_NAME_TABLES = {
        "authors": ("authors", "name", "author"),
        "series": ("series", "name", "series"),
        "publishers": ("publishers", "name", "publisher"),
        "tags": ("tags", "name", "tag"),
    }

    def rename_entity(
        self, kind: str, old: str, new: str, *, restrict_to_book_ids: list[int] | None = None
    ) -> int:
        """Rename an author, series, publisher, or tag everywhere.

        The fix-the-misspelled-name verb (upstream ``rename_items``,
        cache.py:2758-2862). ``old`` resolves case-insensitively (authors
        also try the piped display form as a final stage, 1.27); ``new``
        is the row's new spelling. When ``new`` already exists as another
        row (a case-variant or duplicate spelling; for authors, also the
        piped spelling of the comma form, 1.27) the rows MERGE: the old
        row's links move to the survivor, duplicate links are dropped, and
        the old row is deleted (the survivor keeps its stored name,
        exactly upstream's replace path). Every affected book is touched
        and queued
        for OPF resync. For authors, ``books.author_sort`` is recomputed
        from the surviving authors' sort keys and each affected book's
        on-disk layout re-lays (the directory carries the author name; the
        fs half lands after the commit, riding the batch machinery). For a
        series MERGE, incoming books get the next free series index
        (``max + 1`` over the survivor's books); an in-place series rename
        keeps every index. Returns the number of affected books; renaming
        to the row's current spelling is an honest 0.

        Raises ValueError for an unknown kind, an empty name, or when no
        row matches ``old``.
        """
        table, name_col, fk = self._entity_name_table(kind)
        old = old.strip() if isinstance(old, str) else ""
        new = new.strip() if isinstance(new, str) else ""
        if not old or not new:
            raise ValueError("Entity names must not be empty")
        affected: list[int] = []
        if restrict_to_book_ids is not None:
            # Upstream's VL-scoped rename (issue #35): the row still renames
            # everywhere, but only the scoped books are touched + queued for
            # OPF resync / author_sort recomputation / relayout.
            affected = [b for b in restrict_to_book_ids]

        with self.batch():
            if kind == "authors":
                # Exact spelling wins; the NOCASE fallback (lowest id) only
                # fires when no exact match exists, so a library with
                # several case variants resolves deterministically. 1.27
                # appends the piped display form as a final stage (upstream
                # keys author lookups by the display form).
                oid = self._resolve_author_id(old)
                row = (
                    None
                    if oid is None
                    else self.conn.execute(
                        f"SELECT id, {name_col} AS name FROM {table} WHERE id = ?",
                        (oid,),
                    ).fetchone()
                )
            else:
                row = self.conn.execute(
                    f"SELECT id, {name_col} AS name FROM {table} WHERE {name_col} = ?",
                    (old,),
                ).fetchone()
                if row is None:
                    row = self.conn.execute(
                        f"SELECT id, {name_col} AS name FROM {table} "
                        f"WHERE {name_col} = ? COLLATE NOCASE ORDER BY id LIMIT 1",
                        (old,),
                    ).fetchone()
            if row is None:
                raise ValueError(f"No {kind} row matching {old!r}")
            if row["name"] == new:
                return 0  # identical spelling: honest no-op
            other = self.conn.execute(
                f"SELECT id FROM {table} WHERE {name_col} = ? COLLATE NOCASE "
                f"AND id != ?",
                (new, row["id"]),
            ).fetchone()
            if other is None and kind == "authors":
                # Merge detection by the display form too (1.27, upstream
                # compares id_map display forms): renaming to a comma
                # spelling merges into an existing piped row, whose stored
                # name the survivor keeps -- exactly upstream's replace
                # path.
                piped_new = new.replace(",", "|")
                if piped_new != new:
                    other = self.conn.execute(
                        f"SELECT id FROM {table} WHERE {name_col} = ? COLLATE NOCASE "
                        f"AND id != ?",
                        (piped_new, row["id"]),
                    ).fetchone()
            affected = [
                r["book"]
                for r in self.conn.execute(
                    f"SELECT book FROM books_{table}_link WHERE {fk} = ? ORDER BY book",
                    (row["id"],),
                )
            ]
            merge = other is not None
            if merge:
                survivor = other["id"]
                # Drop links that would collide with the survivor's
                # UNIQUE(book, fk), then move the rest.
                self.conn.execute(
                    f"DELETE FROM books_{table}_link WHERE {fk} = ? AND book IN "
                    f"(SELECT book FROM books_{table}_link WHERE {fk} = ?)",
                    (row["id"], survivor),
                )
                self.conn.execute(
                    f"UPDATE OR IGNORE books_{table}_link SET {fk} = ? WHERE {fk} = ?",
                    (survivor, row["id"]),
                )
                self.conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))
                if kind == "series":
                    for book_id in affected:
                        # Next free index over the survivor's OTHER books
                        # (the moving book's stale index must not count).
                        nxt = self.conn.execute(
                            "SELECT COALESCE(MAX(series_index), 0) + 1 AS nxt "
                            "FROM books_series_link l JOIN books b ON b.id = l.book "
                            "WHERE l.series = ? AND b.id != ?",
                            (survivor, book_id),
                        ).fetchone()["nxt"]
                        self.conn.execute(
                            "UPDATE books SET series_index = ? WHERE id = ?",
                            (nxt, book_id),
                        )
            else:
                self.conn.execute(
                    f"UPDATE {table} SET {name_col} = ? WHERE id = ?",
                    (new, row["id"]),
                )
            for book_id in affected:
                if kind == "authors":
                    self._recompute_books_author_sort(book_id)
                self._touch_book(book_id)
            if kind == "authors":
                for book_id in affected:
                    title = self.conn.execute(
                        "SELECT title FROM books WHERE id = ?", (book_id,)
                    ).fetchone()
                    self._relayout_book_path(
                        book_id,
                        title["title"] or "",
                        self._first_author_name(book_id),
                    )
        return len(affected)

    def remove_entity_everywhere(self, kind: str, name: str) -> int:
        """Remove an author, series, publisher, or tag from every book.

        Resolves ``name`` case-insensitively (authors also try the piped
        display form, 1.27), deletes the entity's links
        (the fkc_delete_on_* order), then the row itself, and touches +
        queues OPF resync for every affected book. For a series the
        affected books' ``series_index`` is reset to 1.0 too, matching
        :meth:`set_series`'s clear semantics (the column is NOT NULL in
        real libraries; 1.0 is the schema's no-series value); for authors
        the books' ``author_sort`` is recomputed from the remaining
        authors and the on-disk layout re-lays (fs after the commit).
        Returns the number of affected books; a name matching no row is
        an honest 0.
        """
        table, name_col, fk = self._entity_name_table(kind)
        name = name.strip() if isinstance(name, str) else ""
        if not name:
            raise ValueError("Entity name must not be empty")
        affected: list[int] = []
        with self.batch():
            if kind == "authors":
                aid = self._resolve_author_id(name)
                row = (
                    None
                    if aid is None
                    else self.conn.execute(
                        f"SELECT id FROM {table} WHERE id = ?", (aid,)
                    ).fetchone()
                )
            else:
                row = self.conn.execute(
                    f"SELECT id FROM {table} WHERE {name_col} = ?", (name,)
                ).fetchone()
                if row is None:
                    row = self.conn.execute(
                        f"SELECT id FROM {table} WHERE {name_col} = ? COLLATE NOCASE "
                        f"ORDER BY id LIMIT 1",
                        (name,),
                    ).fetchone()
            if row is None:
                return 0
            affected = [
                r["book"]
                for r in self.conn.execute(
                    f"SELECT book FROM books_{table}_link WHERE {fk} = ? ORDER BY book",
                    (row["id"],),
                )
            ]
            self.conn.execute(
                f"DELETE FROM books_{table}_link WHERE {fk} = ?", (row["id"],)
            )
            if kind == "series" and affected:
                self.conn.execute(
                    f"UPDATE books SET series_index = 1.0 WHERE id IN "
                    f"({','.join('?' * len(affected))})",
                    affected,
                )
            self.conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))
            for book_id in affected:
                if kind == "authors":
                    self._recompute_books_author_sort(book_id)
                self._touch_book(book_id)
            if kind == "authors":
                for book_id in affected:
                    title = self.conn.execute(
                        "SELECT title FROM books WHERE id = ?", (book_id,)
                    ).fetchone()
                    self._relayout_book_path(
                        book_id,
                        title["title"] or "",
                        self._first_author_name(book_id),
                    )
        return len(affected)

    def set_author_sort_name(
        self, name: str, sort: str, *, update_books: bool = True
    ) -> int:
        """Set one author's per-author sort key (upstream
        ``set_sort_for_authors``, the row-level column behind the book-level
        ``author_sort``).

        The author resolves exact-spelling-first with a lowest-id NOCASE
        fallback and, since 1.27, the piped display form as a final stage
        (upstream keys author lookups by the display form, so a comma name
        reaches a piped row), ``authors.sort`` stores ``sort`` verbatim,
        and every book
        of the author recomputes ``books.author_sort`` as its authors' sort
        keys joined " & " in link order -- the same computation
        :meth:`set_authors` performs -- touched and queued for OPF resync.
        ``update_books=False`` (upstream's
        ``set_sort_for_authors(..., update_books=False)`` shape, used by the
        cross-library copy) writes the sort ROW only, leaving every book's
        ``author_sort`` and the queues untouched. An equal stored sort is an
        honest no-op returning 0. Returns the number of books affected.
        Raises ValueError for an empty sort, an unknown author, or a schema
        whose authors table predates the ``sort`` column.
        """
        if not isinstance(sort, str) or not sort.strip():
            raise ValueError("Author sort must not be empty")
        name = name.strip() if isinstance(name, str) else ""
        if not name:
            raise ValueError("Author name must not be empty")
        affected: list[int] = []
        with self.batch():
            aid = self._resolve_author_id(name)
            row = (
                None
                if aid is None
                else self.conn.execute(
                    "SELECT id, sort FROM authors WHERE id = ?", (aid,)
                ).fetchone()
            )
            if row is None:
                raise ValueError(f"No author row matching {name!r}")
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(authors)")}
            if "sort" not in cols:
                raise ValueError("Authors table predates the sort column")
            if (row["sort"] or "") == sort:
                # Honest no-op: an equal stored sort must not touch and
                # queue every book of the author. Nothing was written, so
                # no transaction helper runs here (an unpaired _rollback
                # would pop a foreign savepoint once verbs nest).
                return 0
            self.conn.execute(
                "UPDATE authors SET sort = ? WHERE id = ?", (sort, row["id"])
            )
            affected = [
                r["book"]
                for r in self.conn.execute(
                    "SELECT book FROM books_authors_link WHERE author = ? "
                    "ORDER BY book",
                    (row["id"],),
                )
            ]
            if not update_books:
                # Upstream's update_books=False: the sort ROW commits (the
                # batch exit) but no book is touched or queued.
                return len(affected)
            for book_id in affected:
                self._recompute_books_author_sort(book_id)
                self._touch_book(book_id)
        return len(affected)

    def set_link_map(
        self,
        kind: str,
        value_to_link: dict[str, str | None],
        *,
        only_set_if_no_existing_link: bool = False,
    ) -> int:
        """Write link URLs per value (upstream ``set_link_map``):
        ``{value: link}`` over authors/series/publishers/tags, or a custom
        column by ``#label``.

        This is the column cquarry could read but never edit before: the
        ``link`` URL beside author (and publisher/series/tag) rows, and the
        per-value ``link`` column of normalized custom-column value tables.
        Names resolve exact-spelling-first with a NOCASE fallback; author
        names also try the piped display form as a final stage (1.27,
        upstream keys author lookups by the display form); unknown
        values raise (upstream skips them silently -- a link targeted at a
        misspelled name should fail loudly, not vanish). ``None`` clears a
        link; ``only_set_if_no_existing_link`` leaves values that already
        carry one alone (the fill-in-the-blanks mode). Every book linked to
        a changed value is touched and queued for OPF resync. Returns the
        number of books affected. Raises ValueError for an unknown kind,
        unknown values, or a schema whose table predates the ``link``
        column.
        """
        if not isinstance(value_to_link, dict):
            raise TypeError("value_to_link must be a dict of {value: link}")
        kind = (kind or "").strip()
        affected: set[int] = set()
        with self.batch():
            if kind.startswith("#") or kind.lower() in {
                k for k in self._custom_by_meta_label()
            }:
                changed = self._set_custom_column_links(
                    kind, value_to_link, only_set_if_no_existing_link
                )
                for book_id in changed:
                    self._touch_book(book_id)
                return len(changed)
            table, name_col, fk = self._entity_name_table(kind)
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if "link" not in cols:
                raise ValueError(f"{table} predates the link column")
            for value, link in value_to_link.items():
                value = value.strip() if isinstance(value, str) else ""
                if not value:
                    raise ValueError("Entity values must not be empty")
                if table == "authors":
                    # 1.27: the display-form stage too (upstream keys
                    # author lookups by the display form).
                    vid = self._resolve_author_id(value)
                    row = (
                        None
                        if vid is None
                        else self.conn.execute(
                            f"SELECT id, link FROM {table} WHERE id = ?", (vid,)
                        ).fetchone()
                    )
                else:
                    row = self.conn.execute(
                        f"SELECT id, link FROM {table} WHERE {name_col} = ?",
                        (value,),
                    ).fetchone()
                    if row is None:
                        row = self.conn.execute(
                            f"SELECT id, link FROM {table} WHERE {name_col} = ? "
                            "COLLATE NOCASE ORDER BY id LIMIT 1",
                            (value,),
                        ).fetchone()
                if row is None:
                    raise ValueError(f"No {kind} row matching {value!r}")
                if only_set_if_no_existing_link and row["link"]:
                    continue
                if (row["link"] or None) == (link or None):
                    continue  # equal link: honest no-op
                self.conn.execute(
                    f"UPDATE {table} SET link = ? WHERE id = ?",
                    (link, row["id"]),
                )
                affected.update(
                    r["book"]
                    for r in self.conn.execute(
                        f"SELECT book FROM books_{table}_link WHERE {fk} = ?",
                        (row["id"],),
                    )
                )
        return len(affected)

    def _custom_by_meta_label(self) -> dict[str, dict]:
        # The write module addresses custom columns by #label (the reader's
        # _custom_by_label is read-side); labels are case-insensitive.
        return {
            row["label"].lower(): row
            for row in self.conn.execute(
                "SELECT id, label, name, datatype FROM custom_columns"
            ).fetchall()
        }

    def _set_custom_column_links(
        self,
        kind: str,
        value_to_link: dict[str, str | None],
        only_existing: bool,
    ) -> set[int]:
        """The custom-column arm of :meth:`set_link_map`.

        ``kind`` resolves to a normalized (Pattern A) column; its value
        table's ``link`` column is updated per stored value. Direct-storage
        columns have no per-value link and raise. Returns the affected book
        ids; the caller touches them (inside the caller's batch).
        """
        label = kind.removeprefix("#")
        meta = self._custom_by_meta_label().get(label.lower())
        if meta is None:
            raise ValueError(f"No custom column matching {kind!r}")
        cid = int(meta["id"])
        value_table = f"custom_column_{cid}"
        link_table = f"books_custom_column_{cid}_link"
        has_link_table = self._table_exists(link_table)
        cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({value_table})")}
        if not has_link_table or "link" not in cols:
            raise ValueError(
                f"{kind!r} is not a normalized column with a value link column"
            )
        affected: set[int] = set()
        for value, link in value_to_link.items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Custom-column values must not be empty")
            row = self.conn.execute(
                f"SELECT id, link FROM {value_table} WHERE value = ?", (value,)
            ).fetchone()
            if row is None:
                raise ValueError(
                    f"No {kind} value matching {value!r} (values must already exist)"
                )
            if only_existing and row["link"]:
                continue
            if (row["link"] or None) == (link or None):
                continue
            self.conn.execute(
                f"UPDATE {value_table} SET link = ? WHERE id = ?",
                (link, row["id"]),
            )
            affected.update(
                r["book"]
                for r in self.conn.execute(
                    f"SELECT book FROM {link_table} WHERE value = ?", (row["id"],)
                )
            )
        return affected

    def _entity_name_table(self, kind: str) -> tuple[str, str, str]:
        kind = (kind or "").strip().lower()
        if kind not in self._ENTITY_NAME_TABLES:
            raise ValueError(
                f"Unknown entity kind {kind!r}. Available: "
                + ", ".join(sorted(self._ENTITY_NAME_TABLES))
            )
        return self._ENTITY_NAME_TABLES[kind]

    def set_series(
        self, book_id: int, name: str | None, index: float | None = None
    ) -> bool:
        """Assign (or clear, with ``name=None`` or an empty/whitespace-only
        string) the book's series.

        Returns True when stored state changed. The name is normalized like
        upstream's ``single_text`` adapter (>= 1.29.2): ends stripped and
        breaking-whitespace runs collapsed (the three non-breaking spaces
        preserved), and an empty result clears -- it used to reach the row
        resolver verbatim and INSERT a ghost row with an empty name.
        ``index`` defaults to 1.0 on a
        fresh assignment; clearing deletes the link and resets
        ``books.series_index`` to 1.0 -- the column is NOT NULL in real
        libraries (``REAL NOT NULL DEFAULT 1.0``) and Calibre's state for a
        book that never had a series is index 1.0 with no link row;
        orphaned series rows are pruned. Since 1.28 a name matching an
        existing row only by case re-cases the shared row (upstream's
        ``allow_case_change=True`` write default) and touches every linked
        book; indexes are untouched by a re-case, exactly like an in-place
        ``rename_entity``.
        """
        name = _normalize_ws(name) if name is not None else None
        if not name:
            name = None
        with self._write_tx():
            self._require_book(book_id)
            old = self.conn.execute(
                "SELECT series FROM books_series_link WHERE book = ?",
                (book_id,),
            ).fetchone()

            def _current_index() -> float | None:
                row = self.conn.execute(
                    "SELECT series_index FROM books WHERE id = ?", (book_id,)
                ).fetchone()
                return (
                    float(row["series_index"])
                    if row["series_index"] is not None
                    else None
                )

            if name is None:
                if old is None:
                    return False
                self.conn.execute(
                    "DELETE FROM books_series_link WHERE book = ?", (book_id,)
                )
                self.conn.execute(
                    "UPDATE books SET series_index = 1.0, last_modified = ? "
                    "WHERE id = ?",
                    (self._now(), book_id),
                )
                self._prune_orphans("series")
                self._mark_dirty(book_id)
                return True

            sid, recased = self._resolve_or_create("series", "name", name.strip())
            for other in recased:
                self._touch_book(other)
            if index is not None:
                new_index = float(index)
            elif old is not None and old["series"] == sid:
                new_index = _current_index() if _current_index() is not None else 1.0
            else:
                new_index = 1.0
            if (
                not recased
                and old is not None
                and old["series"] == sid
                and _current_index() == new_index
            ):
                return False
            self.conn.execute(
                "DELETE FROM books_series_link WHERE book = ?", (book_id,)
            )
            self.conn.execute(
                "INSERT INTO books_series_link (book, series) VALUES (?, ?)",
                (book_id, sid),
            )
            self.conn.execute(
                "UPDATE books SET series_index = ?, last_modified = ? WHERE id = ?",
                (new_index, self._now(), book_id),
            )
            self._prune_orphans("series")
            self._mark_dirty(book_id)
            return True

    def set_series_index(self, book_id: int, index: float) -> bool:
        """Set the book's series index verbatim (the bare-setter completion
        of the 1.19 passthrough family; 1.23).

        Unlike re-calling :meth:`set_series` -- which deletes and reinserts
        the link row just to change the number -- this updates
        ``books.series_index`` only. The book must already belong to a
        series (assigning one is :meth:`set_series`'s job, and an index
        without a series is not a correction); ``None`` raises too, since
        clearing the index alone would strand the link (clearing both is
        ``set_series(book_id, None)``). Returns True when stored state
        changed; an equal value is an honest no-op."""
        if index is None:
            raise ValueError(
                "set_series_index(None) is not supported; clearing both the "
                "series and its index is set_series(book_id, None)"
            )
        new = float(index)
        with self._write_tx():
            self._require_book(book_id)
            row = self.conn.execute(
                "SELECT b.series_index AS idx, l.id AS link FROM books b "
                "LEFT JOIN books_series_link l ON l.book = b.id WHERE b.id = ?",
                (book_id,),
            ).fetchone()
            if row["link"] is None:
                raise ValueError(
                    f"Book {book_id} has no series to index; set_series() assigns one"
                )
            if row["idx"] is not None and float(row["idx"]) == new:
                return False
            self.conn.execute(
                "UPDATE books SET series_index = ?, last_modified = ? WHERE id = ?",
                (new, self._now(), book_id),
            )
            self._mark_dirty(book_id)
            self._commit()
            return True

    def set_publisher(self, book_id: int, name: str | None) -> bool:
        """Replace (or clear, with ``name=None`` or an empty/whitespace-only
        string) the book's publisher.

        Returns True when stored state changed; the name is normalized like
        upstream's ``single_text`` adapter (>= 1.29.2): ends stripped and
        breaking-whitespace runs collapsed (the three non-breaking spaces
        preserved), and an empty result clears -- it used to reach the row
        resolver verbatim and INSERT a ghost row with an empty name.
        Orphaned publisher rows are
        pruned. Since 1.28 a name matching an existing row only by case
        re-cases the shared row to the requested spelling (upstream's
        ``allow_case_change=True`` write default) and touches every book
        linked to it, so ``set_publisher(id, "DAW Books")`` on a
        ``Daw Books`` row is a real consolidation, not a silent no-op
        (issue #6).
        """
        name = _normalize_ws(name) if name is not None else None
        if not name:
            name = None
        with self._write_tx():
            self._require_book(book_id)
            old = self.conn.execute(
                "SELECT publisher FROM books_publishers_link WHERE book = ?",
                (book_id,),
            ).fetchone()
            if name is None:
                if old is None:
                    return False
                self.conn.execute(
                    "DELETE FROM books_publishers_link WHERE book = ?", (book_id,)
                )
            else:
                pid, recased = self._resolve_or_create(
                    "publishers", "name", name.strip()
                )
                if recased:
                    for other in recased:
                        self._touch_book(other)
                elif old is not None and old["publisher"] == pid:
                    return False
                self.conn.execute(
                    "DELETE FROM books_publishers_link WHERE book = ?", (book_id,)
                )
                self.conn.execute(
                    "INSERT INTO books_publishers_link (book, publisher) VALUES (?, ?)",
                    (book_id, pid),
                )
            self._prune_orphans("publishers")
            self._touch_book(book_id)
            self._commit()
            return True

    def set_rating(self, book_id: int, stars: float | None) -> bool:
        """Set the rating in 0-5 stars (Calibre stores ``stars * 2``).

        Returns True when stored state changed. The ratings table is
        UNIQUE(rating): rows are found-or-created accordingly and orphaned
        rows pruned. ``None`` clears the rating.
        """
        with self._write_tx():
            self._require_book(book_id)
            old = self.conn.execute(
                "SELECT rating FROM books_ratings_link WHERE book = ?",
                (book_id,),
            ).fetchone()
            if stars is None:
                if old is None:
                    return False
                self.conn.execute(
                    "DELETE FROM books_ratings_link WHERE book = ?", (book_id,)
                )
            else:
                internal = round(float(stars) * 2)
                if not 0 <= internal <= 10:
                    raise ValueError(f"Rating must be within 0-5 stars, got {stars}")
                if internal == 0:
                    # Calibre maps 0 to unrated: no row (upstream purges
                    # 0-rating rows), so 0 stars clears like None.
                    if old is None:
                        return False
                    self.conn.execute(
                        "DELETE FROM books_ratings_link WHERE book = ?", (book_id,)
                    )
                else:
                    row = self.conn.execute(
                        "SELECT id FROM ratings WHERE rating = ?", (internal,)
                    ).fetchone()
                    rid = (
                        row["id"]
                        if row is not None
                        else self.conn.execute(
                            "INSERT INTO ratings (rating) VALUES (?)", (internal,)
                        ).lastrowid
                    )
                    if old is not None and old["rating"] == rid:
                        return False
                    self.conn.execute(
                        "DELETE FROM books_ratings_link WHERE book = ?", (book_id,)
                    )
                    self.conn.execute(
                        "INSERT INTO books_ratings_link (book, rating) VALUES (?, ?)",
                        (book_id, rid),
                    )
            self._prune_orphans("ratings")
            self._touch_book(book_id)
            self._commit()
            return True

    def clear_rating(self, book_id: int) -> bool:
        """Clear the book's rating. Self-documenting alias of
        ``set_rating(book_id, None)`` so an audit trail names the operation.

        Deletes the link and prunes the orphaned rating row; returns True
        when stored state changed, False when the book was already unrated.
        """
        return self.set_rating(book_id, None)

    def set_languages(self, book_id: int, codes: list[str] | str | None) -> bool:
        """Replace the book's languages. Returns True when changed.

        Accepts ISO 639-2 codes or English names - canonicalized through the
        same map the search engine uses (``English`` -> ``eng``). A bare
        comma-separated string is split first; ``None``/empty clears the list.
        Orphaned language rows are pruned.
        """
        from .search import canonical_language

        if codes is None or codes == "":
            raw_items: list[str] = []
        elif isinstance(codes, str):
            raw_items = [p for p in (x.strip() for x in codes.split(",")) if p]
        else:
            raw_items = [str(c).strip() for c in codes]
        cleaned: list[str] = []
        for item in raw_items:
            canon = canonical_language(item)
            if canon and canon not in cleaned:
                cleaned.append(canon)
        with self._write_tx():
            self._require_book(book_id)
            old_ids = [
                r["lang_code"]
                for r in self.conn.execute(
                    "SELECT lang_code FROM books_languages_link WHERE book=? "
                    "ORDER BY id",
                    (book_id,),
                )
            ]
            if not cleaned:
                if not old_ids:
                    return False
                self.conn.execute(
                    "DELETE FROM books_languages_link WHERE book=?", (book_id,)
                )
            else:
                new_ids: list[int] = []
                for code in cleaned:
                    # Language codes are canonical spellings, not display
                    # names: upstream's writer keys them exactly (no case
                    # changes), so an odd-case stored row is reused as-is.
                    lid, _recased = self._resolve_or_create(
                        "languages", "lang_code", code, case_change=False
                    )
                    if lid not in new_ids:
                        new_ids.append(lid)
                if new_ids == old_ids:
                    return False
                self.conn.execute(
                    "DELETE FROM books_languages_link WHERE book=?", (book_id,)
                )
                # item_order is written when the schema carries it: Calibre
                # orders a book's languages by it, and leaving every row at
                # 0 handed ordering to the link-id tiebreaker instead.
                has_item_order = "item_order" in {
                    r[1]
                    for r in self.conn.execute(
                        "PRAGMA table_info(books_languages_link)"
                    )
                }
                for pos, lid in enumerate(new_ids):
                    if has_item_order:
                        self.conn.execute(
                            "INSERT INTO books_languages_link "
                            "(book, lang_code, item_order) VALUES (?, ?, ?)",
                            (book_id, lid, pos),
                        )
                    else:
                        self.conn.execute(
                            "INSERT INTO books_languages_link (book, lang_code) "
                            "VALUES (?, ?)",
                            (book_id, lid),
                        )
            self._prune_orphans("languages")
            self._touch_book(book_id)
            self._commit()
            return True

    def set_comments(self, book_id: int, text: str | None) -> bool:
        """Upsert (or clear, with ``None``/empty) the book's comments HTML.

        The comments table is UNIQUE(book): a 1:1 upsert. Returns True when
        stored state changed. Raw HTML is stored verbatim - Calibre treats
        this column as HTML; readers sanitize via ``strip_html``.
        """
        with self._write_tx():
            self._require_book(book_id)
            clean = text.strip() if isinstance(text, str) else None
            row = self.conn.execute(
                "SELECT id, text FROM comments WHERE book = ?", (book_id,)
            ).fetchone()
            if not clean:
                if row is None:
                    return False
                self.conn.execute("DELETE FROM comments WHERE book = ?", (book_id,))
                changed = True
            elif row is None:
                self.conn.execute(
                    "INSERT INTO comments (book, text) VALUES (?, ?)",
                    (book_id, clean),
                )
                changed = True
            else:
                changed = row["text"] != clean
                if changed:
                    self.conn.execute(
                        "UPDATE comments SET text = ? WHERE book = ?",
                        (clean, book_id),
                    )
            if changed:
                self._touch_book(book_id)
            self._commit()
            return changed

    def set_pubdate(self, book_id: int, value: str | date | datetime | None) -> bool:
        """Set the publication date. Returns True if the stored value changed.

        Accepts ``'YYYY-MM-DD'``, a full ISO datetime string, :class:`date`,
        or :class:`datetime` (naive taken as UTC); ``None`` stores Calibre's
        undefined-date sentinel, which Calibre and the search engine both
        treat as "no pubdate".
        """
        new = _normalize_pubdate(value)
        with self._write_tx():
            self._require_book(book_id)
            row = self.conn.execute(
                "SELECT pubdate FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if _same_instant(row["pubdate"] if row else None, new):
                return False
            self.conn.execute(
                "UPDATE books SET pubdate = ? WHERE id = ?", (new, book_id)
            )
            self._touch_book(book_id)
            return True

    # -- Passthrough sort/timestamp setters (1.19; the approved C.6) --

    def set_author_sort(self, book_id: int, value: str) -> bool:
        """Override the book's ``author_sort`` string verbatim.

        The passthrough for hand-tuned corrections: unlike
        :meth:`set_authors`, which recomputes the sort from the authors'
        sort keys, this stores exactly what you pass. Returns True when
        stored state changed. A later ``set_authors``/author rename will
        recompute over the override -- that is their job, not a bug.
        """
        return self._set_book_text_column(book_id, "author_sort", value)

    def set_title_sort(self, book_id: int, value: str) -> bool:
        """Override the book's ``title_sort`` (``books.sort``) verbatim.

        The passthrough for mangled sort keys; unlike
        :meth:`update_title`, which recomputes the sort through
        ``title_sort()``, this stores exactly what you pass. Returns True
        when stored state changed. A later ``update_title`` recomputes
        over the override."""
        return self._set_book_text_column(book_id, "sort", value)

    def set_timestamp(self, book_id: int, value: str | date | datetime | None) -> bool:
        """Set the book's ``timestamp`` (its addition date).

        Normalized exactly like :meth:`set_pubdate` (ISO text in UTC,
        ``None`` writes the undefined-date sentinel, an equal instant is
        an honest no-op). Note the search grammar's bare ``timestamp``
        location reads this column; Calibre sorts "recently added" by it.
        """
        new = _normalize_pubdate(value)
        with self._write_tx():
            self._require_book(book_id)
            row = self.conn.execute(
                "SELECT timestamp FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if _same_instant(row["timestamp"] if row else None, new):
                return False
            self.conn.execute(
                "UPDATE books SET timestamp = ? WHERE id = ?", (new, book_id)
            )
            self._touch_book(book_id)
            return True

    def _set_book_text_column(self, book_id: int, column: str, value: str) -> bool:
        new = value.strip() if isinstance(value, str) else ""
        if not new:
            raise ValueError(f"{column} must not be empty")
        with self._write_tx():
            self._require_book(book_id)
            row = self.conn.execute(
                f"SELECT {column} AS cur FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if row is not None and row["cur"] == new:
                return False
            self.conn.execute(
                f"UPDATE books SET {column} = ?, last_modified = ? WHERE id = ?",
                (new, self._now(), book_id),
            )
            self._mark_dirty(book_id)
            self._commit()
            return True

    # -- Custom-column writers --

    def _custom_column_meta(self, label: str) -> dict[str, Any]:
        """One custom_columns row by label (case-insensitive), or ValueError.

        Schemas predating the editable/display columns raise the house
        ValueError too (the read side degrades with documented defaults; a
        writer cannot -- it would guess the column's contract)."""
        try:
            row = self.conn.execute(
                "SELECT id, label, name, datatype, is_multiple, editable, display "
                "FROM custom_columns WHERE label = ? COLLATE NOCASE",
                (label.lstrip("#"),),
            ).fetchone()
        except sqlite3.OperationalError as e:
            raise ValueError(
                f"Custom column #{label} is unreadable: the custom_columns "
                f"table predates the modern schema ({e})"
            ) from e
        if row is None:
            raise ValueError(f"Custom column #{label} not found")
        meta = dict(row)
        try:
            meta["display"] = json.loads(meta["display"]) if meta["display"] else {}
        except json.JSONDecodeError, TypeError:
            meta["display"] = {}
        return meta

    def _validate_enum(self, meta: dict[str, Any], sval: str) -> None:
        """Enumeration membership check shared by the Pattern-A writers.

        An empty ``enum_values`` rejects every value: upstream's writer
        filters any non-member, so an empty allowed set silently drops the
        whole write; cquarry says so with a raise instead.
        """
        allowed = (meta["display"] or {}).get("enum_values") or []
        if sval in allowed:
            return
        if allowed:
            raise ValueError(
                f"Value {sval!r} is not in #{meta['label']}'s enumeration: "
                f"{', '.join(map(str, allowed))}"
            )
        raise ValueError(
            f"#{meta['label']} has an empty enumeration (display.enum_values "
            "is missing or []); no value is writable"
        )

    def set_custom_column(self, book_id: int, label: str, value: Any) -> bool:
        """Write one custom-column value (or clear with ``value=None``).

        Storage follows the column's physical layout, detected by whether the
        ``books_custom_column_N_link`` table exists (the same rule the reader
        uses):
          - Pattern A (link table): text / multi-valued text / enumeration /
            series-typed columns. Values live in ``custom_column_N`` and are
            joined through links; enumerations are validated against
            ``display.enum_values``.
          - Pattern B (direct): int / float / bool / datetime / comments.
        Composite columns are computed, not stored - writing raises.
        Returns True when stored state changed. Non-editable columns raise.
        """
        meta = self._custom_column_meta(label)
        if not meta["editable"]:
            raise ValueError(f"Custom column #{label} is not editable")
        # int() before any f-string SQL: a corrupt store's TEXT id must hit
        # the table names as a number, never as raw SQL text.
        cid = int(meta["id"])
        datatype = str(meta["datatype"]).lower()
        if datatype == "composite":
            raise ValueError(
                f"#{label} is a composite column; Calibre computes it and it "
                "has no storage to write"
            )
        link_table = f"books_custom_column_{cid}_link"
        value_table = f"custom_column_{cid}"
        has_link = self._table_exists(link_table)
        # Datatype dispatch: only the datatypes Calibre ships may be written,
        # each through its own storage pattern. Unknown datatypes (and known
        # datatypes on the wrong layout) raise rather than being stringified.
        known = _PATTERN_A_DATATYPES if has_link else _PATTERN_B_DATATYPES
        if datatype not in known:
            raise ValueError(
                f"#{label} is a {datatype!r} column on "
                f"{'link-table' if has_link else 'direct'} storage; refusing to "
                "write it (unsupported datatype or datatype/layout mismatch)"
            )
        with self._write_tx():
            self._require_book(book_id)
            changed = False
            if has_link:
                changed = self._write_pattern_a(
                    meta, link_table, value_table, book_id, value
                )
            else:
                changed = self._write_pattern_b(meta, value_table, book_id, value)
            if changed:
                self._touch_book(book_id)
            self._commit()
            return changed

    def _clear_pattern_a(
        self, link_table: str, value_table: str, book_id: int, keep_values: bool = True
    ) -> None:
        self.conn.execute(f"DELETE FROM {link_table} WHERE book = ?", (book_id,))
        # Value rows are shared across books only via is_multiple joins;
        # single-valued columns can orphan rows once no link references them.
        if keep_values:
            self.conn.execute(
                f"DELETE FROM {value_table} WHERE id NOT IN "
                f"(SELECT value FROM {link_table})"
            )

    def _write_pattern_a(self, meta, link_table, value_table, book_id, value) -> bool:
        old_rows = [
            r["v"]
            for r in self.conn.execute(
                f"SELECT c.value AS v FROM {link_table} l "
                f"JOIN {value_table} c ON c.id = l.value WHERE l.book = ? "
                f"ORDER BY l.rowid",
                (book_id,),
            ).fetchall()
        ]
        datatype = str(meta["datatype"]).lower()
        is_multiple = bool(meta["is_multiple"])
        if value is None or value == "":
            if not old_rows:
                return False
            self._clear_pattern_a(link_table, value_table, book_id)
            return True
        if datatype == "enumeration":
            # Upstream routes enum values through the same single_text
            # adapter BEFORE validating (9.16 added the whitespace collapse;
            # the strip is older; 9.17 made it NBSP-preserving), so a
            # double-spaced spelling of a listed value normalizes to the
            # listed spelling, and a whitespace-only value reduces to None,
            # which clears.
            sval = _normalize_ws(str(value))
            if not sval:
                if not old_rows:
                    return False
                self._clear_pattern_a(link_table, value_table, book_id)
                return True
            self._validate_enum(meta, sval)
            new_vals: list[Any] = [sval]
        elif datatype == "rating":
            # Custom ratings share builtin ratings' storage scale (0-10,
            # UNIQUE value rows) but the API takes stars, exactly like
            # set_rating, so one library never carries two conventions.
            # 0 stars means unrated: Calibre purges 0-rating rows.
            stars = float(value)
            if not 0 <= stars <= 5:
                raise ValueError(f"Rating must be within 0-5 stars, got {stars:g}")
            internal = round(stars * 2)
            if internal == 0:
                if not old_rows:
                    return False
                self._clear_pattern_a(link_table, value_table, book_id)
                return True
            new_vals = [internal]
        elif is_multiple or isinstance(value, (list, tuple)):
            # Each item normalizes like upstream's multiple_text adapter
            # (strip the ends, collapse breaking whitespace, preserve the
            # non-breaking spaces; mirrored since 1.26.2, NBSP-preserving
            # since 1.28.1 after upstream's fix landed in 9.17), and items
            # dedupe case-insensitively keeping the first spelling (upstream
            # many_many's uniq(vals, kmap) -- so ["ya", "YA"] stores one
            # "ya" row instead of fighting over the re-case).
            items: list[str] = []
            lowered: set[str] = set()
            if isinstance(value, (list, tuple)):
                for v in value:
                    if v is None:
                        # A None entry is skipped, never stringified into
                        # the literal 'None'.
                        continue
                    s = _normalize_ws(str(v))
                    if s and s.lower() not in lowered:
                        items.append(s)
                        lowered.add(s.lower())
            else:
                # A bare string is ONE value: comma-splitting it made
                # "Last, First" round-trip as two phantom values. Callers
                # with multiple values pass a list (both writers do).
                s = _normalize_ws(str(value))
                if s:
                    items = [s]
            new_vals = [x for x in items if x]
        else:  # text (single-valued) and series: one text value
            # Upstream's single_text adapter (9.16's collapse, 9.17's
            # NBSP preservation) collapses breaking whitespace runs and
            # reduces a whitespace-only value to None, which clears.
            collapsed = _normalize_ws(str(value))
            if not collapsed:
                if not old_rows:
                    return False
                self._clear_pattern_a(link_table, value_table, book_id)
                return True
            new_vals = [collapsed]
        if new_vals == old_rows:
            return False
        self._clear_pattern_a(link_table, value_table, book_id)
        link_cols = {
            r[1] for r in self.conn.execute(f"PRAGMA table_info({link_table})")
        }
        for val in new_vals:
            vrow = self.conn.execute(
                f"SELECT id, value FROM {value_table} WHERE value = ?", (val,)
            ).fetchone()
            if (
                vrow is None and datatype not in ("enumeration", "rating")
                # Upstream's enum writer hardcodes allow_case_change=False
                # (and exact membership was validated above); ratings are
                # numeric, so the NOCASE re-case is text-family only.
            ):
                vrow = self.conn.execute(
                    f"SELECT id, value FROM {value_table} "
                    f"WHERE value = ? COLLATE NOCASE",
                    (val,),
                ).fetchone()
                if vrow is not None and vrow["value"] != val:
                    # 1.28: re-case the shared value row (upstream
                    # many_one/many_many change_case) and touch every book
                    # that shows it.
                    self.conn.execute(
                        f"UPDATE {value_table} SET value = ? WHERE id = ?",
                        (val, vrow["id"]),
                    )
                    linked = self.conn.execute(
                        f"SELECT book FROM {link_table} WHERE value = ? ORDER BY book",
                        (vrow["id"],),
                    ).fetchall()
                    for r in linked:
                        self._touch_book(r["book"])
            vid = (
                vrow["id"]
                if vrow is not None
                else self.conn.execute(
                    f"INSERT INTO {value_table} (value) VALUES (?)", (val,)
                ).lastrowid
            )
            if datatype == "series" and "extra" in link_cols:
                # Upstream seeds a fresh series assignment's index at 1.0
                # (db/write.py:365-368); leaving extra NULL made the
                # #label_index location permanently unreadable.
                self.conn.execute(
                    f"INSERT INTO {link_table} (book, value, extra) VALUES (?, ?, 1.0)",
                    (book_id, vid),
                )
            else:
                self.conn.execute(
                    f"INSERT INTO {link_table} (book, value) VALUES (?, ?)",
                    (book_id, vid),
                )
        return True

    def _write_pattern_b(self, meta, value_table, book_id, value) -> bool:
        datatype = str(meta["datatype"]).lower()
        stored: Any
        if value is None or value == "":
            stored = None
        elif datatype == "bool":
            if isinstance(value, str):
                # The engine's own tristate vocabulary (cquarry.search
                # BOOL_TRUE_WORDS/BOOL_FALSE_WORDS): a word search reads as
                # true/false must not raise here.
                low = value.strip().lower()
                if low in BOOL_TRUE_WORDS:
                    stored = 1
                elif low in BOOL_FALSE_WORDS:
                    stored = 0
                else:
                    raise ValueError(f"{value!r} is not a boolean for #{meta['label']}")
            else:
                stored = 1 if value else 0
        elif datatype == "int":
            stored = int(value)
        elif datatype == "float":
            stored = float(value)
        elif datatype == "datetime":
            # The set_pubdate convention: ISO text in UTC, never a naive
            # str() without the offset (Calibre reads these as timestamps).
            stored = _normalize_pubdate(value)
        elif datatype == "comments":
            stored = str(value)
        else:  # unreachable: set_custom_column's dispatch gate raised first
            raise ValueError(
                f"#{meta['label']}: {datatype!r} is not writable on direct storage"
            )
        old = self.conn.execute(
            f"SELECT value FROM {value_table} WHERE book = ?", (book_id,)
        ).fetchone()
        if stored is None:
            if old is None or old["value"] is None:
                return False
            self.conn.execute(f"DELETE FROM {value_table} WHERE book = ?", (book_id,))
            return True
        if old is not None and old["value"] == stored:
            return False
        if old is None:
            self.conn.execute(
                f"INSERT INTO {value_table} (book, value) VALUES (?, ?)",
                (book_id, stored),
            )
        else:
            self.conn.execute(
                f"UPDATE {value_table} SET value = ? WHERE book = ?",
                (stored, book_id),
            )
        return True

    def add_custom_column_values(
        self, book_id: int, label: str, values: list[str] | tuple[str, ...]
    ) -> int:
        """Append values to a multi-valued custom column. Returns how many
        links were added.

        ``set_custom_column`` is replace-only, so adding a second audience
        beside an existing one took a read-modify-replace dance. This
        appends: values already on the book are deduped away (the link
        table is ``UNIQUE(book, value)``), duplicates within ``values``
        collapse, only genuinely new ones insert, and the returned count is
        honest. Values are normalized exactly like ``set_custom_column``'s
        multi branch (per-item whitespace collapse, since 1.26.2). A no-op
        append does not bump ``last_modified`` or queue anything.

        Only ``is_multiple`` Pattern-A (link-table) columns qualify; a
        single-valued column has one value to replace, so it raises with a
        pointer to ``set_custom_column``. A bare string is rejected rather
        than comma-split: for an append, ``"Rin, Brandon"`` naming one
        value or two is the caller's knowledge, not the API's guess.
        """
        meta = self._custom_column_meta(label)
        if not meta["editable"]:
            raise ValueError(f"Custom column #{label} is not editable")
        if str(meta["datatype"]).lower() == "composite":
            raise ValueError(
                f"#{label} is a composite column; Calibre computes it and it "
                "has no storage to write"
            )
        if not meta["is_multiple"]:
            raise ValueError(
                f"#{label} is not multi-valued; add_custom_column_values "
                "appends, and a single-valued column only has a value to "
                "replace (set_custom_column)"
            )
        datatype = str(meta["datatype"]).lower()
        if datatype not in _PATTERN_A_DATATYPES:
            raise ValueError(
                f"#{label}: {datatype!r} columns are not append targets; use "
                "set_custom_column"
            )
        if isinstance(values, str) or not isinstance(values, (list, tuple)):
            raise TypeError(
                "values must be a list of strings; a bare string is "
                "ambiguous for an append (one value or comma-joined?) and "
                "is rejected"
            )
        items: list[str] = []
        lowered: set[str] = set()
        for v in values:
            if v is None:
                # A None entry is skipped, never stringified into 'None'.
                continue
            # Same per-item normalization as set_custom_column's multi
            # branch (upstream multiple_text, NBSP-preserving since 9.17),
            # so both verbs store rows that agree.
            s = _normalize_ws(str(v))
            if not s:
                continue
            if datatype == "enumeration":
                self._validate_enum(meta, s)
            # Case-insensitive within-call dedupe, first spelling wins
            # (upstream many_many's uniq(vals, kmap); the exact-spelling
            # form predates 1.28).
            if s not in items and s.lower() not in lowered:
                items.append(s)
                lowered.add(s.lower())
        cid = int(meta["id"])  # f-string SQL below; never interpolate raw ids
        link_table = f"books_custom_column_{cid}_link"
        value_table = f"custom_column_{cid}"
        if not self._table_exists(link_table):
            raise ValueError(
                f"#{label} has no link table (direct storage); use set_custom_column"
            )
        with self._write_tx():
            self._require_book(book_id)
            existing = {
                r["v"]: r["vid"]
                for r in self.conn.execute(
                    f"SELECT c.value AS v, c.id AS vid FROM {link_table} l "
                    f"JOIN {value_table} c ON c.id = l.value WHERE l.book = ?",
                    (book_id,),
                ).fetchall()
            }
            existing_ids = set(existing.values())
            added = 0
            for val in items:
                vrow = self.conn.execute(
                    f"SELECT id, value FROM {value_table} WHERE value = ?", (val,)
                ).fetchone()
                if vrow is None and datatype not in ("enumeration", "rating"):
                    vrow = self.conn.execute(
                        f"SELECT id, value FROM {value_table} "
                        f"WHERE value = ? COLLATE NOCASE",
                        (val,),
                    ).fetchone()
                    if vrow is not None and vrow["value"] != val:
                        # 1.28: re-case the shared value row (upstream
                        # change_case) and touch every book that shows it;
                        # this book may already link it under the old
                        # spelling, which the id-dedupe below absorbs.
                        # Exclusions match _write_pattern_a: enums are
                        # validated exact (upstream hardcodes case changes
                        # off) and ratings are numeric.
                        self.conn.execute(
                            f"UPDATE {value_table} SET value = ? WHERE id = ?",
                            (val, vrow["id"]),
                        )
                        for r in self.conn.execute(
                            f"SELECT book FROM {link_table} WHERE value = ? "
                            f"ORDER BY book",
                            (vrow["id"],),
                        ).fetchall():
                            self._touch_book(r["book"])
                vid = (
                    vrow["id"]
                    if vrow is not None
                    else self.conn.execute(
                        f"INSERT INTO {value_table} (value) VALUES (?)", (val,)
                    ).lastrowid
                )
                if vid in existing_ids:
                    continue
                self.conn.execute(
                    f"INSERT INTO {link_table} (book, value) VALUES (?, ?)",
                    (book_id, vid),
                )
                existing_ids.add(vid)
                added += 1
            if added:
                self._touch_book(book_id)
            self._commit()
            return added

    # -- Format management --

    def _ensure_fts_attached(self) -> bool:
        """Attach the library's full-text-search.db for writing, once.

        Returns True when ``fts_db`` is attached and the dirty-queue writes
        can run. The attach happens BEFORE a transaction opens so the queue
        is guaranteed available once writes begin (SQLite builds before
        3.21.0 forbid ATTACH inside a transaction; resolving the state up
        front keeps the queue working on those and keeps the queue-vs-
        transaction coupling uniform). Format setters call this before
        ``_begin()``; a missing sidecar or a failed attach (locked,
        unreadable) marks this connection FTS-unavailable -- dirtying is
        best-effort and degrades to a no-op, never blocks a format write.
        """
        if self._fts_state is None:
            path = os.path.join(os.path.dirname(self.db_path), "full-text-search.db")
            if not os.path.exists(path):
                self._fts_state = False
            else:
                try:
                    self.conn.execute("ATTACH DATABASE ? AS fts_db", (path,))
                    self._fts_state = True
                except sqlite3.Error:
                    self._fts_state = False
        return self._fts_state

    def _mark_fts_dirty(self, book_id: int, fmt: str) -> None:
        """Queue (book, format) for FTS re-extraction and a pages rescan.

        Upstream's TEMP triggers (``fts_triggers.sql``) insert into the
        sidecar's ``dirtied_formats`` on every data INSERT/UPDATE, and
        format adds queue a pages scan (``cache.py:2472``). Without this, a
        repaired format file leaves Calibre's content index and page counts
        stale forever -- Calibre never re-reads a file on its own; it only
        processes its queues. The writes join the caller's transaction, so
        a batch rollback undoes them. ``needs_scan`` is skipped on schemas
        predating ``books_pages_link``.

        Since 1.29.2 the pages rescan flips BEFORE the sidecar gate: page
        scanning is independent of the content index (remove_format already
        queued it unconditionally), so a missing or unattachable sidecar
        degrades only the extraction queue to a no-op, never the rescan.
        """
        with contextlib.suppress(sqlite3.OperationalError):
            self.conn.execute(
                "UPDATE books_pages_link SET needs_scan = 1 WHERE book = ?",
                (book_id,),
            )
        if not self._ensure_fts_attached():
            return
        self.conn.execute(
            "INSERT OR IGNORE INTO fts_db.dirtied_formats(book, format) VALUES (?, ?)",
            (book_id, fmt.upper()),
        )

    def _clear_fts_dirty(self, book_id: int, fmt: str) -> None:
        """Drop the (book, format) FTS queue entry alongside a removal, so
        Calibre never re-extracts a vanished file.

        The stale ``books_text`` row stays: only Calibre itself can delete
        it, because the sidecar's delete triggers maintain the FTS5 index
        through Calibre's custom tokenizer, which does not exist here --
        deleting from ``books_text`` outside Calibre would corrupt the
        index, so this deliberately does not try (Calibre's re-extraction
        or next index maintenance cleans the row).
        """
        if not self._ensure_fts_attached():
            return
        self.conn.execute(
            "DELETE FROM fts_db.dirtied_formats WHERE book = ? AND format = ?",
            (book_id, fmt.upper()),
        )

    # -- FTS queue management (1.24; the Phase 15 ring) --
    #
    # The queue is the only FTS surface a stdlib process can write: the
    # index rows themselves (books_text + the FTS5 tables behind them)
    # delete through triggers that tokenize with Calibre's custom tokenizer,
    # which does not exist here, so removing indexed text stays Calibre's
    # job. These verbs manage the queue only.

    def fts_reindex_book(self, book_id: int, fmts: list[str] | None = None) -> int:
        """Queue a book's formats for FTS re-extraction and a pages rescan
        (upstream ``reindex_fts_book`` / ``dirty_book``). Returns how many
        queue rows were inserted; an already-queued pair is not duplicated,
        and 0 means "nothing new queued" -- including the missing-sidecar
        case, where there is no queue to write to. ``fmts=None`` queues
        every catalogued format the book carries; explicit formats queue
        verbatim (extraction of a file that turns out to be missing is the
        worker's finding, not this verb's). Extraction itself stays
        Calibre's job."""
        if not self._ensure_fts_attached():
            return 0
        with self._write_tx():
            self._require_book(book_id)
            if fmts is None:
                rows = self.conn.execute(
                    "SELECT format FROM data WHERE book = ?", (book_id,)
                ).fetchall()
                fmts = [r[0] for r in rows if r[0]]
            added = 0
            for fmt in fmts:
                fmt = str(fmt).strip().upper()
                if not fmt:
                    continue
                before = self.conn.total_changes
                self.conn.execute(
                    "INSERT OR IGNORE INTO fts_db.dirtied_formats(book, format) "
                    "VALUES (?, ?)",
                    (book_id, fmt),
                )
                added += self.conn.total_changes - before
            if added:
                with contextlib.suppress(sqlite3.OperationalError):
                    self.conn.execute(
                        "UPDATE books_pages_link SET needs_scan = 1 WHERE book = ?",
                        (book_id,),
                    )
            self._commit()
            return added

    def fts_reindex_all(self) -> int:
        """Queue every catalogued format for FTS re-extraction (upstream's
        ``dirty_existing`` sweep, the shape ``enable_fts(True)`` uses when
        nothing is indexed yet). Returns the inserted-row count; 0 when the
        sidecar is absent. The closer cousin of upstream's
        delete-the-sidecar ``reindex_fts``: this keeps the index tables
        untouched and lets Calibre's extraction pool re-write every row
        through its own triggers at its own pace."""
        if not self._ensure_fts_attached():
            return 0
        with self._write_tx():
            before = self.conn.total_changes
            self.conn.execute(
                "INSERT OR IGNORE INTO fts_db.dirtied_formats(book, format) "
                "SELECT book, format FROM main.data"
            )
            added = self.conn.total_changes - before
            if added:
                with contextlib.suppress(sqlite3.OperationalError):
                    self.conn.execute("UPDATE books_pages_link SET needs_scan = 1")
            self._commit()
            return added

    def fts_queue_clear(
        self, book_id: int | None = None, fmt: str | None = None
    ) -> int:
        """Remove entries from the FTS extraction queue. Returns the number
        of queue rows removed: everything (no arguments), one book's
        entries (``book_id``), or one pair (``book_id`` + ``fmt``).

        This is the queue half of upstream's ``fts_unindex`` /
        ``remove_dirty`` / ``clear_all_dirty``. The index rows themselves
        are process-bound (see the section note above), so "unindex" in the
        full upstream sense stays Calibre's job. A ``fmt`` without a
        ``book_id`` raises: the queue is keyed by pairs."""
        if book_id is None and fmt is not None:
            raise ValueError("fmt without book_id is not a queue address")
        if not self._ensure_fts_attached():
            return 0
        with self._write_tx():
            before = self.conn.total_changes
            if book_id is None:
                self.conn.execute("DELETE FROM fts_db.dirtied_formats")
            elif fmt is None:
                self.conn.execute(
                    "DELETE FROM fts_db.dirtied_formats WHERE book = ?", (book_id,)
                )
            else:
                self.conn.execute(
                    "DELETE FROM fts_db.dirtied_formats WHERE book = ? AND format = ?",
                    (book_id, str(fmt).strip().upper()),
                )
            removed = self.conn.total_changes - before
            self._commit()
            return removed

    def add_format(self, book_id: int, fmt: str, name: str, size: int) -> bool:
        """Register a format row in ``data``. Returns True when inserted.

        ``name`` is the filename stem (Calibre's ``data.name``) and ``size``
        the uncompressed byte size; the file itself is the caller's
        responsibility - cquarry never touches files. Raises ValueError if
        the book already carries that format, or if ``name`` carries the
        format's own extension (the stem is stored verbatim and every
        consumer resolves the file as ``<name>.<fmt.lower()>``).
        """
        fmt = fmt.strip().upper()
        name = name.strip()
        if not fmt or not name:
            raise ValueError("Format and name must not be empty")
        _reject_extension_name(fmt, name)
        if size < 0:
            raise ValueError(f"Format size must not be negative, got {size}")
        # ATTACH must precede the transaction (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self._write_tx():
            self._require_book(book_id)
            exists = self.conn.execute(
                "SELECT 1 FROM data WHERE book = ? AND upper(format) = ?",
                (book_id, fmt),
            ).fetchone()
            if exists is not None:
                raise ValueError(f"Book {book_id} already has a {fmt} format")
            self.conn.execute(
                "INSERT INTO data (book, format, uncompressed_size, name) "
                "VALUES (?, ?, ?, ?)",
                (book_id, fmt, int(size), name),
            )
            self._mark_fts_dirty(book_id, fmt)
            self._touch_book(book_id)
            self._commit()
            return True

    def remove_format(self, book_id: int, fmt: str) -> bool:
        """Drop a format row from ``data``. Returns True when removed.

        The FTS sidecar's queue entry for the pair is cleared too (when the
        sidecar exists), so Calibre never re-extracts a vanished file; the
        stale ``books_text`` row is Calibre's own to clean (see
        :meth:`_clear_fts_dirty`)."""
        self._ensure_fts_attached()
        with self._write_tx():
            self._require_book(book_id)
            before = self.conn.total_changes
            self.conn.execute(
                "DELETE FROM data WHERE book = ? AND upper(format) = upper(?)",
                (book_id, fmt.strip()),
            )
            changed = self.conn.total_changes > before
            if changed:
                self._clear_fts_dirty(book_id, fmt.strip().upper())
                # Upstream's remove_formats queues a pages rescan
                # (cache.py:2576-2577) -- page counts may reflect the
                # removed format until one is recomputed. Schema-guarded
                # like set_pages.
                if self._table_exists("books_pages_link"):
                    self.conn.execute(
                        "UPDATE books_pages_link SET needs_scan = 1 WHERE book = ?",
                        (book_id,),
                    )
                self._touch_book(book_id)
            self._commit()
            return changed

    def set_format(self, book_id: int, fmt: str, name: str, size: int) -> bool:
        """Sanctioned replace of one format row, remove+add in one
        transaction. Returns True when a row was written, False when the
        identical row (same format, name, and size) already exists.

        This is the row half of swapping a repaired file into place: the
        file itself stays the caller's atomic-replace job (Calibre's layout
        never changes for a same-format swap), and this only keeps ``data``
        truthful. The replacement is queued for FTS re-extraction (when the
        sidecar exists) and a pages rescan (always, since 1.29.2), so
        Calibre's content index and page counts follow the repaired file --
        the identical-row path queues them too (1.29.8, issue #29): two
        distinct files can share a byte length (attribute/ID repairs, ZIP
        repacks), so a same-size swap still changed the bytes on disk and
        only the ROW write is skipped behind the False return. Raises
        ValueError on a negative size, an empty fmt/name, or a name
        carrying the format's extension, exactly like :meth:`add_format`.
        """
        fmt = fmt.strip().upper()
        name = name.strip()
        if not fmt or not name:
            raise ValueError("Format and name must not be empty")
        _reject_extension_name(fmt, name)
        if size < 0:
            raise ValueError(f"Format size must not be negative, got {size}")
        size = int(size)  # uncompressed_size stores integers, like add_format
        # ATTACH must precede the transaction (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self._write_tx():
            self._require_book(book_id)
            old = self.conn.execute(
                "SELECT id, name, uncompressed_size FROM data "
                "WHERE book = ? AND upper(format) = ?",
                (book_id, fmt),
            ).fetchone()
            if (
                old is not None
                and old["name"] == name
                and old["uncompressed_size"] == size
            ):
                # Same-size replacement (issue #29): queue the extraction/
                # rescan/dirty pass like a changed row would. The False
                # return keeps its documented meaning -- the ROW is
                # unchanged -- nothing else is.
                self._mark_fts_dirty(book_id, fmt)
                self._touch_book(book_id)
                return False
            if old is not None:
                self.conn.execute("DELETE FROM data WHERE id = ?", (old["id"],))
            self.conn.execute(
                "INSERT INTO data (book, format, uncompressed_size, name) "
                "VALUES (?, ?, ?, ?)",
                (book_id, fmt, size, name),
            )
            self._mark_fts_dirty(book_id, fmt)
            self._touch_book(book_id)
            return True

    def refresh_format_sizes(self) -> int:
        """Sync every ``data.uncompressed_size`` against the file on disk
        (issue #35, upstream ``cache.refresh_format_sizes``): one pass
        over :meth:`CalibreDB.format_path_index`, missing files skipped.
        Returns how many rows changed; the rows commit through the write
        connection, and a read-side holder must
        :meth:`refresh() <CalibreDB.refresh>` before its cache sees them.
        """
        changed = 0
        with self._write_tx():
            # One join builds every catalogued format path exactly like the
            # read side's format_path_index (the writer has no CalibreDB
            # read connection to borrow it from).
            for book_id, fmt, rel_path, name in self.conn.execute(
                "SELECT d.book, d.format, b.path, d.name FROM data d "
                "JOIN books b ON b.id = d.book WHERE b.path != '' "
                "AND d.name != ''"
            ).fetchall():
                path = os.path.join(
                    os.path.dirname(self.db_path),
                    *rel_path.split("/"),
                    name + "." + fmt.lower(),
                )
                if not os.path.isfile(path):
                    continue
                actual = os.path.getsize(path)
                stored = self.conn.execute(
                    "SELECT uncompressed_size FROM data WHERE book = ? "
                    "AND upper(format) = ?",
                    (book_id, fmt),
                ).fetchone()
                if stored is not None and stored[0] != actual:
                    self.conn.execute(
                        "UPDATE data SET uncompressed_size = ? WHERE "
                        "book = ? AND upper(format) = ?",
                        (actual, book_id, fmt),
                    )
                    changed += 1
        return changed

    def reindex_annotations(self, book_ids: list[int] | None = None) -> int:
        """Rebuild the ``annotations_fts`` / ``annotations_fts_stemmed``
        rows for one book list or the whole library (issue #35): the FTS
        tables are content-less external-content tables (content=
        'annotations', content_rowid='id'), so the rebuild is DELETE by
        rowid + reINSERT of the annotations table's searchable_text --
        exactly what the insert triggers do. ``None`` reindexes every
        annotation; returns the count. Raises ``ValueError`` on schemas
        without the FTS tables (they arrived with Calibre 6; the writer
        refuses instead of silently no-oping a schema Calibre itself
        would have indexed).
        """
        if not self._table_exists("annotations_fts"):
            raise ValueError("Schema predates the annotations_fts tables")
        scope = ""
        params: list[Any] = []
        if book_ids is not None:
            ids = [int(b) for b in book_ids]
            scope = " WHERE " + ",".join("?" * len(ids)) if ids else " WHERE 0"
            params = list(ids)
        with self._write_tx():
            for table in ("annotations_fts", "annotations_fts_stemmed"):
                self.conn.execute(f"DELETE FROM {table}{scope}", params)
            self.conn.execute(
                f"INSERT INTO annotations_fts(rowid, searchable_text)"
                f" SELECT id, searchable_text FROM annotations{scope}",
                params,
            )
            self.conn.execute(
                f"INSERT INTO annotations_fts_stemmed(rowid, searchable_text)"
                f" SELECT id, searchable_text FROM annotations{scope}",
                params,
            )
            count = self.conn.execute(
                "SELECT COUNT(*) FROM annotations" + scope, params
            ).fetchone()[0]
        return count

    def write_metadata_db_prefs_backup(self) -> str:
        """Write ``metadata_db_prefs_backup.json`` beside metadata.db
        (issue #35, upstream ``write_serialized``): the whole preferences
        table JSON-encoded, ``set``/``datetime``/``bytearray`` values
        tagged with their ``__class__`` so Calibre's own
        ``read_serialized`` revives them. Returns the path. Calibre
        rewrites this on every GUI close, so a cquarry-written copy is a
        snapshot, not an authority.
        """
        prefs = {k: v for k, v in self._write_preferences_dump().items()}
        path = os.path.join(
            os.path.dirname(self.db_path), "metadata_db_prefs_backup.json"
        )

        def _to_json(obj):
            if isinstance(obj, set):
                return {"__class__": "set", "__value__": tuple(obj)}
            if isinstance(obj, datetime):
                return {
                    "__class__": "datetime.datetime",
                    "__value__": obj.isoformat(),
                }
            if isinstance(obj, bytearray):
                import base64

                return {
                    "__class__": "bytearray",
                    "__value__": base64.standard_b64encode(bytes(obj)).decode("ascii"),
                }
            raise TypeError(repr(obj) + " is not JSON serializable")

        with open(path, "wb") as f:
            f.write(json.dumps(prefs, indent=2, default=_to_json).encode("utf-8"))
        return path

    def _write_preferences_dump(self) -> dict[str, Any]:
        rows = self.conn.execute("SELECT key, val FROM preferences").fetchall()
        prefs: dict[str, Any] = {}
        for row in rows:
            raw = row["val"]
            if isinstance(raw, str) and raw.strip():
                try:
                    prefs[row["key"]] = json.loads(raw)
                    continue
                except json.JSONDecodeError:
                    pass
            prefs[row["key"]] = raw
        return prefs

    def mark_for_pages_recount(
        self, book_ids: int | list[int] | tuple[int, ...]
    ) -> int:
        """Queue books for Calibre's page-count rescan: ``needs_scan = 1``
        on their ``books_pages_link`` rows (upstream ``mark_for_counts``,
        issue #35). Accepts one id or a sequence; returns how many rows
        flipped. Books with no ``books_pages_link`` row are skipped
        (nothing to flag -- a row appears when Calibre or
        :meth:`set_pages` records counts), and a schema predating the
        table raises ``ValueError`` like :meth:`set_pages`.
        """
        if isinstance(book_ids, int):
            book_ids = [book_ids]
        book_ids = list(book_ids)
        if not self._table_exists("books_pages_link"):
            raise ValueError("Schema predates books_pages_link")
        changed = 0
        with self._write_tx():
            for book_id in book_ids:
                cur = self.conn.execute(
                    "UPDATE books_pages_link SET needs_scan = 1 WHERE book = ?",
                    (int(book_id),),
                )
                changed += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        return changed

    def pages_needs_scan(self) -> list[int]:
        """The book ids queued for Calibre's page-count rescan
        (``needs_scan = 1``), sorted -- the read half of
        :meth:`mark_for_pages_recount` (issue #35). Empty list on schemas
        predating the table."""
        if not self._table_exists("books_pages_link"):
            return []
        return [
            r[0]
            for r in self.conn.execute(
                "SELECT book FROM books_pages_link WHERE needs_scan = 1 ORDER BY book"
            ).fetchall()
        ]

    def set_pages(
        self,
        book_id: int,
        pages: int,
        *,
        algorithm: int = 0,
        format: str = "",
        format_size: int = 0,
    ) -> bool:
        """Set the page-count row (upstream ``set_pages``): a frontend that
        computes page counts itself records the value and clears
        ``needs_scan``.

        One ``books_pages_link`` row per book (the column is the table's
        PRIMARY KEY): an existing row is replaced, ``needs_scan`` lands as 0
        -- a real value is exactly what the pending rescan was waiting for
        -- and the book is touched and queued for OPF resync like every
        setter. ``algorithm`` is the producing profile (Calibre's CountPages
        ids), ``format``/``format_size`` the provenance of the file the
        count came from. Returns True when a row was written, False when an
        identical row with ``needs_scan`` already 0 exists. Raises
        ValueError for a negative ``pages``, an unknown book, or a schema
        predating the native table.
        """
        if pages is None or int(pages) < 0:
            raise ValueError(f"pages must be a non-negative integer, got {pages!r}")
        with self._write_tx():
            self._require_book(book_id)
            if not self._table_exists("books_pages_link"):
                raise ValueError("Schema predates books_pages_link")
            old = self.conn.execute(
                "SELECT pages, algorithm, format, format_size, needs_scan "
                "FROM books_pages_link WHERE book = ?",
                (book_id,),
            ).fetchone()
            new = (
                int(pages),
                int(algorithm),
                (format or "").upper(),
                int(format_size),
            )
            if (
                old is not None
                and not old["needs_scan"]
                and (
                    int(old["pages"]),
                    int(old["algorithm"]),
                    old["format"] or "",
                    int(old["format_size"]),
                )
                == new
            ):
                return False
            self.conn.execute("DELETE FROM books_pages_link WHERE book = ?", (book_id,))
            self.conn.execute(
                "INSERT INTO books_pages_link (book, pages, algorithm, format, "
                "format_size, timestamp, needs_scan) VALUES (?,?,?,?,?,?,0)",
                (book_id, new[0], new[1], new[2], new[3], self._now()),
            )
            self._touch_book(book_id)
            self._commit()
            return True

    # -- Opaque-blob passthrough writers (1.25, Phase 17 item 18) --
    # None of these queue OPF resync or touch the book: the payloads are
    # sidecar-shaped state (plugin metrics, conversion recipes, viewer
    # storage) that metadata sync never carries, exactly as upstream's
    # writers leave them.

    def set_plugin_data(self, book_id: int, name: str, val: Any | None) -> bool:
        """Upsert one ``books_plugin_data`` row (upstream
        ``add_custom_book_data``, per book); ``None`` deletes the row.

        The row is the (book, name, val) UNIQUE pair the read side's
        :meth:`CalibreDB.get_plugin_data` surfaces. Serialization: every
        payload goes through ``json.dumps(val, default=str)`` (since 1.26.0;
        upstream's reader json.loads with a revive hook, so a verbatim plain
        string is unreadable to it -- the 1.25 str-verbatim shortcut is
        gone). Returns True when a row was written or deleted, False when a
        delete found nothing. Raises ValueError for an empty name, an
        unknown book, or a schema predating the table.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("Plugin-data name must not be empty")
        with self._write_tx():
            self._require_book(book_id)
            self._require_table("books_plugin_data")
            if val is None:
                before = self.conn.total_changes
                self.conn.execute(
                    "DELETE FROM books_plugin_data WHERE book = ? AND name = ?",
                    (book_id, name),
                )
                return self.conn.total_changes > before
            # Upstream add_custom_data json.dumps EVERY value (its reader
            # json.loads with a revive hook), so a verbatim plain string is
            # unreadable to Calibre -- the 1.25 str-verbatim shortcut is
            # gone; payloads serialize exactly like upstream's writer.
            payload = json.dumps(val, default=str)
            self.conn.execute(
                "INSERT OR REPLACE INTO books_plugin_data (book, name, val) "
                "VALUES (?, ?, ?)",
                (book_id, name, payload),
            )
            return True

    def conversion_options_payload(self, book_id: int, fmt: str = "PIPE"):
        """Decode one ``conversion_options`` blob's option dict (issue
        #35; Brandon's recorded 2026-12-01 reversal: the decode is SAFE --
        a restricted ``pickle.Unpickler`` allowlisting only the container
        types upstream's recipe dicts use, rejecting every global lookup,
        so an untrusted database cannot execute code through it). Returns
        the decoded payload (typically a dict) or None when the row is
        absent/undecodable. ``fmt`` defaults to Calibre's ``PIPE``.

        Read-side callers should go through the write module's
        :class:`WritableCalibreDB` -- the decode is deliberately not on
        :class:`CalibreDB` so the read-only class keeps zero pickle
        machinery.
        """
        fmt = (fmt or "").strip().upper()
        row = self.conn.execute(
            "SELECT data FROM conversion_options WHERE book = ? AND format = ?",
            (book_id, fmt),
        ).fetchone()
        if row is None:
            return None
        import pickle as _pickle

        class _RestrictedUnpickler(_pickle.Unpickler):
            def find_class(self, module, name):
                # Only the containers/atoms upstream's recipe dicts use.
                # Everything else -- every __builtin__ global, every
                # module class -- raises UnpicklingError.
                raise _pickle.UnpicklingError(
                    f"Forbidden global {module}.{name} in conversion-options "
                    "payload (restricted unpickler)"
                )

        try:
            return _RestrictedUnpickler(io.BytesIO(row[0])).load()
        except Exception:
            return None

    def set_conversion_options(
        self,
        book_id: int,
        data: str | bytes | None,
        *,
        fmt: str = "PIPE",
    ) -> bool:
        """Upsert one ``conversion_options`` blob (upstream
        ``set_conversion_options``); ``None`` deletes the row.

        The ``(format, book)`` UNIQUE pair behind the read side's
        :meth:`CalibreDB.get_conversion_profiles`; ``fmt`` defaults to
        Calibre's ``PIPE`` profile. Passthrough by recorded scope: bytes
        store verbatim, ``str`` encodes UTF-8 -- upstream pickles its
        recipe payloads in-process, and reproducing that serialization for
        callers is this blob's boundary (hand it the bytes you want
        stored). Returns True when a row was written or deleted, False
        when a delete found nothing; unknown books and schemas predating
        the table raise ValueError.
        """
        with self._write_tx():
            self._require_book(book_id)
            self._require_table("conversion_options")
            fmt = (fmt or "").strip().upper()
            if not fmt:
                raise ValueError("Conversion-option format must not be empty")
            if data is None:
                before = self.conn.total_changes
                self.conn.execute(
                    "DELETE FROM conversion_options WHERE book = ? AND format = ?",
                    (book_id, fmt),
                )
                return self.conn.total_changes > before
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            # Upstream set_conversion_options wraps the payload in a fixed
            # protocol-2 BINSTRING pickle frame (backend.py:2955-2964:
            # b'\x80\x02T' + 4-byte LE length + payload + b'.'). The frame
            # is deterministic bytes -- no pickle module needed to WRITE it;
            # without it Calibre's unpickling reader answers None for every
            # fresh cquarry-written row.
            payload = b"\x80\x02T" + len(raw).to_bytes(4, "little") + raw + b"."
            self.conn.execute(
                "INSERT OR REPLACE INTO conversion_options (book, format, data) "
                "VALUES (?, ?, ?)",
                (book_id, fmt, payload),
            )
            return True

    # Upstream validate_book_storage (db/book_storage.py): the data map's
    # keys AND values must be str, the serialized size caps at 1 MiB counted
    # as the SUM OF UTF-16 CODE UNITS of keys and values (book_storage_size;
    # the old utf-16-le encoding of the whole JSON counted syntax punctuation
    # and 2 bytes per BMP character, rejecting valid payloads past ~512 KiB
    # of content -- issue #34.2), and the timestamp is a non-negative float.
    # Matching the rule here keeps every cquarry-written row readable by
    # Calibre's viewer.
    _BOOK_STORAGE_MAX_CODE_UNITS = 1024 * 1024

    @staticmethod
    def _utf16_length(text: str) -> int:
        # Upstream utf16_length: UTF-16 code units, so a non-BMP
        # character is 2.
        return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)

    @staticmethod
    def _validate_book_storage(data: dict[str, Any]) -> None:
        for key, value in data.items():
            if not isinstance(key, str) or not isinstance(value, str):
                # Upstream raises InvalidBookStorage -- a ValueError -- for
                # both shapes; noqa:TRY004 is the deliberate exception-type
                # mapping, not an isinstance slip.
                raise ValueError(  # noqa: TRY004
                    "Book-storage keys and values must be strings "
                    "(upstream validate_book_storage rejects anything else)"
                )
        size = sum(
            WritableCalibreDB._utf16_length(key)
            + WritableCalibreDB._utf16_length(value)
            for key, value in data.items()
        )
        if size > WritableCalibreDB._BOOK_STORAGE_MAX_CODE_UNITS:
            raise ValueError("Book-storage payload exceeds the 1 MiB cap")

    def set_book_storage(
        self,
        book_id: int,
        fmt: str,
        data: dict[str, str] | None,
        *,
        user_type: str = "local",
        user: str = "viewer",
    ) -> bool:
        """Upsert one ``book_storage`` entry (upstream
        ``update_book_storage_for_book``, the viewers' per-book
        localStorage); ``None`` deletes the row.

        The ``data`` column stores ONLY the payload map, JSON-encoded with
        ``ensure_ascii=False`` exactly like upstream (the timestamp lives in
        its own REAL column); storing the wrapped ``{'timestamp', 'data'}``
        entry there was the 1.25 shape bug -- upstream's reader validates the
        column as the bare str->str map and silently dropped every
        cquarry-written row. Upstream's other guards are reproduced: keys and
        values must be ``str``, the UTF-16 payload caps at 1 MiB, and an
        OLDER entry never overwrites a newer one (newest-timestamp-wins).
        ``fmt`` uppercases; the (book, format, user_type, user) key is
        UNIQUE. Returns True when a row was written or deleted, False when a
        delete found nothing or an older entry was refused; unknown books and
        schemas predating the (newer-Calibre) table raise ValueError.
        """
        fmt = (fmt or "").strip().upper()
        if not fmt:
            raise ValueError("Book-storage format must not be empty")
        with self._write_tx():
            self._require_book(book_id)
            self._require_table("book_storage")
            if data is not None and not isinstance(data, dict):
                raise ValueError("Book-storage payload must be a dict or None")
            if data is None:
                before = self.conn.total_changes
                self.conn.execute(
                    "DELETE FROM book_storage WHERE book = ? AND format = ? "
                    "AND user_type = ? AND user = ?",
                    (book_id, fmt, user_type, user),
                )
                return self.conn.total_changes > before
            self._validate_book_storage(data)
            timestamp = time.time()
            existing = self.conn.execute(
                "SELECT timestamp FROM book_storage WHERE book = ? AND "
                "format = ? AND user_type = ? AND user = ?",
                (book_id, fmt, user_type, user),
            ).fetchone()
            if existing is not None and float(existing["timestamp"]) > timestamp:
                # Upstream's guard: a newer stored entry never regresses.
                return False
            self.conn.execute(
                "INSERT OR REPLACE INTO book_storage "
                "(book, format, user_type, user, timestamp, data) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    book_id,
                    fmt,
                    user_type,
                    user,
                    timestamp,
                    json.dumps(data, ensure_ascii=False),
                ),
            )
            return True

    def _require_table(self, name: str) -> None:
        """Raise the house ValueError when a table the verb targets predates
        this schema."""
        if not self._table_exists(name):
            raise ValueError(f"Schema predates the {name} table")

    def _table_exists(self, name: str) -> bool:
        """One sqlite_master probe per (connection, table), cached for the
        writer's lifetime (1.31.0, issue #36): the old inline probes
        re-queried sqlite_master on every call. The cache invalidates on
        the only DDL this module issues (create_custom_column) -- drops
        are mark_for_delete flags, never table drops."""
        if name not in self._table_cache:
            row = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (name,),
            ).fetchone()
            if row is not None:
                self._table_cache.add(name)
        return name in self._table_cache

    def set_custom_series_index(
        self, book_id: int, label: str, index: float | None
    ) -> bool:
        """Set one custom series column's index for a book (upstream
        ``custom_series_index``): updates the link row's ``extra`` float
        in place, the value row untouched.

        The book must already belong to the series column's named series
        (``set_custom_column`` assigns one); ``None`` writes the schema's
        no-index value 1.0, exactly like the builtin ``set_series_index``'s
        clear semantics. ``label`` addresses the column as in
        ``set_custom_column``. Returns True when the extra changed, False
        on an equal value; unknown books/columns, a non-series column, or
        a book with no series in the column raise ValueError.
        """
        with self._write_tx():
            self._require_book(book_id)
            meta = self._custom_column_meta(label)
            if str(meta["datatype"]).lower() != "series":
                raise ValueError(f"{label!r} is not a series column")
            cid = int(meta["id"])
            link_table = f"books_custom_column_{cid}_link"
            row = self.conn.execute(
                f"SELECT value, extra FROM {link_table} WHERE book = ?",
                (book_id,),
            ).fetchone()
            if row is None:
                raise ValueError(
                    f"Book {book_id} has no series in {label!r} "
                    "(set_custom_column assigns one first)"
                )
            new = round(float(index), 2) if index is not None else 1.0
            if row["extra"] is not None and float(row["extra"]) == new:
                return False
            self.conn.execute(
                f"UPDATE {link_table} SET extra = ? WHERE book = ? AND value = ?",
                (new, book_id, row["value"]),
            )
            self._touch_book(book_id)
            self._commit()
            return True

    def set_has_cover(self, book_id: int, has_cover: bool) -> bool:
        """Toggle the catalogued ``has_cover`` flag (the cover FILE itself is
        the caller's responsibility). Returns True when the flag flipped."""
        with self._write_tx():
            self._require_book(book_id)
            current = self.conn.execute(
                "SELECT has_cover FROM books WHERE id = ?", (book_id,)
            ).fetchone()["has_cover"]
            new = 1 if has_cover else 0
            if int(current or 0) == new:
                return False
            self.conn.execute(
                "UPDATE books SET has_cover = ?, last_modified = ? WHERE id = ?",
                (new, self._now(), book_id),
            )
            self._mark_dirty(book_id)
            self._commit()
            return True

    # -- Cover management (1.19; the approved C.3) --

    def set_cover(self, book_id: int, data: bytes | str | os.PathLike) -> bool:
        """Write the book's cover file and set ``has_cover``.

        ``data`` is the image bytes, or a path to read them from. The
        sniff-or-raise rule is ``add_book``'s: JPEG or PNG data is
        accepted, anything unparseable raises rather than being
        catalogued with ``has_cover=1``. The file is ALWAYS
        ``cover.jpg`` -- upstream Calibre only ever reads
        ``COVER_FILE_NAME`` (issue #10: a ``cover.png`` was invisible in
        the GUI, on devices, and in every cover query), so the validated
        bytes land there verbatim, PNG included (upstream's
        ``no_processing`` shape; its default path re-encodes PNG to JPEG
        through PIL, which no stdlib encoder can mirror -- the recorded
        §5 deviation). Readers sniff content over extension, so the GUI
        displays the stored bytes unchanged. A stale ``cover.png`` is
        removed so legacy pre-1.28.3 rows heal on their next write. The
        file lands only after the commit (deferred inside a
        :meth:`batch`), so a failed pass never catalogues a cover it did
        not keep. Returns True; use :meth:`remove_cover` to clear.
        """
        if data is None:
            raise TypeError(
                "set_cover(book_id, None) is not supported; use remove_cover()"
            )
        if isinstance(data, (str, os.PathLike)):
            with open(os.fspath(data), "rb") as f:
                data = f.read()
        data = bytes(data)
        if sniff_image_format(data) is None:
            raise ValueError(
                "Cover is neither JPEG nor PNG (sniff-or-raise: an "
                "unparseable cover must not be catalogued with has_cover=1)"
            )
        with self.batch():
            self._require_book(book_id)
            book_dir = self._book_dir_path(book_id)
            if book_dir is None:
                raise ValueError(f"Book {book_id} has no path to place a cover in")
            self.conn.execute(
                "UPDATE books SET has_cover = 1, last_modified = ? WHERE id = ?",
                (self._now(), book_id),
            )
            self._mark_dirty(book_id)

            def _place(book_dir=book_dir, data=data):
                os.makedirs(book_dir, exist_ok=True)
                _place_bytes(data, os.path.join(book_dir, "cover.jpg"))
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(book_dir, "cover.png"))

            self._pending_post_commit.append(("fs_op", _place))
        return True

    def remove_cover(self, book_id: int) -> bool:
        """Clear the cover: ``has_cover`` goes to 0 and both cover files
        (``cover.jpg``/``cover.png``) are removed after the commit.
        Returns True when the catalogued flag actually changed."""
        with self.batch():
            self._require_book(book_id)
            current = self.conn.execute(
                "SELECT has_cover FROM books WHERE id = ?", (book_id,)
            ).fetchone()["has_cover"]
            changed = bool(current)
            book_dir = self._book_dir_path(book_id)
            if changed:
                self.conn.execute(
                    "UPDATE books SET has_cover = 0, last_modified = ? WHERE id = ?",
                    (self._now(), book_id),
                )
                self._mark_dirty(book_id)

            def _remove(book_dir=book_dir):
                if book_dir is None:
                    return
                for name in ("cover.jpg", "cover.png"):
                    with contextlib.suppress(OSError):
                        os.unlink(os.path.join(book_dir, name))

            self._pending_post_commit.append(("fs_op", _remove))
        return changed

    # -- Trash lifecycle (1.20; the approved C.5) --

    # Upstream's trash categories: 'b' holds trashed book directories,
    # 'f' trashed formats. remove_book(delete_files="trash") writes 'b'.
    _TRASH_CATEGORIES = ("b", "f")
    _TRASH_DEFAULT_EXPIRY_SECONDS = 14 * 86400  # upstream defs.py default

    # -- Extra files: the book's data/ directory (1.25, Phase 17 item 16) --

    def add_data_file(
        self,
        book_id: int,
        relpath: str,
        data: bytes | str | os.PathLike,
        *,
        replace: bool = False,
        auto_rename: bool = False,
    ) -> str | None:
        """Write one extra file into the book's ``data/`` directory (upstream
        ``add_extra_files``), returning the relpath actually written.

        ``relpath`` is the forward-slash path under ``data/``; parent
        directories are created as needed. ``data`` is bytes or a source
        path (copied). Pure filesystem like the trash verbs -- no database
        rows exist for extra files and none are written, so no queues, no
        touching, and no batch interaction. When the target exists:
        ``replace`` overwrites, ``auto_rename`` writes beside it under
        ``merge conflict[N]/`` (upstream's layout), and neither set answers
        None. Unsafe relpaths (absolute, ``..``, empty components) raise
        ValueError -- the same guard the read side applies -- and a book
        with no on-disk directory raises too.
        """
        parts = self._safe_data_relpath(relpath)
        if parts is None:
            raise ValueError(f"Unsafe data-file path: {relpath!r}")
        data_dir = self._book_data_dir(book_id)
        if data_dir is None:
            # The book exists (or _book_data_dir raised); its data/ dir is
            # created on first write.
            brow = self.conn.execute(
                "SELECT path FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if brow is None:
                raise ValueError(f"Book {book_id} not found")
            if not brow["path"]:
                raise ValueError(f"Book {book_id} has no on-disk directory")
            data_dir = os.path.join(os.path.dirname(self.db_path), brow["path"], "data")
        dest = os.path.join(data_dir, *parts)
        if os.path.lexists(dest) and not replace:
            if not auto_rename:
                return None
            dirname, basename = os.path.split(dest)
            num = 0
            while True:
                conflict = "merge conflict" if num == 0 else f"merge conflict {num}"
                candidate = os.path.join(dirname, conflict, basename)
                if not os.path.lexists(candidate):
                    dest = candidate
                    break
                num += 1
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        # Write through a temp file + atomic replace: opening dest directly
        # truncated an existing file whenever the source read or the write
        # failed part way (upstream 9.17's add_extra_file fix).
        tmp = dest + ".cquarry-tmp"
        try:
            if isinstance(data, (str, os.PathLike)):
                with open(os.fspath(data), "rb") as fsrc, open(tmp, "wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst)
                    fdst.flush()
                    os.fsync(fdst.fileno())
                shutil.copystat(os.fspath(data), tmp)  # as copy2() did
            else:
                with open(tmp, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
            os.replace(tmp, dest)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        return os.path.relpath(dest, data_dir).replace(os.sep, "/")

    def _book_data_dir(self, book_id: int) -> str | None:
        """The book's ``data/`` directory, or None when there is no directory yet."""
        brow = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if brow is None:
            raise ValueError(f"Book {book_id} not found")
        if not brow["path"]:
            return None
        data_dir = os.path.join(os.path.dirname(self.db_path), brow["path"], "data")
        return data_dir if os.path.isdir(data_dir) else None

    @staticmethod
    def _safe_data_relpath(relpath: str) -> list[str] | None:
        """Split a ``data/`` relpath into components, None when unsafe.

        The write-side twin of the read-side guard (CalibreDB's
        ``_safe_data_relpath``): absolute spellings, empty components,
        ``.``, and ``..`` all refuse. Duplicated rather than imported so
        this module keeps its zero-imports-from-the-read-module property.
        """
        if not isinstance(relpath, str) or not relpath.strip():
            return None
        normalized = relpath.replace("\\", "/")
        if normalized.startswith("/"):
            return None
        parts = list(normalized.split("/"))
        if any(p in ("", ".", "..") for p in parts):
            return None
        return parts

    def rename_data_file(
        self, book_id: int, relpath: str, new_relpath: str, *, replace: bool = False
    ) -> bool:
        """Move one extra file within the book's ``data/`` directory
        (upstream ``rename_extra_file``). False when the source is absent or
        the target exists without ``replace``; unsafe paths raise ValueError
        (the shared guard).
        """
        src_parts = self._safe_data_relpath(relpath)
        dst_parts = self._safe_data_relpath(new_relpath)
        if src_parts is None:
            raise ValueError(f"Unsafe data-file path: {relpath!r}")
        if dst_parts is None:
            raise ValueError(f"Unsafe data-file path: {new_relpath!r}")
        data_dir = self._book_data_dir(book_id)
        if data_dir is None:
            return False
        src = os.path.join(data_dir, *src_parts)
        dest = os.path.join(data_dir, *dst_parts)
        if not os.path.isfile(src):
            return False
        if os.path.lexists(dest) and not replace:
            return False
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(src, dest)
        return True

    def remove_data_files(
        self, book_id: int, relpaths: list[str]
    ) -> dict[str, Exception | None]:
        """Delete extra files from the book's ``data/`` directory (upstream
        ``remove_extra_files``; permanently -- the recycle-bin mode is a GUI
        concept with no library-side form). Returns
        ``{relpath: None | the OSError}`` per requested path; unsafe paths
        raise ValueError before anything is removed.
        """
        results: dict[str, Exception | None] = {}
        parts_map: dict[str, list[str]] = {}
        data_dir = self._book_data_dir(book_id)
        for relpath in relpaths:
            parts = self._safe_data_relpath(relpath)
            if parts is None:
                raise ValueError(f"Unsafe data-file path: {relpath!r}")
            parts_map[relpath] = parts
            if data_dir is None:
                results[relpath] = FileNotFoundError(relpath)
        if data_dir is None:
            return results
        for relpath, parts in parts_map.items():
            path = os.path.join(data_dir, *parts)
            try:
                os.remove(path)
                results[relpath] = None
            except OSError as e:
                results[relpath] = e
        return results

    def _trash_root(self) -> str:
        return os.path.join(os.path.dirname(self.db_path), self._TRASH_DIR_NAME)

    def _trash_entries(self, category: str) -> list[tuple[str, float]]:
        """The ``<book_id>, mtime`` entries of one trash category."""
        base = os.path.join(self._trash_root(), category)
        out: list[tuple[str, float]] = []
        if not os.path.isdir(base):
            return out
        for name in sorted(os.listdir(base)):
            path = os.path.join(base, name)
            if os.path.isdir(path):
                try:
                    mtime = os.stat(path).st_mtime
                except OSError:
                    mtime = 0.0
                out.append((name, mtime))
        return out

    def list_trash(self) -> list[dict[str, Any]]:
        """Inventory the library's trash: one dict per entry.

        ``{category: "book" | "format", book_id, mtime, files}`` sorted by
        category then id -- the read that makes
        :meth:`expire_trash`/:meth:`empty_trash` reviewable before they
        run. Upstream's trash layout (``.caltrash/b/<id>/`` for books,
        ``.caltrash/f/<id>/`` for formats); a missing trash dir is an
        empty list."""
        out: list[dict[str, Any]] = []
        for category, label in zip(self._TRASH_CATEGORIES, ("book", "format")):
            base = os.path.join(self._trash_root(), category)
            for name, mtime in self._trash_entries(category):
                files: list[str] = []
                path = os.path.join(base, name)
                for root, _dirs, names in os.walk(path):
                    files.extend(names)
                out.append(
                    {
                        "category": label,
                        "book_id": int(name) if name.isdigit() else name,
                        "mtime": mtime,
                        "files": sorted(files),
                    }
                )
        return out

    def empty_trash(self) -> int:
        """Permanently delete everything in the library's trash.

        Upstream's ``clear_trash_dir``: the ``.caltrash`` directory is
        removed whole and recreated empty (``b/`` and ``f/``). This is the
        irreversible half of ``remove_book(delete_files="trash")`` --
        call :meth:`list_trash` first if review is wanted. Returns the
        number of trash entries removed."""
        root = self._trash_root()
        count = len(self._trash_entries("b")) + len(self._trash_entries("f"))
        existed = os.path.isdir(root)
        if existed:
            shutil.rmtree(root, ignore_errors=False)
            for category in self._TRASH_CATEGORIES:
                os.makedirs(os.path.join(root, category), exist_ok=True)
        return count

    def expire_trash(self, older_than: float | timedelta | None = None) -> int:
        """Delete trash entries older than ``older_than`` seconds.

        Mirrors upstream's ``expire_old_trash`` mtime rule: an entry goes
        when its modification time plus the age is past. The default is
        upstream's 14 days; a :class:`timedelta` is accepted; a value
        ``<= 0`` expires everything (that is :meth:`empty_trash`'s job,
        but honored here for parity). Returns the number of entries
        removed."""
        if older_than is None:
            age = float(self._TRASH_DEFAULT_EXPIRY_SECONDS)
        elif isinstance(older_than, timedelta):
            age = older_than.total_seconds()
        else:
            age = float(older_than)
        now = datetime.now(UTC).timestamp()
        removed = 0
        root = self._trash_root()
        for category in self._TRASH_CATEGORIES:
            base = os.path.join(root, category)
            for name, mtime in self._trash_entries(category):
                if age <= 0 or mtime + age <= now:
                    try:
                        shutil.rmtree(os.path.join(base, name))
                    except OSError:
                        continue  # a failed removal is not a removal
                    removed += 1
        if removed:
            # Recreate the emptied categories only when something actually
            # expired: expiring an empty trash must not materialize a
            # .caltrash tree in a library that never trashed anything.
            for category in self._TRASH_CATEGORIES:
                os.makedirs(os.path.join(root, category), exist_ok=True)
        return removed

    # -- Restore from trash (1.24; the Phase 14 opener) --

    # Upstream's reserved names inside a trashed book directory: every other
    # extension-bearing file is a format to re-register (backend.py
    # get_metadata_for_trash_book).
    _TRASH_RESERVED_NAMES = frozenset({"cover.jpg", "cover.png", "metadata.opf"})

    def _trash_entry_path(self, category: str, book_id: int) -> str:
        if category not in self._TRASH_CATEGORIES:
            raise ValueError(
                f"category must be 'b' (books) or 'f' (formats), got {category!r}"
            )
        return os.path.join(self._trash_root(), category, str(book_id))

    def copy_format_from_trash(self, book_id: int, fmt: str, dest: str) -> str:
        """Copy a trashed format file out of the trash to ``dest``.

        The rescue half of the format trash (upstream
        ``copy_format_from_trash``): no database involvement, the file just
        lands at ``dest`` (created, an existing file replaced) and its
        absolute path is returned. The trash entry stores files under their
        bare extension (``.caltrash/f/<book_id>/<fmt>``), so ``fmt`` is
        case-insensitive. Raises ValueError when the entry or the format
        file is missing."""
        fmt = (fmt or "").strip().upper()
        if not fmt:
            raise ValueError("Format must not be empty")
        src = os.path.join(self._trash_entry_path("f", book_id), fmt.lower())
        if not os.path.isfile(src):
            raise ValueError(f"No {fmt} format in the trash for book {book_id}")
        dest = os.path.abspath(os.path.expanduser(dest))
        parent = os.path.dirname(dest)
        if parent:
            os.makedirs(parent, exist_ok=True)
        shutil.copyfile(src, dest)
        return dest

    def copy_book_from_trash(self, book_id: int, dest: str) -> str:
        """Copy a trashed book directory out of the trash to ``dest``.

        The rescue half of the book trash (upstream
        ``copy_book_from_trash``): no database involvement, the whole entry
        (OPF sidecar, covers, format files) is copied to ``dest`` (created
        when missing, merged over an existing directory) and returned as an
        absolute path. Raises ValueError when the trash entry is missing."""
        src = self._trash_entry_path("b", book_id)
        if not os.path.isdir(src):
            raise ValueError(f"Book {book_id} is not in the trash")
        dest = os.path.abspath(os.path.expanduser(dest))
        os.makedirs(dest, exist_ok=True)
        shutil.copytree(src, dest, dirs_exist_ok=True)
        return dest

    def delete_trash_entry(self, book_id: int, category: str) -> bool:
        """Delete one trash entry outright. Returns True when removed.

        ``category`` is ``'b'`` for books, ``'f'`` for formats (upstream
        ``delete_trash_entry``). Irreversible -- call :meth:`list_trash`
        first if review is wanted. A missing entry is an honest False, and a
        library with no trash at all stays untouched (no tree is
        materialized)."""
        path = self._trash_entry_path(category, book_id)
        if not os.path.isdir(path):
            return False
        shutil.rmtree(path)
        return True

    def move_format_from_trash(self, book_id: int, fmt: str) -> bool:
        """Undelete one format from the trash into its book (upstream
        ``move_format_from_trash``). Returns True.

        The book must exist and have a path; the trashed file (stored under
        its bare extension) is re-registered in ``data`` under the book's
        shared filename stem -- the stem of its surviving formats, or the
        freshly computed ``Title - Author`` stem when none are left -- and
        the file is placed into the book directory only after the commit
        (deferred inside a :meth:`batch`). The restored format is queued for
        FTS re-extraction and a pages rescan (the :meth:`set_format`
        machinery), and the trash entry directory is removed once only its
        ``metadata.json`` bookkeeping file remains. Raises ValueError when
        the book, its path, or the trashed file is missing."""
        fmt = (fmt or "").strip().upper()
        if not fmt:
            raise ValueError("Format must not be empty")
        # ATTACH must precede the transaction (see _ensure_fts_attached):
        # set_format's queue write joins it.
        self._ensure_fts_attached()
        with self.batch():
            self._require_book(book_id)
            trash_dir = self._trash_entry_path("f", book_id)
            src = os.path.join(trash_dir, fmt.lower())
            if not os.path.isfile(src):
                raise ValueError(f"No {fmt} format in the trash for book {book_id}")
            with open(src, "rb") as f:
                data = f.read()
            # All of a book's formats share one filename stem (data.name);
            # a book with no formats left gets the add_book stem.
            row = self.conn.execute(
                "SELECT name FROM data WHERE book = ? AND name IS NOT NULL "
                "AND name != '' LIMIT 1",
                (book_id,),
            ).fetchone()
            if row is not None:
                stem = row["name"]
            else:
                brow = self.conn.execute(
                    "SELECT title FROM books WHERE id = ?", (book_id,)
                ).fetchone()
                stem = _construct_file_name(
                    brow["title"] or "",
                    self._first_author_name(book_id),
                    len(fmt) + 1,
                )
            book_dir = self._book_dir_path(book_id)
            if book_dir is None:
                raise ValueError(f"Book {book_id} has no path to place a format in")
            dest = os.path.join(book_dir, f"{stem}.{fmt.lower()}")
            self.set_format(book_id, fmt, stem, len(data))

            def _place(dest=dest, data=data):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                _place_bytes(data, dest)

            self._pending_post_commit.append(("fs_op", _place))

            def _clean_entry(trash_dir=trash_dir, consumed=src):
                # The trashed file was copied, not moved (the placement is
                # commit-deferred), so the restore consumes it here; the
                # entry goes once only metadata.json (or nothing) remains,
                # upstream's remove_trash_formats_dir_if_empty rule.
                with contextlib.suppress(OSError):
                    os.unlink(consumed)
                with contextlib.suppress(OSError):
                    if len(os.listdir(trash_dir)) <= 1:
                        shutil.rmtree(trash_dir)

            self._pending_post_commit.append(("fs_op", _clean_entry))
        return True

    def move_book_from_trash(self, book_id: int) -> None:
        """Undelete a whole book from the trash (upstream
        ``move_book_from_trash``).

        The book id must NOT exist in the database; the trash entry's
        sidecar ``metadata.opf`` (Calibre's own backup, written into the
        directory before the trash move) is parsed to rebuild the row:
        title and title sort, authors (the OPF's ``author_sort`` stored
        verbatim over the recomputed one), tags, identifiers (the uuid
        scheme becomes the preserved per-book ``uuid``), comments,
        publisher, languages, pubdate, timestamp, series + index, and
        rating. Every other extension-bearing file in the entry is
        re-registered in ``data`` under its stored stem and queued for FTS
        re-extraction; a cover file sets ``has_cover``. The directory moves
        back to its ``Author/Title (id)`` place only after the rows COMMIT
        (deferred inside a :meth:`batch`), and the OPF-resync queue entry
        has Calibre regenerate a fresh sidecar on next start.

        Custom-column values, annotations, and plugin data are NOT restored:
        the sidecar OPF carries only the core metadata (annotation writes
        are a recorded decline). Raises ValueError when the id is live, the
        trash entry is missing, or the entry carries no ``metadata.opf``.
        """
        # ATTACH must precede the transaction (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self.batch():
            if (
                self.conn.execute(
                    "SELECT 1 FROM books WHERE id = ?", (book_id,)
                ).fetchone()
                is not None
            ):
                raise ValueError(f"A book with the id {book_id} already exists")
            trash_dir = self._trash_entry_path("b", book_id)
            if not os.path.isdir(trash_dir):
                raise ValueError(f"Book {book_id} is not in the trash")
            opf_path = os.path.join(trash_dir, "metadata.opf")
            if not os.path.isfile(opf_path):
                raise ValueError(
                    f"Book {book_id}'s trash entry has no metadata.opf; the row "
                    "cannot be rebuilt (Calibre writes the sidecar OPF into "
                    "directories it manages; a book trashed before Calibre "
                    "ever saw it has none)"
                )
            meta = _read_trash_opf(opf_path)
            title = meta["title"] or "Unknown"
            authors: list[str] = meta["authors"]
            first_author = authors[0] if authors else ""
            # The entry dir carries the original id, so the recomputed
            # layout is the layout it left with.
            rel_path = _construct_path_name(book_id, title, first_author)
            self.conn.execute(
                "INSERT INTO books (id, title, author_sort, series_index, "
                "pubdate, timestamp, path, last_modified) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    book_id,
                    title,
                    meta["author_sort"] or "",
                    meta["series_index"] if meta["series_index"] is not None else 1.0,
                    _normalize_pubdate(meta["pubdate"]),
                    _normalize_pubdate(meta["timestamp"]),
                    rel_path,
                    self._now(),
                ),
            )
            # books_insert_trg filled sort/uuid from the title; the OPF's
            # stored values are the trash-time truth and win.
            self.conn.execute(
                "UPDATE books SET sort = ? WHERE id = ?",
                (meta["title_sort"] or title_sort(title), book_id),
            )
            if meta["uuid"]:
                self.conn.execute(
                    "UPDATE books SET uuid = ? WHERE id = ?", (meta["uuid"], book_id)
                )
            if authors:
                self.set_authors(book_id, authors)
                if meta["author_sort"]:
                    # set_authors recomputes from the authors' sort columns;
                    # a fresh author row defaults to the display name, so the
                    # OPF's stored sort is applied verbatim over it.
                    self.conn.execute(
                        "UPDATE books SET author_sort = ? WHERE id = ?",
                        (meta["author_sort"], book_id),
                    )
            for tag in meta["tags"]:
                self.add_tag(book_id, tag)
            if meta["publisher"]:
                self.set_publisher(book_id, meta["publisher"])
            if meta["languages"]:
                self.set_languages(book_id, meta["languages"])
            if meta["identifiers"]:
                self.set_identifiers(book_id, meta["identifiers"])
            if meta["comments"]:
                self.set_comments(book_id, meta["comments"])
            if meta["series"]:
                self.set_series(book_id, meta["series"], meta["series_index"])
            if meta["rating"]:
                # The OPF carries the internal 0-10 value; set_rating takes
                # stars and stores it back verbatim.
                self.set_rating(book_id, meta["rating"] / 2)
            for name in sorted(os.listdir(trash_dir)):
                path = os.path.join(trash_dir, name)
                if name in self._TRASH_RESERVED_NAMES or not os.path.isfile(path):
                    continue
                stem, dot_ext = os.path.splitext(name)
                ext = dot_ext[1:]
                if not ext:
                    continue
                self.conn.execute(
                    "INSERT INTO data (book, format, uncompressed_size, name) "
                    "VALUES (?, ?, ?, ?)",
                    (book_id, ext.upper(), os.path.getsize(path), stem),
                )
                self._mark_fts_dirty(book_id, ext.upper())
            if any(
                os.path.isfile(os.path.join(trash_dir, cover))
                for cover in ("cover.jpg", "cover.png")
            ):
                self.conn.execute(
                    "UPDATE books SET has_cover = 1 WHERE id = ?", (book_id,)
                )
            self._touch_book(book_id)
            # The setters above may have re-laid books.path (a piped or
            # path-changing creator normalization in set_authors queues a
            # relayout); the directory must land at the COMMITTED path,
            # not the pre-setter guess computed from the raw OPF creator
            # (issue #16, path C).
            final_rel = (
                self.conn.execute(
                    "SELECT path FROM books WHERE id = ?", (book_id,)
                ).fetchone()["path"]
                or rel_path
            )
            book_dir = os.path.join(os.path.dirname(self.db_path), final_rel)

            def _move_back(trash_dir=trash_dir, book_dir=book_dir):
                # Idempotent on a retried flush like every queued verb: a
                # source that is already gone means this move ran in the
                # failed pass, and re-running it here would rmtree the
                # restored, committed book's directory (a retried flush
                # reaches this closure from a bare setter's whole-queue
                # flush too). The stale-orphan sweep below only runs when
                # there is something real to move.
                if not os.path.isdir(trash_dir):
                    return
                os.makedirs(os.path.dirname(book_dir), exist_ok=True)
                if os.path.exists(book_dir):
                    # ids are unique in paths, so a live book cannot own
                    # this directory; it is a stale orphan, same rule as
                    # _apply_relayout.
                    shutil.rmtree(book_dir)
                shutil.move(trash_dir, book_dir)

            self._pending_post_commit.append(("fs_op", _move_back))

    # -- Original-format save/restore (1.19; the approved C.8) --

    def save_original_format(self, book_id: int, fmt: str) -> bool:
        """Save a copy of the format as ``ORIGINAL_<FMT>`` (upstream
        cache.py:1581), overwriting any previously saved original.

        The undo-able repair primitive: call before swapping a repaired
        file into place, and :meth:`restore_original_format` can put the
        bytes back. The copy is a real ``data`` row plus a
        ``<stem>.original_<ext>`` file beside the original, so Calibre sees
        it exactly as it sees one of its own. Returns True when saved,
        False when the book has no such format (or its file is missing on
        disk). Raises ValueError when ``fmt`` is itself an ORIGINAL
        format."""
        fmt = (fmt or "").strip().upper()
        if not fmt:
            raise ValueError("Format must not be empty")
        if "ORIGINAL" in fmt:
            raise ValueError("Cannot save an original of an original format")
        # Attach before the batch opens so the nested add_format/set_format
        # can always queue (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self.batch():
            self._require_book(book_id)
            src = self.conn.execute(
                "SELECT id, name, uncompressed_size FROM data "
                "WHERE book = ? AND upper(format) = ?",
                (book_id, fmt),
            ).fetchone()
            if src is None:
                return False
            book_dir = self._book_dir_path(book_id)
            if book_dir is None:
                return False
            src_path = os.path.join(book_dir, f"{src['name']}.{fmt.lower()}")
            if not os.path.isfile(src_path):
                return False
            with open(src_path, "rb") as f:
                data = f.read()
            nfmt = "ORIGINAL_" + fmt
            orig = self.conn.execute(
                "SELECT id, name FROM data WHERE book = ? AND upper(format) = ?",
                (book_id, nfmt),
            ).fetchone()
            if orig is None:
                self.add_format(book_id, nfmt, src["name"], len(data))
            else:
                self.set_format(book_id, nfmt, src["name"], len(data))
                old_stem = orig["name"]
                old_name = src["name"]

                def _sweep_old_stem(
                    book_dir=book_dir, old_stem=old_stem, old_name=old_name, nfmt=nfmt
                ):
                    if old_stem != old_name:
                        with contextlib.suppress(OSError):
                            os.unlink(
                                os.path.join(book_dir, f"{old_stem}.{nfmt.lower()}")
                            )

                self._pending_post_commit.append(("fs_op", _sweep_old_stem))
            dest = os.path.join(book_dir, f"{src['name']}.{nfmt.lower()}")

            def _place_copy(dest=dest, data=data):
                _place_bytes(data, dest)

            self._pending_post_commit.append(("fs_op", _place_copy))
        return True

    def restore_original_format(self, book_id: int, original_fmt: str) -> bool:
        """Restore the format from a previously saved ``ORIGINAL_<FMT>``,
        removing the original afterwards (upstream cache.py:1595).

        The ORIGINAL file's bytes become the target format's file (its
        ``data`` row keeps the target's filename stem), and the ORIGINAL
        row and file are removed. Returns True on success, False when no
        accessible ORIGINAL row/file exists. The restored format is queued
        for FTS re-extraction and a pages rescan (the same machinery a
        :meth:`set_format` repair uses)."""
        nfmt = (original_fmt or "").strip().upper()
        if not nfmt.startswith("ORIGINAL_") or len(nfmt) <= len("ORIGINAL_"):
            raise ValueError(f"Expected an ORIGINAL_<FMT> format, got {original_fmt!r}")
        fmt = nfmt[len("ORIGINAL_") :]
        # Attach before the batch opens so the restored format can always
        # be queued (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self.batch():
            self._require_book(book_id)
            orig = self.conn.execute(
                "SELECT id, name FROM data WHERE book = ? AND upper(format) = ?",
                (book_id, nfmt),
            ).fetchone()
            if orig is None:
                return False
            book_dir = self._book_dir_path(book_id)
            if book_dir is None:
                return False
            orig_path = os.path.join(book_dir, f"{orig['name']}.{nfmt.lower()}")
            if not os.path.isfile(orig_path):
                return False
            with open(orig_path, "rb") as f:
                data = f.read()
            target = self.conn.execute(
                "SELECT id, name FROM data WHERE book = ? AND upper(format) = ?",
                (book_id, fmt),
            ).fetchone()
            if target is None:
                self.add_format(book_id, fmt, orig["name"], len(data))
                dest_stem = orig["name"]
            else:
                self.set_format(book_id, fmt, target["name"], len(data))
                dest_stem = target["name"]
            # The bytes on disk changed even when the row was already
            # correct (an honest set_format no-op): queue re-extraction
            # unconditionally -- INSERT OR IGNORE dedupes when the row
            # change already queued it.
            self._mark_fts_dirty(book_id, fmt)
            dest = os.path.join(book_dir, f"{dest_stem}.{fmt.lower()}")

            def _swap(dest=dest, data=data, orig_path=orig_path):
                _place_bytes(data, dest)
                with contextlib.suppress(OSError):
                    os.unlink(orig_path)

            self._pending_post_commit.append(("fs_op", _swap))
            # The ORIGINAL row and its FTS queue entry do not survive a
            # restore (remove_format clears the queue entry).
            self.remove_format(book_id, nfmt)
        return True

    # -- Book creation (Phase 10) --

    def add_book(
        self,
        title: str,
        authors: list[str],
        *,
        formats: list[str | os.PathLike] | None = None,
        cover: str | os.PathLike | bytes | None = None,
        identifiers: dict[str, str] | None = None,
        language: str | None = None,
        pubdate: str | date | datetime | None = None,
        publisher: str | None = None,
        dry_run: bool = False,
    ) -> int | dict[str, Any]:
        """Create a book row with triggers intact and return the new id.

        The creation path the automated phase-2 import stands on. Mirrors
        Calibre's own add sequence: insert ``(title, series_index,
        author_sort)`` FIRST and let ``books_insert_trg`` fill ``sort`` and
        ``uuid``; id from ``lastrowid``; the ``Author/Title (id)`` directory
        and format files (``Title - Author.ext``, truthful ``data`` sizes)
        written after. Everything lands in ONE ``batch()``: a failure rolls
        the SQL back and the tracked directory is removed, so a failed add
        leaves zero rows, zero links, and no directory. ``_touch_book()``
        queues the id so Calibre generates the sidecar ``.opf`` on next
        startup; no ``metadata.opf`` is written here.

        Seeds, all optional: format FILES copied into the book directory
        (``data`` rows follow, one per file, type taken from the file
        extension), a cover (path or bytes; JPEG/PNG only, sniff-or-raise:
        an unparseable cover raises rather than being catalogued with
        ``has_cover=1``; the file is ALWAYS ``cover.jpg`` -- upstream
        reads only ``COVER_FILE_NAME``, so PNG source data is stored
        verbatim inside it, never as ``cover.png``, issue #10),
        ``identifiers`` (types normalized like
        ``set_identifier``), one ``language`` (canonicalized through the
        search engine's map, ``English`` -> ``eng``; unknown names pass
        through verbatim, exactly like ``set_languages``), ``pubdate``, and
        a ``publisher``.
        No tags, series, ratings, comments, or custom columns at creation:
        phase 2 clears/sets those itself and phase 3 curates. An empty or
        blank title becomes ``Unknown`` (Calibre parity); an EMPTY author
        list is legal and leaves the book with no author links, exactly
        what ``find_authorless`` expects (the path component falls back to
        ``Unknown``).

        With ``dry_run=True`` nothing is written: the computed plan is
        returned instead, with the id predicted from ``sqlite_sequence``
        (labeled ``predicted_id``) and the row that would be inserted.

        Copy only by design: sources are never moved or deleted; queue
        hygiene is the runner's post-success policy.
        """
        title = (title or "").strip() or "Unknown"
        cleaned_authors: list[str] = []
        for name in authors or []:
            # Display-normalized like set_authors (1.27, upstream's
            # authors-only write adapter): pipes become commas before any
            # resolution, dedupe, or path construction.
            cleaned = name.strip().replace("|", ",")
            if cleaned and not any(
                cleaned.lower() == existing.lower() for existing in cleaned_authors
            ):
                cleaned_authors.append(cleaned)
        first_author = cleaned_authors[0] if cleaned_authors else ""
        author_sort = " & ".join(
            sort for _name, sort, _new in self._author_sort_keys(cleaned_authors)
        )

        fmt_entries: list[tuple[str, str, str, int]] = []
        seen_fmts: set[str] = set()
        for raw in formats or []:
            src = os.path.abspath(os.fspath(raw))
            if not os.path.isfile(src):
                raise FileNotFoundError(f"Format file not found: {src}")
            ext = os.path.splitext(src)[1][1:]
            fmt = ext.upper()
            if not fmt:
                raise ValueError(f"Format file has no extension: {src!r}")
            if fmt in seen_fmts:
                raise ValueError(f"Duplicate format seed: {fmt}")
            seen_fmts.add(fmt)
            fmt_entries.append((fmt, src, ext, os.path.getsize(src)))
        # The 'never imported twice' invariant: a byte-identical re-import
        # of a file the library already catalogues raises before anything
        # is written (dry runs included).
        self._reject_catalogued_duplicates(fmt_entries)

        cover_data: bytes | None = None
        cover_ext: str | None = None
        if cover is not None:
            if isinstance(cover, (bytes, bytearray)):
                cover_data = bytes(cover)
            else:
                cover_path = os.fspath(cover)
                if not os.path.isfile(cover_path):
                    raise FileNotFoundError(f"Cover file not found: {cover_path}")
                with open(cover_path, "rb") as f:
                    cover_data = f.read()
            cover_ext = sniff_image_format(cover_data)
            if cover_ext is None:
                raise ValueError(
                    "Cover is neither JPEG nor PNG (sniff-or-raise: an "
                    "unparseable cover must not be catalogued with has_cover=1)"
                )

        clean_identifiers: dict[str, str] = {}
        for id_type, val in (identifiers or {}).items():
            id_type = id_type.strip().lower()
            if not id_type:
                raise ValueError("Identifier type must not be empty")
            if not str(val).strip():
                raise ValueError(
                    f"Identifier value for {id_type!r} must not be empty "
                    "(set_identifier deletes; add_book has nothing to delete)"
                )
            clean_identifiers[id_type] = str(val).strip()

        clean_language: str | None = None
        if language is not None:
            from .search import canonical_language

            clean_language = canonical_language(str(language).strip())

        clean_publisher = (publisher or "").strip() or None
        pubdate_text = _normalize_pubdate(pubdate)

        if dry_run:
            return self._add_book_plan(
                title,
                cleaned_authors,
                author_sort,
                first_author,
                fmt_entries,
                cover_ext,
                clean_identifiers,
                clean_language,
                clean_publisher,
                pubdate_text,
            )

        book_dir: str | None = None
        # Attach before the batch opens so the seeded formats can be queued
        # for extraction (see _ensure_fts_attached).
        self._ensure_fts_attached()
        try:
            with self.batch():
                # Insert FIRST, id from lastrowid (books_insert_trg fills
                # sort/uuid; the caller never passes either); path written
                # after, now that the id exists.
                cur = self.conn.execute(
                    "INSERT INTO books (title, series_index, author_sort) "
                    "VALUES (?, ?, ?)",
                    (title, 1.0, author_sort),
                )
                book_id = cur.lastrowid
                rel_path = _construct_path_name(book_id, title, first_author)
                self.conn.execute(
                    "UPDATE books SET path = ? WHERE id = ?", (rel_path, book_id)
                )
                self.conn.execute(
                    "UPDATE books SET pubdate = ? WHERE id = ?",
                    (pubdate_text, book_id),
                )
                # The directory name carries the fresh id, so it cannot
                # belong to any live book; a leftover orphan from a crashed
                # prior attempt is absorbed (and removed wholesale if this
                # attempt fails).
                book_dir = os.path.join(os.path.dirname(self.db_path), rel_path)
                os.makedirs(book_dir, exist_ok=True)
                # Batch-scoped compensation: the outermost batch's failed
                # exit removes every directory created inside the pass
                # (always registered: add_book only ever runs inside its
                # own batch()).
                self._batch_dirs.append(book_dir)
                for fmt, src, ext, _size in fmt_entries:
                    stem = _construct_file_name(title, first_author, len(ext) + 1)
                    placed = _place_stream(
                        src, os.path.join(book_dir, f"{stem}.{ext.lower()}")
                    )
                    self.conn.execute(
                        "INSERT INTO data (book, format, uncompressed_size, name) "
                        "VALUES (?, ?, ?, ?)",
                        (book_id, fmt, placed, stem),
                    )
                    # Issue #26: fold this row into the duplicate-check
                    # snapshot so the NEXT add_book probe sees it without a
                    # rebuild (the bulk path's whole point). A rolled-back
                    # pass invalidates the map at the batch exit, so no
                    # phantom entry survives a failure.
                    if self._dup_map is not None:
                        self._dup_map.setdefault((fmt.upper(), placed), []).append(
                            (book_id, stem)
                        )
                    # Upstream's own add path queues every data INSERT for
                    # extraction (the TEMP triggers); so does ours -- a new
                    # book's formats are indexed and page-counted like any
                    # repaired format. The queue write joins the batch, so
                    # a rollback undoes it.
                    self._mark_fts_dirty(book_id, fmt)
                if cover_data is not None and cover_ext is not None:
                    # Always cover.jpg (upstream's COVER_FILE_NAME); the
                    # sniffed extension only validated the bytes (issue #10).
                    _place_bytes(cover_data, os.path.join(book_dir, "cover.jpg"))
                    self.conn.execute(
                        "UPDATE books SET has_cover = 1 WHERE id = ?", (book_id,)
                    )
                # The setters reuse their tested link/sort/prune logic; inside
                # this batch their per-call control is a savepoint release.
                if cleaned_authors:
                    self.set_authors(book_id, cleaned_authors)
                if clean_publisher:
                    self.set_publisher(book_id, clean_publisher)
                if clean_language:
                    self.set_languages(book_id, clean_language)
                if clean_identifiers:
                    self.set_identifiers(book_id, clean_identifiers)
                self._touch_book(book_id)
                # Issue #26: this verb's own writes are now accounted for;
                # the drift net must not count them as unhooked mutations.
                self._dup_map_sync()
            return book_id
        except BaseException:
            # Failure compensation for the filesystem half: the SQL undoes
            # itself via the batch above; the created directory goes too.
            if book_dir is not None:
                shutil.rmtree(book_dir, ignore_errors=True)
            raise

    def _dup_candidates(self, fmt: str, size: int) -> list[tuple[int, str]]:
        """The ``(book_id, name)`` candidates for one (format-upper, size)
        probe, from the issue-#26 snapshot map: built once, maintained by
        the bulk path's own inserts, rebuilt whenever the drift net smells
        an unhooked mutation (this connection's other writes via
        ``total_changes``, another process's committed writes via
        ``PRAGMA data_version``). The build is a stable-read loop (review
        pass): the baseline records the data_version read BEFORE the
        snapshot SELECT, and a commit racing between the two forces a
        rebuild, so the snapshot can never adopt a baseline newer than
        the rows it holds."""
        while True:
            dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
            if (
                self._dup_map is not None
                and self.conn.total_changes == self._dup_map_tc
                and dv == self._dup_map_dv
            ):
                break
            m: dict[tuple[str, int], list[tuple[int, str]]] = {}
            for r in self.conn.execute(
                "SELECT book, format, uncompressed_size, name FROM data "
                "WHERE name IS NOT NULL AND name != '' AND format IS NOT NULL"
            ):
                if not r[1]:
                    continue  # a NULL/empty format matches nothing, skip
                m.setdefault((r[1].upper(), r[2]), []).append((r[0], r[3]))
            dv_after = self.conn.execute("PRAGMA data_version").fetchone()[0]
            if dv_after != dv:
                # An external commit raced the snapshot: rebuild around it.
                continue
            self._dup_map = m
            self._dup_map_tc = self.conn.total_changes
            self._dup_map_dv = dv_after
            break
        return self._dup_map.get((fmt.upper(), size), [])

    def _dup_map_sync(self) -> None:
        """Re-baseline the drift net after this verb's OWN writes (the
        add_book hook): everything the verb changed is accounted for, so
        the next probe must not rebuild. No-op when no map is held."""
        if self._dup_map is not None:
            self._dup_map_tc = self.conn.total_changes
            self._dup_map_dv = self.conn.execute("PRAGMA data_version").fetchone()[0]

    def _reject_catalogued_duplicates(
        self, fmt_entries: list[tuple[str, str, str, int]]
    ) -> None:
        """Refuse a byte-identical re-import (the CQ Phase 18 carve-out).

        Any catalogued ``data`` row with the same format and byte size is a
        candidate; identical CONTENT raises, so a file that already lives in
        the library can never be added twice. Candidates come from the
        issue-#26 snapshot map (one query per writer, not one scan per
        input file -- Calibre's real schema carries no index on ``data``);
        byte comparison stays conclusive. Content-agnostic duplicate
        SCREENING (metadata-based, fuzzier) stays a frontend concern.
        """
        root = os.path.dirname(self.db_path)
        for fmt, src, _ext, size in fmt_entries:
            for book, name in self._dup_candidates(fmt, size):
                path = self.conn.execute(
                    "SELECT path FROM books WHERE id = ?", (book,)
                ).fetchone()
                if not path or not path[0] or not name:
                    continue
                existing = os.path.join(root, path[0], name + "." + fmt.lower())
                if os.path.isfile(existing) and filecmp.cmp(
                    src, existing, shallow=False
                ):
                    raise ValueError(
                        f"Refusing to import a duplicate: this file is already "
                        f"catalogued as book {book}'s {fmt} "
                        "(byte-identical re-import)"
                    )

    def copy_book_from_library(
        self,
        src_db: CalibreDB,
        book_id: int,
        *,
        preserve_timestamp: bool = True,
    ) -> int:
        """Copy one book from another library into this one (upstream
        ``copy_one_book``, copy_to_library.py:77, the blessed composition of
        sanctioned reads and writes).

        Carried over: title (and its stored sort), authors (with each
        author's stored per-author sort key, then the book-level
        ``author_sort`` verbatim), the format FILES (verified source paths
        copied through :meth:`add_book`'s seed path, so ``data`` rows and
        the FTS/pages queues fill in), the cover bytes, tags, series +
        index, publisher, rating, languages, identifiers, comments,
        ``pubdate``, and -- ``preserve_timestamp`` (upstream
        ``preserve_date``) -- the addition timestamp. The source cover is
        read through :meth:`cquarry.db.CalibreDB.get_cover_bytes`, so since
        1.28.3 it is ``cover.jpg`` only (issue #10; upstream's
        ``copy_one_book`` reads ``COVER_FILE_NAME`` too): a legacy png-only
        source book copies WITHOUT a cover and ``has_cover=0`` -- heal the
        source first (one ``set_cover`` call) if the art should ride along.
        NOT carried, each for
        a recorded reason: annotations (the postprocess decline), ``data/``
        extras (outside the copy's scope), plugin data and conversion
        options (the conversion overrides DO ride along through
        :meth:`set_conversion_options`; plugin data stays put, exactly like
        upstream's copy), custom columns (the source OPF carries none of them;
        ``move_book_from_trash``'s rule), and the uuid (always fresh, like
        upstream's ``preserve_uuid=False`` default).

        The whole copy is ONE ``batch()`` on this library: any failure --
        including a missing source format file -- rolls everything back and
        leaves zero rows and no directory. Duplicate policy stays with the
        frontend (upstream's ``duplicate_action``): this is the plain add
        path, and a byte-identical re-import raises through
        :meth:`add_book`'s invariant. Returns the new book id; unknown
        source books raise ValueError.
        """
        row = src_db.get_book(book_id, include_comments=True)
        if row is None:
            raise ValueError(f"Book {book_id} not found in the source library")
        formats = [
            src_db.get_format_path(book_id, fmt) for fmt in src_db.get_formats(book_id)
        ]
        cover = src_db.get_cover_bytes(book_id)
        authors: list[str] = row["authors"] or []
        author_sorts: list[str] = row.get("author_sorts") or []
        with self.batch():
            new_id = self.add_book(
                row["title"],
                authors,
                formats=formats,
                cover=cover,
                identifiers=dict(row["identifiers"] or {}),
                publisher=row["publisher"] or None,
                pubdate=row["pubdate"] or None,
            )
            for tag in row["tags"] or []:
                self.add_tag(new_id, tag)
            if row["series"]:
                # Verbatim index (upstream carries mi.series_index as-is):
                # a legitimate 0.0 must not be coerced to 1.0.
                index = row["series_index"] if row["series_index"] is not None else 1.0
                self.set_series(new_id, row["series"], index)
            if row["rating"]:
                self.set_rating(new_id, row["rating"] / 2.0)
            if row["languages"]:
                self.set_languages(new_id, list(row["languages"]))
            if row.get("comments"):
                self.set_comments(new_id, row["comments"])
            # Per-author sort keys first (they feed the recomputation), then
            # the book-level sort verbatim, so a hand-tuned override
            # survives the copy exactly as it reads in the source.
            for name, stored in zip(authors, author_sorts):
                if stored and stored != name:
                    # update_books=False, upstream's postprocess_copy: the
                    # sort ROW is set but existing destination books keep
                    # their author_sort (only the new book reflects it).
                    self.set_author_sort_name(name, stored, update_books=False)
            if row["author_sort"]:
                self.set_author_sort(new_id, row["author_sort"])
            if row["title_sort"] and row["title_sort"] != row["title"]:
                self.set_title_sort(new_id, row["title_sort"])
            # Upstream stamps now() when not preserving; an empty source
            # timestamp gets the same treatment either way.
            if preserve_timestamp and row["timestamp"]:
                self.set_timestamp(new_id, row["timestamp"])
            else:
                self.set_timestamp(new_id, datetime.now(UTC))
            # The postprocess half of copy_one_book: conversion overrides
            # ride the blob writer verbatim (upstream copies them the same
            # way; plugin data it does not copy, and neither do we). The
            # source blob arrives FRAMED (upstream's stored shape), so the
            # inner payload is unwrapped before the writer re-frames it.
            for profile in src_db.get_conversion_profiles(book_id):
                blob = profile.get("data")
                if isinstance(blob, (bytes, bytearray)) and blob:
                    self.set_conversion_options(
                        new_id,
                        _unframe_conversion_blob(bytes(blob)),
                        fmt=profile.get("format") or "PIPE",
                    )
        return new_id

    def _author_sort_keys(self, names: list[str]) -> list[tuple[str, str, bool]]:
        """Resolve author names to (name, sort, is_new) without writing.

        Existing rows keep their hand-tuned ``sort``; new ones default it
        to the display name, Calibre's starting point. Resolution matches
        ``_resolve_or_create``, so an existing piped row is reported as
        ``new: False`` with its stored sort instead of a phantom new
        author (issue #5); the display-default sort for genuinely new
        authors predates this and is the plan's documented shape.
        """
        resolved: list[tuple[str, str, bool]] = []
        for name in names:
            row = self._author_row_for_name(name)
            if row is None:
                resolved.append((name, name, True))
            else:
                resolved.append((name, row["sort"] or name, False))
        return resolved

    def _add_book_plan(
        self,
        title: str,
        authors: list[str],
        author_sort: str,
        first_author: str,
        fmt_entries: list[tuple[str, str, str, int]],
        cover_ext: str | None,
        identifiers: dict[str, str],
        language: str | None,
        publisher: str | None,
        pubdate_text: str,
    ) -> dict[str, Any]:
        """The ``dry_run=True`` plan: predicted id/path, filenames, row diff."""
        try:
            seq = self.conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = ?", ("books",)
            ).fetchone()
            predicted_id = (seq["seq"] if seq else 0) + 1
        except sqlite3.OperationalError:
            # No sqlite_sequence (no AUTOINCREMENT): max-id fallback.
            predicted_id = self.conn.execute(
                "SELECT IFNULL(MAX(id), 0) + 1 AS nxt FROM books"
            ).fetchone()["nxt"]
        return {
            "dry_run": True,
            "predicted_id": predicted_id,
            "books_row": {
                "title": title,
                "sort": title_sort(title),
                "author_sort": author_sort,
                "series_index": 1.0,
                "pubdate": pubdate_text,
                "path": _construct_path_name(predicted_id, title, first_author),
            },
            "authors": [
                {"name": name, "sort": sort, "new": is_new}
                for name, sort, is_new in self._author_sort_keys(authors)
            ],
            "publisher": publisher,
            "language": language,
            "identifiers": dict(identifiers),
            "formats": [
                {
                    "format": fmt,
                    "filename": f"{_construct_file_name(title, first_author, len(ext) + 1)}.{ext.lower()}",
                    "size": size,
                    "source": src,
                }
                for fmt, src, ext, size in fmt_entries
            ],
            "cover": "cover.jpg" if cover_ext else None,
            "author_sort_computed": author_sort,
        }

    # -- Custom-column schema management (1.20; the approved C.7) --

    # Upstream library/custom_columns.py CUSTOM_DATA_TYPES; the storage
    # mapping is create_custom_column's (backend.py:1384).
    _CUSTOM_DATA_TYPES = frozenset(
        {
            "rating",
            "text",
            "comments",
            "datetime",
            "int",
            "float",
            "bool",
            "series",
            "composite",
            "enumeration",
        }
    )
    # Datatypes stored directly (Pattern B); the rest are normalized
    # (Pattern A: value table + link table).
    _CUSTOM_DIRECT_TYPES = frozenset(
        {"datetime", "comments", "int", "bool", "float", "composite"}
    )
    _CUSTOM_DDL_TYPES = {
        "rating": "INT",
        "int": "INT",
        "text": "TEXT",
        "comments": "TEXT",
        "series": "TEXT",
        "composite": "TEXT",
        "enumeration": "TEXT",
        "float": "REAL",
        "datetime": "timestamp",
        "bool": "BOOL",
    }

    def create_custom_column(
        self,
        label: str,
        name: str,
        datatype: str,
        *,
        is_multiple: bool = False,
        editable: bool = True,
        display: dict[str, Any] | None = None,
    ) -> int:
        """Create a custom column and return its column number.

        Mirrors upstream's ``create_custom_column`` (backend.py:1384)
        DDL-for-DDL: the ``custom_columns`` row, the storage tables (value
        table + link table for the normalized datatypes
        text/enumeration/series/rating; a direct table for
        int/float/bool/datetime/comments/composite), the fkc guard
        triggers, the series ``extra`` index column, and the
        ``tag_browser_*`` views (including the ``filtered_`` one, whose
        ``books_list_filter()`` only evaluates inside Calibre -- views are
        lazy, so creating it is safe and keeps the schema faithful).
        Label rules are upstream's: lowercase letters/digits/underscores,
        starting with a letter. ``is_multiple`` only applies to text (and
        composite). Also sets Calibre's
        ``update_all_last_mod_dates_on_start`` pref, exactly like upstream,
        so the next Calibre start refreshes every book's metadata. Once
        created, the standard write/read surface
        (:meth:`set_custom_column`, :meth:`load_custom_column
        <cquarry.db.CalibreDB.load_custom_column>`, the ``#label`` search
        locations) picks the column up automatically; a long-lived
        :class:`cquarry.db.CalibreDB` reader must ``refresh()`` to see it.
        """
        label = (label or "").strip()
        if not label:
            raise ValueError("No label was provided")
        if (
            re.match(r"^\w*$", label) is None
            or not label[0].isalpha()
            or label.lower() != label
        ):
            raise ValueError(
                "The label must contain only lower case letters, digits "
                "and underscores, and start with a letter"
            )
        datatype = (datatype or "").strip().lower()
        if datatype not in self._CUSTOM_DATA_TYPES:
            raise ValueError(f"{datatype!r} is not a supported data type")
        display = display if display is not None else {}
        if self.conn.execute(
            "SELECT 1 FROM custom_columns WHERE label = ?", (label,)
        ).fetchone():
            raise ValueError(f"A custom column with label {label!r} already exists")
        required = {"editable", "display", "normalized"}
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(custom_columns)")}
        if not required.issubset(cols):
            raise ValueError(
                "The custom_columns table predates the editable/display/"
                "normalized columns; column creation needs a modern schema"
            )
        normalized = datatype not in self._CUSTOM_DIRECT_TYPES
        is_multiple = bool(is_multiple) and datatype in ("text", "composite")
        with self.batch():
            # The column number must not collide with storage tables that
            # still exist for a flag-deleted column (Calibre purges those
            # tables at its next startup, so a fresh id can otherwise land
            # on a live table). One past the highest row id AND table
            # number is always free -- a deliberate, documented deviation
            # from upstream's bare lastrowid.
            num = self.conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM custom_columns"
            ).fetchone()[0]
            for (tbl,) in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND "
                "(name LIKE 'custom_column_%' OR name LIKE 'books_custom_column_%')"
            ):
                m = re.search(r"(\d+)$", tbl)
                if m:
                    num = max(num, int(m.group(1)))
            num += 1
            self.conn.execute(
                "INSERT INTO custom_columns"
                "(id,label,name,datatype,is_multiple,editable,display,normalized)"
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    num,
                    label,
                    name,
                    datatype,
                    int(is_multiple),
                    int(editable),
                    json.dumps(display),
                    int(normalized),
                ),
            )
            table, lt = f"custom_column_{num}", f"books_custom_column_{num}_link"
            dt = self._CUSTOM_DDL_TYPES[datatype]
            collate = "COLLATE NOCASE" if dt == "TEXT" else ""
            # One statement per execute(): executescript() would COMMIT
            # the open batch transaction (Python's legacy transaction
            # control), breaking the pass's atomicity.
            stmts: list[str] = []
            if normalized:
                extra = "extra REAL," if datatype == "series" else ""
                stmts.append(f"""
                    CREATE TABLE {table}(
                        id    INTEGER PRIMARY KEY AUTOINCREMENT,
                        value {dt} NOT NULL {collate},
                        link TEXT NOT NULL DEFAULT "",
                        UNIQUE(value));""")
                stmts.append(f"CREATE INDEX {table}_idx ON {table} (value {collate});")
                stmts.append(f"""
                    CREATE TABLE {lt}(
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        book INTEGER NOT NULL,
                        value INTEGER NOT NULL,
                        {extra}
                        UNIQUE(book, value));""")
                stmts.append(f"CREATE INDEX {lt}_aidx ON {lt} (value);")
                stmts.append(f"CREATE INDEX {lt}_bidx ON {lt} (book);")
                stmts.append(f"""
                    CREATE TRIGGER fkc_update_{lt}_a
                            BEFORE UPDATE OF book ON {lt}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from books WHERE id=NEW.book) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: book not in books')
                                END;
                            END;""")
                # Upstream writes `BEFORE UPDATE OF author` here -- a column
                # this link table does not have -- so that guard can never
                # fire; the value column is what is actually being guarded.
                stmts.append(f"""
                    CREATE TRIGGER fkc_update_{lt}_b
                            BEFORE UPDATE OF value ON {lt}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from {table} WHERE id=NEW.value) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: value not in {table}')
                                END;
                            END;""")
                stmts.append(f"""
                    CREATE TRIGGER fkc_insert_{lt}
                            BEFORE INSERT ON {lt}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from books WHERE id=NEW.book) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: book not in books')
                                    WHEN (SELECT id from {table} WHERE id=NEW.value) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: value not in {table}')
                                END;
                            END;""")
                stmts.append(f"""
                    CREATE TRIGGER fkc_delete_{lt}
                            AFTER DELETE ON {table}
                            BEGIN
                                DELETE FROM {lt} WHERE value=OLD.id;
                            END;""")
                stmts.append(f"""
                    CREATE VIEW tag_browser_{table} AS SELECT
                        id,
                        value,
                        (SELECT COUNT(id) FROM {lt} WHERE value={table}.id) count,
                        (SELECT AVG(r.rating)
                         FROM {lt},
                              books_ratings_link as bl,
                              ratings as r
                         WHERE {lt}.value={table}.id and bl.book={lt}.book and
                               r.id = bl.rating and r.rating <> 0) avg_rating,
                        value AS sort
                    FROM {table};""")
                stmts.append(f"""
                    CREATE VIEW tag_browser_filtered_{table} AS SELECT
                        id,
                        value,
                        (SELECT COUNT({lt}.id) FROM {lt} WHERE value={table}.id AND
                        books_list_filter(book)) count,
                        (SELECT AVG(r.rating)
                         FROM {lt},
                              books_ratings_link as bl,
                              ratings as r
                         WHERE {lt}.value={table}.id AND bl.book={lt}.book AND
                               r.id = bl.rating and r.rating <> 0 AND
                               books_list_filter(bl.book)) avg_rating,
                        value AS sort
                    FROM {table};""")
            else:
                stmts.append(f"""
                    CREATE TABLE {table}(
                        id    INTEGER PRIMARY KEY AUTOINCREMENT,
                        book  INTEGER,
                        value {dt} NOT NULL {collate},
                        UNIQUE(book));""")
                stmts.append(f"CREATE INDEX {table}_idx ON {table} (book);")
                stmts.append(f"""
                    CREATE TRIGGER fkc_insert_{table}
                            BEFORE INSERT ON {table}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from books WHERE id=NEW.book) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: book not in books')
                                END;
                            END;""")
                stmts.append(f"""
                    CREATE TRIGGER fkc_update_{table}
                            BEFORE UPDATE OF book ON {table}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from books WHERE id=NEW.book) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: book not in books')
                                END;
                            END;""")
            for statement in stmts:
                self.conn.execute(statement)
            # Upstream sets this pref so the next Calibre start refreshes
            # every book's last_modified (new column = new metadata shape).
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("update_all_last_mod_dates_on_start", "true"),
            )
        # The DDL invalidated the sqlite_master cache (1.31.0).
        self._table_cache.clear()
        return num

    def delete_custom_column(self, label: str) -> bool:
        """Flag a custom column for deletion (returns True when flagged).

        Upstream's ``delete_custom_column`` does NOT drop the storage: it
        sets ``mark_for_delete=1`` on the ``custom_columns`` row, and the
        physical purge (value tables, link tables, the row itself) happens
        at Calibre's next startup. cquarry keeps that contract -- nothing
        is dropped here -- and, faithful to the reader, the flagged column
        stays listed and functional until Calibre's purge. Raises
        ValueError for an unknown label, and on schemas predating the
        ``mark_for_delete`` column (deletion needs a modern schema).
        """
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(custom_columns)")}
        if "mark_for_delete" not in cols:
            # Checked first: resolving the column on such a schema would
            # fail confusingly on its missing modern columns anyway.
            raise ValueError(
                "The custom_columns table predates mark_for_delete; "
                "column deletion needs a modern schema"
            )
        row = self._custom_column_meta(label)
        with self._write_tx():
            self.conn.execute(
                "UPDATE custom_columns SET mark_for_delete = 1 WHERE id = ?",
                (row["id"],),
            )
            self._commit()
            return True

    def set_custom_column_metadata(
        self,
        label: str,
        *,
        name: str | None = None,
        editable: bool | None = None,
        display: dict[str, Any] | None = None,
    ) -> bool:
        """Modify an existing custom column's name, editable flag, or
        display JSON (upstream ``set_custom_column_metadata``,
        backend.py:1407). Returns True when stored state changed.

        This is the verb that populates an enumeration's value list without
        Calibre open: ``display={"enum_values": ["A", "B"]}`` and
        :meth:`set_custom_column` accepts those values from here on. The
        display dict REPLACES the stored payload wholesale, exactly like
        upstream; ``None`` leaves a field untouched, and an honest no-op
        (all-None or equal values) returns False without touching the
        database.

        There is deliberately no datatype parameter: a column's type is
        baked into its storage layout, and changing it would strand every
        stored value, so type changes are refused by omission (schema
        compatibility is a hard rule; Calibre's own UI refuses them too).
        Label changes are not offered either: the label IS the ``#label``
        search token, and upstream pairs a rename with its notes system,
        which this library does not read.

        A change also sets Calibre's
        ``update_all_last_mod_dates_on_start`` preference, exactly like
        upstream's wrapper, so the next Calibre start refreshes every book's
        ``last_modified`` for the new metadata shape. Column metadata is not
        book state, so nothing is queued in ``metadata_dirtied``.
        """
        meta = self._custom_column_meta(label)
        if name is None and editable is None and display is None:
            return False
        updates: dict[str, Any] = {}
        if name is not None:
            clean = name.strip()
            if not clean:
                raise ValueError("Custom column name must not be empty")
            if clean != meta["name"]:
                updates["name"] = clean
        if editable is not None:
            flag = 1 if editable else 0
            if flag != int(bool(meta["editable"])):
                updates["editable"] = flag
        if display is not None:
            if not isinstance(display, dict):
                raise TypeError(
                    "display must be a dict (the decoded display payload), "
                    f"got {type(display).__name__}"
                )
            if display != meta["display"]:
                updates["display"] = json.dumps(display)
        if not updates:
            return False
        with self._write_tx():
            sets = ", ".join(f"{column} = ?" for column in updates)
            self.conn.execute(
                f"UPDATE custom_columns SET {sets} WHERE id = ?",
                (*updates.values(), meta["id"]),
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("update_all_last_mod_dates_on_start", "true"),
            )
            self._commit()
            return True

    # -- Typed preferences (1.24; the Phase 15 ring, the 2026-09-29
    # automation-set reversal) --

    # The GUI-state rows cquarry reads and now writes: search-grammar state
    # the ecosystem composes from. Anything else stays out: the preferences
    # table is full of GUI internals a stdlib writer has no business
    # guessing at.
    _TYPED_PREFERENCE_KEYS = frozenset(
        {
            "saved_searches",
            "virtual_libraries",
            "user_categories",
            "grouped_search_terms",
            "fts_enabled",
        }
    )

    def _validate_preference(self, key: str, value: Any) -> str:
        """Type-check one writable preference payload; returns the JSON."""
        if key == "fts_enabled":
            if not isinstance(value, bool):
                raise ValueError("fts_enabled takes a bool")
        elif key in ("saved_searches", "virtual_libraries"):
            if not isinstance(value, dict):
                raise ValueError(f"{key} is a dict of name -> search expression")
            for name, expr in value.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError(f"{key}: every name must be a non-empty string")
                if not isinstance(expr, str) or not expr.strip():
                    raise ValueError(
                        f"{key}: {name!r} needs a non-empty search expression"
                    )
        elif key == "grouped_search_terms":
            if not isinstance(value, dict):
                raise ValueError("grouped_search_terms is a dict of name -> locations")
            for name, members in value.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("grouped_search_terms: names must be non-empty")
                if (
                    not isinstance(members, list)
                    or not members
                    or not all(isinstance(m, str) and m.strip() for m in members)
                ):
                    raise ValueError(
                        f"grouped_search_terms: {name!r} needs a non-empty list "
                        "of member locations"
                    )
        elif key == "user_categories":
            if not isinstance(value, dict):
                raise ValueError("user_categories is a dict of name -> member lists")
            for name, members in value.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("user_categories: names must be non-empty")
                if not isinstance(members, list):
                    raise TypeError(
                        f"user_categories: {name!r} needs a list of members"
                    )
                for member in members:
                    if (
                        not isinstance(member, (list, tuple))
                        or len(member) < 2
                        or not str(member[0]).strip()
                    ):
                        raise ValueError(
                            f"user_categories: {name!r} has a malformed member "
                            "(each is [value, location, ...])"
                        )
        else:
            raise ValueError(
                f"{key!r} is not a writable preference. Writable: "
                + ", ".join(sorted(self._TYPED_PREFERENCE_KEYS))
            )
        return json.dumps(value)

    def set_preference(self, key: str, value: Any) -> bool:
        """Typed upsert of one search-grammar preference row (1.24).

        The keys are the GUI-state rows cquarry already reads and the
        ecosystem composes from: ``saved_searches`` (name -> expression),
        ``virtual_libraries`` (name -> expression), ``user_categories``
        (name -> ``[value, location, ...]`` member lists),
        ``grouped_search_terms`` (name -> member locations), and
        ``fts_enabled`` (bool; Calibre builds the sidecar and drains the
        queue on its next start). Each payload is validated by key BEFORE
        anything is written -- a typo'd dict must not become GUI-visible
        state -- and the whole payload is stored as one JSON row, exactly
        the shape Calibre reads. Returns True when the stored JSON changed;
        the callers that mutate one entry inside a map are
        :meth:`saved_search_add` / :meth:`saved_search_delete` /
        :meth:`saved_search_rename`.
        """
        if key not in self._TYPED_PREFERENCE_KEYS:
            raise ValueError(
                f"{key!r} is not a writable preference. Writable: "
                + ", ".join(sorted(self._TYPED_PREFERENCE_KEYS))
            )
        payload = self._validate_preference(key, value)
        with self._write_tx():
            row = self.conn.execute(
                "SELECT val FROM preferences WHERE key = ?", (key,)
            ).fetchone()
            if row is not None and row["val"] == payload:
                return False
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                (key, payload),
            )
            self._commit()
            return True

    def _read_pref_map(self, key: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT val FROM preferences WHERE key = ?", (key,)
        ).fetchone()
        if row is None or not isinstance(row["val"], str) or not row["val"].strip():
            return {}
        try:
            decoded = json.loads(row["val"])
        except json.JSONDecodeError:
            return {}
        return decoded if isinstance(decoded, dict) else {}

    def saved_search_add(self, name: str, expression: str) -> bool:
        """Add (or replace) one saved search. Returns True when changed.

        The calibredb ``saved_searches`` parity verb over the typed
        preference writer: an upsert on the name, the expression stored
        stripped like upstream. An identical re-add is an honest False."""
        name = (name or "").strip()
        expression = (expression or "").strip()
        if not name:
            raise ValueError("Saved search name must not be empty")
        if not expression:
            raise ValueError("Saved search expression must not be empty")
        with self._write_tx():
            searches = self._read_pref_map("saved_searches")
            if searches.get(name) == expression:
                return False
            searches[name] = expression
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("saved_searches", json.dumps(searches)),
            )
            self._commit()
            return True

    def saved_search_delete(self, name: str) -> bool:
        """Delete one saved search by its stored spelling. Returns True
        when a row was removed; an unknown name is an honest False
        (upstream's exact-key pop, not a case-folding lookup)."""
        name = (name or "").strip()
        if not name:
            raise ValueError("Saved search name must not be empty")
        with self._write_tx():
            searches = self._read_pref_map("saved_searches")
            if name not in searches:
                return False
            del searches[name]
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("saved_searches", json.dumps(searches)),
            )
            self._commit()
            return True

    def saved_search_rename(self, old_name: str, new_name: str) -> bool:
        """Rename one saved search, keeping its expression. Returns True
        when changed.

        The old name resolves against the stored spellings first exactly,
        then case-insensitively (the house entity-resolution rule).
        Renaming onto another EXISTING saved search raises instead of
        upstream's silent overwrite -- losing a saved search to a typo'd
        rename is not recoverable here. An equal-spelling rename is an
        honest False."""
        old_name = (old_name or "").strip()
        new_name = (new_name or "").strip()
        if not old_name or not new_name:
            raise ValueError("Saved search names must not be empty")
        with self._write_tx():
            searches = self._read_pref_map("saved_searches")
            if old_name in searches:
                stored = old_name
            else:
                stored = next(
                    (n for n in searches if n.lower() == old_name.lower()),
                    None,
                )
                if stored is None:
                    raise ValueError(f"No saved search named {old_name!r}")
            if stored == new_name:
                return False
            if new_name in searches:
                raise ValueError(
                    f"A saved search named {new_name!r} already exists; "
                    "renaming would overwrite it (upstream does overwrite; "
                    "this deliberately refuses)"
                )
            searches[new_name] = searches.pop(stored)
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("saved_searches", json.dumps(searches)),
            )
            self._commit()
            return True

    # -- Book lifecycle --

    # Upstream's library-local trash directory (constants.py TRASH_DIR_NAME);
    # a plain shutil.move target, so stdlib-only trash is exact parity.
    _TRASH_DIR_NAME = ".caltrash"

    def _book_dir_path(self, book_id: int) -> str | None:
        """The absolute directory of a book, or None when it has no path."""
        row = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if row is None or not row["path"]:
            return None
        return os.path.join(os.path.dirname(self.db_path), row["path"])

    # -- Path re-laying (C.1, upstream backend.update_path) --

    def _relayout_book_path(self, book_id: int, title: str, first_author: str) -> None:
        """Re-lay a book's directory and format filenames after a rename.

        The completion of the curation-rename story: ``update_title`` and
        ``set_authors`` used to move the rows while the on-disk layout kept
        the old ``Author/Title (id)`` directory and ``Title - Author.ext``
        stems, silently corrupting the human-navigable library. Computes the
        new layout (upstream ``construct_path_name``/``construct_file_name``
        via the same helpers ``add_book`` uses), writes ``books.path`` and
        ``data.name`` in the transaction, and defers the filesystem half
        (dir rename, per-format file renames, emptied-parent removal) to
        after the outermost COMMIT -- a rollback drops it, so rows and files
        never disagree inside a failed pass. Books with no stored path get
        the db-only correction, exactly like upstream.
        """
        new_rel = _construct_path_name(book_id, title, first_author)
        try:
            formats = [
                r["format"]
                for r in self.conn.execute(
                    "SELECT format FROM data WHERE book = ?", (book_id,)
                )
                if r["format"]
            ]
        except sqlite3.OperationalError:
            formats = []  # schema predates the data table
        # No formats means no renames, but keep the ORIGINAL_ prefix budget
        # (len("ORIGINAL_") = 9, +1 for the dot) so the stem width matches a
        # book that has formats; _construct_file_name's own floor (14) rules
        # either way today.
        extlen = max((len(f) for f in formats), default=9) + 1
        new_stem = _construct_file_name(title, first_author, extlen)
        try:
            renames = [
                (r["format"], r["name"])
                for r in self.conn.execute(
                    "SELECT format, name FROM data WHERE book = ?", (book_id,)
                )
                if r["format"] and r["name"] and r["name"] != new_stem
            ]
        except sqlite3.OperationalError:
            renames = []  # schema predates the data table
        old_row = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        old_rel = old_row["path"] or ""
        if old_rel == new_rel and not renames:
            return
        # SQL first: in-transaction, so a failed pass rolls the rows back.
        self.conn.execute("UPDATE books SET path = ? WHERE id = ?", (new_rel, book_id))
        if renames and self._dup_map is not None:
            # Issue #26 (review pass): this UPDATE rewrites other books'
            # `data.name` when a case-different author re-case re-lays
            # them; add_book's closing sync would swallow the drift and
            # leave stale pre-rename stems in the snapshot, letting a
            # byte-identical re-import of a re-laid format slip through.
            # Invalidate outright: relayouts never ride the bulk path.
            self._dup_map = None
        for fmt, _old_name in renames:
            self.conn.execute(
                "UPDATE data SET name = ? WHERE book = ? AND format = ?",
                (new_stem, book_id, fmt),
            )
        op = (book_id, old_rel, new_rel, renames, new_stem)
        # Always queued: the fs half lands only after the rows COMMIT.
        # Inside a batch that is the outermost exit's flush; a bare setter
        # flushes right after its own commit (a failed commit then leaves
        # rows and files in agreement: both old).
        self._pending_post_commit.append(("relayout", op))

    def _flush_pending_post_commit(self) -> None:
        """Run the deferred filesystem work in CAUSAL order (issue #16):
        one FIFO queue holds the removals, path re-lays, and file
        placements/removals in exactly the order their SQL operations
        ran, so a cover queued before a rename rides the rename's move
        and a removal queued after it trashes the renamed directory.
        Called only after the outermost COMMIT: a rollback that
        resurrected rows drops the queue instead. An op that raises
        leaves the queue populated for a retried flush (every verb is
        idempotent: removals and re-lays skip missing sources, and the
        trash-restore move skips an already-moved source so a retry can
        never rmtree the restored book); the clear runs only after the
        whole pass."""
        pending = self._pending_post_commit
        for kind, op in pending:
            if kind == "removal":
                self._remove_book_dir(*op)
            elif kind == "relayout":
                self._apply_relayout(op)
            else:  # "fs_op": the deferred closure itself
                op()
        pending.clear()

    def _apply_relayout(self, op: tuple) -> None:
        """The filesystem half of one re-lay: dir rename, file renames,
        emptied-parent removal. Best-effort like upstream (a missing source
        directory is a db-only correction; the target of a move is removed
        only when it is a stale leftover -- ids are unique in paths, so it
        cannot be a live book's directory)."""
        _book_id, old_rel, new_rel, renames, new_stem = op
        root = os.path.dirname(self.db_path)
        old_dir = os.path.join(root, *old_rel.split("/")) if old_rel else None
        new_dir = os.path.join(root, *new_rel.split("/"))
        if old_dir and os.path.exists(old_dir):
            if os.path.exists(new_dir) and os.path.samefile(old_dir, new_dir):
                # Same directory under a case-differing spelling
                # (case-insensitive filesystems): fix the spelling segment
                # by segment, exactly like upstream.
                segs_old, segs_new = old_rel.split("/"), new_rel.split("/")
                if len(segs_old) == len(segs_new):
                    cur = root
                    for o_seg, n_seg in zip(segs_old, segs_new):
                        if o_seg.lower() == n_seg.lower() and o_seg != n_seg:
                            with contextlib.suppress(OSError):
                                os.replace(
                                    os.path.join(cur, o_seg), os.path.join(cur, n_seg)
                                )
                        cur = os.path.join(cur, n_seg)
            else:
                if os.path.exists(new_dir):
                    shutil.rmtree(new_dir)
                os.makedirs(os.path.dirname(new_dir), exist_ok=True)
                try:
                    os.rename(old_dir, new_dir)
                except OSError:
                    shutil.move(old_dir, new_dir)
                parent = os.path.dirname(old_dir)
                if parent != root:
                    with contextlib.suppress(OSError):
                        os.rmdir(parent)  # only succeeds when empty
        # Format files ride the dir rename; rename them to the new stem.
        if renames and os.path.isdir(new_dir):
            for fmt, old_name in renames:
                src = os.path.join(new_dir, old_name + "." + fmt.lower())
                dest = os.path.join(new_dir, new_stem + "." + fmt.lower())
                if src == dest or not os.path.exists(src):
                    continue
                if os.path.isfile(dest) and not os.path.samefile(src, dest):
                    # A DISTINCT file already occupies the destination stem
                    # (issue #27: a side-by-side export, a manually placed
                    # edition, a leftover format file). os.replace would
                    # delete its bytes silently -- the old catalogued layout
                    # became unreadable the moment the rows committed.
                    # Preserve the occupant beside the book under a marked
                    # collision name instead: nothing is overwritten and
                    # both files survive the rename (case-only renames hit
                    # samefile and skip this branch entirely).
                    n = 1
                    while os.path.lexists(
                        spared := os.path.join(
                            new_dir, f"{new_stem}.collision-{n}.{fmt.lower()}"
                        )
                    ):
                        n += 1
                    os.replace(dest, spared)
                os.replace(src, dest)

    def _remove_book_dir(self, book_id: int, book_dir: str, mode: str) -> None:
        if not os.path.isdir(book_dir):
            # Idempotent: a retried flush (an earlier pass's flush failure
            # leaves its queue populated) must not move or rmtree a
            # directory that is already gone.
            return
        if mode == "trash":
            trash_b = os.path.join(
                os.path.dirname(self.db_path), self._TRASH_DIR_NAME, "b"
            )
            os.makedirs(trash_b, exist_ok=True)
            dest = os.path.join(trash_b, str(book_id))
            if os.path.exists(dest):
                shutil.rmtree(dest, ignore_errors=True)
            shutil.move(book_dir, dest)
        else:  # permanent
            shutil.rmtree(book_dir, ignore_errors=True)
        # Upstream removes an emptied parent (the author directory) too.
        parent = os.path.dirname(book_dir)
        if parent != os.path.dirname(self.db_path):
            with contextlib.suppress(OSError):
                os.rmdir(parent)  # only succeeds when empty

    def remove_book(self, book_id: int, delete_files: str | None = None) -> None:
        """Remove a book and all of its satellite rows.

        ``books_delete_trg`` cascades the standard link tables, data,
        annotations, comments, conversion options and plugin data when the
        books row goes. What the trigger does NOT cover is cleaned here:
        custom-column rows (both storage patterns, every column), the dirtied
        queues (metadata, annotations, and the FTS sidecar's
        ``dirtied_formats`` when the sidecar exists), and now-orphaned entity
        rows (pruned AFTER the cascade so the fkc_delete_on_* guards pass).
        Irreversible - callers own confirmation.

        ``delete_files`` extends the removal to the book's on-disk directory
        (``Author/Title (id)/``), matching upstream's remove flow:
        ``"trash"`` moves it into the library-local ``.caltrash/b/<id>/``
        (upstream's own trash layout, recoverable by hand), ``"permanent"``
        deletes it outright, and ``None`` (default) leaves the files for the
        caller to sweep. File removal happens only after the rows COMMIT:
        inside a ``batch()`` it is deferred to the outermost commit, so a
        rollback that resurrects the rows never leaves them fileless.
        """
        if delete_files not in (None, "permanent", "trash"):
            raise ValueError(
                f"delete_files must be None, 'permanent', or 'trash', "
                f"got {delete_files!r}"
            )
        # ATTACH must precede the transaction (see _ensure_fts_attached):
        # the dirtied_formats clears below join it.
        self._ensure_fts_attached()
        with self._write_tx():
            self._require_book(book_id)
            # Capture the directory before the cascade: the row (and its
            # path) must exist to resolve it, and the fs step only runs
            # after a commit anyway.
            book_dir = self._book_dir_path(book_id) if delete_files else None
            # The book's formats, captured before the cascade drops the data
            # rows: each format's FTS queue entry must not outlive the book.
            book_fmts: list[str] = []
            with contextlib.suppress(sqlite3.OperationalError):
                book_fmts = [
                    r[0]
                    for r in self.conn.execute(
                        "SELECT DISTINCT format FROM data WHERE book = ?",
                        (book_id,),
                    ).fetchall()
                    if r[0]
                ]
            # Custom columns: both patterns, for every defined column.
            # int() before the f-string table names (corrupt-store defense).
            col_ids = [
                int(r[0])
                for r in self.conn.execute("SELECT id FROM custom_columns").fetchall()
            ]
            for cid in col_ids:
                link_table = f"books_custom_column_{cid}_link"
                value_table = f"custom_column_{cid}"
                if self._table_exists(link_table):
                    self.conn.execute(
                        f"DELETE FROM {link_table} WHERE book = ?", (book_id,)
                    )
                # Value tables only carry a `book` column on the direct
                # (non-normalized) storage pattern; normalized ones are
                # (id, value, link) and are cleaned via their links above,
                # leaving shared values intact for other books.
                cols = {
                    r[1] for r in self.conn.execute(f"PRAGMA table_info({value_table})")
                }
                if "book" in cols:
                    self.conn.execute(
                        f"DELETE FROM {value_table} WHERE book = ?", (book_id,)
                    )
            # Dirtied queues must not outlive their book.
            for queue in ("metadata_dirtied", "annotations_dirtied"):
                with contextlib.suppress(sqlite3.OperationalError):
                    # schema predating the queue skips the delete
                    self.conn.execute(f"DELETE FROM {queue} WHERE book = ?", (book_id,))
            # The FTS sidecar's queue too (the attach above preceded this
            # transaction, so the clears run; a missing sidecar degrades
            # to a no-op inside _clear_fts_dirty).
            for fmt in book_fmts:
                self._clear_fts_dirty(book_id, fmt)
            # books_pages_link and book_storage have ON DELETE CASCADE FKs
            # that upstream's connection (PRAGMA foreign_keys=ON) fires but
            # this write connection deliberately does not engage -- and the
            # books_delete_trg cascade covers neither table. Without these
            # deletes a stranded pages row (the table's PRIMARY KEY) makes
            # any later move_book_from_trash of the same id abort with
            # IntegrityError. Schema-guarded like every optional table.
            for table in ("books_pages_link", "book_storage"):
                if self._table_exists(table):
                    self.conn.execute(f"DELETE FROM {table} WHERE book = ?", (book_id,))
            # The cascade trigger does the rest.
            self.conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
            # Orphan pruning AFTER the cascade: links are gone, so the
            # fkc_delete_on_* guards are satisfied.
            for table in self._ENTITY_TABLES:
                self._prune_orphans(table)
            # File removal strictly after the rows commit: outside a batch
            # this runs now; inside one it defers to the outermost commit.
            if book_dir is not None:
                if self._batch_depth:
                    self._pending_post_commit.append(
                        ("removal", (book_id, book_dir, delete_files))
                    )
                else:
                    self._remove_book_dir(book_id, book_dir, delete_files)
