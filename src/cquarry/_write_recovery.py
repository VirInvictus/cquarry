"""Crash-durable write recovery for the whole deferred write surface (#303).

The write path already keeps file work reversible inside one process:
changes install before the SQLite commit with undo entries, and a failed
commit restores the prior files. What process death (SIGKILL, power loss)
skips is exactly that undo, and SQLite's own journal never covered the
renamed files. This module adds the durable half:

- Before any destructive step of a journaled operation, a JSON intent
  record is written and fsynced into ``<library>/.cquarry-journal/``,
  carrying the transaction id, library UUID, exact old/new paths, and
  old/new SHA-256 digests. Phase 1 (v3.3.0) covered the two pre-commit
  file changes: format swaps and path repairs. Phase 2 (v3.5.0) extends
  the same journal schema to everything else the write path defers: the
  pre-commit OPF sidecar writes, untracked-format creation, and the
  add-book staging directory, plus the post-commit queue -- relayouts,
  cover writes and removals, format trash moves and removals, trash
  restores, original-format saves and restores, and whole-book removals.
  Queue producers append typed records (not closures) so the journal can
  serialize them and recovery can replay them.
- Destructive steps are bracketed: the swap notes its backup path and
  marks itself installed around the ``os.replace``; queue entries note
  each install as the flush completes them; a committed marker is
  fsynced after SQLite confirms.
- After the post-commit flush succeeds the journals are completed and
  removed. A crash anywhere leaves a journal on disk whose recorded
  state, compared against the real files and rows, classifies the
  transaction as converged-before (restore the recorded prior state),
  converged-after (the committed after-state is the truth; uninstalled
  queue work is replayed forward through the same typed records), or
  held (the disk shows neither recorded state, or no row witness can
  decide the commit window; never touched automatically).

Guarantees, stated honestly: process-crash convergence is tested
(``os._exit`` at every checkpoint); power-loss convergence additionally
depends on the filesystem honoring the fsyncs, which is documented, not
claimed. There is no global atomicity promise across filesystems or
attached databases, and no uncertain bytes are ever deleted
automatically: held journals stay until a person decides.

Recovery is explicit. Nothing here runs on open; reads never require it,
and the affected write verbs refuse to start while an unresolved journal
names their book.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import shutil
import sqlite3
import uuid
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cquarry._internal import file_sha256_or_none
from cquarry.helpers import (
    _book_directory,
    _contained_path,
    _format_file_path,
    is_safe_book_path,
    is_safe_file_name,
)

__all__ = [
    "JOURNAL_DIR",
    "RecoveryJournal",
    "RecoveryMixin",
    "RecoveryOp",
    "RecoveryPendingError",
    "RecoveryReport",
    "abort_journals",
    "classify_journal",
    "complete_journals",
    "journal_root",
    "load_journal",
    "recover_journals",
    "scan_journals",
]

JOURNAL_DIR = ".cquarry-journal"
SCHEMA_VERSION = 1


class RecoveryPendingError(RuntimeError):
    """A write was refused because an unresolved journal names its book."""


@dataclass
class RecoveryOp:
    """One serializable destructive operation (issue #303: data, not closures)."""

    kind: str  # "format_swap" | "path_repair" (phase 1); phase 2 adds:
    # "opf_write" | "format_create" | "book_stage" | "file_create" (pre-commit
    # changes; a book merge's extra files), and
    # the post-commit queue: "relayout" | "cover_write" | "cover_remove" |
    # "format_remove" | "format_sweep" | "format_restore" | "trash_cleanup" |
    # "book_restore" | "original_save" | "original_restore" | "book_removal"
    book_id: int
    # format_swap
    fmt: str | None = None
    target_rel: str | None = None  # path relative to the library root
    old_sha256: str | None = None
    new_sha256: str | None = None
    new_size: int | None = None
    # The target's pre-swap size (3.6.0, #356): with old_size == new_size
    # the committed data-row size cannot witness the crash window, and
    # the journal holds instead of guessing. Records predating 3.6.0
    # leave None, and an ambiguous window holds too.
    old_size: int | None = None
    # The ORIGINAL_<fmt> copy a preserve_original swap created (3.6.0,
    # #356): a converged-before restore removes it alongside the swap,
    # so a rolled-back batch cannot strand an untracked original.
    original_rel: str | None = None
    # The swap's .cquarry-format-* staging directory (3.6.0, #356),
    # reaped with the record: process death skips the in-process cleanup.
    stage_dir_rel: str | None = None
    backup_rel: str | None = None  # set once the backup exists
    # path_repair / relayout
    old_rel_dir: str | None = None
    new_rel_dir: str | None = None
    renames: list[tuple[str, str]] = field(default_factory=list)
    new_stem: str | None = None
    # phase-2 deferred-queue records
    mode: str | None = None  # "trash" | "permanent" removals
    name: str | None = None  # format_remove's data.name stem
    dir_rel: str | None = None  # format_remove's book dir; cover ops' dir;
    # book_stage's staged directory
    src_rel: str | None = None  # restore sources (trash files, originals)
    dest_rel: str | None = None  # restore destinations
    entry_rel: str | None = None  # trash entry directory
    consumed_rel: str | None = None  # trash cleanup's consumed file
    stage_rel: str | None = None  # journal payload file (bytes a replay needs)
    original_fmt: str | None = None  # ORIGINAL_<FMT> of a save/restore
    # file_create: the book's last_modified before and after the batch
    witness_value: str | None = None
    files: list = field(default_factory=list)  # book_stage [fmt, name, sha256, size]
    created_dirs: list = field(default_factory=list)  # format/file_create parents
    stage: str = "intent"

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible record."""
        return asdict(self)


@dataclass
class RecoveryReport:
    """One journal's classification, with the reasons behind the verdict."""

    tx_id: str
    library_uuid: str
    created: str
    ops: tuple[RecoveryOp, ...]
    verdict: str  # "converged_before" | "converged_after" | "held" | "recovered"
    reasons: tuple[str, ...]
    foreign: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible record."""
        return {
            **asdict(self),
            "ops": [op.to_dict() for op in self.ops],
            "reasons": list(self.reasons),
        }


# Journal creation order, process-local (#383): see RecoveryJournal.create.
_JOURNAL_CREATION_SEQ = itertools.count(1)


def journal_root(db_path: str) -> str:
    """The journal directory for a library (next to metadata.db)."""
    return os.path.join(os.path.dirname(db_path), JOURNAL_DIR)


def _contained_join(root: str, rel: Any) -> str:
    """Resolve one recorded relative path under the library root (#355).

    Rejects non-strings, empties, absolute or backslash spellings, ``..``
    components, drive prefixes, and any symlink beneath the root, so a
    forged record can neither steer a read nor a replace outside the
    library. Raises ValueError; classifiers turn that into ``held`` and
    the restore paths catch it into a held reason.
    """
    if not isinstance(rel, str) or not is_safe_book_path(rel):
        raise ValueError(f"recorded path escapes the library: {rel!r}")
    return _contained_path(root, *rel.replace("\\", "/").split("/"))


def _fsync_dir(path: str) -> None:
    # Directory fds are portable enough on the platforms this ships for;
    # where the platform refuses, durability falls back to the file fsyncs.
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _rows_in_folder(
    conn: Any, relpath: str, book_id: int, *, inside: bool = False
) -> list[int]:
    """Catalogue rows other than ``book_id`` whose folder is ``relpath``.

    ``inside`` finds the rows whose folder lies below it instead.
    """
    # Both separators resolve to the same path in _book_directory.
    # Match case-insensitively, following the restore collision guard.
    folder = relpath.replace("\\", "/")
    column = "replace(path, char(92), '/')"
    if inside:
        folder += "/"
        column = f"substr({column}, 1, {len(folder)})"
    return [
        row[0]
        for row in conn.execute(
            f"SELECT id FROM books WHERE id != ? AND {column} = ? COLLATE NOCASE "
            "ORDER BY id",
            (book_id, folder),
        )
    ]


def _crash_after() -> str | None:
    """The fault-injection checkpoint (test hooks only)."""
    return os.environ.get("CQUARRY_TEST_CRASH_AFTER") or None


def _maybe_crash(point: str) -> None:
    if _crash_after() == point:
        # Process death, not an exception: exactly the case the protocol
        # exists for (#303 validation).
        os._exit(97)


class RecoveryJournal:
    """One in-flight transaction's durable record.

    Every mutation rewrites the JSON atomically (tmp file, fsync, rename,
    directory fsync), so a reader never sees a half-written record.
    """

    def __init__(self, db_path: str, tx_id: str, payload: dict[str, Any]) -> None:
        self.db_path = db_path
        self.tx_id = tx_id
        self.payload = payload

    @classmethod
    def create(
        cls,
        db_path: str,
        library_uuid: str | None,
        ops: list[RecoveryOp],
    ) -> RecoveryJournal:
        # A monotonically increasing, zero-padded creation sequence
        # prefixes the id (#383): journals of one batch are created in
        # causal op order, and when coarse mtimes tie,
        # scan_journals()'s name tie-break would otherwise sort them by
        # random uuid -- a trash_cleanup could replay before the
        # format_restore it depends on and permanently lose the trashed
        # bytes. Within one library the writer holds the SQLite write
        # lock across journal creation, so a process-local counter
        # orders every tie that can happen.
        tx_id = f"{next(_JOURNAL_CREATION_SEQ):08d}-{uuid.uuid4().hex}"
        payload = {
            "schema_version": SCHEMA_VERSION,
            "tx_id": tx_id,
            "library_uuid": library_uuid,
            "created": uuid.uuid4().hex,  # opaque id, not a clock claim
            "ops": [op.to_dict() for op in ops],
            "status": "in_flight",
        }
        journal = cls(db_path, tx_id, payload)
        journal._write()
        _maybe_crash("journal_intent")
        return journal

    @property
    def path(self) -> str:
        return os.path.join(journal_root(self.db_path), f"{self.tx_id}.json")

    def _write(self) -> None:
        root = journal_root(self.db_path)
        os.makedirs(root, exist_ok=True)
        tmp = os.path.join(root, f".{self.tx_id}.tmp")
        with open(tmp, "w", encoding="utf-8") as stream:
            json.dump(self.payload, stream, sort_keys=True, indent=1)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.path)
        _fsync_dir(root)

    def _set_op_stage(self, index: int, stage: str, **updates: Any) -> None:
        op = self.payload["ops"][index]
        op.update(updates)
        op["stage"] = stage
        self._write()

    def note_backup(self, index: int, backup_rel: str) -> None:
        """The swap's backup exists: the destructive step can now run."""
        self._set_op_stage(index, "noted", backup_rel=backup_rel)
        _maybe_crash("journal_noted")

    def note_paths(self, index: int, **updates: Any) -> None:
        """Record auxiliary paths (staging dir, created original) without
        advancing the op stage -- the destructive-step gate is ``noted``,
        and these ride the same record (3.6.0, #356)."""
        self.payload["ops"][index].update(updates)
        self._write()

    def stage_payload(self, index: int, data: bytes) -> None:
        """Durably stage bytes a replay may need (a queued cover write's
        new bytes). The payload file lives inside the journal directory
        and is removed with the record; the op stage advances to
        ``noted`` -- rollback/forward data exists, the destructive step
        may run (#303 phase 2)."""
        root = journal_root(self.db_path)
        rel = os.path.join(JOURNAL_DIR, f"{self.tx_id}.{index}.payload")
        path = os.path.join(os.path.dirname(self.db_path), rel)
        with open(path, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _fsync_dir(root)
        self._set_op_stage(index, "noted", stage_rel=rel)
        _maybe_crash("journal_noted")

    def note_installed(self, index: int) -> None:
        """The destructive step completed on disk."""
        self._set_op_stage(index, "installed")
        _maybe_crash("journal_installed")

    def note_committed(self) -> None:
        """SQLite confirmed the rows: the after-state is now the truth.

        Without this record a crash between install and commit is
        indistinguishable from one after it, and recovery would trust
        files whose rows rolled back (#303).
        """
        self.payload["committed"] = True
        self._write()

    def complete(self) -> None:
        """Mark committed work done, then remove the record and staging.

        Only called after the post-commit flush succeeded. The unlink is
        the last step: a crash before it leaves an in_flight record whose
        files already show the after state, which classifies as
        converged-after and reaps idempotently.
        """
        self.payload["status"] = "completed"
        self._write()
        library = os.path.dirname(self.db_path)
        for op in self.payload["ops"]:
            for key in ("backup_rel", "stage_rel"):
                rel = op.get(key)
                if not rel:
                    continue
                try:
                    # Cleanup targets resolve under the same containment
                    # as every recorded path (#382): a symlinked parent
                    # inside the library must not turn this unlink into
                    # a delete outside it. A refused target stays on
                    # disk -- a leftover backup/staging file, never
                    # catalogued state.
                    target = _contained_join(library, rel)
                except ValueError:
                    continue
                with contextlib.suppress(OSError):
                    os.unlink(target)
                    _fsync_dir(os.path.dirname(target))
            # The swap's staging directory is ours end to end (a fresh
            # tempfile name the install recorded), so a crash-skipped
            # cleanup is reaped here in every verdict (3.6.0, #356).
            stage_dir = op.get("stage_dir_rel")
            if (
                stage_dir
                and isinstance(stage_dir, str)
                and is_safe_book_path(stage_dir)
            ):
                try:
                    directory = _contained_join(library, stage_dir)
                except ValueError:
                    continue
                if os.path.isdir(directory) and not os.path.islink(directory):
                    shutil.rmtree(directory, ignore_errors=True)
                    _fsync_dir(os.path.dirname(directory))
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        _fsync_dir(journal_root(self.db_path))

    def abort(self) -> None:
        """Remove the record after a survived rollback restored the files.

        The bytes staged beside it go too, by name: a failure while staging
        leaves them unrecorded. A swap's backup sits in the book folder and is
        not this record's to delete. An OPF backup stays when the rollback
        could not put the old sidecar back, because it may be the last copy.
        """
        library = os.path.dirname(self.db_path)
        for index, op in enumerate(self.payload["ops"]):
            staged = {"cover_write": "payload", "opf_write": "backup"}.get(op["kind"])
            if staged is None:
                continue
            with contextlib.suppress(OSError, ValueError):
                if staged == "backup" and op["old_sha256"] != file_sha256_or_none(
                    _contained_join(library, op["target_rel"])
                ):
                    continue
                os.unlink(
                    _contained_join(
                        library, f"{JOURNAL_DIR}/{self.tx_id}.{index}.{staged}"
                    )
                )
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        _fsync_dir(journal_root(self.db_path))


def _validated_op(raw: Any) -> RecoveryOp | str:
    """Parse one op record; a string return is the rejection reason."""
    if not isinstance(raw, dict):
        return "op record is not an object"
    try:
        op = RecoveryOp(**raw)
    except TypeError:
        return "op record has unknown or missing fields"
    for name in ("book_id",):
        value = getattr(op, name)
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{name} is not an integer"
    for name in ("old_size", "new_size"):
        value = getattr(op, name)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int)
        ):
            return f"{name} is not an integer"
    # created_dirs must type-check before it is unpacked: a forged
    # non-iterable record crashed recovery with TypeError instead of
    # holding (#412).
    if op.created_dirs is not None and not isinstance(op.created_dirs, list):
        return "recorded created_dirs are not a list"
    # Every recorded relative path: cross-platform component checks, not
    # just the POSIX ones (a backslash or drive spelling escapes on
    # Windows and means a forged record anywhere) (#355).
    recorded = (
        op.target_rel,
        op.old_rel_dir,
        op.new_rel_dir,
        op.backup_rel,
        op.original_rel,
        op.stage_dir_rel,
        op.dir_rel,
        op.src_rel,
        op.dest_rel,
        op.entry_rel,
        op.consumed_rel,
        op.stage_rel,
        *op.created_dirs,
    )
    for path in recorded:
        if path is None:
            continue
        if not is_safe_book_path(path):
            return "recorded path escapes the library"
    if op.name is not None and not is_safe_file_name(op.name):
        return "recorded name is not a single path component"
    if op.new_stem is not None and not is_safe_file_name(op.new_stem):
        return "recorded stem is not a single path component"
    # The staged-files record: a list of [fmt, filename, sha256, size]
    # with safe leaf names, or the restore walk crashes on it instead
    # of holding (#382).
    if op.files is not None:
        if not isinstance(op.files, list):
            return "recorded files are not a list"
        for entry in op.files:
            if (
                not isinstance(entry, (list, tuple))
                or len(entry) != 4
                or not all(isinstance(part, str) for part in entry[:3])
                or not is_safe_file_name(entry[1])
                or not entry[2]
            ):
                return "recorded files are malformed"
    if not isinstance(op.renames, list):
        return "recorded renames are not a list"
    for pair in op.renames:
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or not all(isinstance(part, str) for part in pair)
            or not is_safe_file_name(pair[1])
        ):
            return "recorded renames are malformed"
    return op


