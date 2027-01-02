"""Transaction, savepoint, UDF, and date/text normalization helpers for WritableCalibreDB."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import sqlite3
import uuid as _uuid
from collections.abc import Generator, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Self

from cquarry._internal import file_sha256_or_none
from cquarry.helpers import _book_directory, _contained_path, title_sort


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


def register_udfs(
    conn: sqlite3.Connection,
    *,
    order: str | None = None,
    articles: Mapping[str, Sequence[str]] | None = None,
) -> None:
    """Register the SQL functions/collations Calibre triggers depend on.

    Call this on any read-write connection before touching ``books``; the
    schema triggers invoke ``title_sort()`` and ``uuid4()`` on insert/update.
    Optional ``order`` / ``articles`` forward library preferences
    (``title_series_sorting`` / ``per_language_title_sort_articles``) to the
    SQLite ``title_sort`` UDF.
    """
    if order is None and articles is None:
        conn.create_function("title_sort", 1, title_sort)
    else:
        conn.create_function(
            "title_sort",
            1,
            lambda t: title_sort(t, order=order, articles=articles),
        )
    # deliberately NOT deterministic=True: SQLite may reuse a deterministic
    # function's result within one statement, and a UUID must be fresh on
    # every call. Today's triggers call uuid4() at most once per statement,
    # but the honest registration costs nothing and survives new callers.
    conn.create_function("uuid4", 0, uuid4)
    conn.create_collation("PYNOCASE", _pynocase)


# Calibre's undefined-date sentinel: what the GUI writes when a pubdate is
# cleared, and what the search engine's date matcher treats as absent.
_UNDEFINED_PUBDATE = "0101-01-01 00:00:00+00:00"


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
    if not isinstance(value, date):
        # The typed-error contract: a bare AttributeError from value.year
        # is never the surface for a wrong pubdate type (issue #178).
        raise TypeError(
            "Expected str, date, datetime, or None for pubdate, "
            f"got {type(value).__name__}"
        )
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


def _split_names(value: str, separator: str) -> list[str]:
    """The distinct names a multi-valued new name stands for, in order.

    Blank parts are dropped and the first spelling of a name wins.
    """
    names: dict[str, str] = {}
    for part in value.split(separator):
        if name := _normalize_ws(part):
            names.setdefault(name.lower(), name)
    return list(names.values())


def _format_code(
    fmt: str, *, allow_original: bool = False, error: str = "Invalid format:"
) -> str:
    """The stored form of a format code, refusing one no file can carry."""
    code = fmt.strip().upper()
    if not code.replace("_", "").isalnum() or (
        code.startswith("ORIGINAL_") and not allow_original
    ):
        raise ValueError(f"{error} {code!r}")
    return code


def _reject_boolean_numbers(*, message: str | None = None, **values: Any) -> None:
    for name, value in values.items():
        if isinstance(value, bool):
            raise TypeError(message or f"{name} must be numeric, got bool")


class _TxMixin:
    def _require_live_writer(self) -> None:
        if self._dry_run_active:
            raise RuntimeError("Use the yielded writer inside dry_run()")

    def _begin(self) -> None:
        """BEGIN IMMEDIATE unless inside a batch() — the batch opened it.

        Inside a batch() every setter still gets its own SAVEPOINT (issue
        #18): a failure the caller catches rolls back to the savepoint, so
        the setter's partial writes never ride the batch's commit, while a
        clean setter releases it and the pass continues."""
        self._require_live_writer()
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
            self._savepoint_stack.append(
                (name, len(self._pending_post_commit), len(self._pending_file_changes))
            )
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
        self._require_live_writer()
        self._batch_depth += 1
        ok = False
        try:
            if self._batch_depth == 1:
                # Watermarks for the auto-rollback arm of _rollback()
                # (issue #171): everything queued since this line dies
                # when SQLite aborts the batch's transaction underneath
                # it, pre-batch queue entries survive.
                self._batch_queue_mark = len(self._pending_post_commit)
                self._batch_swap_mark = len(self._pending_file_changes)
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
                            if self._pending_file_changes:
                                self._commit_file_changes()
                            else:
                                self._commit_with_queue_intents()
                        except BaseException as exc:
                            # A SQLite commit error can leave the transaction
                            # open or roll it back automatically. An interrupt
                            # after a successful commit leaves no transaction
                            # and keeps the committed file work queued.
                            if (
                                isinstance(exc, sqlite3.Error)
                                or self.conn.in_transaction
                            ):
                                with contextlib.suppress(sqlite3.Error):
                                    self.conn.rollback()
                                # Trim to the batch-entry watermark, never
                                # clear() (issue #172): a retry tail left by
                                # an EARLIER committed batch's failed flush
                                # is committed work that a later flush must
                                # still complete.
                                self._truncate_post_commit(self._batch_queue_mark)
                                self._dup_map = None
                                for orphan in self._batch_dirs:
                                    shutil.rmtree(orphan, ignore_errors=True)
                                # The rows rolled back, so the intents this
                                # batch opened are uncommitted work: abort
                                # them. abort_journals keeps committed
                                # records, so an interrupt that landed AFTER
                                # the commit still leaves them for recovery
                                # (#303).
                                self._abort_recovery_journals()
                            raise
                        # CAUSAL order (issue #16): the queue is one FIFO
                        # list now, so a cover queued before a rename rides
                        # that rename's directory move, and a removal queued
                        # after it trashes the RENAMED directory.
                        self._flush_pending_post_commit()
                        self._complete_recovery_journals()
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
                        # were aimed at: everything queued inside THIS batch
                        # dies with the transaction (trimmed to the
                        # batch-entry watermark, not cleared -- issue #172),
                        # never flushed by a LATER batch against rows the
                        # rollback brought back, while a retry tail left by
                        # an earlier committed batch's failed flush survives
                        # for the next flush to complete. The duplicate map
                        # dies too: its appended entries reference rows the
                        # rollback undid (the drift net would also catch
                        # this, but a rollback is exactly when to not trust
                        # the snapshot).
                        self._truncate_post_commit(self._batch_queue_mark)
                        self._dup_map = None
                        # The commit never happened: every journal this
                        # pass opened (file changes, queue intents, staged
                        # books) is uncommitted work whose rows rolled
                        # back -- the records die with the transaction,
                        # and the rollback/compensation above restored
                        # whatever files existed (#303).
                        self._abort_recovery_journals()
                finally:
                    # Reset BEFORE propagating: a flush failure after the
                    # COMMIT must not leave this batch's directories queued
                    # for a LATER failed exit to rmtree -- those directories
                    # hold committed books now. The savepoint stack clears
                    # here too (issue #24/#28): no entry may survive ANY
                    # outermost exit, or the next batch's watermarks and
                    # savepoint releases stack onto stale names.
                    self._batch_dirs.clear()
                    self._pending_file_changes.clear()
                    self._batch_poisoned = False
                    self._savepoint_stack.clear()
            elif not ok:
                # An inner batch's exception must stick even when the caller
                # catches it: the inner segment's partial writes are still
                # pending in the shared transaction, so letting the outer
                # block commit would land a half-finished pass.
                self._batch_poisoned = True

    def _commit_file_changes(self) -> None:
        # The write lock stays held while installing file changes. Keep
        # the changes reversible until SQLite confirms the rows are committed.
        # Durable intent for the phase-1 kinds rides the journals first
        # (issue #303): a SIGKILL between a destructive step and the commit
        # leaves a record recovery can classify and converge from.
        # Imported here: _write_books imports this module, so the recovery
        # names stay out of module scope (no import cycle).
        from cquarry._write_recovery import _maybe_crash

        journals = self._open_recovery_journals()
        self._open_queue_journals()
        landed = False
        unlanded_failure = False
        try:
            with contextlib.ExitStack() as cleanup, contextlib.ExitStack() as undo:
                commit_started = False
                receipts = []
                try:
                    for index, change in enumerate(self._pending_file_changes):
                        journal = journals.get(index)
                        if journal is not None:
                            receipt = change.install(
                                cleanup, undo, journal=journal, op_index=0
                            )
                        else:
                            receipt = change.install(cleanup, undo)
                        if receipt is not None:
                            receipts.append(receipt)
                    if not self.conn.in_transaction:
                        raise sqlite3.ProgrammingError(
                            "The file batch lost its transaction"
                        )
                    commit_started = True
                    _maybe_crash("pre_commit")
                    self.conn.commit()
                    # The commit has landed: from here nothing may undo
                    # the files or abort the journals (#24's interrupt
                    # guarantee, now journal-aware for #303).
                    landed = True
                    # Every journal this writer opened -- the pre-commit
                    # file changes and the queue intents -- is committed
                    # work now (the list also carries journals opened
                    # mid-batch, like add_book's staging intent).
                    for journal in getattr(self, "_recovery_journals", []) or []:
                        journal.note_committed()
                except BaseException as exc:
                    # `landed` is set one statement after commit() returns;
                    # an async interrupt in that window must not undo
                    # committed rows. The connection is the witness: an
                    # open transaction means the rows never landed, and a
                    # SQLite error means the commit failed and rolled
                    # back. Anything else (a KeyboardInterrupt after the
                    # commit, a note_committed failure) keeps the files
                    # and leaves the journals in flight, where recovery's
                    # row witnesses classify them (#24, #303).
                    if not landed and (
                        self.conn.in_transaction or isinstance(exc, sqlite3.Error)
                    ):
                        commit_started = False
                        unlanded_failure = True
                    raise
                finally:
                    if commit_started and not self.conn.in_transaction:
                        undo.pop_all()
                        if receipts:
                            self._last_format_install_receipts = tuple(receipts)
                        self._retarget_repaired_covers()
                    _maybe_crash("post_commit")
        finally:
            if unlanded_failure:
                # Abort only after the undo stack has unwound (this
                # finally runs once it has): aborting earlier would let a
                # kill in the window destroy the recovery record while
                # the files are still half-installed (#303).
                self._abort_recovery_journals()

    def _library_uuid(self) -> str | None:
        try:
            row = self.conn.execute("SELECT uuid FROM library_id").fetchone()
        except sqlite3.Error:
            return None
        return row[0] if row else None

    def _open_recovery_journals(self) -> dict[int, Any]:
        """One durable intent per pre-commit file change (issue #303)."""
        from cquarry._write_books import _FormatSwap
        from cquarry._write_merge import _ExtraFileCopies
        from cquarry._write_opf import _OpfWrite
        from cquarry._write_paths import _PathRepair
        from cquarry._write_recovery import (
            RecoveryJournal,
            RecoveryOp,
            abort_journals,
        )

        journals: dict[int, Any] = {}
        if not hasattr(self, "_recovery_journals"):
            self._recovery_journals = []
        library_uuid = self._library_uuid()
        root = Path(self.db_path).parent
        for index, change in enumerate(self._pending_file_changes):
            op = None
            if isinstance(change, _FormatSwap) and not change.create:
                target_rel = os.path.relpath(os.fspath(change.target), os.fspath(root))
                old_digest = file_sha256_or_none(os.fspath(change.target))
                if old_digest is None:
                    continue  # install's own guards will refuse first
                try:
                    old_size = os.path.getsize(os.fspath(change.target))
                except OSError:
                    continue  # install's own guards will refuse first
                op = RecoveryOp(
                    kind="format_swap",
                    book_id=change.book_id,
                    fmt=change.fmt,
                    target_rel=target_rel,
                    old_sha256=old_digest,
                    old_size=old_size,
                    new_sha256=change.source_sha256,
                    new_size=change.size,
                )
            elif isinstance(change, _FormatSwap) and change.create:
                # An untracked-format publication (issue #303 phase 2):
                # the file lands before the commit, so its intent goes
                # first and a rolled-back batch's file is ours to remove.
                target_rel = os.path.relpath(os.fspath(change.target), os.fspath(root))
                created_dirs = []
                for parent in change.target.parents:
                    if not parent.is_relative_to(root):
                        break
                    if not os.path.exists(parent):
                        created_dirs.append(
                            os.path.relpath(os.fspath(parent), os.fspath(root))
                        )
                op = RecoveryOp(
                    kind="format_create",
                    book_id=change.book_id,
                    fmt=change.fmt,
                    target_rel=target_rel,
                    new_sha256=change.source_sha256,
                    new_size=change.size,
                    created_dirs=created_dirs,
                )
            elif isinstance(change, _OpfWrite):
                # An OPF sidecar write installs before the commit; the
                # old sidecar is backed up into the journal directory so
                # a rolled-back batch's write can be undone (#303 phase 2).
                target = Path(
                    _contained_path(
                        _book_directory(os.fspath(root), change.relpath),
                        "metadata.opf",
                    )
                )
                op = RecoveryOp(
                    kind="opf_write",
                    book_id=change.book_id,
                    target_rel=os.path.relpath(os.fspath(target), os.fspath(root)),
                    old_sha256=file_sha256_or_none(os.fspath(target)),
                    new_sha256=hashlib.sha256(change.data).hexdigest(),
                )
            elif (
                isinstance(change, _PathRepair)
                # A rename-only repair (old_rel == new_rel, renames
                # non-empty) still moves format stems on disk: a
                # pre-commit crash must restore them, so it journals
                # (#383). A pathless book's repair remains a db-only
                # correction: the empty old_rel_dir would classify as
                # permanently held against a malformed empty path
                # (#356), so it never journals.
                and change.old_rel
                and (change.old_rel != change.new_rel or change.renames)
            ):
                op = RecoveryOp(
                    kind="path_repair",
                    book_id=change.book_id,
                    old_rel_dir=change.old_rel,
                    new_rel_dir=change.new_rel,
                    renames=[list(pair) for pair in change.renames],
                    new_stem=change.new_stem,
                )
            ops = [op] if op is not None else []
            if isinstance(change, _ExtraFileCopies):
                ops = change.recovery_ops(self.conn)
            if not ops:
                continue
            try:
                journal = RecoveryJournal.create(self.db_path, library_uuid, ops)
                # Registered BEFORE any staging work (issue #303 review):
                # a failure in the backup copy below must abort a record
                # the abort pass knows about, or its in-flight bytes block
                # the book until a manual recovery pass.
                self._recovery_journals.append(journal)
                journals[index] = journal
                if isinstance(change, _OpfWrite) and op.old_sha256 is not None:
                    backup_rel = os.path.join(
                        ".cquarry-journal", f"{journal.tx_id}.0.backup"
                    )
                    shutil.copy2(
                        os.fspath(target),
                        os.path.join(os.fspath(root), backup_rel),
                    )
                    journal.note_backup(0, backup_rel)
            except BaseException:
                # The batch cannot proceed with half its intents recorded;
                # journals already written name untouched files and would
                # block those books forever if left behind.
                abort_journals(self)
                raise
        return journals

    def _truncate_post_commit(self, keep: int) -> None:
        """Discard rolled-back queue entries and their journal bindings."""
        journals = getattr(self, "_queue_recovery_journals", None)
        if journals:
            for entry in self._pending_post_commit[keep:]:
                journals.pop(id(entry), None)
        del self._pending_post_commit[keep:]
        self._queue_journaled_upto = min(
            getattr(self, "_queue_journaled_upto", 0), len(self._pending_post_commit)
        )

    def _open_queue_journals(self) -> None:
        """One durable intent per queued post-commit operation (#303, phase 2).

        Runs on every commit path BEFORE the commit: the queue is
        committed work's to-do list, so a crash between the commit and
        the flush must leave the records recovery replays from. Typed
        queue entries serialize here; the flush notes each install; the
        batch exit completes the records. Cover writes stage their new
        bytes into the journal so a replay never needs the caller's
        originals."""
        from cquarry._write_paths import _CoverWrite, _QueuedCover, queue_recovery_op
        from cquarry._write_recovery import (
            RecoveryJournal,
            abort_journals,
        )

        pending = self._pending_post_commit
        # One persistent binding map, pruned to the live entries at
        # every open: rebuilding it empty on every pass orphaned a
        # retry tail's bindings, whose note_installed() then never ran
        # and left already-installed ops at intent for a double replay
        # (#412).
        journals = getattr(self, "_queue_recovery_journals", None)
        if journals is None:
            journals = {}
            self._queue_recovery_journals = journals
        live = {id(item) for item in pending}
        for key in list(journals):
            if key not in live:
                del journals[key]
        if not pending:
            self._queue_journaled_upto = 0
            return
        if not hasattr(self, "_recovery_journals"):
            self._recovery_journals = []
        library_uuid = self._library_uuid()
        root = os.fspath(Path(self.db_path).parent)
        try:
            # Only entries queued SINCE the last journal pass open a
            # record (#383): a retry tail left by a partial flush is
            # already journaled, and re-journaling it duplicates
            # records recovery would replay twice. Journals bind to
            # the entry's identity, not its list index, so a trimmed
            # retry tail keeps its own record through every retry.
            upto = getattr(self, "_queue_journaled_upto", 0)
            for index in range(upto, len(pending)):
                queued = pending[index]
                op = queue_recovery_op(queued, root)
                if op is None:
                    journals[id(queued)] = None
                    continue
                journal = RecoveryJournal.create(self.db_path, library_uuid, [op])
                self._recovery_journals.append(journal)
                journals[id(queued)] = journal
                if isinstance(queued, _QueuedCover) and isinstance(
                    queued.operation, _CoverWrite
                ):
                    journal.stage_payload(0, queued.operation.data)
            self._queue_journaled_upto = len(pending)
        except BaseException:
            # Same rule as the file-change intents: no half-recorded
            # queues -- the records would block their books forever.
            # The map itself keeps the surviving tail's bindings rather
            # than wiping them (#412); dead bindings die with the next
            # live-set prune.
            abort_journals(self)
            raise

    def _commit_with_queue_intents(self) -> None:
        """The plain-commit path with queue intents (#303, phase 2).

        Every commit that a flush follows opens the queue's durable
        intents first and marks them committed after SQLite confirms:
        batch exits without file changes, and the non-batch ``_commit``
        of flush-carrying verbs."""
        from cquarry._write_recovery import _maybe_crash

        self._open_queue_journals()
        self.conn.commit()
        for journal in getattr(self, "_recovery_journals", []) or []:
            journal.note_committed()
        # The same post-commit checkpoint the file-change path fires, so
        # the fault matrix can kill a queue-only batch at the same spot.
        _maybe_crash("post_commit")

    def _abort_recovery_journals(self) -> None:
        from cquarry._write_recovery import abort_journals

        abort_journals(self)

    def _complete_recovery_journals(self) -> None:
        from cquarry._write_recovery import complete_journals

        complete_journals(self)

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
        self._require_live_writer()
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
        and the savepoint slot is freed. When SQLite has already
        auto-rolled back the transaction (a setter body can swallow a
        severe ``sqlite3.Error`` around its write, so the body returns
        normally with the savepoint gone), the impossible RELEASE is
        skipped and the pass is poisoned exactly like ``_rollback``'s
        auto-rollback arm (issue #171): queue watermarks trim, the stack
        clears, and the exit can never flush the dead transaction's
        filesystem work."""
        if self._batch_depth:
            if self._savepoint_stack:
                if self.conn.in_transaction:
                    name, _, _ = self._savepoint_stack[-1]
                    self.conn.execute(f"RELEASE SAVEPOINT {name}")
                    self._savepoint_stack.pop()
                else:
                    self._savepoint_stack.clear()
                    self._truncate_post_commit(self._batch_queue_mark)
                    del self._pending_file_changes[self._batch_swap_mark :]
                    self._batch_poisoned = True
            return
        self._commit_with_queue_intents()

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
        stay.

        When SQLite has already auto-rolled back the whole transaction
        (the SQLITE_FULL/IOERR/NOMEM class destroys every savepoint and
        clears ``in_transaction``), the savepoint release would raise
        ``no such savepoint`` and MASK the original error (issue #171).
        There is nothing left to roll back, so the savepoint is dropped
        without SQL, both queues trim to their batch-entry watermarks
        (everything queued inside the batch died with the transaction),
        the remaining savepoints come off the stack (fresh names issue
        from the fresh transaction), and the pass is poisoned so the
        outermost exit can never commit a silent no-op and flush the
        rolled-back batch's filesystem mutations against resurrected
        rows."""
        if self._batch_depth:
            if self._savepoint_stack:
                name, queue_mark, swap_mark = self._savepoint_stack.pop()
                self._truncate_post_commit(queue_mark)
                del self._pending_file_changes[swap_mark:]
                if self.conn.in_transaction:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
                    self.conn.execute(f"RELEASE SAVEPOINT {name}")
                else:
                    self._truncate_post_commit(self._batch_queue_mark)
                    del self._pending_file_changes[self._batch_swap_mark :]
                    self._savepoint_stack.clear()
                    self._batch_poisoned = True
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
        queue_mark = len(self._pending_post_commit)
        self._begin()
        try:
            yield
            self._commit()
        except BaseException:
            self._rollback()
            if not self._batch_depth:
                self._truncate_post_commit(queue_mark)
                # The non-batch commit never happened: queue intents
                # opened for it die with the transaction (#303).
                self._abort_recovery_journals()
            raise
        if flush and not self._batch_depth:
            # A flush failure occurs after commit. Keep its retry tail.
            self._flush_pending_post_commit()
            self._complete_recovery_journals()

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
        if self._preview_touched is not None:
            self._preview_touched.add(book_id)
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

    def _title_sort_prefs(self) -> tuple[str | None, dict[str, Sequence[str]] | None]:
        """Read ``title_series_sorting`` and ``per_language_title_sort_articles``
        from the library's ``preferences`` table, degrading to ``(None, None)``
        when the table or keys are absent."""
        from cquarry._write_prefs import _read_preference_value

        if not self._table_exists("preferences"):
            return None, None
        try:
            _, order = _read_preference_value(
                self.conn, "title_series_sorting", mode="plain"
            )
            _, articles = _read_preference_value(
                self.conn, "per_language_title_sort_articles", mode="plain"
            )
        except sqlite3.OperationalError:
            return None, None
        return (
            order if isinstance(order, str) else None,
            articles if isinstance(articles, dict) else None,
        )

    def _book_primary_language(self, book_id: int) -> str | None:
        """Return a book's primary language code (``item_order`` first), or None."""
        if not (
            self._table_exists("languages")
            and self._table_exists("books_languages_link")
        ):
            return None
        try:
            cols = {
                r[1]
                for r in self.conn.execute("PRAGMA table_info(books_languages_link)")
            }
            order_by = "l.item_order, l.id" if "item_order" in cols else "l.id"
            row = self.conn.execute(
                f"SELECT lang.lang_code FROM books_languages_link l "
                f"JOIN languages lang ON lang.id = l.lang_code "
                f"WHERE l.book = ? ORDER BY {order_by} LIMIT 1",
                (book_id,),
            ).fetchone()
            return str(row["lang_code"]) if row and row["lang_code"] else None
        except sqlite3.OperationalError:
            return None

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
