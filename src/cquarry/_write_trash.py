"""Library-local .caltrash lifecycle and OPF-backed restore-from-trash mixin."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
from datetime import UTC, datetime, timedelta
from typing import Any
from xml.etree import ElementTree

from cquarry._write_paths import (
    _construct_file_name,
    _construct_path_name,
    _place_bytes,
)
from cquarry._write_tx import _normalize_pubdate
from cquarry.helpers import (
    _book_directory,
    _contained_path,
    _format_file_path,
    title_sort,
)

_COLLISION_SUFFIX = re.compile(r"\.collision-[1-9]\d*$")


def _trash_format_code(fmt: str) -> str:
    code = fmt.strip().upper() if isinstance(fmt, str) else ""
    if not code.replace("_", "").isalnum():
        raise ValueError(f"Invalid trash format code: {fmt!r}")
    return code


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


class _TrashMixin:
    # Upstream's trash categories: 'b' holds trashed book directories,
    # 'f' trashed formats. remove_book(delete_files="trash") writes 'b'.
    _TRASH_CATEGORIES = ("b", "f")

    _TRASH_DEFAULT_EXPIRY_SECONDS = 14 * 86400  # upstream defs.py default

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
        file is missing."""
        fmt = _trash_format_code(fmt)
        src = _contained_path(self._trash_entry_path("f", book_id), fmt.lower())
        if not os.path.isfile(src):
            raise ValueError(f"No {fmt} format in the trash for book {book_id}")
        dest = os.path.abspath(os.path.expanduser(dest))
        parent = os.path.dirname(dest)
        if parent:
            os.makedirs(parent, exist_ok=True)
        shutil.copyfile(src, dest)
        return dest

    def copy_book_from_trash(self, book_id: int, dest: str | os.PathLike[str]) -> str:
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

        def ignore_junctions(directory, names):
            return [
                name
                for name in names
                if os.path.isjunction(os.path.join(directory, name))
            ]

        shutil.copytree(
            src, dest, symlinks=True, ignore=ignore_junctions, dirs_exist_ok=True
        )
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
        fmt = _trash_format_code(fmt)
        trash_dir = self._trash_entry_path("f", book_id)
        # ATTACH must precede the transaction (see _ensure_fts_attached):
        # set_format's queue write joins it.
        self._ensure_fts_attached()
        with self.batch():
            self._require_book(book_id)
            src = _contained_path(trash_dir, fmt.lower())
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
            dest = _format_file_path(book_dir, stem, fmt)
            self.set_format(book_id, fmt, stem, len(data))

            def _place(dest=dest, data=data):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                _place_bytes(data, dest)

            self._pending_post_commit.append(("book_fs_op", (book_id, fmt, _place)))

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
        rating. The restore registers one regular file per format and
        preserves duplicate files on disk. Only ``cover.jpg`` sets
        ``has_cover``. The directory moves
        back to its ``Author/Title (id)`` place only after the rows COMMIT
        (deferred inside a :meth:`batch`), and the OPF-resync queue entry
        has Calibre regenerate a fresh sidecar on next start.

        Custom-column values, annotations, and plugin data are NOT restored:
        the sidecar OPF carries only the core metadata (annotation writes
        are a recorded decline). Raises ValueError when the id is live, the
        trash entry is missing, or the entry carries no ``metadata.opf``.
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
                seen_formats.add(fmt)
                self.conn.execute(
                    "INSERT INTO data (book, format, uncompressed_size, name) "
                    "VALUES (?, ?, ?, ?)",
                    (book_id, fmt, os.path.getsize(path), stem),
                )
                self._mark_fts_dirty(book_id, fmt)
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

            self._pending_post_commit.append(
                ("book_fs_op", (book_id, None, _move_back))
            )

    # Upstream's library-local trash directory (constants.py TRASH_DIR_NAME);
    # a plain shutil.move target, so stdlib-only trash is exact parity.
    _TRASH_DIR_NAME = ".caltrash"