def load_journal(db_path: str, path: str) -> RecoveryJournal | str:
    """Parse one journal file; a string return is the load failure reason."""
    if os.path.islink(path):
        return "the journal file is a symlink"
    try:
        with open(path, encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, UnicodeDecodeError) as error:
        return f"unreadable: {type(error).__name__}"
    except json.JSONDecodeError as error:
        return f"corrupt JSON: {error.msg}"
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != SCHEMA_VERSION
        or not isinstance(payload.get("tx_id"), str)
        or not isinstance(payload.get("ops"), list)
    ):
        return "unsupported or malformed record"
    # The in-file tx_id steers every later write and rename of this
    # record: it must be a single safe component matching the scanned
    # filename, or the record is forged and holds (#355).
    stem = os.path.basename(path)[: -len(".json")]
    if not is_safe_file_name(payload["tx_id"]) or payload["tx_id"] != stem:
        return "the record's tx_id disagrees with its file"
    return RecoveryJournal(db_path, payload["tx_id"], payload)


def scan_journals(db_path: str) -> list[tuple[str, RecoveryJournal | str]]:
    """Every journal file, oldest first, loaded (or its failure reason)."""
    root = journal_root(db_path)
    if os.path.islink(root):
        return [(root, "the journal directory is a symlink")]
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return []
    except OSError as error:
        # A non-directory or unreadable journal directory must block and
        # hold, never read as "no journals" (#355).
        return [(root, f"unreadable journal directory: {type(error).__name__}")]
    staged = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(root, name)
        try:
            order = os.lstat(path).st_mtime_ns
        except OSError:
            order = 0
        staged.append((order, name, path))
    out = []
    for _order, _name, path in sorted(staged):
        loaded = load_journal(db_path, path)
        out.append((path, loaded))
    return out


