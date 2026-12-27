"""Library-local .caltrash lifecycle and OPF-backed restore-from-trash mixin."""

from __future__ import annotations

import contextlib
import math
import os
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cquarry._db_hydration import _list_trash_entries
from cquarry._write_paths import (
    _check_relayout_destination,
    _construct_file_name,
    _move_book_directory,
    _PathRepair,
    _place_stream,
    _reject_unsafe_format_parts,
    construct_book_path,
)
from cquarry._write_preview import FileOperation, _QueuedFileOperation
from cquarry._write_tx import _normalize_pubdate, _reject_boolean_numbers
from cquarry.helpers import (
    _book_directory,
    _contained_path,
    _format_file_path,
    title_sort,
)
from cquarry.opf import parse_opf

_COLLISION_SUFFIX = re.compile(r"\.collision-[1-9]\d*$")


def _trash_format_code(fmt: str) -> str:
    code = fmt.strip().upper() if isinstance(fmt, str) else ""
    if not code.replace("_", "").isalnum():
        raise ValueError(f"Invalid trash format code: {fmt!r}")
    return code


def _read_trash_opf(opf_path: str) -> dict[str, Any]:
    """Read an OPF sidecar from disk."""
    with open(opf_path, "rb") as stream:
        return parse_opf(stream.read())


def _reject_trash_symlinks(trash_dir: str) -> None:
    """Refuse a trash entry that carries a symlink or junction anywhere
    beneath it (issue #248, Brandon's option): the restore's final move
    would promote an untracked link straight into the live library, so
    the entry is refused instead of silently rewritten. The regular
    per-file skips during format/cover registration stay; this is the
    whole-entry guard."""
    for root, dirs, files in os.walk(trash_dir):
        for name in dirs + files:
            path = os.path.join(root, name)
            if os.path.islink(path) or (
                hasattr(os.path, "isjunction") and os.path.isjunction(path)
            ):
                raise ValueError(
                    f"Refusing to restore trash entry {trash_dir!r}: it "
                    f"contains a symlink or junction at "
                    f"{os.path.relpath(path, trash_dir)!r}"
                )


