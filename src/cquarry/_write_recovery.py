"""Crash-durable write recovery for format swaps and relayouts (issue #303).

The write path already keeps file work reversible inside one process:
changes install before the SQLite commit with undo entries, and a failed
commit restores the prior files. What process death (SIGKILL, power loss)
skips is exactly that undo, and SQLite's own journal never covered the
renamed files. This module adds the durable half:

- Before any destructive step of a phase-1 operation -- a format swap or a
  path repair -- a JSON intent record is written and fsynced into
  ``<library>/.cquarry-journal/``, carrying the transaction id, library
  UUID, exact old/new paths, and old/new SHA-256 digests.
- The swap notes its backup path and marks itself installed around the
  ``os.replace``; the path repair's manifest is the intent.
- After the post-commit flush succeeds the journals are completed and
  removed. A crash anywhere leaves a journal on disk whose recorded state,
  compared against the real files and rows, classifies the transaction as
  converged-before (restore the recorded prior state), converged-after
  (nothing to do but reap), or held (the disk shows neither recorded
  state; never touched automatically).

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
import hashlib
import json
import os
import shutil
import sqlite3
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from cquarry.helpers import _book_directory, _format_file_path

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
STAGES = ("intent", "noted", "installed")


class RecoveryPendingError(RuntimeError):
    """A write was refused because an unresolved journal names its book."""


@dataclass
class RecoveryOp:
    """One serializable destructive operation (issue #303: data, not closures)."""

    kind: str  # "format_swap" | "path_repair"
    book_id: int
    # format_swap
    fmt: str | None = None
    target_rel: str | None = None  # path relative to the library root
    old_sha256: str | None = None
    new_sha256: str | None = None
    new_size: int | None = None
    backup_rel: str | None = None  # set once the backup exists
    # path_repair
    old_rel_dir: str | None = None
    new_rel_dir: str | None = None
    renames: list[tuple[str, str]] = field(default_factory=list)
    new_stem: str | None = None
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
    verdict: str  # "converged_before" | "converged_after" | "held" | "unreadable"
    reasons: tuple[str, ...]
    foreign: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible record."""
        return {
            **asdict(self),
            "ops": [op.to_dict() for op in self.ops],
            "reasons": list(self.reasons),
        }


def journal_root(db_path: str) -> str:
    """The journal directory for a library (next to metadata.db)."""
    return os.path.join(os.path.dirname(db_path), JOURNAL_DIR)


def _sha256(path: str) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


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
        tx_id = uuid.uuid4().hex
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
        for op in self.payload["ops"]:
            backup_rel = op.get("backup_rel")
            if backup_rel:
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(os.path.dirname(self.db_path), backup_rel))
                    _fsync_dir(
                        os.path.dirname(
                            os.path.join(os.path.dirname(self.db_path), backup_rel)
                        )
                    )
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        _fsync_dir(journal_root(self.db_path))

    def abort(self) -> None:
        """Remove the record after a survived rollback restored the files."""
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
    for recorded in (op.target_rel, op.old_rel_dir, op.new_rel_dir, op.backup_rel):
        if recorded is None:
            continue
        if os.path.isabs(recorded) or ".." in os.path.normpath(recorded).split(os.sep):
            return "recorded path escapes the library"
    return op


def load_journal(db_path: str, path: str) -> RecoveryJournal | str:
    """Parse one journal file; a string return is the load failure reason."""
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
    return RecoveryJournal(db_path, payload["tx_id"], payload)


def scan_journals(db_path: str) -> list[tuple[str, RecoveryJournal | str]]:
    """Every journal file, oldest first, loaded (or its failure reason)."""
    root = journal_root(db_path)
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return []
    staged = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(root, name)
        try:
            order = os.stat(path).st_mtime_ns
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
    verdict = "converged_after"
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
            verdict = "held"
            reasons.append(f"op {index}: journal belongs to another library")
            continue
        committed = bool(journal.payload.get("committed"))
        if op.kind == "format_swap":
            verdict, reason = _classify_swap(root, db, op, committed)
        elif op.kind == "path_repair":
            verdict, reason = _classify_repair(root, db, op, committed)
        else:
            verdict, reason = "held", f"op {index}: unknown kind {op.kind!r}"
        if reason:
            reasons.append(f"op {index}: {reason}")
        if verdict == "held":
            break
        if verdict == "converged_before":
            # The most conservative overall verdict wins.
            break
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


def _classify_swap(
    root: str, db: Any, op: RecoveryOp, committed: bool
) -> tuple[str, str]:
    if not op.target_rel or not op.old_sha256 or not op.new_sha256:
        return "held", "record is missing its swap fields"
    target = os.path.join(root, op.target_rel)
    digest = _sha256(target)
    if digest is None:
        return "held", "the target file is gone"
    if digest == op.old_sha256:
        if committed:
            return "held", "rows committed but the file shows the old bytes"
        return "converged_before", ""
    if digest == op.new_sha256:
        if committed:
            return "converged_after", ""
        # The crash window: installed, and the durable committed marker
        # never written. The commit may or may not have landed; the row
        # size is the witness (#303: committed-state evidence).
        row_size = _format_row_size(db, op.book_id, op.fmt or "")
        if row_size is None or row_size != op.new_size:
            # Rows rolled back (or disagree): the new bytes are the lie.
            return "converged_before", ""
        return "converged_after", ""
    return "held", "the target matches neither recorded digest"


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
    if old_exists and new_exists:
        return "held", "both directories exist: an external edit or a crash mid-move"
    if not old_exists and not new_exists:
        return "held", "neither directory exists"
    # Journaled repairs always change books.path, so the row itself is
    # the commit witness -- stronger than the marker, which may be
    # missing in the commit-to-note_committed window.
    rows = _row_state(db, op)
    if rows == op.new_rel_dir:
        return "converged_after", ""
    if rows == op.old_rel_dir:
        return "converged_before", ""
    return "held", "rows point at neither recorded path"


def _restore_swap(root: str, op: RecoveryOp) -> str | None:
    target = os.path.join(root, op.target_rel or "")
    if _sha256(target) == op.old_sha256:
        return None  # already the recorded before-state (an intent crash)
    backup = os.path.join(root, op.backup_rel) if op.backup_rel else None
    if backup is None or not os.path.isfile(backup):
        return "the backup file is gone; restore it by hand from the report"
    os.replace(backup, target)
    _fsync_dir(os.path.dirname(target))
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
                    tx_id=os.path.basename(path)[:-5],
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
            failure = _converge(root, loaded, report)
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
    root: str, journal: RecoveryJournal, report: RecoveryReport
) -> str | None:
    """Bring the disk to the recorded state; None means success."""
    if report.verdict == "converged_after":
        return None  # reap only
    if report.verdict != "converged_before":
        return "held journals need a person"
    for index, raw in enumerate(journal.payload["ops"]):
        parsed = _validated_op(raw)
        if isinstance(parsed, str):
            return f"op {index}: {parsed}"
        op = parsed
        if op.kind == "format_swap":
            failure = _restore_swap(root, op)
        elif op.kind == "path_repair":
            failure = _restore_repair(root, op)
        else:
            failure = "unknown op kind"
        if failure is not None:
            return failure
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
    earlier batch's flush-failed tail): their records stay for recovery
    to classify and reap.
    """
    journals = getattr(writer, "_recovery_journals", None) or []
    for journal in journals:
        if not journal.payload.get("committed"):
            journal.abort()
    writer._recovery_journals = []


def pending_book_ids(db_path: str) -> set[int] | None:
    """Books named by any unresolved journal (None: cannot scan)."""
    ids: set[int] = set()
    for _path, loaded in scan_journals(db_path):
        if isinstance(loaded, str):
            return None  # unreadable journal: block conservatively
        for raw in loaded.payload["ops"]:
            book = raw.get("book_id")
            if isinstance(book, int):
                ids.add(book)
    return ids


def ensure_no_pending(db_path: str, book_id: int) -> None:
    """Refuse a write whose book an unresolved journal names (#303)."""
    ids = pending_book_ids(db_path)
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


class RecoveryMixin:
    """Writer-facing recovery verbs (issue #303): explicit, never automatic."""

    def recovery_status(self) -> tuple[RecoveryReport, ...]:
        """Classify every unresolved journal. Reads only."""
        return recover_journals(self, self.db_path, apply=False)

    def recover_interrupted(self) -> tuple[RecoveryReport, ...]:
        """Converge every resolvable journal, then report what is left.

        Converged-before transactions are restored to their recorded prior
        state; converged-after ones are reaped. Held journals (external
        edits, unreadable records, foreign libraries) are never touched.
        Idempotent.
        """
        return recover_journals(self, self.db_path, apply=True)

    def acknowledge_held(self, tx_id: str) -> bool:
        """Retire a held journal by human decision (issue #303).

        The only sanctioned escape for a ``held`` record: the bytes move
        to ``<tx>.acknowledged`` (kept on disk, no longer scanned), so a
        person has explicitly accepted whatever divergence the report
        described. Returns False when the id names no live journal.
        """
        root = journal_root(self.db_path)
        path = os.path.join(root, f"{tx_id}.json")
        if not os.path.exists(path):
            return False
        os.replace(path, os.path.join(root, f"{tx_id}.acknowledged"))
        _fsync_dir(root)
        return True