def _format_row_size(db: Any, book_id: int, fmt: str) -> int | None:
    row = db.conn.execute(
        "SELECT uncompressed_size FROM data WHERE book = ? AND format = ?",
        (book_id, fmt),
    ).fetchone()
    return row[0] if row is not None else None


def _row_state(db: Any, op: RecoveryOp) -> str | None:
    """The committed layout state for a path repair, read from books.path."""
    row = db.conn.execute(
        "SELECT path FROM books WHERE id = ?", (op.book_id,)
    ).fetchone()
    if row is None:
        return None
    return row["path"]


def classify_journal(journal: RecoveryJournal, db: Any) -> RecoveryReport:
    """Compare a journal's recorded state with the real disk and rows.

    Read-only: nothing is changed here. ``held`` means the disk shows
    neither recorded state (an external edit, a wrong library, or a
    missing backup) and the journal must wait for a person.
    """
    reasons: list[str] = []
    root = os.path.dirname(journal.db_path)
    library_now = None
    try:
        row = db.conn.execute("SELECT uuid FROM library_id").fetchone()
        library_now = row[0] if row else None
    except sqlite3.Error:
        library_now = None
    foreign = bool(
        journal.payload.get("library_uuid")
        and library_now
        and journal.payload["library_uuid"] != library_now
    )
    # Every op is classified (no early break): the strictest verdict wins
    # and disagreeing ops hold the journal (#356 -- an op-0
    # converged-before must never let recovery run over an op-1 external
    # edit it never inspected).
    verdicts: list[str] = []
    for index, raw in enumerate(journal.payload["ops"]):
        parsed = _validated_op(raw)
        if isinstance(parsed, str):
            return RecoveryReport(
                tx_id=journal.tx_id,
                library_uuid=journal.payload.get("library_uuid") or "",
                created=str(journal.payload.get("created", "")),
                ops=(),
                verdict="held",
                reasons=(f"op {index}: {parsed}",),
                foreign=foreign,
            )
        op = parsed
        if foreign:
            verdicts.append("held")
            reasons.append(f"op {index}: journal belongs to another library")
            continue
        committed = bool(journal.payload.get("committed"))
        verdict, reason = _classify_op(root, db, op, committed)
        if shared := _shared_folder(root, db, op, verdict):
            verdict, reason = "held", shared
        verdicts.append(verdict)
        if reason:
            reasons.append(f"op {index}: {reason}")
    if "held" in verdicts:
        verdict = "held"
    elif "converged_before" in verdicts and "converged_after" in verdicts:
        verdict = "held"
        reasons.append("ops disagree on which side of the commit the crash landed")
    elif "converged_before" in verdicts:
        verdict = "converged_before"
    else:
        verdict = "converged_after"
    return RecoveryReport(
        tx_id=journal.tx_id,
        library_uuid=journal.payload.get("library_uuid") or "",
        created=str(journal.payload.get("created", "")),
        ops=tuple(
            op
            for op in (_validated_op(raw) for raw in journal.payload["ops"])
            if not isinstance(op, str)
        ),
        verdict=verdict,
        reasons=tuple(reasons),
        foreign=foreign,
    )


