"""On-disk path building, path relayout, cover placement, and post-commit FS queue mixin."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from cquarry._atomic_files import _atomic_output
from cquarry._write_preview import FileOperation, _QueuedFileOperation
from cquarry._write_recovery import ensure_no_pending
from cquarry.helpers import (
    _PATH_LIMIT,
    _ascii_filename,
    _book_directory,
    _contained_path,
    _format_file_path,
    construct_book_path,
    is_safe_file_name,
    sniff_image_format,
)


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


def _reject_unsafe_format_parts(fmt: str, name: str) -> None:
    """Refuse a format value or filename stem that is not a single safe
    path component (upstream's ``add_format`` guard, Calibre 9.21
    934dbc1af3: ``is_safe_file_name('x.' + fmt)``).

    ``data.format`` and ``data.name`` are joined as ``<name>.<fmt.lower()>``
    under the book directory by every reader, so a traversal component
    stored here would point reads outside the library; the read side
    already refuses such rows, and the write side must not create them
    (#143). The ``:`` check is cquarry's own read-side rule
    (``_format_file_path`` refuses Windows alternate-data-stream spellings
    that upstream's single-component predicate lets through)."""
    for label, value, probe in (("format", fmt, f"x.{fmt}"), ("name", name, name)):
        if not is_safe_file_name(probe):
            raise ValueError(f"Invalid {label}: {value!r}")
        if ":" in value:
            raise ValueError(f"Invalid {label}: {value!r}")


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
    with (
        _atomic_output(dest, sync_directory=True) as temp,
        open(src, "rb") as fin,
        open(temp, "wb") as fout,
    ):
        shutil.copyfileobj(fin, fout, length=1024 * 1024)
    return os.path.getsize(dest)


def _place_bytes(data: bytes, dest: str) -> None:
    """Write bytes into place atomically (the cover path)."""
    with _atomic_output(dest, sync_directory=True) as temp, open(temp, "wb") as fout:
        fout.write(data)


def _remove_empty_directory(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.rmdir()


def _check_relayout_destination(old: Path | None, new: Path) -> bool:
    """Return whether the destination already names the source directory."""
    if not os.path.lexists(new):
        return False
    if (
        old is not None
        and str(old).casefold() == str(new).casefold()
        and old.is_dir()
        and old.samefile(new)
    ):
        return True
    raise ValueError(f"Book directory is already occupied: {new}")


def _move_book_directory(source: Path, target: Path) -> None:
    """Rename to an unoccupied path without replacing another directory."""
    try:
        if os.name == "nt":
            os.rename(source, target)  # Windows rename refuses existing paths.
            return
        # POSIX rename can replace an empty directory. Reserve the name
        # exclusively so the rename replaces only our own empty directory.
        target.mkdir()
    except FileExistsError as exc:
        raise ValueError(f"Book directory is already occupied: {target}") from exc
    reservation = target.stat()
    try:
        os.rename(source, target)
    except BaseException:
        with contextlib.suppress(OSError):
            if os.path.samestat(reservation, target.lstat()):
                target.rmdir()
        raise


@dataclass(frozen=True)
class _PathRepair:
    book_id: int
    root: Path
    old_rel: str
    new_rel: str
    renames: list[tuple[str, str]]
    new_stem: str
    has_formats: bool

    def affects_format(self, fmt: str) -> bool:
        return self.old_rel != self.new_rel or any(
            renamed.upper() == fmt for renamed, _ in self.renames
        )

    def _directories(self) -> tuple[Path | None, Path]:
        root = os.fspath(self.root)
        old = Path(_book_directory(root, self.old_rel)) if self.old_rel else None
        new = Path(_book_directory(root, self.new_rel))
        return old, new

    def preflight(self) -> bool:
        old, new = self._directories()
        same_directory = _check_relayout_destination(old, new)
        if old is None or not old.is_dir():
            if self.has_formats or (old is not None and os.path.lexists(old)):
                raise ValueError(f"Book directory is missing or invalid: {old}")
            return same_directory
        for fmt, name in self.renames:
            source = Path(_format_file_path(os.fspath(old), name, fmt))
            target = Path(_format_file_path(os.fspath(old), self.new_stem, fmt))
            if not source.is_file():
                raise ValueError(f"Catalogued format is missing or invalid: {source}")
            if os.path.lexists(target) and not target.samefile(source):
                raise ValueError(f"Format destination is already occupied: {target}")
        return same_directory

    def install(
        self,
        cleanup: contextlib.ExitStack,
        undo: contextlib.ExitStack,
        *,
        journal: Any = None,
        op_index: int = 0,
    ) -> None:
        same_directory = self.preflight()
        old, new = self._directories()
        if old is None or not old.is_dir():
            return

        if old != new:
            if same_directory:
                # The same directory under a case-differing spelling
                # (case-insensitive filesystems): rename every differing
                # segment in order, exactly like _apply_relayout, with
                # matching undo entries (#175, the closed #105 survivor
                # -- a single os.rename only fixes the leaf's casing).
                segs_old = self.old_rel.split("/")
                segs_new = self.new_rel.split("/")
                if len(segs_old) == len(segs_new):
                    current = os.fspath(self.root)
                    for old_seg, new_seg in zip(segs_old, segs_new):
                        previous = os.path.join(current, old_seg)
                        following = os.path.join(current, new_seg)
                        if old_seg != new_seg:
                            os.replace(previous, following)
                            undo.callback(os.replace, following, previous)
                        current = following
            else:
                if not new.parent.exists():
                    new.parent.mkdir()
                    undo.callback(new.parent.rmdir)
                _move_book_directory(old, new)
                undo.callback(_move_book_directory, new, old)
                if old.parent not in (new.parent, self.root):
                    # Undo runs before cleanup. On rollback the old parent again
                    # contains the book, so the attempted rmdir leaves it intact.
                    cleanup.callback(_remove_empty_directory, old.parent)

        if journal is not None:
            # The intent record already carries the full manifest; the
            # dir move is the destructive step, so it is checkpointed
            # (issue #303).
            journal.note_installed(op_index)
        for fmt, name in self.renames:
            source = Path(_format_file_path(os.fspath(new), name, fmt))
            target = Path(_format_file_path(os.fspath(new), self.new_stem, fmt))
            if not source.is_file():
                raise ValueError(f"Catalogued format is missing or invalid: {source}")
            if os.path.lexists(target) and not target.samefile(source):
                raise ValueError(f"Format destination is already occupied: {target}")
            os.rename(source, target)
            undo.callback(os.rename, target, source)


class _PathsMixin:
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
            return True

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
            _contained_path(book_dir, "cover.jpg")
            _contained_path(book_dir, "cover.png")
            self.conn.execute(
                "UPDATE books SET has_cover = 1, last_modified = ? WHERE id = ?",
                (self._now(), book_id),
            )
            self._mark_dirty(book_id)

            def _place(book_dir, data=data):
                os.makedirs(book_dir, exist_ok=True)
                _place_bytes(data, _contained_path(book_dir, "cover.jpg"))
                with contextlib.suppress(OSError):
                    os.unlink(_contained_path(book_dir, "cover.png"))

            operation = _QueuedFileOperation(
                _place, FileOperation("write_cover", book_id)
            )
            self._pending_post_commit.append(("cover", (book_dir, operation)))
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

            if book_dir is not None:
                _contained_path(book_dir, "cover.jpg")
                _contained_path(book_dir, "cover.png")

                def _remove(book_dir):
                    for name in ("cover.jpg", "cover.png"):
                        with contextlib.suppress(OSError):
                            os.unlink(_contained_path(book_dir, name))

                operation = _QueuedFileOperation(
                    _remove, FileOperation("delete_cover", book_id)
                )
                self._pending_post_commit.append(("cover", (book_dir, operation)))
        return changed

    def _book_dir_path(self, book_id: int) -> str | None:
        """The absolute directory of a book, or None when it has no path."""
        row = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if row is None or not row["path"]:
            return None
        return _book_directory(os.path.dirname(self.db_path), row["path"])

    def book_dir_path(self, book_id: int) -> str | None:
        """The book's absolute catalogued directory on the write handle.

        Write-side twin of the private layout reader the path verbs ride:
        reads ``books.path`` through this handle's connection (so callers
        inside a batch see uncommitted rows) and builds
        ``<library root>/<books.path>``. Returns None when the book is
        unknown or its ``path`` column is empty -- the caller decides
        whether that means "prove the book exists" or "uncatalogued row",
        which is exactly the distinction a raw ``SELECT path FROM books``
        cannot make safely inside a write lock (issue #156; bindery's
        install_format retires its last raw read with this).
        """
        return self._book_dir_path(book_id)

    def catalogued_format_path(
        self, book_id: int, fmt: str, verify: bool = True
    ) -> str:
        """Resolve the absolute path of a catalogued format file on the write
        handle.

        Write-side twin of :meth:`cquarry.db.CalibreDB.get_format_path`: reads
        ``books.path`` and ``data.name`` through this handle's connection (so
        callers inside a batch see uncommitted rows) and builds
        ``<library root>/<books.path>/<data.name>.<lower(fmt)>``. Raises
        ValueError when the book or format is unknown and FileNotFoundError
        when ``verify`` is set and the file is missing on disk.
        """
        row = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"Book {book_id} not found")
        drow = self.conn.execute(
            "SELECT name FROM data WHERE book = ? AND upper(format) = upper(?)",
            (book_id, fmt),
        ).fetchone()
        if drow is None:
            avail = [
                r["format"]
                for r in self.conn.execute(
                    "SELECT format FROM data WHERE book = ?", (book_id,)
                )
            ]
            raise ValueError(
                f"Book {book_id} has no {fmt.upper()} format. Available: "
                f"{', '.join(avail) or 'none'}"
            )
        root = os.path.dirname(self.db_path)
        if not row["path"]:
            # The sibling methods' message shape (issue #254): the bare
            # _book_directory refusal ("Invalid library book directory:
            # ''") named the value, not the book.
            raise ValueError(f"Book {book_id} has no path")
        path = _format_file_path(_book_directory(root, row["path"]), drow["name"], fmt)
        if verify and not os.path.exists(path):
            raise FileNotFoundError(f"Format file missing on disk: {path}")
        return path

    def update_path(self, book_id: int) -> bool:
        """Repair a book's directory and format names using its stored metadata.

        Return False if the layout rows already agree. Refuse an occupied
        destination or missing source files needed for the move. Files moved
        by this action are restored if the enclosing batch fails.
        """
        if not self._batch_depth:
            with self.batch():
                return self.update_path(book_id)

        ensure_no_pending(self.db_path, book_id)
        with self._write_tx():
            row = self.conn.execute(
                "SELECT title FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"Book {book_id} not found")
            changed = self._relayout_book_path(
                book_id,
                row["title"] or "",
                self._first_author_name(book_id),
                repair=True,
            )
            if changed:
                self._touch_book(book_id)
            return changed

    def _relayout_book_path(
        self, book_id: int, title: str, first_author: str, *, repair: bool = False
    ) -> bool:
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
        new_rel = construct_book_path(title, [first_author], book_id)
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
            return False
        if repair and (
            self._has_deferred_layout_work(book_id)
            or (
                old_rel != new_rel
                and any(
                    change.book_id == book_id for change in self._pending_file_changes
                )
            )
        ):
            raise ValueError(f"Repair the path for book {book_id} in a separate batch")
        if old_rel and repair:
            try:
                _book_directory(os.path.dirname(self.db_path), old_rel)
            except ValueError as exc:
                raise ValueError(f"Invalid catalogued book path: {old_rel!r}") from exc
        old_dir, new_dir = self._relayout_directories(
            old_rel, new_rel, renames, new_stem
        )
        physical_rel = old_rel
        for kind, queued in reversed(self._pending_post_commit):
            if (
                kind == "relayout"
                and queued[0] == book_id
                and queued[2] == physical_rel
            ):
                physical_rel = queued[1]
        if self.conn.execute(
            "SELECT 1 FROM books WHERE path IN (?, ?) AND id != ?",
            (physical_rel or new_rel, new_rel, book_id),
        ).fetchone():
            raise ValueError(f"Book directory is already occupied: {new_rel}")
        if repair:
            path_repair = _PathRepair(
                book_id,
                Path(self.db_path).parent.resolve(),
                old_rel,
                new_rel,
                renames,
                new_stem,
                bool(formats),
            )
            path_repair.preflight()
        else:
            if physical_rel != old_rel:
                old_dir = (
                    _book_directory(os.path.dirname(self.db_path), physical_rel)
                    if physical_rel
                    else None
                )
            _check_relayout_destination(
                Path(old_dir) if old_dir else None, Path(new_dir)
            )
            if old_dir and os.path.lexists(old_dir) and not os.path.isdir(old_dir):
                raise ValueError(f"Book directory is invalid: {old_dir}")
        # Update the rows in the transaction, so a failed pass rolls them back.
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
        if repair:
            self._pending_file_changes.append(path_repair)
            return True
        op = (book_id, old_rel, new_rel, renames, new_stem)
        # Always queued: the fs half lands only after the rows COMMIT.
        # Inside a batch that is the outermost exit's flush; a bare setter
        # flushes right after its own commit (a failed commit then leaves
        # rows and files in agreement: both old).
        self._pending_post_commit.append(("relayout", op))
        return True

    def _has_deferred_format_work(self, book_id: int, fmt: str | None) -> bool:
        return any(
            kind == "book_fs_op"
            and op[0] == book_id
            and (
                fmt is None
                or op[1] is None
                or op[1] == fmt
                or getattr(op[2], "related_format", None) == fmt
            )
            for kind, op in self._pending_post_commit
        )

    def _has_deferred_layout_work(self, book_id: int, fmt: str | None = None) -> bool:
        for kind, op in self._pending_post_commit:
            if kind == "relayout" and op[0] == book_id:
                _, old, new, renames, _ = op
                if (
                    fmt is None
                    or old != new
                    or any(f.upper() == fmt for f, _ in renames)
                ):
                    return True
        return self._has_deferred_format_work(book_id, fmt)

    def _retarget_repaired_covers(self) -> None:
        """Point queued cover changes at directories moved before commit."""
        library = os.path.dirname(self.db_path)
        moves = {
            os.path.normcase(
                os.path.normpath(_book_directory(library, change.old_rel))
            ): _book_directory(library, change.new_rel)
            for change in self._pending_file_changes
            if isinstance(change, _PathRepair)
            and change.old_rel
            and change.old_rel != change.new_rel
        }
        if not moves:
            return
        for index, (kind, op) in enumerate(self._pending_post_commit):
            if kind == "cover":
                book_dir, apply = op
                new = moves.get(os.path.normcase(os.path.normpath(book_dir)))
                if new is not None:
                    self._pending_post_commit[index] = (kind, (new, apply))

    def pending_file_operations(self) -> tuple[FileOperation, ...]:
        """The unflushed post-commit tail, as preview-shaped records
        (issue #254).

        After a flush failure the queue keeps the committed batch's
        remaining file work; this is the public inspection half of
        recovering from it (the refusal message on a later
        :meth:`dry_run` names the same tail). Entries that carry no
        book id in the queue (cover writes, raw ``fs_op`` closures)
        report ``book_id=0``; ``book_fs_op`` entries that carry a
        preview record pass it through verbatim.
        """
        out: list[FileOperation] = []
        for kind, op in self._pending_post_commit:
            if kind == "removal":
                book_id, path, _mode = op
                out.append(FileOperation("removal", book_id, destination=path))
            elif kind == "relayout":
                book_id, old_rel, new_rel, _renames, _stem = op
                out.append(FileOperation("relayout", book_id, old_rel, new_rel))
            elif kind == "cover":
                book_dir, queued = op
                # The queued wrapper carries the real preview (write vs
                # delete and the book id); only the destination is
                # re-anchored to the directory this tail entry targets
                # (issue #254 review).
                preview = replace(queued.preview_file_operation, destination=book_dir)
                out.append(preview)
            elif kind == "book_fs_op":
                book_id, fmt, callable_ = op
                preview = getattr(callable_, "preview_file_operation", None)
                if preview is not None:
                    out.append(preview)
                else:
                    out.append(FileOperation("book_fs_op", book_id, format=fmt))
            else:  # "fs_op": a raw deferred closure
                out.append(FileOperation("fs_op", 0))
        return tuple(out)

    def flush_pending_file_operations(self) -> int:
        """Retry a failed post-commit tail outside a write (issue #254).

        Runs the same causal-ordered flush the batch exit runs, so a
        transient filesystem failure after SQLite committed can be
        completed by the caller without starting a new write batch.
        Returns the number of operations completed. Refuses inside an
        active ``batch()`` -- there the queue belongs to the batch's own
        exit.
        """
        self._require_live_writer()
        if self._batch_depth:
            raise RuntimeError(
                "flush_pending_file_operations owns the queue outside a "
                "batch; the active batch flushes its own tail on exit"
            )
        pending = len(self._pending_post_commit)
        self._flush_pending_post_commit()
        # A retry tail a flush failure left behind carries this batch's
        # journals; a successful retry completes them like any exit.
        self._complete_recovery_journals()
        return pending - len(self._pending_post_commit)

    def _flush_pending_post_commit(self) -> None:
        """Run deferred file work in call order after the outermost commit.

        If an operation fails, retry it and the remaining entries. Replaying
        a cover write after a successful move could recreate the old directory.
        """
        pending = self._pending_post_commit
        completed = 0
        try:
            for kind, op in pending:
                if kind == "removal":
                    self._remove_book_dir(*op)
                elif kind == "relayout":
                    self._apply_relayout(op)
                elif kind == "cover":
                    book_dir, apply = op
                    root = os.path.dirname(self.db_path)
                    apply(_book_directory(root, os.path.relpath(book_dir, root)))
                elif kind == "book_fs_op":
                    _book_id, _fmt, apply = op
                    apply()
                else:  # "fs_op": the deferred closure itself
                    op()
                completed += 1
        finally:
            del pending[:completed]

    def _relayout_directories(
        self, old_rel: str, new_rel: str, renames: list[tuple[str, str]], new_stem: str
    ) -> tuple[str | None, str]:
        root = os.path.dirname(self.db_path)
        old_dir = _book_directory(root, old_rel) if old_rel else None
        new_dir = _book_directory(root, new_rel)
        for fmt, name in renames:
            _format_file_path(old_dir or new_dir, name, fmt)
            _format_file_path(old_dir or new_dir, new_stem, fmt)
        return old_dir, new_dir

    def _apply_relayout(self, op: tuple) -> None:
        """Move a book's files in queue order and undo a partial relayout."""
        _book_id, old_rel, new_rel, renames, new_stem = op
        root = os.path.dirname(self.db_path)
        old_dir, new_dir = self._relayout_directories(
            old_rel, new_rel, renames, new_stem
        )
        old = Path(old_dir) if old_dir else None
        new = Path(new_dir)
        same_directory = _check_relayout_destination(old, new)
        if old is None or not os.path.lexists(old):
            return  # A missing directory allows a catalogue-only correction.
        if not old.is_dir():
            raise ValueError(f"Book directory is invalid: {old}")
        with contextlib.ExitStack() as undo:
            if old != new and same_directory:
                current = Path(root)
                for old_seg, new_seg in zip(
                    old_rel.split("/"), new_rel.split("/"), strict=True
                ):
                    previous = current / old_seg
                    following = current / new_seg
                    if old_seg != new_seg:
                        os.replace(previous, following)
                        undo.callback(os.replace, following, previous)
                    current = following
            elif old != new:
                new.parent.mkdir(parents=True, exist_ok=True)
                _move_book_directory(old, new)
                undo.callback(_move_book_directory, new, old)
            for fmt, old_name in renames:
                src = _format_file_path(new_dir, old_name, fmt)
                dest = _format_file_path(new_dir, new_stem, fmt)
                if src == dest or not os.path.exists(src):
                    continue
                if os.path.lexists(dest) and not os.path.samefile(src, dest):
                    if not os.path.isfile(dest):
                        raise ValueError(
                            f"Format destination is already occupied: {dest}"
                        )
                    # Keep both format files when the new stem is occupied (#27).
                    n = 1
                    while os.path.lexists(
                        spared := os.path.join(
                            new_dir, f"{new_stem}.collision-{n}.{fmt.lower()}"
                        )
                    ):
                        n += 1
                    os.rename(dest, spared)
                    undo.callback(os.rename, spared, dest)
                os.replace(src, dest)
                undo.callback(os.replace, dest, src)
            undo.pop_all()
        if old.parent not in (new.parent, Path(root)):
            _remove_empty_directory(old.parent)

    def _remove_book_dir(self, book_id: int, book_dir: str, mode: str) -> None:
        root = os.path.dirname(self.db_path)
        book_dir = _book_directory(root, os.path.relpath(book_dir, root))
        if not os.path.isdir(book_dir):
            # Idempotent: a retried flush (an earlier pass's flush failure
            # leaves its queue populated) must not move or rmtree a
            # directory that is already gone.
            return
        if mode == "trash":
            trash_b = _contained_path(root, self._TRASH_DIR_NAME, "b")
            dest = _contained_path(trash_b, str(book_id))
            os.makedirs(trash_b, exist_ok=True)
            if os.path.lexists(dest):
                raise ValueError(f"Book trash destination is already occupied: {dest}")
            _move_book_directory(Path(book_dir), Path(dest))
        else:  # permanent
            shutil.rmtree(book_dir, ignore_errors=True)
        # Upstream removes an emptied parent (the author directory) too.
        parent = os.path.dirname(book_dir)
        if parent != os.path.dirname(self.db_path):
            with contextlib.suppress(OSError):
                os.rmdir(parent)  # only succeeds when empty
