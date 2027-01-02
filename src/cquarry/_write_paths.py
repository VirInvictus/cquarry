"""On-disk path building, path relayout, cover placement, and post-commit FS queue mixin."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar

from cquarry._atomic_files import _atomic_output
from cquarry._db_hydration import _TRASH_DIR_NAME
from cquarry._internal import file_sha256_or_none, remove_empty_directory
from cquarry._write_preview import FileOperation
from cquarry._write_recovery import (
    RecoveryOp,
    _contained_join,
    _maybe_crash,
    _rows_in_folder,
)
from cquarry.helpers import (
    _PATH_LIMIT,
    _ascii_filename,
    _book_directory,
    _contained_path,
    _format_file_path,
    _publish_no_clobber,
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
                    cleanup.callback(remove_empty_directory, old.parent)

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


# ---------------------------------------------------------------------------
# Typed deferred queue operations (issue #303, phase 2)
#
# Every post-commit queue entry used to be a closure; a journal cannot
# serialize a closure, so each producer now appends a typed record instead.
# The call shapes the flush always ran are unchanged -- covers take the
# (retargeted) book directory, format ops take nothing -- and the
# ``preview_file_operation`` / ``related_format`` surface keeps the public
# preview and the deferral guards identical. Recovery rebuilds these
# records from a journal's library-relative fields and replays them.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CoverWrite:
    book_id: int
    data: bytes

    @property
    def preview_file_operation(self) -> FileOperation:
        return FileOperation("write_cover", self.book_id)

    @property
    def related_format(self) -> str | None:
        return None

    def __call__(self, book_dir: str) -> None:
        os.makedirs(book_dir, exist_ok=True)
        _place_bytes(self.data, _contained_path(book_dir, "cover.jpg"))
        with contextlib.suppress(OSError):
            os.unlink(_contained_path(book_dir, "cover.png"))


@dataclass(frozen=True)
class _CoverRemove:
    book_id: int

    @property
    def preview_file_operation(self) -> FileOperation:
        return FileOperation("delete_cover", self.book_id)

    @property
    def related_format(self) -> str | None:
        return None

    def __call__(self, book_dir: str) -> None:
        for name in ("cover.jpg", "cover.png"):
            with contextlib.suppress(OSError):
                os.unlink(_contained_path(book_dir, name))


@dataclass(frozen=True)
class _FormatRemove:
    book_id: int
    fmt: str
    library: str
    relpath: str
    name: str
    trash: bool

    @property
    def related_format(self) -> str | None:
        return self.fmt

    def _trash_entry(self) -> str:
        return _contained_path(self.library, _TRASH_DIR_NAME, "f", str(self.book_id))

    @property
    def preview_file_operation(self) -> FileOperation:
        source = _format_file_path(
            _book_directory(self.library, self.relpath), self.name, self.fmt
        )
        destination = (
            _contained_path(self._trash_entry(), self.fmt.lower())
            if self.trash
            else None
        )
        return FileOperation(
            "trash_format" if self.trash else "delete_format",
            self.book_id,
            source,
            destination,
            self.fmt,
        )

    def __call__(self) -> None:
        current = _format_file_path(
            _book_directory(self.library, self.relpath), self.name, self.fmt
        )
        if not os.path.isfile(current):
            return
        if self.trash:
            directory = self._trash_entry()
            target = _contained_path(directory, self.fmt.lower())
            os.makedirs(directory, exist_ok=True)
            if not os.path.exists(target) or not os.path.samefile(current, target):
                # The shared no-clobber publication (issue #259): the
                # exclusive-create copy refuses instead of clobbering a
                # file that appeared between the pre-check and this run.
                _publish_no_clobber(current, target)
        os.unlink(current)


@dataclass(frozen=True)
class _FormatRestore:
    book_id: int
    fmt: str
    src: str
    dest: str
    size: int
    old_name: str | None = None  # the row's stem before the batch (None: absent)
    new_name: str | None = None  # the stem the batch gave the row

    @property
    def related_format(self) -> str | None:
        return self.fmt

    @property
    def preview_file_operation(self) -> FileOperation:
        return FileOperation(
            "restore_format", self.book_id, self.src, self.dest, self.fmt
        )

    def __call__(self) -> None:
        os.makedirs(os.path.dirname(self.dest), exist_ok=True)
        _place_stream(self.src, self.dest)


@dataclass(frozen=True)
class _TrashCleanup:
    book_id: int
    fmt: str
    trash_dir: str
    consumed: str
    old_name: str | None = None  # the restore row's stem before the batch
    new_name: str | None = None  # the stem the batch gave the row

    @property
    def related_format(self) -> str | None:
        return self.fmt

    @property
    def preview_file_operation(self) -> FileOperation:
        return FileOperation(
            "consume_format_trash", self.book_id, source=self.consumed, format=self.fmt
        )

    def __call__(self) -> None:
        # The trashed file was copied, not moved (the placement is
        # commit-deferred), so the restore consumes it here; the entry
        # goes once only metadata.json (or nothing) remains, upstream's
        # remove_trash_formats_dir_if_empty rule.
        with contextlib.suppress(OSError):
            os.unlink(self.consumed)
        with contextlib.suppress(OSError):
            remaining = os.listdir(self.trash_dir)
            if remaining == ["metadata.json"]:
                os.unlink(os.path.join(self.trash_dir, "metadata.json"))
            if not remaining or remaining == ["metadata.json"]:
                os.rmdir(self.trash_dir)


@dataclass(frozen=True)
class _BookRestore:
    book_id: int
    trash_dir: str
    book_dir: str

    @property
    def preview_file_operation(self) -> FileOperation:
        return FileOperation(
            "restore_book", self.book_id, self.trash_dir, self.book_dir
        )

    @property
    def related_format(self) -> str | None:
        return None

    def __call__(self) -> None:
        # Idempotent on a retried flush like every queued verb: a source
        # that is already gone means this move ran in the failed pass.
        if not os.path.isdir(self.trash_dir):
            return
        os.makedirs(os.path.dirname(self.book_dir), exist_ok=True)
        # A path that appeared after the commit keeps both directories
        # and leaves the restore queued for retry.
        _check_relayout_destination(None, Path(self.book_dir))
        _move_book_directory(Path(self.trash_dir), Path(self.book_dir))


@dataclass(frozen=True)
class _OriginalSave:
    book_id: int
    fmt: str
    original_fmt: str
    src: str
    dest: str
    size: int
    old_name: str | None = None  # the ORIGINAL row's stem before the batch
    new_name: str | None = None  # the stem the batch gave the row

    @property
    def related_format(self) -> str | None:
        return self.original_fmt

    @property
    def preview_file_operation(self) -> FileOperation:
        return FileOperation(
            "save_original", self.book_id, self.src, self.dest, self.fmt
        )

    def __call__(self) -> None:
        # Streaming placement (issue #254): the source file is this
        # verb's own input and stays put until the flush, so the record
        # carries a path, never whole-file bytes.
        _place_stream(self.src, self.dest)


@dataclass(frozen=True)
class _OriginalRestore:
    book_id: int
    fmt: str
    original_fmt: str
    orig_path: str
    dest: str
    size: int

    @property
    def related_format(self) -> str | None:
        return self.original_fmt

    @property
    def preview_file_operation(self) -> FileOperation:
        return FileOperation(
            "restore_original", self.book_id, self.orig_path, self.dest, self.fmt
        )

    def __call__(self) -> None:
        # A replay after a crash between the placement and the unlink
        # finds the original already gone; the placed bytes at dest are
        # the completed state, and a missing source with no placed copy
        # is a real divergence that holds (#383).
        if not os.path.lexists(self.orig_path):
            if not os.path.isfile(self.dest):
                raise FileNotFoundError(
                    f"the original is gone and no placed copy sits at {self.dest}"
                )
            return
        # Streaming placement (issue #254): the ORIGINAL file is the
        # source and its unlink runs only after this copy (one record,
        # queue order preserved), so nothing buffers whole-file bytes.
        _place_stream(self.orig_path, self.dest)
        with contextlib.suppress(OSError):
            os.unlink(self.orig_path)


@dataclass(frozen=True)
class _OriginalSweep:
    book_id: int
    fmt: str  # the ORIGINAL_<FMT> the sweep belongs to
    old_path: str
    old_name: str  # the swept stem (the row's name before the batch)
    new_name: str  # the stem the batch renamed the row to

    @property
    def related_format(self) -> str | None:
        return None

    @property
    def preview_file_operation(self) -> FileOperation:
        return FileOperation(
            "delete_format", self.book_id, source=self.old_path, format=self.fmt
        )

    def __call__(self) -> None:
        with contextlib.suppress(OSError):
            os.unlink(self.old_path)


def _replay_book_path(db: Any, op: Any) -> str:
    row = db.conn.execute(
        "SELECT path FROM books WHERE id = ?", (op.book_id,)
    ).fetchone()
    if row is None or not row["path"]:
        raise ValueError(f"book {op.book_id} has no committed path to replay against")
    return row["path"]


def _replay_payload(root: str, op: Any) -> bytes:
    # Journal-recorded paths replay under the same containment the
    # classifiers use (#382): a symlinked parent inside the library
    # must not steer a read (or the writes downstream of it) outside
    # the root; the ValueError holds the record like any divergence.
    path = _contained_join(root, op.stage_rel)
    try:
        with open(path, "rb") as stream:
            return stream.read()
    except OSError as error:
        raise ValueError(f"the staged cover payload is gone: {error}") from error


@dataclass(frozen=True)
class _QueuedCover:
    kind: ClassVar[str] = "cover"
    book_dir: str
    operation: _CoverWrite | _CoverRemove


@dataclass(frozen=True)
class _QueuedRelayout:
    kind: ClassVar[str] = "relayout"
    book_id: int
    old_rel: str
    new_rel: str
    renames: list[tuple[str, str]]
    new_stem: str


@dataclass(frozen=True)
class _QueuedBookFS:
    kind: ClassVar[str] = "book_fs_op"
    book_id: int
    fmt: str | None
    operation: (
        _FormatRemove
        | _FormatRestore
        | _TrashCleanup
        | _BookRestore
        | _OriginalSave
        | _OriginalRestore
        | _OriginalSweep
    )


@dataclass(frozen=True)
class _QueuedRemoval:
    kind: ClassVar[str] = "removal"
    book_id: int
    book_dir: str
    mode: str


@dataclass(frozen=True)
class _QueuedCallback:
    kind: ClassVar[str] = "fs_op"
    operation: Callable[[], None]


type _QueuedOperation = (
    _QueuedCover | _QueuedRelayout | _QueuedBookFS | _QueuedRemoval | _QueuedCallback
)


def _preview_relayout(
    library: Path,
    book_id: int,
    old_rel: str,
    new_rel: str,
    renames: list[tuple[str, str]],
    new_stem: str,
) -> tuple[FileOperation, ...]:
    operations = []
    if old_rel and old_rel != new_rel:
        operations.append(
            FileOperation(
                "move_book",
                book_id,
                os.fspath(library / old_rel),
                os.fspath(library / new_rel),
            )
        )
    for fmt, old_stem in renames:
        directory = library / new_rel
        operations.append(
            FileOperation(
                "rename_format",
                book_id,
                os.fspath(directory / f"{old_stem}.{fmt.lower()}"),
                os.fspath(directory / f"{new_stem}.{fmt.lower()}"),
                fmt,
            )
        )
    return tuple(operations)


def _to_file_operations(
    entry: _QueuedOperation,
    *,
    preview_root: Path | None = None,
    repaired_cover_dirs: dict[str, str] | None = None,
) -> tuple[FileOperation, ...]:
    """Project a queued operation as a pending record or a detailed preview."""
    if isinstance(entry, _QueuedCover):
        directory = entry.book_dir
        if repaired_cover_dirs is not None:
            directory = repaired_cover_dirs.get(directory, directory)
        return (
            replace(
                entry.operation.preview_file_operation,
                destination=os.path.join(directory, "cover.jpg"),
            ),
        )
    if isinstance(entry, _QueuedBookFS):
        return (entry.operation.preview_file_operation,)
    if isinstance(entry, _QueuedRelayout):
        if preview_root is not None:
            return _preview_relayout(
                preview_root,
                entry.book_id,
                entry.old_rel,
                entry.new_rel,
                entry.renames,
                entry.new_stem,
            )
        return (FileOperation("relayout", entry.book_id, entry.old_rel, entry.new_rel),)
    if isinstance(entry, _QueuedRemoval):
        if preview_root is None:
            return (
                FileOperation("removal", entry.book_id, destination=entry.book_dir),
            )
        if entry.mode == "trash":
            target = preview_root / ".caltrash" / "b" / str(entry.book_id)
            return (
                FileOperation(
                    "trash_book", entry.book_id, entry.book_dir, os.fspath(target)
                ),
            )
        return (FileOperation("delete_book", entry.book_id, entry.book_dir),)
    return (FileOperation("fs_op", 0),) if preview_root is None else ()


def queue_recovery_op(entry: _QueuedOperation, root: str) -> RecoveryOp | None:
    """Serialize a deferred operation to its journal record when it has one."""

    def rel(path: str) -> str:
        return os.path.relpath(path, root)

    if isinstance(entry, _QueuedCover):
        book_rel = rel(entry.book_dir)
        directory = _book_directory(root, book_rel)
        operation = entry.operation
        old_sha256 = file_sha256_or_none(os.path.join(directory, "cover.jpg"))
        if isinstance(operation, _CoverWrite):
            return RecoveryOp(
                kind="cover_write",
                book_id=operation.book_id,
                dir_rel=book_rel,
                old_sha256=old_sha256,
                new_sha256=hashlib.sha256(operation.data).hexdigest(),
            )
        return RecoveryOp(
            kind="cover_remove",
            book_id=operation.book_id,
            dir_rel=book_rel,
            old_sha256=old_sha256,
        )
    if isinstance(entry, _QueuedRelayout):
        return RecoveryOp(
            kind="relayout",
            book_id=entry.book_id,
            old_rel_dir=entry.old_rel,
            new_rel_dir=entry.new_rel,
            renames=[list(pair) for pair in entry.renames],
            new_stem=entry.new_stem,
        )
    if isinstance(entry, _QueuedBookFS):
        book_id, fmt, operation = entry.book_id, entry.fmt, entry.operation
        if isinstance(operation, _FormatRemove):
            return RecoveryOp(
                kind="format_remove",
                book_id=book_id,
                fmt=fmt,
                mode="trash" if operation.trash else "permanent",
                dir_rel=operation.relpath,
                name=operation.name,
            )
        if isinstance(operation, _FormatRestore):
            return RecoveryOp(
                kind="format_restore",
                book_id=book_id,
                fmt=fmt,
                src_rel=rel(operation.src),
                dest_rel=rel(operation.dest),
                new_size=operation.size,
                name=operation.old_name,
                new_stem=operation.new_name,
            )
        if isinstance(operation, _TrashCleanup):
            return RecoveryOp(
                kind="trash_cleanup",
                book_id=book_id,
                fmt=fmt,
                entry_rel=rel(operation.trash_dir),
                consumed_rel=rel(operation.consumed),
                name=operation.old_name,
                new_stem=operation.new_name,
            )
        if isinstance(operation, _BookRestore):
            return RecoveryOp(
                kind="book_restore",
                book_id=book_id,
                src_rel=rel(operation.trash_dir),
                dest_rel=rel(operation.book_dir),
            )
        if isinstance(operation, _OriginalSave):
            return RecoveryOp(
                kind="original_save",
                book_id=book_id,
                fmt=fmt,
                original_fmt=operation.original_fmt,
                src_rel=rel(operation.src),
                dest_rel=rel(operation.dest),
                new_size=operation.size,
                name=operation.old_name,
                new_stem=operation.new_name,
            )
        if isinstance(operation, _OriginalRestore):
            return RecoveryOp(
                kind="original_restore",
                book_id=book_id,
                fmt=fmt,
                original_fmt=operation.original_fmt,
                src_rel=rel(operation.orig_path),
                dest_rel=rel(operation.dest),
                new_size=operation.size,
            )
        if isinstance(operation, _OriginalSweep):
            return RecoveryOp(
                kind="format_sweep",
                book_id=book_id,
                fmt=fmt,
                original_fmt=operation.fmt,
                target_rel=rel(operation.old_path),
                name=operation.old_name,
                new_stem=operation.new_name,
            )
        return None
    if isinstance(entry, _QueuedRemoval):
        return RecoveryOp(
            kind="book_removal",
            book_id=entry.book_id,
            dir_rel=rel(entry.book_dir),
            mode=entry.mode,
        )
    return None


def _replay_queue_op(root: str, db: Any, op: Any) -> None:
    """Replay one deferred queue operation from its journal record.

    Runs the same typed record the flush runs, rebuilt from the
    journal's library-relative fields; every replay body is idempotent
    the way a retried flush always was. Raises OSError/ValueError on
    divergence; recovery turns a raise into a held report.
    """
    if op.kind == "relayout":
        _apply_relayout_core(
            root,
            op.old_rel_dir or "",
            op.new_rel_dir or "",
            [tuple(pair) for pair in (op.renames or [])],
            op.new_stem or "",
            resume=True,
        )
        return
    if op.kind in ("cover_write", "cover_remove"):
        row = db.conn.execute(
            "SELECT path FROM books WHERE id = ?", (op.book_id,)
        ).fetchone()
        if row is None or not row["path"]:
            # a same-batch remove_book took the committed path (#412):
            # there is no after-state to place or clear bytes against,
            # and the replay must not write for a book the catalog no
            # longer has
            return
    if op.kind == "cover_write":
        _CoverWrite(op.book_id, _replay_payload(root, op))(
            _book_directory(root, _replay_book_path(db, op))
        )
        return
    if op.kind == "cover_remove":
        _CoverRemove(op.book_id)(_book_directory(root, _replay_book_path(db, op)))
        return
    if op.kind == "format_remove":
        _FormatRemove(
            op.book_id,
            op.fmt or "",
            root,
            op.dir_rel or "",
            op.name or "",
            op.mode == "trash",
        )()
        return
    if op.kind == "format_restore":
        _FormatRestore(
            op.book_id,
            op.fmt or "",
            _contained_join(root, op.src_rel),
            _contained_join(root, op.dest_rel),
            int(op.new_size or 0),
        )()
        return
    if op.kind == "trash_cleanup":
        consumed = _contained_join(root, op.consumed_rel)
        row = db.conn.execute(
            "SELECT b.path, d.name FROM data d JOIN books b ON b.id = d.book "
            "WHERE d.book = ? AND upper(d.format) = upper(?)",
            (op.book_id, op.fmt or ""),
        ).fetchone()
        if row is not None and os.path.isfile(consumed):
            # The restore has its own record, and that one may be held. Until
            # the file is back in the book folder, this copy may be the last.
            restored = _format_file_path(
                _book_directory(root, row["path"]), row["name"], op.fmt or ""
            )
            if file_sha256_or_none(restored) != file_sha256_or_none(consumed):
                raise ValueError(
                    f"the {op.fmt} file is not restored yet, so its trash copy is kept"
                )
        _TrashCleanup(
            op.book_id, op.fmt or "", _contained_join(root, op.entry_rel), consumed
        )()
        return
    if op.kind == "book_restore":
        _BookRestore(
            op.book_id,
            _contained_join(root, op.src_rel),
            _contained_join(root, op.dest_rel),
        )()
        return
    if op.kind == "original_save":
        _OriginalSave(
            op.book_id,
            op.fmt or "",
            op.original_fmt or op.fmt or "",
            _contained_join(root, op.src_rel),
            _contained_join(root, op.dest_rel),
            int(op.new_size or 0),
        )()
        return
    if op.kind == "original_restore":
        _OriginalRestore(
            op.book_id,
            op.fmt or "",
            op.original_fmt or "",
            _contained_join(root, op.src_rel),
            _contained_join(root, op.dest_rel),
            int(op.new_size or 0),
        )()
        return
    if op.kind == "book_removal":
        _remove_book_dir_path(
            root,
            op.book_id,
            _contained_join(root, op.dir_rel),
            op.mode or "permanent",
        )
        return
    if op.kind == "format_sweep":
        # Containment first (#382): a forged target must hold, not
        # vanish into the OSError suppress.
        target = _contained_join(root, op.target_rel)
        with contextlib.suppress(OSError):
            os.unlink(target)
        return
    raise ValueError(f"unknown queue kind {op.kind!r}")


def _apply_relayout_core(
    root: str,
    old_rel: str,
    new_rel: str,
    renames: list[tuple[str, str]],
    new_stem: str,
    *,
    resume: bool = False,
) -> None:
    """Move a book's files and rename stems to a relayout's after-state.

    ``resume=True`` is recovery's replay half (issue #303): a crash
    between the directory move and the stem renames leaves the directory
    at its new place with old-named files, and a normal call would
    return early (the old directory is gone). The resume pass finishes
    the recorded renames against the moved directory instead. The normal
    flush keeps ``resume=False`` and its exact prior behavior.
    """
    old_dir = _book_directory(root, old_rel) if old_rel else None
    new_dir = _book_directory(root, new_rel)
    old = Path(old_dir) if old_dir else None
    new = Path(new_dir)
    if resume and (old is None or not os.path.lexists(old)) and os.path.isdir(new_dir):
        # The directory already moved: finish the recorded renames only.
        old = new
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
        # The fault matrix's mid-relayout checkpoint: a crash here leaves
        # the directory at its new place with old-named files, the state
        # only the resume replay finishes (#303 phase 2).
        _maybe_crash("relayout_moved")
        for fmt, old_name in renames:
            src = _format_file_path(new_dir, old_name, fmt)
            dest = _format_file_path(new_dir, new_stem, fmt)
            if src == dest or not os.path.exists(src):
                continue
            if os.path.lexists(dest) and not os.path.samefile(src, dest):
                if not os.path.isfile(dest):
                    raise ValueError(f"Format destination is already occupied: {dest}")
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
        remove_empty_directory(old.parent)


def _remove_book_dir_path(root: str, book_id: int, book_dir: str, mode: str) -> None:
    """The book-directory removal half of remove_book, extracted so
    recovery's replay runs the same code as the flush. The trash root is
    the module constant (the same ".caltrash" the mixin attribute and the
    read side carry)."""
    book_dir = _book_directory(root, os.path.relpath(book_dir, root))
    if mode == "trash":
        if not os.path.isdir(book_dir):
            # Idempotent: a retried flush must not move a directory
            # that is already gone.
            return
        trash_b = _contained_path(root, _TRASH_DIR_NAME, "b")
        dest = _contained_path(trash_b, str(book_id))
        os.makedirs(trash_b, exist_ok=True)
        if os.path.lexists(dest):
            raise ValueError(f"Book trash destination is already occupied: {dest}")
        _move_book_directory(Path(book_dir), Path(dest))
    else:  # permanent
        # A missing directory is an idempotent success; other errors
        # must reach the post-commit retry queue and recovery journal.
        # rmtree ignores missing children (Python 3.13+), not the root.
        try:
            shutil.rmtree(book_dir)
        except FileNotFoundError:
            return
    # Upstream removes an emptied parent (the author directory) too.
    parent = os.path.dirname(book_dir)
    if parent != root:
        with contextlib.suppress(OSError):
            os.rmdir(parent)  # only succeeds when empty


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
        not keep. Returns True; use :meth:`remove_cover` to clear. Raises
        ValueError when another book shares the folder.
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
            self._ensure_no_pending(book_id)
            book_dir = self._book_dir_path(book_id)
            if book_dir is None:
                raise ValueError(f"Book {book_id} has no path to place a cover in")
            self._refuse_shared_book_folder(
                book_id, "repair the catalogue before changing its cover"
            )
            _contained_path(book_dir, "cover.jpg")
            _contained_path(book_dir, "cover.png")
            self.conn.execute(
                "UPDATE books SET has_cover = 1, last_modified = ? WHERE id = ?",
                (self._now(), book_id),
            )
            self._mark_dirty(book_id)
            operation = _CoverWrite(book_id, data)
            self._pending_post_commit.append(_QueuedCover(book_dir, operation))
        return True

    def remove_cover(self, book_id: int) -> bool:
        """Clear the cover: ``has_cover`` goes to 0 and both cover files
        (``cover.jpg``/``cover.png``) are removed after the commit.
        Returns True when the catalogued flag actually changed. Raises
        ValueError when another book shares the folder; :meth:`set_has_cover`
        changes only the flag."""
        with self.batch():
            self._require_book(book_id)
            self._ensure_no_pending(book_id)
            self._refuse_shared_book_folder(
                book_id, "use set_has_cover() to change only the flag"
            )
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
                operation = _CoverRemove(book_id)
                self._pending_post_commit.append(_QueuedCover(book_dir, operation))
        return changed

    def _book_dir_path(self, book_id: int) -> str | None:
        """The absolute directory of a book, or None when it has no path."""
        row = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if row is None or not row["path"]:
            return None
        return _book_directory(os.path.dirname(self.db_path), row["path"])

    def _shared_book_folder_ids(self, book_id: int) -> list[int]:
        """Other catalogue rows sharing a non-empty book directory."""
        row = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if row is None or not row["path"]:
            return []
        return self._books_in_folder(row["path"], book_id)

    def _books_in_folder(self, relpath: str, book_id: int) -> list[int]:
        """Catalogue rows other than ``book_id`` whose folder is ``relpath``."""
        return _rows_in_folder(self.conn, relpath, book_id)

    def _nested_book_folder_ids(self, book_id: int) -> list[int]:
        """Other catalogue rows whose folder lies inside this book's (#587)."""
        row = self.conn.execute(
            "SELECT path FROM books WHERE id = ?", (book_id,)
        ).fetchone()
        if row is None or not row["path"]:
            return []
        return _rows_in_folder(self.conn, row["path"], book_id, inside=True)

    def _refuse_shared_book_folder(
        self, book_id: int, remedy: str, *, whole: bool = False
    ) -> None:
        """Refuse to change files that another book may also own (#549).

        ``whole`` is for work on the folder itself, which would take a folder
        nested inside it along.
        """
        if shared := self._shared_book_folder_ids(book_id):
            raise ValueError(
                f"Book {book_id}'s folder is shared with book(s) {shared}; {remedy}"
            )
        if whole and (nested := self._nested_book_folder_ids(book_id)):
            raise ValueError(
                f"Book {book_id}'s folder contains the folder of book(s) {nested}; "
                f"{remedy}"
            )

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

        self._ensure_no_pending(book_id)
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
        # A relayout moves the book's directory and format stems -- file
        # work an unresolved journal could collide with or misclassify
        # (#354). The writer's own mid-batch records never block it.
        self._ensure_no_pending(book_id)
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
        # A pending format swap and a rename relayout compose (#383):
        # the swap installs PRE-commit (its journal restore path is
        # valid then), the relayout runs POST-commit, and a crash in
        # either window classifies held instead of losing bytes. v3.13.2
        # briefly refused the combination; that broke the engine's own
        # add-format-then-rename flow (find_duplicates' merge) and is
        # reverted here with this note as the record.
        if old_rel and repair:
            try:
                _book_directory(os.path.dirname(self.db_path), old_rel)
            except ValueError as exc:
                raise ValueError(f"Invalid catalogued book path: {old_rel!r}") from exc
        self._relayout_directories(old_rel, new_rel, renames, new_stem)
        physical_rel = old_rel
        for queued in reversed(self._pending_post_commit):
            if (
                isinstance(queued, _QueuedRelayout)
                and queued.book_id == book_id
                and queued.new_rel == physical_rel
            ):
                physical_rel = queued.old_rel
        self._refuse_occupied_folder(book_id, physical_rel, new_rel)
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
            self._check_relayout_folders(physical_rel, new_rel)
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
        op = _QueuedRelayout(book_id, old_rel, new_rel, renames, new_stem)
        # Always queued: the fs half lands only after the rows COMMIT.
        # Inside a batch that is the outermost exit's flush; a bare setter
        # flushes right after its own commit (a failed commit then leaves
        # rows and files in agreement: both old).
        self._pending_post_commit.append(op)
        return True

    def _refuse_occupied_folder(
        self, book_id: int, physical_rel: str, new_rel: str
    ) -> None:
        """Refuse a relayout when another row uses either folder."""
        if physical_rel and (shared := self._books_in_folder(physical_rel, book_id)):
            raise ValueError(
                f"Book directory is already occupied: {physical_rel} "
                f"is shared with book(s) {shared}"
            )
        if physical_rel and (
            nested := _rows_in_folder(self.conn, physical_rel, book_id, inside=True)
        ):
            raise ValueError(
                f"Book directory cannot move: {physical_rel} contains the "
                f"folder of book(s) {nested}"
            )
        if self._books_in_folder(new_rel, book_id):
            raise ValueError(f"Book directory is already occupied: {new_rel}")

    def _check_relayout_folders(self, physical_rel: str, new_rel: str) -> None:
        """Refuse a relayout that the folders on disk rule out."""
        root = os.path.dirname(self.db_path)
        old_dir = _book_directory(root, physical_rel) if physical_rel else None
        _check_relayout_destination(
            Path(old_dir) if old_dir else None, Path(_book_directory(root, new_rel))
        )
        if old_dir and os.path.lexists(old_dir) and not os.path.isdir(old_dir):
            raise ValueError(f"Book directory is invalid: {old_dir}")

    def _has_deferred_format_work(self, book_id: int, fmt: str | None) -> bool:
        return any(
            isinstance(op, _QueuedBookFS)
            and op.book_id == book_id
            and (
                fmt is None
                or op.fmt is None
                or op.fmt == fmt
                or op.operation.related_format == fmt
            )
            for op in self._pending_post_commit
        )

    def _has_deferred_layout_work(self, book_id: int, fmt: str | None = None) -> bool:
        for op in self._pending_post_commit:
            if (
                isinstance(op, _QueuedRelayout)
                and op.book_id == book_id
                and (
                    fmt is None
                    or op.old_rel != op.new_rel
                    or any(f.upper() == fmt for f, _ in op.renames)
                )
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
        for index, op in enumerate(self._pending_post_commit):
            if isinstance(op, _QueuedCover):
                new = moves.get(os.path.normcase(os.path.normpath(op.book_dir)))
                if new is not None:
                    self._pending_post_commit[index] = replace(op, book_dir=new)

    def pending_file_operations(self) -> tuple[FileOperation, ...]:
        """The unflushed post-commit tail, in causal order.

        The queue keeps the remaining file work after a flush failure.
        A deferred callback with no book association reports book ID 0.
        """
        return tuple(
            record
            for entry in self._pending_post_commit
            for record in _to_file_operations(entry)
        )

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
        Journaled entries (#303, phase 2) note their install so recovery
        replays only what a crash left undone.
        """
        pending = self._pending_post_commit
        journals = getattr(self, "_queue_recovery_journals", None) or {}
        completed = 0
        try:
            for entry in list(pending):
                # Journals bind to the entry's identity (#383): after a
                # partial failure trims the list, a retry reads each
                # entry's OWN record -- the old index lookup noted the
                # wrong journals and left the failed op's record stuck
                # at intent.
                journal = journals.get(id(entry))
                if journal is not None:
                    _maybe_crash(f"queue_{entry.kind}_{completed}")
                if isinstance(entry, _QueuedRemoval):
                    self._remove_book_dir(entry.book_id, entry.book_dir, entry.mode)
                elif isinstance(entry, _QueuedRelayout):
                    self._apply_relayout(entry)
                elif isinstance(entry, _QueuedCover):
                    root = os.path.dirname(self.db_path)
                    entry.operation(
                        _book_directory(root, os.path.relpath(entry.book_dir, root))
                    )
                else:
                    entry.operation()
                if journal is not None:
                    journal.note_installed(0)
                completed += 1
        finally:
            del pending[:completed]
            if completed:
                # Drop the trimmed entries' bindings (their ids could be
                # reused) and pull the journal watermark back with them,
                # so the surviving tail keeps its records.
                live = {id(item) for item in pending}
                for key in list(journals):
                    if key not in live:
                        del journals[key]
                if hasattr(self, "_queue_journaled_upto"):
                    self._queue_journaled_upto = max(
                        0, self._queue_journaled_upto - completed
                    )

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

    def _apply_relayout(self, op: _QueuedRelayout) -> None:
        """Move a book's files in queue order and undo a partial relayout."""
        root = os.path.dirname(self.db_path)
        self._relayout_directories(op.old_rel, op.new_rel, op.renames, op.new_stem)
        _apply_relayout_core(root, op.old_rel, op.new_rel, op.renames, op.new_stem)

    def _remove_book_dir(self, book_id: int, book_dir: str, mode: str) -> None:
        _remove_book_dir_path(os.path.dirname(self.db_path), book_id, book_dir, mode)