def _shared_folder(root: str, db: Any, op: RecoveryOp, verdict: str) -> str | None:
    """Why this op's remaining folder work could reach another book's files.

    The original call refused a shared folder, but the catalogue can change
    before recovery runs, and a record can predate that check (issue #589).
    Restores of a single file are left alone: their digests already prove the
    bytes are the record's own.
    """
    whole = False  # the work moves or deletes the folder itself
    folders: list[str | None] = []
    if verdict == "converged_after" and op.stage != "installed":
        if op.kind == "relayout":
            whole = True
            folders = [op.old_rel_dir, op.new_rel_dir]
        elif op.kind in ("cover_write", "cover_remove"):
            row = _books_row(db, op.book_id)
            folders = [row["path"] if row is not None else None]
        elif op.kind in ("format_remove", "book_removal"):
            whole = op.kind == "book_removal"
            folders = [op.dir_rel]
        elif op.kind == "book_restore":
            folders = [op.dest_rel]
        elif op.kind in ("format_restore", "original_save", "original_restore"):
            folders = [os.path.dirname(op.dest_rel or "")]
        elif op.kind == "format_sweep":
            folders = [os.path.dirname(op.target_rel or "")]
    elif verdict == "converged_before":
        if op.kind == "path_repair":
            whole = True
            folders = [op.new_rel_dir]
        elif op.kind == "book_stage":
            whole = True
            folders = [op.dir_rel]
    for folder in filter(None, folders):
        try:
            if not os.path.isdir(_book_directory(root, folder)):
                continue  # nothing there to move, delete, or overwrite
        except ValueError:
            continue  # the work itself refuses a malformed path
        others = _rows_in_folder(db.conn, folder, op.book_id)
        if whole:
            others += _rows_in_folder(db.conn, folder, op.book_id, inside=True)
        if others:
            return (
                f"the folder {folder} is also used by book(s) {sorted(others)}; "
                "repair the catalogue, then recover"
            )
    return None


def _classify_swap(
    root: str, db: Any, op: RecoveryOp, committed: bool
) -> tuple[str, str]:
    if not op.target_rel or not op.old_sha256 or not op.new_sha256:
        return "held", "record is missing its swap fields"
    try:
        target = _contained_join(root, op.target_rel)
    except ValueError as error:
        return "held", str(error)
    digest = file_sha256_or_none(target)
    if digest is None:
        return "held", "the target file is gone"
    original_committed = (
        bool(op.original_rel)
        and _data_row(db, op.book_id, f"ORIGINAL_{op.fmt or ''}") is not None
    )
    if digest == op.new_sha256:
        if committed:
            # Identical-byte swaps land here too: committed new bytes are
            # the after-state whatever the old digest said (#356).
            return "converged_after", ""
        if op.old_sha256 == op.new_sha256:
            # Byte-identical swap: converging to either recorded state
            # leaves the same bytes on disk (#356) -- but a
            # preserve_original swap has a second act the bytes cannot
            # witness: the ORIGINAL_<fmt> row the committed transaction
            # writes. When that row exists the commit landed, and
            # reaping as before would delete the committed original
            # file under its live row (#383).
            if original_committed:
                return "converged_after", ""
            return "converged_before", ""
        # The crash window: installed, and the durable committed marker
        # never written. The commit may or may not have landed; the row
        # size is the witness (#303: committed-state evidence) -- except
        # when a same-size swap makes both sides indistinguishable
        # (#356): rolled-back rows and committed rows then carry the same
        # size, and only the recorded pre-swap size can say so. A
        # preserve_original's ORIGINAL_<fmt> row is a second witness the
        # rollback cannot fake (#383).
        if (
            op.old_size is not None
            and op.new_size is not None
            and op.old_size == op.new_size
        ):
            if original_committed:
                return "converged_after", ""
            return (
                "held",
                "a same-size swap's row size cannot witness the commit window",
            )
        row_size = _format_row_size(db, op.book_id, op.fmt or "")
        if row_size is None or row_size != op.new_size:
            # Rows rolled back (or disagree): the new bytes are the lie.
            return "converged_before", ""
        if op.old_size is None:
            # A pre-3.6.0 record without the pre-swap size: a matching row
            # size may be a committed swap or a rolled-back same-size one,
            # and this record cannot say which (#356).
            return "held", "the record predates the pre-swap size witness"
        return "converged_after", ""
    if digest == op.old_sha256:
        if committed:
            return "held", "rows committed but the file shows the old bytes"
        return "converged_before", ""
    return "held", "the target matches neither recorded digest"


def _is_same_directory(first: str, second: str) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _classify_repair(
    root: str, db: Any, op: RecoveryOp, committed: bool
) -> tuple[str, str]:
    if op.new_rel_dir is None or op.old_rel_dir is None:
        return "held", "record is missing its repair fields"
    try:
        old_dir = _book_directory(root, op.old_rel_dir)
        new_dir = _book_directory(root, op.new_rel_dir)
    except ValueError:
        return "held", "recorded paths are malformed"

    old_exists = os.path.isdir(old_dir)
    new_exists = os.path.isdir(new_dir)
    # Two spellings of one folder: backslashes, or letter case on a
    # case-insensitive disk (#586). The path row still changes.
    same_folder = old_exists and new_exists and _is_same_directory(old_dir, new_dir)
    if op.old_rel_dir != op.new_rel_dir and not same_folder:
        # The two-directory shape check only means something when the
        # repair moved the book: a rename-only repair (same directory,
        # new stems) sees the same directory twice and must witness on
        # the renames instead (#383).
        if old_exists and new_exists:
            return (
                "held",
                "both directories exist: an external edit or a crash mid-move",
            )
        if not old_exists and not new_exists:
            return "held", "neither directory exists"
    # Journaled repairs always change books.path, so the row is the
    # commit witness. On the after side it must agree with the disk
    # (#356): a row on the new path beside a disk still showing only the
    # old directory is a disagreement recovery must not reap. On the
    # before side both single-directory shapes converge-before -- an
    # install that never ran, and one that ran and must move back --
    # because the restore moves the directory only when it actually
    # moved.
    rows = _row_state(db, op)
    if rows is None and committed:
        # The durable marker says the commit landed, but a same-batch
        # remove_book() took the books row the witness needs (#383):
        # the after-state is the truth, and the install finishes the
        # move idempotently if the disk still needs it.
        return "converged_after", ""
    if op.old_rel_dir == op.new_rel_dir:
        # Rename-only repair: one path, so the path row cannot decide
        # and the two-directory shape check saw the same directory
        # twice (#383). The stems decide: every recorded rename sits at
        # the old or the new name on disk, or the directory holds
        # foreign bytes -- and the data rows witness the commit window,
        # because a crash after the commit must never rename committed
        # files back to their stale stems (#412).
        committed_rows = rolled_rows = False
        for fmt, name in op.renames or []:
            source = _format_file_path(old_dir, name, fmt)
            target = _format_file_path(old_dir, op.new_stem or "", fmt)
            if not os.path.isfile(source) and not os.path.isfile(target):
                return (
                    "held",
                    f"a renamed format sits at neither recorded stem: {name}",
                )
            row = _data_row(db, op.book_id, fmt)
            if row is None or row["name"] is None:
                # a same-batch removal may have taken the row: the
                # marker decides below (#383's committed-removal rule)
                continue
            if row["name"] == op.new_stem:
                committed_rows = True
            elif row["name"] == name:
                rolled_rows = True
            else:
                return "held", "the rename rows match neither recorded stem"
        if committed_rows and rolled_rows:
            return "held", "the rename rows disagree"
        if committed:
            if rolled_rows and not committed_rows:
                return (
                    "held",
                    "the marker says committed but the rename rows show the old stems",
                )
            # committed: the after-state is the truth, with or without
            # rows (a same-batch removal may have taken them, #383)
            return "converged_after", ""
        if committed_rows:
            return "converged_after", ""
        return "converged_before", ""
    if rows == op.new_rel_dir:
        if new_exists and (same_folder or not old_exists):
            return "converged_after", ""
        return "held", "rows show the new path but the disk disagrees"
    if rows == op.old_rel_dir:
        return "converged_before", ""
    return "held", "rows point at neither recorded path"


