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
import os
import sqlite3
from typing import Self

from cquarry._write_annotations import _AnnotationWritesMixin
from cquarry._write_books import FormatInstallReceipt, _BooksMixin, _FormatSwap
from cquarry._write_custom_columns import _CustomColumnsMixin
from cquarry._write_entities import _EntitiesMixin
from cquarry._write_extras import _ExtrasMixin
from cquarry._write_library import clone_library, create_library, restore_database
from cquarry._write_merge import _MergeMixin
from cquarry._write_opf import _OpfWrite, _OpfWritesMixin
from cquarry._write_paths import (
    _PathRepair,
    _PathsMixin,
    _QueuedOperation,
)
from cquarry._write_prefs import _PrefsMixin
from cquarry._write_preview import (
    ChangePlan,
    FieldDiff,
    FileOperation,
    SetDiff,
    _dry_run,
)
from cquarry._write_recovery import (
    RecoveryJournal,
    RecoveryMixin,
    RecoveryOp,
    RecoveryPendingError,
    RecoveryReport,
)
from cquarry._write_trash import _TrashMixin
from cquarry._write_tx import _TxMixin, register_udfs, uuid4
from cquarry.helpers import title_sort

__all__ = [
    "ChangePlan",
    "FieldDiff",
    "FileOperation",
    "FormatInstallReceipt",
    "RecoveryOp",
    "RecoveryPendingError",
    "RecoveryReport",
    "SetDiff",
    "WritableCalibreDB",
    "clone_library",
    "create_library",
    "register_udfs",
    "restore_database",
    "title_sort",
    "uuid4",
]


class WritableCalibreDB(
    _TxMixin,
    RecoveryMixin,
    _EntitiesMixin,
    _CustomColumnsMixin,
    _PathsMixin,
    _TrashMixin,
    _ExtrasMixin,
    _BooksMixin,
    _PrefsMixin,
    _AnnotationWritesMixin,
    _MergeMixin,
    _OpfWritesMixin,
):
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

    def __init__(self, db_path: str | os.PathLike[str]):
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
        self._init_write_state()

    def _init_write_state(self) -> None:
        self._dry_run_active = False
        self._preview_touched: set[int] | None = None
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
        # from update_title/set_authors's path re-lays, ("cover", (dir, typed_op))
        # from set_cover/remove_cover, and ("book_fs_op", (book_id, fmt, typed_op))
        # for path-sensitive file placement. Other work uses ("fs_op", callable).
        # Since #303 phase 2 the typed entries are serializable records the
        # recovery journal serializes and replays; raw closures stay
        # unjournaled. Flushed in list order after the outermost COMMIT (a
        # rollback drops everything queued); the old three type-grouped
        # queues flushed in a fixed removals->relayouts->fs_ops order that
        # broke causal chains mixing renames with covers/removals.
        self._pending_post_commit: list[_QueuedOperation] = []
        self._pending_file_changes: list[_FormatSwap | _PathRepair | _OpfWrite] = []
        # Every recovery journal still open, the queue's own journals keyed
        # by entry identity, and how much of the queue already has one.
        self._recovery_journals: list[RecoveryJournal] = []
        self._queue_recovery_journals: dict[int, RecoveryJournal | None] = {}
        self._queue_journaled_upto = 0
        self._last_format_install_receipts: tuple[FormatInstallReceipt, ...] = ()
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
        self._savepoint_stack: list[tuple[str, int, int]] = []
        # The queue watermarks at the OUTERMOST batch() entry (issue #171):
        # when SQLite auto-rolls back the whole transaction mid-batch, every
        # savepoint dies and the queue entries queued since the batch began
        # die with it, so both queues trim to these marks and the pass is
        # poisoned instead of flushing against resurrected rows.
        self._batch_queue_mark = 0
        self._batch_swap_mark = 0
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

    def dry_run(self):
        """Yield an isolated writer and a ChangePlan filled on successful exit.

        Use only the yielded writer for the proposed edits. Its metadata
        works through the normal setters; nothing reaches the source
        catalogue or executes deferred file work.
        """
        return _dry_run(self)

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