class _TrashMixin:
    # Upstream's trash categories: 'b' holds trashed book directories,
    # 'f' trashed formats. remove_book(delete_files="trash") writes 'b'.
    _TRASH_CATEGORIES = ("b", "f")

    _TRASH_DEFAULT_EXPIRY_SECONDS = 14 * 86400  # upstream defs.py default

    def _trash_category_dir(self, category: str) -> str:
        """The category directory through ``_contained_path``, so a
        symlinked ``.caltrash`` root or category raises like every
        single-entry verb does instead of pointing the bulk verbs at an
        outside tree (issue #170). A missing trash tree passes the link
        check and the callers see it as absent, exactly as before."""
        if category not in self._TRASH_CATEGORIES:
            raise ValueError(
                f"category must be 'b' (books) or 'f' (formats), got {category!r}"
            )
        return _contained_path(
            os.path.dirname(self.db_path), self._TRASH_DIR_NAME, category
        )

    def _trash_entries(self, category: str) -> list[tuple[str, float]]:
        """The ``<book_id>, mtime`` entries of one trash category.

        Entries are probed without following links (upstream's
        ``follow_symlinks=False``): a symlinked entry inside a real
        category is invisible to the bulk verbs, while the single-entry
        verbs keep their own ``_contained_path`` refusal."""
        base = self._trash_category_dir(category)
        out: list[tuple[str, float]] = []
        if not os.path.isdir(base):
            return out
        for name in sorted(os.listdir(base)):
            path = os.path.join(base, name)
            if (
                os.path.isdir(path)
                and not os.path.islink(path)
                and not os.path.isjunction(path)
            ):
                try:
                    mtime = os.stat(path).st_mtime
                except OSError:
                    mtime = 0.0
                out.append((name, mtime))
        return out

    def list_trash(self) -> list[dict[str, Any]]:
        """Inventory the library's trash: one dict per entry, newest-first.

        ``{category: "book" | "format", book_id, mtime, files, title, author,
        formats, restorable}`` shared with read-only :meth:`CalibreDB.list_trash`.
        """
        return _list_trash_entries(self.db_path, self.conn)

    def empty_trash(self) -> int:
        """Permanently delete everything in the library's trash.

        Upstream's ``clear_trash_dir``: the ``.caltrash`` directory is
        removed whole and recreated empty (``b/`` and ``f/``). This is the
        irreversible half of ``remove_book(delete_files="trash")`` --
        call :meth:`list_trash` first if review is wanted. Returns the
        number of trash entries removed."""
        self._require_live_writer()
        # Validate the root and both categories through _contained_path
        # before anything is counted or removed (issue #170): a symlinked
        # .caltrash tree raises here, with the outside directories
        # untouched, instead of rmtree following it out of the library.
        root = _contained_path(os.path.dirname(self.db_path), self._TRASH_DIR_NAME)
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
        self._require_live_writer()
        _reject_boolean_numbers(older_than=older_than)
        if older_than is None:
            age = float(self._TRASH_DEFAULT_EXPIRY_SECONDS)
        elif isinstance(older_than, timedelta):
            age = older_than.total_seconds()
        else:
            age = float(older_than)
        if not math.isfinite(age):
            raise ValueError("Trash expiry age must be finite")
        now = datetime.now(UTC).timestamp()
        removed = 0
        root = _contained_path(os.path.dirname(self.db_path), self._TRASH_DIR_NAME)
        for category in self._TRASH_CATEGORIES:
            # The category path is validated (and its entries link-refused)
            # by _trash_entries; the base here is that same validated path
            # so rmtree cannot ride a symlinked parent outside the library
            # (issue #170).
            base = self._trash_category_dir(category)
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

    # Upstream's reserved names inside a trashed book directory: every other
    # extension-bearing file is a format to re-register (backend.py
    # get_metadata_for_trash_book).
    _TRASH_RESERVED_NAMES = frozenset(
        {"cover.jpg", "cover.png", "metadata.json", "metadata.opf"}
    )

    def _trash_entry_path(self, category: str, book_id: int) -> str:
        if category not in self._TRASH_CATEGORIES:
            raise ValueError(
                f"category must be 'b' (books) or 'f' (formats), got {category!r}"
            )
        if isinstance(book_id, bool) or not isinstance(book_id, int) or book_id < 0:
            raise ValueError(f"Invalid trash book ID: {book_id!r}")
        return _contained_path(
            os.path.dirname(self.db_path), self._TRASH_DIR_NAME, category, str(book_id)
        )

    def copy_format_from_trash(
        self, book_id: int, fmt: str, dest: str | os.PathLike[str]
    ) -> str:
        """Copy a trashed format file out of the trash to ``dest``.

        The rescue half of the format trash (upstream
        ``copy_format_from_trash``): no database involvement, the file just
        lands at ``dest`` (created, an existing file replaced) and its
        absolute path is returned. The trash entry stores files under their
        bare extension (``.caltrash/f/<book_id>/<fmt>``), so ``fmt`` is
        case-insensitive. Raises ValueError when the entry or the format
        file is missing.

        The placement is atomic (issue #180): the copy goes through
        ``_place_stream`` (temp file, fsync, ``os.replace``), so a
        mid-copy failure leaves a pre-existing destination untouched
        instead of truncating it."""
        self._require_live_writer()
        fmt = _trash_format_code(fmt)
        src = _contained_path(self._trash_entry_path("f", book_id), fmt.lower())
        if not os.path.isfile(src):
            raise ValueError(f"No {fmt} format in the trash for book {book_id}")
        dest = os.path.abspath(os.path.expanduser(dest))
        parent = os.path.dirname(dest)
        if parent:
            os.makedirs(parent, exist_ok=True)
        _place_stream(src, dest)
        return dest

    def copy_book_from_trash(self, book_id: int, dest: str | os.PathLike[str]) -> str:
        """Copy a trashed book directory out of the trash to ``dest``.

        The rescue half of the book trash (upstream
        ``copy_book_from_trash``): no database involvement, the whole entry
        (OPF sidecar, covers, format files) is copied to ``dest`` (created
        when missing, merged over an existing directory) and returned as an
        absolute path. Raises ValueError when the trash entry is missing.

        Each file is placed atomically through ``_place_stream`` (issue
        #180): a whole-tree atomic merge is not possible, but per-file
        placement means a mid-copy failure leaves every not-yet-touched
        file of a pre-existing destination exactly as it was."""
        self._require_live_writer()
        src = self._trash_entry_path("b", book_id)
        if not os.path.isdir(src):
            raise ValueError(f"Book {book_id} is not in the trash")
        # Deliberately no _reject_trash_symlinks here: the rescue copy
        # recreates links verbatim at the CALLER's destination (outside
        # the library), which is faithful-rescue semantics, not the
        # live-library promotion #248 guards against.
        dest = os.path.abspath(os.path.expanduser(dest))
        os.makedirs(dest, exist_ok=True)

        for root, dirs, files in os.walk(src):
            dirs[:] = [
                name
                for name in dirs
                if not os.path.isjunction(os.path.join(root, name))
            ]
            rel = os.path.relpath(root, src)
            target_dir = dest if rel == "." else os.path.join(dest, rel)
            os.makedirs(target_dir, exist_ok=True)
            for name in dirs + files:
                source = os.path.join(root, name)
                target = os.path.join(target_dir, name)
                if os.path.islink(source):
                    with contextlib.suppress(OSError):
                        os.symlink(os.readlink(source), target)
                    continue
                if os.path.isjunction(source):
                    continue
                if os.path.isdir(source):
                    continue  # dirs were created above
                _place_stream(source, target)
        return dest

    def delete_trash_entry(self, book_id: int, category: str) -> bool:
        """Delete one trash entry outright. Returns True when removed.

        ``category`` is ``'b'`` for books, ``'f'`` for formats (upstream
        ``delete_trash_entry``). Irreversible -- call :meth:`list_trash`
        first if review is wanted. A missing entry is an honest False, and a
        library with no trash at all stays untouched (no tree is
        materialized)."""
        self._require_live_writer()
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
        fmt = _trash_format_code(fmt)
        trash_dir = self._trash_entry_path("f", book_id)
        # ATTACH must precede the transaction (see _ensure_fts_attached):
        # set_format's queue write joins it.
        self._ensure_fts_attached()
        with self.batch():
            self._require_book(book_id)
            if (
                self._has_deferred_layout_work(book_id, fmt)
                or self._has_pending_format_swap(book_id, fmt)
                or any(
                    isinstance(change, _PathRepair)
                    and change.book_id == book_id
                    and change.affects_format(fmt)
                    for change in self._pending_file_changes
                )
            ):
                raise ValueError(
                    "Restore the format in a separate batch from file layout work"
                )
            src = _contained_path(trash_dir, fmt.lower())
            if not os.path.isfile(src):
                raise ValueError(f"No {fmt} format in the trash for book {book_id}")
            # Streaming (issue #254): the trash file stays put until the
            # queued move runs (the entry sweep is queued after it), so
            # the closure carries the path, never whole-file bytes.
            size = os.path.getsize(src)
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
            dest = _format_file_path(book_dir, stem, fmt)
            self.set_format(book_id, fmt, stem, size)

            def _place(dest=dest, src=src):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                _place_stream(src, dest)

            operation = _QueuedFileOperation(
                _place, FileOperation("restore_format", book_id, src, dest, fmt)
            )
            self._pending_post_commit.append(("book_fs_op", (book_id, fmt, operation)))

            def _clean_entry(trash_dir=trash_dir, consumed=src):
                # The trashed file was copied, not moved (the placement is
                # commit-deferred), so the restore consumes it here; the
                # entry goes once only metadata.json (or nothing) remains,
                # upstream's remove_trash_formats_dir_if_empty rule.
                with contextlib.suppress(OSError):
                    os.unlink(consumed)
                with contextlib.suppress(OSError):
                    remaining = os.listdir(trash_dir)
                    if remaining == ["metadata.json"]:
                        os.unlink(os.path.join(trash_dir, "metadata.json"))
                    if not remaining or remaining == ["metadata.json"]:
                        os.rmdir(trash_dir)

            cleanup = _QueuedFileOperation(
                _clean_entry,
                FileOperation("consume_format_trash", book_id, source=src, format=fmt),
            )
            self._pending_post_commit.append(("book_fs_op", (book_id, fmt, cleanup)))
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
        rating. The restore registers one regular file per format and
        preserves duplicate files on disk. Only ``cover.jpg`` sets
        ``has_cover``. The directory moves
        back to its ``Author/Title (id)`` place only after the rows COMMIT
        (deferred inside a :meth:`batch`), and the OPF-resync queue entry
        has Calibre regenerate a fresh sidecar on next start.

        Matching custom columns and annotations are restored when the
        OPF carries them. Raises ValueError when the id is live, the
        trash entry is missing, the entry carries no ``metadata.opf``,
        or any symlink or junction exists anywhere beneath the entry
        (issue #248, Brandon's option: refuse, never promote an
        untracked link into the live library).
        """
        trash_dir = self._trash_entry_path("b", book_id)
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
            if not os.path.isdir(trash_dir):
                raise ValueError(f"Book {book_id} is not in the trash")
            _reject_trash_symlinks(trash_dir)
            opf_path = _contained_path(trash_dir, "metadata.opf")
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
            rel_path = construct_book_path(title, [first_author], book_id)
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
                    _normalize_pubdate(meta["timestamp"])
                    if meta["timestamp"]
                    else self._now(),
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
            names = sorted(
                os.listdir(trash_dir),
                key=lambda name: (
                    bool(_COLLISION_SUFFIX.search(os.path.splitext(name)[0])),
                    name,
                ),
            )
            seen_formats: set[str] = set()
            for name in names:
                path = os.path.join(trash_dir, name)
                if (
                    name.lower() in self._TRASH_RESERVED_NAMES
                    or os.path.islink(path)
                    or not os.path.isfile(path)
                ):
                    continue
                stem, dot_ext = os.path.splitext(name)
                fmt = dot_ext[1:].upper()
                if not fmt or fmt in seen_formats:
                    continue
                try:
                    _reject_unsafe_format_parts(fmt, stem)
                except ValueError:
                    # Skip files whose extension cannot form a resolvable
                    # format (issue #174): a stray bad.ep:ub in a trashed
                    # folder must not abort the book's recovery, and a row
                    # built from it would fail catalogued_format_path().
                    continue
                seen_formats.add(fmt)
                self.conn.execute(
                    "INSERT INTO data (book, format, uncompressed_size, name) "
                    "VALUES (?, ?, ?, ?)",
                    (book_id, fmt, os.path.getsize(path), stem),
                )
                self._mark_fts_dirty(book_id, fmt)
            self._apply_opf_extras(book_id, meta)
            cover = os.path.join(trash_dir, "cover.jpg")
            if not os.path.islink(cover) and os.path.isfile(cover):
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
            book_dir = _book_directory(os.path.dirname(self.db_path), final_rel)
            # Refuse before the rows commit (issue #326, the restore twin of
            # #302): whatever holds the destination is not ours to delete.
            if self.conn.execute(
                "SELECT 1 FROM books WHERE path = ? COLLATE NOCASE AND id != ?",
                (final_rel, book_id),
            ).fetchone():
                raise ValueError(f"Book directory is already occupied: {book_dir}")
            _check_relayout_destination(None, Path(book_dir))

            def _move_back(trash_dir=trash_dir, book_dir=book_dir):
                # Idempotent on a retried flush like every queued verb: a
                # source that is already gone means this move ran in the
                # failed pass.
                if not os.path.isdir(trash_dir):
                    return
                os.makedirs(os.path.dirname(book_dir), exist_ok=True)
                # A path that appeared after the commit keeps both
                # directories and leaves the restore queued for retry.
                _check_relayout_destination(None, Path(book_dir))
                _move_book_directory(Path(trash_dir), Path(book_dir))

            operation = _QueuedFileOperation(
                _move_back, FileOperation("restore_book", book_id, trash_dir, book_dir)
            )
            self._pending_post_commit.append(("book_fs_op", (book_id, None, operation)))

    # Upstream's library-local trash directory (constants.py TRASH_DIR_NAME);
    # a plain shutil.move target, so stdlib-only trash is exact parity.
    _TRASH_DIR_NAME = ".caltrash"