# Queue kinds ride the flush AFTER the commit: with the committed marker
# present the after-state is the truth and uninstalled ops are replayed.
_QUEUE_KINDS = frozenset(
    {
        "relayout",
        "cover_write",
        "cover_remove",
        "format_remove",
        "format_sweep",
        "format_restore",
        "trash_cleanup",
        "book_restore",
        "original_save",
        "original_restore",
        "book_removal",
    }
)


def _books_row(db: Any, book_id: int) -> Any:
    return db.conn.execute(
        "SELECT path, last_modified FROM books WHERE id = ?", (book_id,)
    ).fetchone()


def _data_row(db: Any, book_id: int, fmt: str) -> Any:
    return db.conn.execute(
        "SELECT name FROM data WHERE book = ? AND upper(format) = upper(?)",
        (book_id, fmt),
    ).fetchone()


def _classify_op(
    root: str, db: Any, op: RecoveryOp, committed: bool
) -> tuple[str, str]:
    """One op's verdict against the real disk and rows."""
    if op.kind == "format_swap":
        return _classify_swap(root, db, op, committed)
    if op.kind == "path_repair":
        return _classify_repair(root, db, op, committed)
    if op.kind == "opf_write":
        return _classify_opf(root, db, op, committed)
    if op.kind == "format_create":
        return _classify_create(root, db, op)
    if op.kind == "file_create":
        return _classify_file_create(root, db, op, committed)
    if op.kind == "book_stage":
        return _classify_stage(db, op, committed)
    if op.kind == "relayout":
        return _classify_relayout(db, op, committed)
    if op.kind in ("cover_write", "cover_remove"):
        return _classify_cover(root, db, op, committed, op.kind == "cover_remove")
    if op.kind in _QUEUE_KINDS:
        return _classify_queue(db, op, committed)
    return "held", f"unknown kind {op.kind!r}"


def _classify_stem_row(db: Any, op: RecoveryOp, fmt: str) -> tuple[str, str]:
    """Witness a set-format row by its renamed stem (issue #303 review).

    A row that pre-existed the batch stays present through a rollback,
    so existence alone would read rolled-back batches as committed and
    replay file work the catalog never accepted; the stem pair the batch
    wrote decides instead. ``op.name`` is the pre-batch stem (None: the
    row was absent, so existence witnesses), ``op.new_stem`` the stem
    the batch gave it. Identical stems cannot decide and hold."""
    row = _data_row(db, op.book_id, fmt)
    if op.name is None:
        if row is None:
            return "converged_before", ""
        if row["name"] == op.new_stem:
            return "converged_after", ""
        return "held", f"the {fmt} row matches neither recorded stem"
    if row is None or row["name"] is None:
        return "held", f"the {fmt} row is missing"
    if op.name == op.new_stem:
        return "held", f"the {fmt} row matches both recorded stems"
    if row["name"] == op.name:
        return "converged_before", ""
    if row["name"] == op.new_stem:
        return "converged_after", ""
    return "held", f"the {fmt} row matches neither recorded stem"


def _classify_queue(db: Any, op: RecoveryOp, committed: bool) -> tuple[str, str]:
    """Queue kinds: the marker decides the window, rows decide the rest.

    The flush runs only after the committed marker is written, so a
    marker-absent journal means the queue never ran; which side of the
    commit the crash landed on is read from the rows the batch itself
    wrote (each producer's row change is its own witness)."""
    if committed:
        return "converged_after", ""
    if op.kind == "format_remove":
        # The batch deleted the data row: present means rolled back.
        return (
            ("converged_before", "")
            if _data_row(db, op.book_id, op.fmt or "")
            else ("converged_after", "")
        )
    if op.kind in ("format_restore", "trash_cleanup"):
        # The batch wrote the format's data row; a pre-existing row
        # (format re-added after trashing) survives rollback, so the
        # renamed stem witnesses instead of existence.
        return _classify_stem_row(db, op, op.fmt or "")
    if op.kind == "book_restore":
        # The batch inserted the book row.
        return (
            ("converged_after", "")
            if _books_row(db, op.book_id)
            else ("converged_before", "")
        )
    if op.kind == "original_save":
        # The batch wrote the ORIGINAL_<FMT> row (add or rename); the
        # rename path needs the stem for the same reason.
        return _classify_stem_row(db, op, op.original_fmt or "")
    if op.kind == "format_sweep":
        # The batch renamed the ORIGINAL row to its new stem; the swept
        # file carries the pre-batch stem.
        row = _data_row(db, op.book_id, op.original_fmt or "")
        if row is None or row["name"] is None:
            return "held", "the original row is missing"
        if row["name"] == op.new_stem:
            return "converged_after", ""
        if row["name"] == op.name:
            return "converged_before", ""
        return "held", "the original row matches neither recorded stem"
    if op.kind == "original_restore":
        if _data_row(db, op.book_id, op.original_fmt or ""):
            return "converged_before", ""
        if _data_row(db, op.book_id, op.fmt or ""):
            return "converged_after", ""
        return "held", "neither the format nor its original row is present"
    if op.kind == "book_removal":
        return (
            ("converged_before", "")
            if _books_row(db, op.book_id)
            else ("converged_after", "")
        )
    return "held", f"unknown queue kind {op.kind!r}"


def _classify_relayout(db: Any, op: RecoveryOp, committed: bool) -> tuple[str, str]:
    """Marker-absent relayouts: the batch's own row writes witness the
    commit -- books.path for directory moves, data.name for rename-only
    relayouts (the same witnesses the path repair rides). A committed
    marker skips the witnesses outright: a second relayout of the same
    book in one batch would otherwise hold spuriously against a moved
    path it never recorded."""
    if committed:
        return "converged_after", ""
    if op.old_rel_dir != op.new_rel_dir:
        path = _row_state(db, op)
        if path == op.new_rel_dir:
            return "converged_after", ""
        if path == (op.old_rel_dir or ""):
            return "converged_before", ""
        return "held", "rows point at neither recorded path"
    saw_committed = saw_rolled = False
    for fmt, old_name in op.renames or []:
        row = _data_row(db, op.book_id, fmt)
        if row is None or row["name"] is None:
            return "held", f"the {fmt} rename row is missing"
        if row["name"] == op.new_stem:
            saw_committed = True
        elif row["name"] == old_name:
            saw_rolled = True
        else:
            return "held", "the rename rows match neither recorded stem"
    if saw_committed and saw_rolled:
        return "held", "the rename rows disagree"
    return ("converged_after", "") if saw_committed else ("converged_before", "")


