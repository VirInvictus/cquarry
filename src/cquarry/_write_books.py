"""Book creation/copy/removal, format & original-format management, FTS queue, and pages mixin."""

from __future__ import annotations

import contextlib
import filecmp
import hashlib
import json
import math
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from cquarry._internal import file_sha256
from cquarry._write_entities import _clean_identifier
from cquarry._write_paths import (
    _construct_file_name,
    _FormatRemove,
    _OriginalRestore,
    _OriginalSave,
    _OriginalSweep,
    _PathRepair,
    _place_bytes,
    _place_stream,
    _QueuedBookFS,
    _QueuedRelayout,
    _QueuedRemoval,
    _reject_extension_name,
    _reject_unsafe_format_parts,
    _remove_empty_directory,
)
from cquarry._write_prefs import _unframe_conversion_blob
from cquarry._write_recovery import (
    RecoveryJournal,
    RecoveryOp,
    RecoveryPendingError,
    pending_book_ids,
)
from cquarry._write_trash import _trash_format_code
from cquarry._write_tx import _normalize_pubdate, _normalize_ws, _reject_boolean_numbers
from cquarry.helpers import (
    _book_directory,
    _contained_path,
    _format_file_path,
    _publish_no_clobber,
    author_to_author_sort,
    construct_book_path,
    sniff_image_format,
)
from cquarry.helpers import title_sort as _title_sort

if TYPE_CHECKING:
    from cquarry.db import CalibreDB


@dataclass(frozen=True)
class FormatInstallReceipt:
    """The bytes and catalogue destination published by a committed install."""

    book_id: int
    format: str
    destination: str
    size: int
    sha256: str


def _sha256(path: Path) -> str:
    return file_sha256(str(path))


def _planned_source_sha256(source: Path, expected: str | None) -> str:
    if expected is not None and (
        not isinstance(expected, str)
        or len(expected) != 64
        or any(character not in "0123456789abcdefABCDEF" for character in expected)
    ):
        raise ValueError("expected_source_digest must be a 64-digit SHA-256 hex digest")
    digest = _sha256(source)
    if expected is not None and digest != expected.lower():
        raise ValueError(f"the source does not match the expected SHA-256: {source}")
    return digest


@dataclass(frozen=True)
class _FormatSwap:
    book_id: int
    fmt: str
    target: Path
    source: Path
    size: int
    expected_digest: str | None
    original: Path | None
    library: Path
    source_sha256: str
    create: bool = False
    adopted: bool = False

    def install(
        self,
        cleanup: contextlib.ExitStack,
        undo: contextlib.ExitStack,
        *,
        journal: Any = None,
        op_index: int = 0,
    ) -> FormatInstallReceipt:
        _contained_path(
            os.fspath(self.library), *self.target.relative_to(self.library).parts
        )
        if self.create:
            if self.target.exists():
                raise ValueError(f"An untracked format already exists: {self.target}")
            for parent in reversed(self.target.parent.parents):
                if parent.is_relative_to(self.library) and not parent.exists():
                    parent.mkdir()
                    cleanup.callback(_remove_empty_directory, parent)
            if not self.target.parent.exists():
                self.target.parent.mkdir()
                cleanup.callback(_remove_empty_directory, self.target.parent)
        elif not self.target.is_file():
            raise ValueError(
                f"the catalogued format is no longer a regular file: {self.target}"
            )
        directory = Path(
            cleanup.enter_context(
                tempfile.TemporaryDirectory(
                    prefix=".cquarry-format-", dir=self.target.parent
                )
            )
        )
        if journal is not None:
            # Record the staging directory as soon as it exists: process
            # death skips the in-process cleanup, and recovery reaps the
            # recorded directory with the record (#356).
            journal.note_paths(
                op_index,
                stage_dir_rel=os.path.relpath(
                    os.fspath(directory), os.fspath(self.library)
                ),
            )
        staged = directory / "replacement"
        shutil.copyfile(self.source, staged)
        if staged.stat().st_size != self.size:
            raise ValueError(
                f"the replacement changed size after planning: {self.source}"
            )
        digest = _sha256(staged)
        if digest != self.source_sha256:
            raise ValueError(
                f"the replacement digest changed after planning: {self.source}"
            )
        if (
            self.expected_digest is not None
            and _sha256(self.target) != self.expected_digest
        ):
            raise ValueError(
                f"the catalogued format changed after planning: {self.target}"
            )
        if not self.create:
            shutil.copymode(self.target, staged)
        with staged.open("rb") as stream:
            os.fsync(stream.fileno())
        receipt = FormatInstallReceipt(
            self.book_id, self.fmt, os.fspath(self.target), self.size, digest
        )

        if self.create:
            # The shared no-clobber publication (issue #259): os.link
            # fast path, exclusive-create copy fallback, partial-copy
            # cleanup on failure -- the #220 hardening _FormatSwap's
            # hand-rolled fallback used to lack.
            _publish_no_clobber(os.fspath(staged), os.fspath(self.target))
            undo.callback(self.target.unlink)
            if journal is not None:
                # The intent recorded the target and the parent dirs the
                # publish may have created; a rolled-back batch's file is
                # recovery's to remove (issue #303 phase 2).
                journal.note_installed(op_index)
            return receipt

        backup = directory / "original"
        try:
            os.link(self.target, backup)
        except OSError:
            shutil.copy2(self.target, backup)
        if journal is not None:
            # Durable intent BEFORE the destructive step (issue #303): the
            # backup is the rollback data, so its path goes to disk first.
            journal.note_backup(
                op_index,
                os.path.relpath(os.fspath(backup), os.fspath(self.library)),
            )
        if self.original is not None:
            self._save_original(backup, self.original, undo)
            if journal is not None:
                # The created original rides the record so a converged-
                # before restore removes it alongside the swap; otherwise
                # a rolled-back batch strands an untracked ORIGINAL_<fmt>
                # that blocks every later preserve_original swap (#356).
                journal.note_paths(
                    op_index,
                    original_rel=os.path.relpath(
                        os.fspath(self.original), os.fspath(self.library)
                    ),
                )
        os.replace(staged, self.target)
        # The undo entry exists BEFORE the journal notes the install: a
        # journal-write failure (disk full) after the destructive step
        # must still leave the restore registered (review, 2026-12-27).
        undo.callback(os.replace, backup, self.target)
        if journal is not None:
            journal.note_installed(op_index)
        return receipt

    @staticmethod
    def _save_original(
        source: Path, original: Path, undo: contextlib.ExitStack
    ) -> None:
        try:
            _publish_no_clobber(os.fspath(source), os.fspath(original))
            undo.callback(original.unlink)
        except FileExistsError as exc:
            raise ValueError(
                f"An untracked original already exists: {original}"
            ) from exc