def _classify_cover(
    root: str, db: Any, op: RecoveryOp, committed: bool, removing: bool
) -> tuple[str, str]:
    """Cover ops have no safe row witness for the commit window: the
    pre-update stamp a lone-verb batch could use is unreadable at intent
    time once any earlier setter in the same batch has moved it, so a
    marker-absent record holds for a person instead of risking a replay
    that deletes a cover the rolled-back catalog still owns or places
    bytes it never accepted (issue #303 review). Digest mismatches still
    name the external edit."""
    row = _books_row(db, op.book_id)
    if row is None:
        if committed:
            # the durable marker says the commit landed and a same-batch
            # remove_book() took the books row: the after-state is the
            # truth (#383's committed-removal rule, missed here in
            # v3.13.2, #412)
            return "converged_after", ""
        return "held", "the book row is missing"
    digest = None
    if row["path"]:
        try:
            directory = _book_directory(root, row["path"])
        except ValueError:
            return "held", "the committed book path is malformed"
        digest = file_sha256_or_none(os.path.join(directory, "cover.jpg"))
    if digest is not None:
        known = (op.old_sha256, op.new_sha256) if not removing else (op.old_sha256,)
        # old_sha256 None means the write CREATED the cover: the new
        # digest is still a known state, and a foreign cover.jpg must
        # name the external edit instead of slipping past (#383).
        if all(state is not None for state in known) and digest not in known:
            return "held", "the cover matches neither recorded digest"
        if op.old_sha256 is None and not removing and digest != op.new_sha256:
            return "held", "the cover matches neither recorded digest"
        if not removing and op.new_sha256 and digest == op.new_sha256 and not committed:
            return "held", "the cover shows the new bytes without a commit marker"
    if committed:
        return "converged_after", ""
    return (
        "held",
        (
            "no row witness decides the cover commit window; acknowledge "
            "the record and re-run the cover write"
        ),
    )


def _classify_opf(
    root: str, db: Any, op: RecoveryOp, committed: bool
) -> tuple[str, str]:
    """OPF sidecar writes install BEFORE the commit (a pre-commit file
    change), so the digest decides like a swap's -- but the sidecar has
    no row witness for the commit-to-marker window: an old-bytes target
    under a committed marker holds instead of guessing."""
    if not op.target_rel or not op.new_sha256:
        return "held", "record is missing its opf fields"
    try:
        target = _contained_join(root, op.target_rel)
    except ValueError as error:
        return "held", str(error)
    digest = file_sha256_or_none(target)
    if digest is None:
        if committed and _books_row(db, op.book_id) is None:
            try:
                os.lstat(target)
            except FileNotFoundError:
                return "converged_after", ""
            except OSError as error:
                return "held", str(error)
        if op.old_sha256 is None:
            return "converged_before", ""  # never existed, never installed
        return "held", "the target file is gone"
    if op.old_sha256 is None:
        if digest == op.new_sha256:
            return (
                ("converged_after", "")
                if committed
                else ("held", "the sidecar shows the new bytes without a commit marker")
            )
        return "held", "the target matches neither recorded state"
    if op.old_sha256 == op.new_sha256:
        # Identical bytes: the sidecar matches both recorded states, so
        # the commit marker is the only witness -- and the old-before-
        # new ordering below used to hold every identical-byte
        # post-commit crash as "rows committed but old bytes" (#383).
        return ("converged_after", "") if committed else ("converged_before", "")
    if digest == op.old_sha256:
        if committed:
            return "held", "rows committed but the sidecar shows the old bytes"
        return "converged_before", ""
    if digest == op.new_sha256:
        if committed:
            return "converged_after", ""
        # The commit-to-marker window: install ran, the marker never
        # landed, and no row witness exists for a sidecar. Held -- the
        # person decides (acknowledge or re-render).
        return "held", "the sidecar shows the new bytes without a commit marker"
    return "held", "the target matches neither recorded digest"


def _classify_create(root: str, db: Any, op: RecoveryOp) -> tuple[str, str]:
    """Untracked-format creation: the batch's data-row insert is the
    commit witness; rolled-back rows mean the created file is ours to
    remove."""
    if not op.target_rel or not op.new_sha256:
        return "held", "record is missing its creation fields"
    try:
        target = _contained_join(root, op.target_rel)
    except ValueError as error:
        return "held", str(error)
    if _data_row(db, op.book_id, op.fmt or ""):
        if file_sha256_or_none(target) is None:
            return "held", "the created file is gone"
        return "converged_after", ""
    digest = file_sha256_or_none(target)
    if digest is None:
        return "converged_before", ""  # never placed
    if digest == op.new_sha256:
        return "converged_before", ""  # placed, rows rolled back: remove
    return "held", "the created file matches neither recorded digest"


def _classify_file_create(
    root: str, db: Any, op: RecoveryOp, committed: bool
) -> tuple[str, str]:
    """An extra file copied by a book merge (issue #513).

    No row names such a file, so the merge stamps the book's last_modified
    and the record keeps the value from each side of the commit. A third value
    means something else wrote the book since, and nothing is removed."""
    if committed:
        return "converged_after", ""
    before, divider, after = (op.witness_value or "").partition("|")
    if not op.target_rel or not op.new_sha256 or not divider:
        return "held", "record is missing its creation fields"
    try:
        target = _contained_join(root, op.target_rel)
    except ValueError as error:
        return "held", str(error)
    row = db.conn.execute(
        "SELECT last_modified FROM books WHERE id = ?", (op.book_id,)
    ).fetchone()
    current = str(row[0]) if row is not None else None
    if before == after or current not in (before, after):
        return "held", "the book's last_modified matches neither recorded value"
    if current == after:
        return "converged_after", ""
    if file_sha256_or_none(target) in (None, op.new_sha256):
        return "converged_before", ""
    return "held", "the copied file does not match its recorded digest"


def _classify_stage(
    db: Any, op: RecoveryOp, committed: bool = False
) -> tuple[str, str]:
    """add_book staging: the batch's books-row insert is the witness.
    Byte verification happens at restore time, where a mismatch holds
    instead of deleting uncertain bytes. A committed marker whose row a
    same-batch remove_book() deleted is the after-state (#383)."""
    if committed:
        return "converged_after", ""
    if not op.dir_rel:
        return "held", "record is missing its staging fields"
    return (
        ("converged_after", "")
        if _books_row(db, op.book_id)
        else ("converged_before", "")
    )


def _restore_swap(root: str, op: RecoveryOp) -> str | None:
    target = _contained_join(root, op.target_rel)
    if file_sha256_or_none(target) != op.old_sha256:
        backup = _contained_join(root, op.backup_rel) if op.backup_rel else None
        if backup is None or not os.path.isfile(backup):
            return "the backup file is gone; restore it by hand from the report"
        os.replace(backup, target)
        _fsync_dir(os.path.dirname(target))
    # A preserve_original swap created the ORIGINAL_<fmt> copy before the
    # destructive step; with the rows rolled back the copy is untracked
    # and ours to remove -- but only while it still holds the recorded
    # prior bytes (#356).
    if op.original_rel:
        original = _contained_join(root, op.original_rel)
        if os.path.lexists(original):
            if file_sha256_or_none(original) != op.old_sha256:
                return "the untracked original holds foreign bytes; resolve it by hand"
            os.unlink(original)
            _fsync_dir(os.path.dirname(original))
    return None


def _restore_repair(root: str, op: RecoveryOp) -> str | None:
    # Same path helpers the forward install used, reversed: renames
    # first, then the directory move.
    new_dir = _book_directory(root, op.new_rel_dir or "")
    old_dir = _book_directory(root, op.old_rel_dir or "")
    for fmt, name in reversed(op.renames or []):
        target = _format_file_path(new_dir, op.new_stem or "", fmt)
        source = _format_file_path(new_dir, name, fmt)
        if os.path.isfile(target) and not os.path.lexists(source):
            os.rename(target, source)
    if os.path.isdir(new_dir) and not os.path.isdir(old_dir):
        parent = os.path.dirname(old_dir)
        os.makedirs(parent, exist_ok=True)
        shutil.move(new_dir, old_dir)
        _fsync_dir(os.path.dirname(old_dir))
    return None


def recover_journals(
    db: Any, db_path: str, *, apply: bool = True
) -> tuple[RecoveryReport, ...]:
    """Classify every journal and, with ``apply``, converge the resolvable.

    Returns one report per journal, each carrying its final verdict after
    any work. Held and foreign journals are never touched; reap-only
    converged-after journals lose their staging and record. Idempotent:
    a second run finds nothing or the same held journals.
    """
    reports: list[RecoveryReport] = []
    root = os.path.dirname(db_path)
    for path, loaded in scan_journals(db_path):
        if isinstance(loaded, str):
            reports.append(
                RecoveryReport(
                    tx_id=os.path.basename(path).removesuffix(".json"),
                    library_uuid="",
                    created="",
                    ops=(),
                    verdict="held",
                    reasons=(loaded,),
                )
            )
            continue
        report = classify_journal(loaded, db)
        if apply and not report.foreign:
            failure = _converge(root, db, loaded, report)
            if failure is None:
                loaded.complete()
                report = RecoveryReport(
                    tx_id=report.tx_id,
                    library_uuid=report.library_uuid,
                    created=report.created,
                    ops=report.ops,
                    verdict="recovered",
                    reasons=report.reasons or ("converged and reaped",),
                )
            else:
                report = RecoveryReport(
                    tx_id=report.tx_id,
                    library_uuid=report.library_uuid,
                    created=report.created,
                    ops=report.ops,
                    verdict="held",
                    reasons=report.reasons + (failure,),
                )
        reports.append(report)
    return tuple(reports)


def _converge(
    root: str, db: Any, journal: RecoveryJournal, report: RecoveryReport
) -> str | None:
    """Bring the disk to the recorded state; None means success.

    Converged-after queue journals replay their uninstalled ops forward
    (the committed after-state is the truth); converged-before
    transactions restore their recorded prior state. Any OSError or
    ValueError during the work becomes a held reason instead of a
    traceback; held journals still need a person.
    """
    if report.verdict == "converged_after":
        for index, raw in enumerate(journal.payload["ops"]):
            parsed = _validated_op(raw)
            if isinstance(parsed, str):
                return f"op {index}: {parsed}"
            if parsed.stage == "installed":
                continue
            failure = _replay_op(root, db, parsed)
            if failure is not None:
                return f"op {index}: {failure}"
        return None
    if report.verdict != "converged_before":
        return "held journals need a person"
    for index, raw in enumerate(journal.payload["ops"]):
        parsed = _validated_op(raw)
        if isinstance(parsed, str):
            return f"op {index}: {parsed}"
        failure = _restore_op(root, parsed)
        if failure is not None:
            return f"op {index}: {failure}"
    return None


def _restore_op(root: str, op: RecoveryOp) -> str | None:
    """Converged-before: bring the disk back to the recorded prior state.

    Queue kinds never ran (the flush starts only after the committed
    marker is written), so they have nothing to restore."""
    try:
        if op.kind == "format_swap":
            return _restore_swap(root, op)
        if op.kind == "path_repair":
            return _restore_repair(root, op)
        if op.kind == "opf_write":
            return _restore_opf(root, op)
        if op.kind == "book_stage":
            return _restore_stage(root, op)
        if op.kind in ("format_create", "file_create"):
            return _restore_create(root, op)
        return None  # queue kinds: the work never started
    except (OSError, ValueError) as error:
        return f"{type(error).__name__}: {error}"


def _restore_opf(root: str, op: RecoveryOp) -> str | None:
    target = _contained_join(root, op.target_rel or "")
    if op.old_sha256 is None:
        # The intent recorded no prior sidecar: the before-state is its
        # absence, so an installed file is ours to remove.
        if os.path.lexists(target):
            os.unlink(target)
            _fsync_dir(os.path.dirname(target))
        return None
    if file_sha256_or_none(target) == op.old_sha256:
        return None  # already the recorded before-state (an intent crash)
    backup = _contained_join(root, op.backup_rel) if op.backup_rel else None
    if backup is None or not os.path.isfile(backup):
        return "the backup file is gone; restore it by hand from the report"
    os.replace(backup, target)
    _fsync_dir(os.path.dirname(target))
    return None


def _restore_stage(root: str, op: RecoveryOp) -> str | None:
    """Remove a rolled-back add_book's staged directory.

    Only recorded bytes may be deleted: every file under the directory
    must be a recorded format or cover whose digest still matches, so
    external bytes hold instead of being removed (#303: no uncertain
    deletes). A recorded file that is already gone is fine -- the crash
    may have landed mid-staging."""
    directory = _contained_join(root, op.dir_rel or "")
    if not os.path.isdir(directory):
        return None
    recorded: dict[str, str | None] = {}
    for entry in op.files or []:
        _fmt, filename, sha, _size = entry
        recorded[str(filename)] = None if sha is None else str(sha)
    # The stage directory is ours end to end: anything the record does
    # not name exactly -- a subdirectory, a symlink, an unrecorded or
    # moved file -- holds instead of letting the rmtree eat it (#382:
    # the old walk compared leaf basenames at any depth, so an
    # unrecorded subdirectory silently died with the directory). The
    # walk closes its descriptor: the early returns used to leak it
    # (#412).
    with os.scandir(directory) as walk:
        for entry in walk:
            if entry.name not in recorded:
                return (
                    "unrecorded bytes sit in the staged directory; "
                    "resolve them by hand from the report"
                )
            if entry.is_symlink() or entry.is_dir():
                return (
                    f"the staged directory holds a subdirectory or symlink "
                    f"the record does not describe: {entry.name}"
                )
            expected = recorded[entry.name]
            if expected is not None and file_sha256_or_none(entry.path) != expected:
                return f"the staged bytes changed after the record: {entry.name}"
    shutil.rmtree(directory)
    _fsync_dir(os.path.dirname(directory))
    return None


def _restore_create(root: str, op: RecoveryOp) -> str | None:
    """Remove a rolled-back untracked-format publication, then the
    parent directories the install created (empty ones only)."""
    target = _contained_join(root, op.target_rel or "")
    target_parents = Path(target).parents
    directories = [Path(_contained_join(root, rel)) for rel in (op.created_dirs or [])]
    digest = file_sha256_or_none(target)
    if digest is not None:
        if digest != op.new_sha256:
            return "the created file matches neither recorded digest"
        os.unlink(target)
        _fsync_dir(os.path.dirname(target))
    for path in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        if path in target_parents:
            with contextlib.suppress(OSError):
                path.rmdir()  # only succeeds when empty
    return None