class _BooksMixin:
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
        self._require_live_writer()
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
        _reject_boolean_numbers(size=size)
        fmt = fmt.strip().upper()
        name = name.strip()
        if not fmt or not name:
            raise ValueError("Format and name must not be empty")
        _reject_extension_name(fmt, name)
        _reject_unsafe_format_parts(fmt, name)
        if size < 0:
            raise ValueError(f"Format size must not be negative, got {size}")
        # The row write participates in recovery classification (data-row
        # witnesses); an unresolved journal naming this book refuses (#354).
        self._ensure_no_pending(book_id)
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
            return True

    def _has_pending_format_swap(self, book_id: int, fmt: str | None = None) -> bool:
        return any(
            isinstance(change, _FormatSwap)
            and change.book_id == book_id
            and (
                fmt is None
                or fmt == change.fmt
                or (change.original is not None and fmt == f"ORIGINAL_{change.fmt}")
            )
            for change in self._pending_file_changes
        )

    def _preflight_format_install(
        self, book_id: int, fmt: str, source: str, *, original: bool = False
    ) -> str | None:
        """The read-only half of add_format_file's refusals (issue #253).

        Dry-run plans run this instead of the verb itself: the layout
        work, source-file, pathless-destination, and untracked-target
        preconditions surface at plan time without touching disk or
        rows. Validate catalogued replacements in the same way as apply.
        Returns the path a new format would take. ``original`` admits the
        ORIGINAL_ formats a book merge brings over.
        """
        fmt = fmt.strip().upper()
        # The same format-code validation add_format_file applies
        # (issue #253 review): a plan must not carry a code the live
        # loop refuses.
        if (
            not fmt
            or not fmt.replace("_", "").isalnum()
            or (fmt.startswith("ORIGINAL_") and not original)
        ):
            raise ValueError(f"Invalid format: {fmt!r}")
        if self._has_deferred_layout_work(book_id, fmt) or any(
            isinstance(change, _PathRepair) and change.book_id == book_id
            for change in self._pending_file_changes
        ):
            raise ValueError("Add the format in a separate batch from file layout work")
        source_path = Path(source).resolve(strict=True)
        if not source_path.is_file() or not source_path.stat().st_size:
            raise ValueError(f"Source must be a nonempty regular file: {source}")
        if self.conn.execute(
            "SELECT 1 FROM data WHERE book = ? AND upper(format) = ?",
            (book_id, fmt),
        ).fetchone():
            self._replacement_target(book_id, fmt, source_path)
            return None
        book = self.conn.execute(
            "SELECT path, title FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if book is None:
            raise ValueError(f"Book {book_id} not found")
        author = self._first_author_name(book_id)
        relpath = book["path"] or construct_book_path(book["title"], [author], book_id)
        directory = _book_directory(os.fspath(Path(self.db_path).parent), relpath)
        if not book["path"] and os.path.exists(directory):
            raise ValueError(f"Book directory already exists: {directory}")
        stem = self.conn.execute(
            "SELECT name FROM data WHERE book = ? AND name != '' ORDER BY id LIMIT 1",
            (book_id,),
        ).fetchone()
        name = (
            stem["name"]
            if stem
            else _construct_file_name(book["title"], author, len(fmt) + 1)
        )
        target = _format_file_path(directory, name, fmt)
        if os.path.lexists(target):
            raise ValueError(f"Untracked file occupies the format path: {target}")
        return target

    def _replacement_target(
        self, book_id: int, fmt: str, source: Path
    ) -> tuple[Path, str]:
        row = self.conn.execute(
            "SELECT name FROM data WHERE book = ? AND UPPER(format) = ?",
            (book_id, fmt),
        ).fetchone()
        directory = self._book_dir_path(book_id)
        if row is None or directory is None:
            raise ValueError(f"book {book_id} has no catalogued {fmt} file")
        self._refuse_shared_book_folder(
            book_id, "repair the catalogue before replacing its files"
        )
        name = row["name"]
        target = Path(_format_file_path(directory, name, fmt))
        if not target.is_file():
            raise ValueError(f"invalid catalogued format path: {target}")
        if source.samefile(target):
            raise ValueError(f"replacement is the catalogued file: {target}")
        if any(
            isinstance(change, _FormatSwap) and change.target == target
            for change in self._pending_file_changes
        ):
            raise ValueError(f"the batch already replaces {target}")
        return target, name

    def last_format_install_receipts(self) -> tuple[FormatInstallReceipt, ...]:
        """Return the installs from this handle's most recent committed format batch."""
        return self._last_format_install_receipts

    def add_format_file(
        self,
        book_id: int,
        fmt: str,
        source: str | os.PathLike[str],
        *,
        replace: bool = True,
        preserve_original: bool = False,
        expected_digest: str | None = None,
        expected_source_digest: str | None = None,
        adopt_untracked: bool = False,
    ) -> bool:
        """Atomically install or replace a format and queue page and FTS work.

        Refuse untracked files at the destination unless ``adopt_untracked``
        is set, which stages the source over an existing untracked destination
        inside the same transaction; the pre-existing file is restored if the
        batch fails. Keep the source available until the enclosing batch ends.
        Pass the reviewed source SHA-256 as ``expected_source_digest`` to
        pin it across review and installation. ``expected_digest`` describes
        the existing destination and is accepted for replacements only.
        """
        fmt = fmt.strip().upper()
        if not fmt or not fmt.replace("_", "").isalnum() or fmt.startswith("ORIGINAL_"):
            raise ValueError(f"Invalid format: {fmt!r}")
        return self._add_format_file(
            book_id,
            fmt,
            source,
            replace=replace,
            preserve_original=preserve_original,
            expected_digest=expected_digest,
            expected_source_digest=expected_source_digest,
            adopt_untracked=adopt_untracked,
        )

    def _add_format_file(
        self,
        book_id: int,
        fmt: str,
        source: str | os.PathLike[str],
        *,
        replace: bool = False,
        preserve_original: bool = False,
        expected_digest: str | None = None,
        expected_source_digest: str | None = None,
        adopt_untracked: bool = False,
    ) -> bool:
        """:meth:`add_format_file` for a checked code. A book merge also brings
        over ORIGINAL_ formats, which the public verb refuses."""
        self._ensure_no_pending(book_id)
        self._ensure_fts_attached()
        with (
            self.batch() if not self._batch_depth else contextlib.nullcontext(),
            self._write_tx(),
        ):
            self._require_book(book_id)
            existing = self.conn.execute(
                "SELECT name FROM data WHERE book = ? AND upper(format) = ?",
                (book_id, fmt),
            ).fetchone()
            if existing is not None:
                if not replace:
                    raise ValueError(f"Book {book_id} already has a {fmt} format")
                if adopt_untracked:
                    raise ValueError(
                        "adopt_untracked applies only when the format row is absent"
                    )
                return self.replace_format_file(
                    book_id,
                    fmt,
                    source,
                    preserve_original=preserve_original,
                    expected_digest=expected_digest,
                    expected_source_digest=expected_source_digest,
                )
            if expected_digest is not None:
                raise ValueError("expected_digest requires an existing format")
            if self._has_deferred_layout_work(book_id, fmt) or any(
                isinstance(change, _PathRepair) and change.book_id == book_id
                for change in self._pending_file_changes
            ):
                raise ValueError(
                    "Add the format in a separate batch from file layout work"
                )
            source_path = Path(source).resolve(strict=True)
            if not source_path.is_file() or not (size := source_path.stat().st_size):
                raise ValueError(f"Source must be a nonempty regular file: {source}")
            source_digest = _planned_source_sha256(source_path, expected_source_digest)
            library = Path(self.db_path).parent
            book = self.conn.execute(
                "SELECT path, title FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            author = self._first_author_name(book_id)
            relpath = book["path"]
            if not relpath:
                relpath = construct_book_path(book["title"], [author], book_id)
                directory = _book_directory(os.fspath(library), relpath)
                if os.path.exists(directory):
                    raise ValueError(f"Book directory already exists: {directory}")
                self.conn.execute(
                    "UPDATE books SET path = ? WHERE id = ?", (relpath, book_id)
                )
            else:
                directory = _book_directory(os.fspath(library), relpath)
            stem = self.conn.execute(
                "SELECT name FROM data WHERE book = ? AND name != '' ORDER BY id LIMIT 1",
                (book_id,),
            ).fetchone()
            name = (
                stem["name"]
                if stem
                else _construct_file_name(book["title"], author, len(fmt) + 1)
            )
            file_path = Path(_format_file_path(directory, name, fmt))
            adopted = file_path.exists()
            if adopted:
                if not adopt_untracked:
                    raise ValueError(f"An untracked format already exists: {file_path}")
                if not file_path.is_file():
                    raise ValueError(
                        f"the untracked path is not a regular file: {file_path}"
                    )
                # Untracked here can still mean catalogued by the other book.
                self._refuse_shared_book_folder(
                    book_id, "repair the catalogue before replacing its files"
                )
            self.add_format(book_id, fmt, name, size)
            self._pending_file_changes.append(
                _FormatSwap(
                    book_id,
                    fmt,
                    file_path,
                    source_path,
                    size,
                    None,
                    None,
                    library,
                    source_digest,
                    create=not adopted,
                    adopted=adopted,
                )
            )
        return True

    def remove_format(
        self,
        book_id: int,
        fmt: str,
        *,
        delete_files: Literal["trash", "permanent"] | None = None,
    ) -> bool:
        """Drop a format row from ``data``. Returns True when removed.

        The FTS sidecar's queue entry for the pair is cleared too (when the
        sidecar exists), so Calibre never re-extracts a vanished file; the
        stale ``books_text`` row is Calibre's own to clean (see
        :meth:`_clear_fts_dirty`). With ``delete_files``, queue a trash move
        or permanent deletion of the file after the database commits. That
        raises ValueError when another book shares the folder; the row-only
        form still works."""
        if delete_files not in (None, "trash", "permanent"):
            raise ValueError("delete_files must be None, 'trash', or 'permanent'")
        # Every path through here writes a data-row witness recovery
        # classifies against, and delete_files queues file work besides
        # (#303, guard widened to the row-only path in #354).
        self._ensure_no_pending(book_id)
        self._ensure_fts_attached()
        with self._write_tx(flush=delete_files is not None):
            self._require_book(book_id)
            fmt = fmt.strip().upper()
            if self._has_pending_format_swap(book_id, fmt):
                raise ValueError(
                    "Remove the format in a separate batch from its replacement"
                )
            if self._has_deferred_format_work(book_id, fmt):
                raise ValueError(
                    "Remove the format in a separate batch from queued format work"
                )
            if delete_files is not None:
                self._queue_format_removal(book_id, fmt, trash=delete_files == "trash")
            before = self.conn.total_changes
            self.conn.execute(
                "DELETE FROM data WHERE book = ? AND upper(format) = upper(?)",
                (book_id, fmt),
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
            return changed

    def _queue_format_removal(self, book_id: int, fmt: str, *, trash: bool) -> None:
        if trash:
            # The trash verbs restore by format code, so an untrashable one
            # is refused at plan time, before any file probing (#174) --
            # the refusal must not depend on the row's file existing.
            _trash_format_code(fmt)
        row = self.conn.execute(
            "SELECT b.path, d.name FROM data d JOIN books b ON b.id = d.book "
            "WHERE d.book = ? AND upper(d.format) = ?",
            (book_id, fmt),
        ).fetchone()
        if row is None or not row["path"]:
            return
        self._refuse_shared_book_folder(
            book_id, "remove only the format row to repair it"
        )
        if self._has_deferred_layout_work(book_id, fmt) or any(
            isinstance(change, _PathRepair)
            and change.book_id == book_id
            and change.affects_format(fmt)
            for change in self._pending_file_changes
        ):
            raise ValueError(
                "Remove the format in a separate batch from file layout work"
            )
        library = os.path.dirname(self.db_path)
        relpath, name = row["path"], row["name"]
        source = _format_file_path(_book_directory(library, relpath), name, fmt)
        if not os.path.lexists(source):
            return
        if not os.path.isfile(source):
            raise ValueError(f"Format is not a regular file: {source}")
        if trash:
            destination = _contained_path(
                self._trash_entry_path("f", book_id), fmt.lower()
            )
            if os.path.exists(destination):
                raise ValueError(
                    f"The trash already contains a {fmt} file for book {book_id}"
                )

        operation = _FormatRemove(book_id, fmt, library, relpath, name, trash)
        self._pending_post_commit.append(_QueuedBookFS(book_id, fmt, operation))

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
        _reject_boolean_numbers(size=size)
        fmt = fmt.strip().upper()
        name = name.strip()
        if not fmt or not name:
            raise ValueError("Format and name must not be empty")
        _reject_extension_name(fmt, name)
        _reject_unsafe_format_parts(fmt, name)
        if size < 0:
            raise ValueError(f"Format size must not be negative, got {size}")
        # Same recovery-classification participation as add_format (#354).
        self._ensure_no_pending(book_id)
        size = int(size)  # uncompressed_size stores integers, like add_format
        # ATTACH must precede the transaction (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self._write_tx():
            self._require_book(book_id)
            if self._has_pending_format_swap(book_id, fmt):
                raise ValueError(
                    "Change the format row in a separate batch from its file swap"
                )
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

    def replace_format_file(
        self,
        book_id: int,
        fmt: str,
        source: str | os.PathLike[str],
        *,
        expected_digest: str | None = None,
        expected_source_digest: str | None = None,
        preserve_original: bool = False,
    ) -> bool:
        """Replace an existing format's bytes and sync its metadata in one batch.

        Keep the catalogued name. When requested, save the previous bytes as
        ORIGINAL_<FMT> if the book has no such registered format. Pass
        ``expected_digest`` for the current destination bytes and
        ``expected_source_digest`` for the reviewed replacement bytes.
        Keep the source available until the batch exits. Commit a pending
        path change for the same book before replacing its format.
        """
        self._ensure_fts_attached()
        if not self._batch_depth:
            with self.batch():
                return self.replace_format_file(
                    book_id,
                    fmt,
                    source,
                    expected_digest=expected_digest,
                    expected_source_digest=expected_source_digest,
                    preserve_original=preserve_original,
                )

        fmt = fmt.strip().upper()
        if not fmt or not fmt.replace("_", "").isalnum() or fmt.startswith("ORIGINAL_"):
            raise ValueError(f"cannot replace format {fmt!r}")
        self._ensure_no_pending(book_id)
        replacement = Path(source).resolve(strict=True)
        if not replacement.is_file() or not (size := replacement.stat().st_size):
            raise ValueError(f"replacement must be a nonempty regular file: {source}")

        with self._write_tx():
            if self._has_deferred_layout_work(book_id, fmt) or any(
                isinstance(change, _PathRepair)
                and change.book_id == book_id
                and change.affects_format(fmt)
                for change in self._pending_file_changes
            ):
                raise ValueError(
                    f"Replace the format for book {book_id} in a separate batch "
                    "after the queued file work has committed"
                )
            target, name = self._replacement_target(book_id, fmt, replacement)
            source_digest = _planned_source_sha256(replacement, expected_source_digest)
            directory = os.fspath(target.parent)

            original = None
            original_fmt = f"ORIGINAL_{fmt}"
            if (
                preserve_original
                and self.conn.execute(
                    "SELECT 1 FROM data WHERE book = ? AND UPPER(format) = ?",
                    (book_id, original_fmt),
                ).fetchone()
                is None
            ):
                original = Path(_format_file_path(directory, name, original_fmt))
                if os.path.lexists(original):
                    raise ValueError(
                        f"An untracked original already exists: {original}"
                    )
                self.add_format(book_id, original_fmt, name, target.stat().st_size)
            self.set_format(book_id, fmt, name, size)
            # Older libraries have no pages table or predate these columns.
            page_columns = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(books_pages_link)")
            }
            if {"format", "format_size", "needs_scan"} <= page_columns:
                self.conn.execute(
                    "UPDATE books_pages_link SET format_size = ?, needs_scan = 1 "
                    "WHERE book = ? AND UPPER(format) = ?",
                    (size, book_id, fmt),
                )
            self._pending_file_changes.append(
                _FormatSwap(
                    book_id,
                    fmt,
                    target,
                    replacement,
                    size,
                    expected_digest,
                    original,
                    Path(self.db_path).parent,
                    source_digest,
                )
            )
        return True

    def refresh_format_sizes(self) -> int:
        """Sync every ``data.uncompressed_size`` against the file on disk
        (issue #35, upstream ``cache.refresh_format_sizes``): one pass
        over catalogued format paths, skipping missing files and rows
        without a format code.
        Returns how many rows changed; the rows commit through the write
        connection, and a read-side holder must
        :meth:`refresh() <CalibreDB.refresh>` before its cache sees them.
        """
        # A pending pre-commit format_swap journals row-size witnesses:
        # this pass would overwrite data.uncompressed_size with the
        # uncommitted file's new size and corrupt the classification
        # (#382), so any unresolved journal blocks the refresh.
        self._ensure_library_clear()
        changed = 0
        with self._write_tx():
            # One join builds every catalogued format path exactly like the
            # read side's format_path_index (the writer has no CalibreDB
            # read connection to borrow it from).
            for row_id, fmt, rel_path, name, stored in self.conn.execute(
                "SELECT d.id, d.format, b.path, d.name, d.uncompressed_size FROM data d "
                "JOIN books b ON b.id = d.book WHERE b.path != '' "
                "AND d.name != '' AND d.format != ''"
            ).fetchall():
                try:
                    directory = _book_directory(os.path.dirname(self.db_path), rel_path)
                    path = _format_file_path(directory, name, fmt)
                except ValueError:
                    continue
                if not os.path.isfile(path):
                    continue
                actual = os.path.getsize(path)
                if stored != actual:
                    self.conn.execute(
                        "UPDATE data SET uncompressed_size = ? WHERE id = ?",
                        (actual, row_id),
                    )
                    changed += 1
        return changed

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
        if isinstance(book_ids, bool):
            raise TypeError("book_ids must be an id or a sequence of ids, got bool")
        if isinstance(book_ids, int):
            book_ids = [book_ids]
        book_ids = list(book_ids)
        if any(isinstance(book_id, bool) for book_id in book_ids):
            raise TypeError(f"book_ids must be ids, got a bool element: {book_ids!r}")
        if not self._table_exists("books_pages_link"):
            raise ValueError("Schema predates books_pages_link")
        changed = 0
        with self._write_tx():
            for book_id in book_ids:
                cur = self.conn.execute(
                    "UPDATE books_pages_link SET needs_scan = 1 "
                    "WHERE book = ? AND needs_scan = 0",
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
        _reject_boolean_numbers(
            pages=pages, algorithm=algorithm, format_size=format_size
        )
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
            return True

    def _require_original_format_layout(self, book_id: int, fmt: str) -> None:
        if (
            self._has_deferred_layout_work(book_id, fmt)
            or self._has_deferred_format_work(book_id, f"ORIGINAL_{fmt}")
            or self._has_pending_format_swap(book_id, fmt)
            or any(
                isinstance(change, _PathRepair)
                and change.book_id == book_id
                and (
                    change.affects_format(fmt)
                    or change.affects_format(f"ORIGINAL_{fmt}")
                )
                for change in self._pending_file_changes
            )
        ):
            raise ValueError(
                "Change the original format in a separate batch from file or layout changes"
            )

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
        # Copies a real file beside the original; an unresolved journal
        # naming this book refuses (#354). Its own batch's records are
        # exempt inside.
        self._ensure_no_pending(book_id)
        # Attach before the batch opens so the nested add_format/set_format
        # can always queue (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self.batch():
            self._require_book(book_id)
            self._require_original_format_layout(book_id, fmt)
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
            src_path = _format_file_path(book_dir, src["name"], fmt)
            if not os.path.isfile(src_path):
                return False
            self._refuse_shared_book_folder(
                book_id, "repair the catalogue before saving an original"
            )
            size = os.path.getsize(src_path)
            nfmt = "ORIGINAL_" + fmt
            orig = self.conn.execute(
                "SELECT id, name FROM data WHERE book = ? AND upper(format) = ?",
                (book_id, nfmt),
            ).fetchone()
            # The journal's row witness: on the overwrite path the
            # ORIGINAL row pre-exists the batch and survives a rollback,
            # so the renamed stem pair -- not existence -- decides the
            # commit window (issue #303 review).
            prev_name = orig["name"] if orig is not None else None
            if orig is None:
                self.add_format(book_id, nfmt, src["name"], size)
            else:
                self.set_format(book_id, nfmt, src["name"], size)
                old_path = _format_file_path(book_dir, orig["name"], nfmt)
                old_name = src["name"]

                if orig["name"] != old_name:
                    operation = _OriginalSweep(
                        book_id, nfmt, old_path, orig["name"], old_name
                    )
                    self._pending_post_commit.append(
                        _QueuedBookFS(book_id, fmt, operation)
                    )
            dest = _format_file_path(book_dir, src["name"], nfmt)

            operation = _OriginalSave(
                book_id, fmt, nfmt, src_path, dest, size, prev_name, src["name"]
            )
            self._pending_post_commit.append(_QueuedBookFS(book_id, fmt, operation))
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
        self._ensure_no_pending(book_id)
        fmt = nfmt[len("ORIGINAL_") :]
        # Attach before the batch opens so the restored format can always
        # be queued (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self.batch():
            self._require_book(book_id)
            self._require_original_format_layout(book_id, fmt)
            orig = self.conn.execute(
                "SELECT id, name FROM data WHERE book = ? AND upper(format) = ?",
                (book_id, nfmt),
            ).fetchone()
            if orig is None:
                return False
            book_dir = self._book_dir_path(book_id)
            if book_dir is None:
                return False
            orig_path = _format_file_path(book_dir, orig["name"], nfmt)
            if not os.path.isfile(orig_path):
                return False
            self._refuse_shared_book_folder(
                book_id, "repair the catalogue before restoring an original"
            )
            size = os.path.getsize(orig_path)
            target = self.conn.execute(
                "SELECT id, name FROM data WHERE book = ? AND upper(format) = ?",
                (book_id, fmt),
            ).fetchone()
            if target is None:
                self.add_format(book_id, fmt, orig["name"], size)
                dest_stem = orig["name"]
            else:
                self.set_format(book_id, fmt, target["name"], size)
                dest_stem = target["name"]
            # The bytes on disk changed even when the row was already
            # correct (an honest set_format no-op): queue re-extraction
            # unconditionally -- INSERT OR IGNORE dedupes when the row
            # change already queued it.
            self._mark_fts_dirty(book_id, fmt)
            dest = _format_file_path(book_dir, dest_stem, fmt)

            # Clear the original's row before queueing this operation, which
            # reserves both formats until the batch has flushed.
            self.remove_format(book_id, nfmt)
            operation = _OriginalRestore(book_id, fmt, nfmt, orig_path, dest, size)
            self._pending_post_commit.append(_QueuedBookFS(book_id, fmt, operation))
        return True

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
        tags: list[str] | None = None,
        series: str | None = None,
        series_index: float | Literal["auto"] | None = None,
        rating: float | None = None,
        comments: str | None = None,
        languages: list[str] | None = None,
        author_sort: str | None = None,
        title_sort: str | None = None,
        timestamp: str | date | datetime | None = None,
        automerge: Literal[
            "disabled", "ignore", "overwrite", "new_record"
        ] = "disabled",
        merge_into: int | None = None,
        apply_defaults: bool = True,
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
        Optional metadata is applied using the normal setters. Explicit
        tags override the library's new-book tags. Sort keys supplied by the
        caller are stored verbatim. An enabled automerge policy uses an
        existing match supplied as ``merge_into``; ``new_record`` creates a new
        book when a format conflicts. Reused books receive formats only.
        An empty or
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
        _reject_boolean_numbers(rating=rating, series_index=series_index)
        title = (title or "").strip() or "Unknown"
        if isinstance(authors, (str, bytes)):
            raise TypeError("authors must be an iterable of author names, not a string")
        # The same guard for the other sequence seeds (#358): a bare
        # string iterated character by character used to split "sci-fi"
        # into letters at the cleaner and "b.epub" into format paths.
        if tags is not None and isinstance(tags, (str, bytes)):
            raise TypeError("tags must be an iterable of tag names, not a string")
        if languages is not None and isinstance(languages, (str, bytes)):
            raise TypeError(
                "languages must be an iterable of language codes, not a string"
            )
        if formats is not None and isinstance(formats, (str, bytes)):
            raise TypeError("formats must be an iterable of file paths, not a string")
        cleaned_authors: list[str] = []
        for name in authors or []:
            # Element types refuse like set_authors' own adapter (#413):
            # a non-string element raised raw AttributeError at .strip.
            if not isinstance(name, str):
                raise TypeError(f"Author must be a string, got {type(name).__name__}")
            # Display-normalized like set_authors (1.27, upstream's
            # authors-only write adapter): pipes become commas before any
            # resolution, dedupe, or path construction.
            cleaned = name.strip().replace("|", ",")
            if cleaned and not any(
                cleaned.lower() == existing.lower() for existing in cleaned_authors
            ):
                cleaned_authors.append(cleaned)
        first_author = cleaned_authors[0] if cleaned_authors else ""
        computed_author_sort = " & ".join(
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
            # The sibling registrars' format-code rule (issues #174/#177):
            # alphanumeric plus underscore, exactly what add_format_file
            # and the trash verbs enforce downstream, so a dry-run plan or
            # a live book can never carry a format like "EP:UB" or "A B".
            if not fmt or not fmt.replace("_", "").isalnum():
                raise ValueError(f"Invalid format: {fmt!r}")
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
            id_type, clean_value = _clean_identifier(id_type, val)
            if not clean_value:
                raise ValueError(
                    f"Identifier value for {id_type!r} must not be empty "
                    "(set_identifier deletes; add_book has nothing to delete)"
                )
            clean_identifiers[id_type] = clean_value

        from .search import canonical_language

        if language is not None and languages is not None:
            raise ValueError("Provide language or languages")
        if languages is not None:
            # Element types refuse like set_languages does (#413).
            for code in languages:
                if not isinstance(code, str):
                    raise TypeError(
                        f"Language must be a string, got {type(code).__name__}"
                    )
        clean_languages = (
            list(
                dict.fromkeys(
                    canonical_language(code.strip())
                    for code in languages
                    if code.strip()
                )
            )
            if languages is not None
            else (
                [canonical_language(str(language).strip())]
                if language is not None and str(language).strip()
                else []
            )
        )
        clean_language = clean_languages[0] if clean_languages else None
        if series_index is not None and not (series and series.strip()):
            raise ValueError("series_index requires a series")
        clean_publisher = (publisher or "").strip() or None
        pubdate_text = _normalize_pubdate(pubdate)

        if automerge not in ("disabled", "ignore", "overwrite", "new_record"):
            raise ValueError(f"Unknown automerge policy: {automerge!r}")
        if automerge == "disabled" and merge_into is not None:
            raise ValueError("merge_into requires an enabled automerge policy")
        if automerge != "disabled":
            if merge_into is None:
                raise ValueError(
                    "Automerge requires a matching book ID from the caller"
                )
            # The ATTACH is a live-connection mutation; a dry run must
            # leave the connection untouched (issue #177).
            if not dry_run:
                self._ensure_fts_attached()
            with self.batch() if not dry_run else contextlib.nullcontext():
                self._require_book(merge_into)
                registered = {
                    row["format"].upper()
                    for row in self.conn.execute(
                        "SELECT format FROM data WHERE book = ?", (merge_into,)
                    )
                }
                if automerge != "new_record" or not registered.intersection(seen_fmts):
                    selected = [
                        (fmt, src)
                        for fmt, src, _, _ in fmt_entries
                        if fmt not in registered or automerge == "overwrite"
                    ]
                    if dry_run:
                        # Preview/live parity (issue #253): the
                        # add_format_file preconditions the live loop
                        # below would hit, checked read-only so the
                        # plan never describes work the apply refuses.
                        for fmt, src in selected:
                            self._preflight_format_install(merge_into, fmt, src)
                        return {
                            "dry_run": True,
                            "merge_into": merge_into,
                            "automerge": automerge,
                            "formats": [
                                {
                                    "format": fmt,
                                    "source": src,
                                    "replaces": fmt in registered,
                                }
                                for fmt, src in selected
                            ],
                        }
                    for fmt, src in selected:
                        self.add_format_file(merge_into, fmt, src)
                    return merge_into

        # Preview/apply parity (issue #177): settle what the live setters
        # below would reject or normalize BEFORE the dry_run split, so a
        # plan never contradicts its own apply.
        if series is not None:
            series = _normalize_ws(str(series)) or None
        if rating is not None:
            numeric_stars = float(rating)
            if not 0 <= numeric_stars <= 5:
                raise ValueError(f"Rating must be within 0-5 stars, got {rating}")
        if author_sort is not None:
            if not isinstance(author_sort, str) or not author_sort.strip():
                raise ValueError("Author sort must be a nonempty string")
            author_sort = author_sort.strip()
        if title_sort is not None:
            if not isinstance(title_sort, str) or not title_sort.strip():
                raise ValueError("Title sort must be a nonempty string")
            title_sort = title_sort.strip()
        comments = (comments.strip() or None) if isinstance(comments, str) else None
        if (
            series is not None
            and series_index is not None
            and series_index != "auto"
            and not math.isfinite(float(series_index))
        ):
            raise ValueError(f"Invalid series index: {series_index!r}")
        # Cleaned BEFORE the split (issue #177, review pass): the plan and
        # the apply must carry the same list -- set_tags refuses blanks,
        # so a raw list that the plan showed cleaned would fail only at
        # apply time. Element types refuse like set_tags does (#413):
        # a non-string element raised raw AttributeError at .strip.
        if tags is not None:
            for tag in tags:
                if not isinstance(tag, str):
                    raise TypeError(f"Tag must be a string, got {type(tag).__name__}")
        tags = (
            [tag for tag in (_normalize_ws(tag) for tag in tags) if tag]
            if tags is not None
            else None
        )

        # Issue #229 parity: the apply refuses an occupied destination,
        # so the plan refuses the same path for the same catalogue state
        # -- a plan never contradicts its own apply (the #177 rule).
        occupied_dir = _book_directory(
            os.path.dirname(self.db_path),
            construct_book_path(title, cleaned_authors, self._predict_book_id()),
        )
        if os.path.lexists(occupied_dir):
            raise ValueError(f"Book directory is already occupied: {occupied_dir}")

        if dry_run:
            plan = self._add_book_plan(
                title,
                cleaned_authors,
                computed_author_sort,
                first_author,
                fmt_entries,
                cover_ext,
                clean_identifiers,
                clean_language,
                clean_publisher,
                pubdate_text,
            )
            row = plan["books_row"]
            if author_sort is not None:
                row["author_sort"] = author_sort
            if title_sort is not None:
                row["sort"] = title_sort
            if series:
                row["series_index"] = (
                    self._series_write_index(series)
                    if series_index == "auto"
                    else float(series_index)
                    if series_index is not None
                    else 1.0
                )
            for name, value in (
                ("tags", tags),
                ("series", series),
                ("rating", rating),
                ("comments", comments),
                ("languages", clean_languages if languages is not None else None),
                (
                    "timestamp",
                    _normalize_pubdate(timestamp) if timestamp is not None else None,
                ),
            ):
                if value is not None:
                    plan[name] = value
            if apply_defaults:
                default_tags, default_columns = self._add_book_defaults(
                    include_tags=tags is None
                )
                if default_tags:
                    plan["new_book_tags"] = default_tags
                custom_defaults = {}
                for label, value in default_columns.items():
                    try:
                        stored = self._preview_custom_default(label, value)
                    except ValueError, sqlite3.OperationalError:
                        continue
                    if stored is not None:
                        custom_defaults[label] = stored
                if custom_defaults:
                    plan["custom_column_defaults"] = custom_defaults
            return plan

        book_dir: str | None = None
        # A pending removal journal may free the predicted id for reuse
        # (#303): refuse while an unresolved record names it, so a
        # replayed removal and this fresh add can never share the id.
        predicted = self._predict_book_id()
        pending = pending_book_ids(self.db_path)
        if pending is not None and predicted in pending:
            raise RecoveryPendingError(
                f"book id {predicted} is named by an unresolved recovery "
                "journal; run recover_interrupted() before adding books"
            )
        # Attach before the batch opens so the seeded formats can be queued
        # for extraction (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self.batch():
            try:
                # Insert FIRST, id from lastrowid (books_insert_trg fills
                # sort/uuid; the caller never passes either); path written
                # after, now that the id exists.
                cur = self.conn.execute(
                    "INSERT INTO books (title, series_index, author_sort) "
                    "VALUES (?, ?, ?)",
                    (title, 1.0, computed_author_sort),
                )
                book_id = cur.lastrowid
                ts_order, ts_articles = self._title_sort_prefs()
                computed_sort = _title_sort(
                    title,
                    order=ts_order,
                    lang=clean_language,
                    articles=ts_articles,
                )
                if computed_sort != _title_sort(title):
                    self.conn.execute(
                        "UPDATE books SET sort = ? WHERE id = ?",
                        (computed_sort, book_id),
                    )
                rel_path = construct_book_path(title, cleaned_authors, book_id)
                self.conn.execute(
                    "UPDATE books SET path = ? WHERE id = ?", (rel_path, book_id)
                )
                self.conn.execute(
                    "UPDATE books SET pubdate = ? WHERE id = ?",
                    (pubdate_text, book_id),
                )
                candidate = _book_directory(os.path.dirname(self.db_path), rel_path)
                if os.path.lexists(candidate):
                    # Issue #229: an occupied destination is refused, never
                    # adopted -- registering an existing directory for
                    # rollback removal would let a later failure delete
                    # files this batch never created (the path repair's
                    # collision rule, same message). The failure arm below
                    # only removes book_dir, so the refusal assigns nothing.
                    raise ValueError(f"Book directory is already occupied: {candidate}")
                # Durable staging intent BEFORE any bytes land (issue #303):
                # the batch's books-row insert is the commit witness, so a
                # crash before it leaves a staged directory recovery can
                # verify digest-by-digest and remove -- and only recorded
                # bytes, anything else holds.
                library_uuid = None
                with contextlib.suppress(sqlite3.Error):
                    uuid_row = self.conn.execute(
                        "SELECT uuid FROM library_id"
                    ).fetchone()
                    library_uuid = uuid_row[0] if uuid_row else None
                staged_files = []
                for fmt, src, ext, _size in fmt_entries:
                    stem = _construct_file_name(title, first_author, len(ext) + 1)
                    staged_files.append(
                        [
                            fmt,
                            os.path.basename(_format_file_path(candidate, stem, ext)),
                            _sha256(Path(src)),
                            os.path.getsize(src),
                        ]
                    )
                if cover_data is not None:
                    staged_files.append(
                        [
                            "COVER",
                            "cover.jpg",
                            hashlib.sha256(cover_data).hexdigest(),
                            len(cover_data),
                        ]
                    )
                stage_journal = RecoveryJournal.create(
                    self.db_path,
                    library_uuid,
                    [
                        RecoveryOp(
                            kind="book_stage",
                            book_id=book_id,
                            dir_rel=rel_path,
                            files=staged_files,
                        )
                    ],
                )
                if not hasattr(self, "_recovery_journals"):
                    self._recovery_journals = []
                self._recovery_journals.append(stage_journal)
                os.makedirs(candidate)
                book_dir = candidate
                # Batch-scoped compensation: the outermost batch's failed
                # exit removes every directory created inside the pass
                # (always registered: add_book only ever runs inside its
                # own batch()).
                self._batch_dirs.append(candidate)
                for fmt, src, ext, _size in fmt_entries:
                    stem = _construct_file_name(title, first_author, len(ext) + 1)
                    placed = _place_stream(src, _format_file_path(book_dir, stem, ext))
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
                    _place_bytes(cover_data, _contained_path(book_dir, "cover.jpg"))
                    self.conn.execute(
                        "UPDATE books SET has_cover = 1 WHERE id = ?", (book_id,)
                    )
                # All staged bytes are on disk: the journal notes it so a
                # committed crash classifies converged-after and keeps them.
                stage_journal.note_installed(0)
                # The setters reuse their tested link/sort/prune logic; inside
                # this batch their per-call control is a savepoint release.
                if cleaned_authors:
                    self.set_authors(book_id, cleaned_authors)
                if clean_publisher:
                    self.set_publisher(book_id, clean_publisher)
                if clean_languages:
                    self.set_languages(book_id, clean_languages)
                if clean_identifiers:
                    self.set_identifiers(book_id, clean_identifiers)
                if apply_defaults:
                    self._apply_add_book_defaults(book_id, include_tags=tags is None)
                if tags is not None:
                    self.set_tags(book_id, tags)
                if series is not None:
                    self.set_series(book_id, series, series_index)
                if rating is not None:
                    self.set_rating(book_id, rating)
                if comments is not None:
                    self.set_comments(book_id, comments)
                if author_sort is not None:
                    self.set_author_sort(book_id, author_sort)
                if title_sort is not None:
                    self.set_title_sort(book_id, title_sort)
                if timestamp is not None:
                    self.set_timestamp(book_id, timestamp)
                self._touch_book(book_id)
                # Issue #26: this verb's own writes are now accounted for;
                # the drift net must not count them as unhooked mutations.
                self._dup_map_sync()
            except BaseException:
                # Only undo a failed add here. The batch handles rollback
                # and can still raise after commit while retrying file work.
                if book_dir is not None:
                    shutil.rmtree(book_dir, ignore_errors=True)
                raise
        return book_id

    def _add_book_defaults(
        self, *, include_tags: bool
    ) -> tuple[list[str], dict[str, Any]]:
        """Read defaults shared by add-book previews and writes."""
        # 1. new_book_tags preference (upstream cache.py:_add_newbook_tag).
        tags = []
        if include_tags:
            from cquarry._write_prefs import _read_preference_value

            try:
                _, raw_tags = _read_preference_value(
                    self.conn, "new_book_tags", mode="plain"
                )
            except sqlite3.OperationalError:
                raw_tags = None
            if isinstance(raw_tags, list):
                tags = [
                    tag.strip()
                    for tag in raw_tags
                    if isinstance(tag, str) and tag.strip()
                ]

        # 2. Custom-column display.default_value (upstream
        #    cache.py:_add_default_custom_column_values).
        try:
            cc_cols = {
                r[1] for r in self.conn.execute("PRAGMA table_info(custom_columns)")
            }
            if "display" not in cc_cols:
                return tags, {}
            extra_cols = []
            if "editable" in cc_cols:
                extra_cols.append("editable")
            if "is_multiple" in cc_cols:
                extra_cols.append("is_multiple")
            suffix = (", " + ", ".join(extra_cols)) if extra_cols else ""
            cc_rows = self.conn.execute(
                f"SELECT label, datatype, display{suffix} FROM custom_columns"
            ).fetchall()
        except sqlite3.OperationalError:
            return tags, {}

        custom = {}
        for cc in cc_rows:
            dtype = str(cc["datatype"] or "").lower()
            if dtype == "composite":
                continue
            if "editable" in cc_cols and not cc["editable"]:
                continue
            raw_disp = cc["display"]
            if not raw_disp:
                continue
            try:
                disp = json.loads(raw_disp)
            except ValueError, TypeError:
                continue
            if not isinstance(disp, dict):
                continue
            dv = disp.get("default_value")
            if dv is None or dv == "":
                continue
            if (
                dtype == "datetime"
                and isinstance(dv, str)
                and dv.strip().lower() == "now"
            ):
                dv = datetime.now(UTC)
            elif (
                dtype == "text"
                and "is_multiple" in cc_cols
                and cc["is_multiple"]
                and isinstance(dv, str)
            ):
                sep = "&" if disp.get("is_names") else ","
                dv = [p.strip() for p in dv.split(sep) if p.strip()]
                if not dv:
                    continue
            custom[cc["label"]] = dv
        return tags, custom

    def _apply_add_book_defaults(
        self, book_id: int, *, include_tags: bool = True
    ) -> None:
        tags, custom = self._add_book_defaults(include_tags=include_tags)
        for tag in tags:
            with contextlib.suppress(sqlite3.OperationalError):
                self.add_tag(book_id, tag)
        for label, value in custom.items():
            try:
                self.set_custom_column(book_id, label, value)
            except ValueError, sqlite3.OperationalError:
                # An invalid or unavailable default never aborts add_book.
                pass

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

    def _live_book_dir(self, root: str, book_id: int, path: str) -> str:
        """Where this book's files physically sit RIGHT NOW (issue #244).

        Inside a batch the row's ``books.path`` is the destination while
        a pending ``_PathRepair`` (pre-commit list, not yet installed at
        probe time) or a pending post-commit ``relayout`` still has the
        files at the source directory; the duplicate probe must compare
        bytes against the real location, not the uncommitted one."""
        for change in self._pending_file_changes:
            if isinstance(change, _PathRepair) and change.book_id == book_id:
                return _book_directory(root, change.old_rel)
        for op in self._pending_post_commit:
            if isinstance(op, _QueuedRelayout) and op.book_id == book_id:
                return _book_directory(root, op.old_rel)
        return _book_directory(root, path)

    def _live_format_name(self, book_id: int, fmt: str, name: str) -> str:
        """The physical filename for one format right now: a pending
        path repair or relayout renames files only when it installs, so
        the probe needs the OLD stem from the queued rename."""
        upper = fmt.upper()
        for change in self._pending_file_changes:
            if isinstance(change, _PathRepair) and change.book_id == book_id:
                for renamed_fmt, old_name in change.renames:
                    if renamed_fmt.upper() == upper:
                        name = old_name
        for op in self._pending_post_commit:
            if isinstance(op, _QueuedRelayout) and op.book_id == book_id:
                for renamed_fmt, old_name in op.renames:
                    if renamed_fmt.upper() == upper:
                        name = old_name
        return name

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
                try:
                    existing = _format_file_path(
                        self._live_book_dir(root, book, path[0]),
                        self._live_format_name(book, fmt, name),
                        fmt,
                    )
                except ValueError:
                    continue
                # A staged format swap's bytes-to-be are what a duplicate
                # would collide with too (issue #244): compare the staged
                # source alongside the file still sitting at the
                # catalogued path.
                swap_source = next(
                    (
                        change.source
                        for change in self._pending_file_changes
                        if isinstance(change, _FormatSwap)
                        and change.book_id == book
                        and change.fmt == fmt
                    ),
                    None,
                )
                comparisons = [existing]
                if swap_source is not None:
                    comparisons.append(os.fspath(swap_source))
                if any(
                    os.path.isfile(candidate)
                    and filecmp.cmp(src, candidate, shallow=False)
                    for candidate in comparisons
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
                apply_defaults=False,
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
                if stored:
                    # update_books=False, upstream's postprocess_copy: the
                    # sort ROW is set but existing destination books keep
                    # their author_sort (only the new book reflects it).
                    self.set_author_sort_name(name, stored, update_books=False)
            if row["author_sort"]:
                self.set_author_sort(new_id, row["author_sort"])
            if row["title_sort"]:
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

        Existing rows keep their hand-tuned ``sort``. New rows use the
        same name-to-sort conversion as ``_resolve_or_create``. Both
        paths resolve the piped storage form of existing names.
        """
        resolved: list[tuple[str, str, bool]] = []
        for name in names:
            row = self._author_row_for_name(name)
            if row is None:
                resolved.append((name, author_to_author_sort(name), True))
            else:
                resolved.append((name, row["sort"] or name, False))
        return resolved

    def _predict_book_id(self) -> int:
        """The id the next ``add_book`` INSERT will take (the dry-run
        plan's prediction and the occupied-destination parity probe share
        one implementation)."""
        try:
            seq = self.conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = ?", ("books",)
            ).fetchone()
            return (seq["seq"] if seq else 0) + 1
        except sqlite3.OperationalError:
            # No sqlite_sequence (no AUTOINCREMENT): max-id fallback.
            return self.conn.execute(
                "SELECT IFNULL(MAX(id), 0) + 1 AS nxt FROM books"
            ).fetchone()["nxt"]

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
        predicted_id = self._predict_book_id()
        ts_order, ts_articles = self._title_sort_prefs()
        return {
            "dry_run": True,
            "predicted_id": predicted_id,
            "books_row": {
                "title": title,
                "sort": _title_sort(
                    title, order=ts_order, lang=language, articles=ts_articles
                ),
                "author_sort": author_sort,
                "series_index": 1.0,
                "pubdate": pubdate_text,
                "path": construct_book_path(title, authors, predicted_id),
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
        caller to sweep. File removal refuses a directory shared by another
        catalogue row, while rows-only removal can repair such a catalogue.
        File removal happens only after the rows COMMIT:
        inside a ``batch()`` it is deferred to the outermost commit, so a
        rollback that resurrects the rows never leaves them fileless.
        """
        if delete_files not in (None, "permanent", "trash"):
            raise ValueError(
                f"delete_files must be None, 'permanent', or 'trash', "
                f"got {delete_files!r}"
            )
        # A pending journal's rollback data lives in the book's directory;
        # deleting that directory would orphan the recovery (review,
        # 2026-12-27).
        self._ensure_no_pending(book_id)
        # ATTACH must precede the transaction (see _ensure_fts_attached):
        # the dirtied_formats clears below join it.
        self._ensure_fts_attached()
        with (
            self.batch()
            if delete_files == "trash" and not self._batch_depth
            else contextlib.nullcontext(),
            self._write_tx(flush=True),
        ):
            self._require_book(book_id)
            if self._has_pending_format_swap(book_id):
                raise ValueError(
                    "Remove the book in a separate batch from its format replacement"
                )
            if delete_files == "trash":
                destination = self._trash_entry_path("b", book_id)
                if os.path.lexists(destination):
                    raise ValueError(
                        f"Book trash destination is already occupied: {destination}"
                    )
            # Capture the directory before the cascade: the row (and its
            # path) must exist to resolve it, and the fs step only runs
            # after a commit anyway.
            book_dir = self._book_dir_path(book_id) if delete_files else None
            if book_dir is not None:
                self._refuse_shared_book_folder(
                    book_id, "remove only the catalogue row to repair it"
                )
            if delete_files == "trash" and book_dir is not None:
                self._queue_trash_opf(book_id, book_dir)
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
            col_ids = (
                [int(r[0]) for r in self.conn.execute("SELECT id FROM custom_columns")]
                if self._table_exists("custom_columns")
                else []
            )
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
            if book_dir is not None:
                self._pending_post_commit.append(
                    _QueuedRemoval(book_id, book_dir, delete_files)
                )