def _replay_op(root: str, db: Any, op: RecoveryOp) -> str | None:
    """Converged-after: complete the queue work a crash left undone.

    The committed after-state is the truth, so recovery replays the
    typed record forward through the same code the flush runs.
    Pre-commit changes (swaps, repairs, OPF installs, staging,
    creation) are already on disk and stay."""
    if op.kind not in _QUEUE_KINDS:
        return None
    _maybe_crash(f"replay_{op.kind}")
    try:
        from cquarry._write_paths import _replay_queue_op

        _replay_queue_op(root, db, op)
    except (OSError, ValueError) as error:
        return f"{type(error).__name__}: {error}"
    return None


def complete_journals(writer: Any) -> None:
    """Complete every journal this writer opened (post-flush)."""
    journals = getattr(writer, "_recovery_journals", None) or []
    for journal in journals:
        journal.complete()
    writer._recovery_journals = []


def abort_journals(writer: Any) -> None:
    """Abort this batch's journals after a survived rollback.

    Journals whose commit already landed belong to committed work (an
    earlier batch's flush-failed tail): their records stay, and their
    handles stay on the writer so a later successful flush completes
    them like any other committed work instead of stranding the records
    for a manual recovery pass (issue #303 review)."""
    journals = getattr(writer, "_recovery_journals", None) or []
    kept = []
    for journal in journals:
        if not journal.payload.get("committed"):
            journal.abort()
        else:
            kept.append(journal)
    writer._recovery_journals = kept


def pending_book_ids(db_path: str, ignore: Collection[str] = ()) -> set[int] | None:
    """Books named by any unresolved journal (None: cannot scan).

    ``ignore`` carries the transaction ids of the caller's own in-flight
    records: a mid-batch staging journal is the same pass's pending work,
    not a foreign unresolved state, and must never block the batch's own
    verbs (#303 phase 2)."""
    ids: set[int] = set()
    for _path, loaded in scan_journals(db_path):
        if isinstance(loaded, str):
            return None  # unreadable journal: block conservatively
        if loaded.tx_id in ignore:
            continue
        for raw in loaded.payload["ops"]:
            # A malformed op record blocks every write rather than being
            # skipped: the conservative answer (#355).
            if not isinstance(raw, dict):
                return None
            book = raw.get("book_id")
            if isinstance(book, bool) or not isinstance(book, int):
                return None
            ids.add(book)
    return ids


def ensure_no_pending(
    db_path: str,
    book_id: int,
    *,
    own_in_flight: Collection[str] = (),
) -> None:
    """Refuse a write whose book an unresolved journal names (#303).

    ``own_in_flight`` skips the caller's own uncommitted records (see
    :func:`pending_book_ids`); committed-but-unflushed tails the writer
    holds still block, because recovery owns those books."""
    ids = pending_book_ids(db_path, ignore=own_in_flight)
    if ids is None:
        raise RecoveryPendingError(
            "an unreadable recovery journal exists in .cquarry-journal/; "
            "resolve it before writing (recovery_status())"
        )
    if book_id in ids:
        raise RecoveryPendingError(
            f"book {book_id} has an unresolved recovery journal; run "
            "recover_interrupted() first, or acknowledge_held() for a "
            "record recovery may not resolve"
        )


def ensure_library_clear_of_journals(
    db_path: str,
    *,
    own_in_flight: Collection[str] = (),
) -> None:
    """Refuse a WHOLE-library write while any unresolved journal exists.

    Unlike the per-book guard, even one named book blocks: a trash
    sweep or a size refresh touches trash shelves and data rows any
    record may own, and a pre-commit crash window could feed it
    uncommitted state or delete bytes a replay needs (#382).
    """
    ids = pending_book_ids(db_path, ignore=own_in_flight)
    if ids is None:
        raise RecoveryPendingError(
            "an unreadable recovery journal exists in .cquarry-journal/; "
            "resolve it before writing (recovery_status())"
        )
    if ids:
        raise RecoveryPendingError(
            f"unresolved recovery journal(s) name book(s) {sorted(ids)[:5]}; "
            "run recover_interrupted() first, or acknowledge_held() for a "
            "record recovery may not resolve"
        )


class RecoveryMixin:
    """Writer-facing recovery verbs (issue #303): explicit, never automatic."""

    def _ensure_library_clear(self) -> None:
        ensure_library_clear_of_journals(
            self.db_path, own_in_flight=self._own_in_flight_ids()
        )

    def _own_in_flight_ids(self) -> list[str]:
        """This writer's own uncommitted transaction ids: the mid-batch
        records (add_book staging) its verbs must never block themselves
        on (#303 phase 2). Committed-but-unflushed tails still block."""
        return [
            journal.tx_id
            for journal in (getattr(self, "_recovery_journals", None) or [])
            if not journal.payload.get("committed")
        ]

    def _ensure_no_pending(self, book_id: int) -> None:
        ensure_no_pending(
            self.db_path, book_id, own_in_flight=self._own_in_flight_ids()
        )

    def _require_outside_batch(self, verb: str) -> None:
        """Recovery verbs classify against COMMITTED rows and files; inside
        batch() the connection's uncommitted state would steer them (a
        classification could reap a record whose witness row is not yet
        real). Refuse like maintain() does (#354)."""
        self._require_live_writer()
        if self._batch_depth:
            raise RuntimeError(
                f"{verb} cannot run inside batch(); commit or roll back first"
            )

    def recovery_status(self) -> tuple[RecoveryReport, ...]:
        """Classify every unresolved journal. Reads only."""
        self._require_outside_batch("recovery_status()")
        return recover_journals(self, self.db_path, apply=False)

    def recover_interrupted(self) -> tuple[RecoveryReport, ...]:
        """Converge every resolvable journal, then report what is left.

        Converged-before transactions are restored to their recorded prior
        state; converged-after ones are reaped. Held journals (external
        edits, unreadable records, foreign libraries) are never touched.
        Idempotent.
        """
        self._require_outside_batch("recover_interrupted()")
        return recover_journals(self, self.db_path, apply=True)

    def acknowledge_held(self, tx_id: str) -> bool:
        """Retire a held journal by human decision (issue #303).

        The only sanctioned escape for a ``held`` record: the bytes move
        to ``<tx>.acknowledged`` (kept on disk, no longer scanned), so a
        person has explicitly accepted whatever divergence the report
        described. Returns False when the id names no live journal.
        """
        self._require_outside_batch("acknowledge_held()")
        # The id is joined onto the journal directory and renamed: it must
        # be a single safe component, or a caller could steer the rename
        # at any .json file on disk (#355).
        if not is_safe_file_name(tx_id):
            raise ValueError(f"invalid transaction id: {tx_id!r}")
        root = journal_root(self.db_path)
        # scan_journals() and load_journal() refuse a symlinked journal
        # directory or file (#355); the acknowledge path moves bytes, so
        # it must refuse the same shapes or a symlinked root/file turns
        # this rename into a move outside the library (#382).
        if os.path.islink(root):
            raise ValueError("the journal directory is a symlink")
        path = os.path.join(root, f"{tx_id}.json")
        if os.path.islink(path):
            raise ValueError("the journal file is a symlink")
        if not os.path.exists(path):
            return False
        os.replace(path, os.path.join(root, f"{tx_id}.acknowledged"))
        _fsync_dir(root)
        return True
