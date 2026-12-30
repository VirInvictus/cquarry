"""The read-only Calibre database layer.

:class:`CalibreDB` is the primary public interface: it opens Calibre's
``metadata.db`` strictly read-only (``?mode=ro``, with a lock-escape snapshot
copy when Calibre holds the lock), hydrates book rows over a 6-JOIN cache,
and implements the :class:`cquarry.search.MetadataProvider` protocol so the
search engine evaluates against it directly. This module owns the read-only
contract: it never writes to the database, and the only sanctioned path for
changing it lives in the separate, opt-in :mod:`cquarry.write` module (never
imported from here).

Everything the module surfaces rides the lazy caches initialized in
:meth:`CalibreDB._init_caches` (``refresh()`` clears them all); reads degrade
to empty results rather than errors on schemas that predate a table.
"""

import contextlib
import math
import os
import sqlite3
import tempfile
import weakref
from typing import Any, Self

from cquarry._db_annotations import _AnnotationsMixin
from cquarry._db_categories import _CategoriesMixin
from cquarry._db_hydration import _HydrationMixin
from cquarry._db_search_provider import (
    _UNSET,
    _SearchProviderMixin,
)
from cquarry._db_snapshot import (
    _backup_into,
    _close_ro_handle,
    _discard_snapshot,
    _open_ro_with_snapshot,
)
from cquarry.search import SearchEngine

__all__ = ["CalibreDB"]

# The backup_to(leash=) sentinel: omitted takes SNAPSHOT_LEASH; an explicit
# leash=None is the documented opt-out from the bounded wait.
_LEASH_DEFAULT: object = object()


def _release_snapshot(conn: sqlite3.Connection, tmp: str | None) -> None:
    """The GC half of the lock-escape snapshot lifecycle (issue #198):
    an instance dropped without close() closes its connection best-effort
    (the finalizer can run on a thread where the close is refused) and
    always unlinks the snapshot copy."""
    with contextlib.suppress(Exception):
        conn.close()
    _discard_snapshot(tmp)


def _release_sidecar_cell(cell: list) -> None:
    """The GC half for the lazily acquired sidecar snapshots (issue #221,
    issue #198's ownership model): drain whatever snapshot copies remain."""
    pairs, cell[:] = cell[:], []
    for conn, tmp in pairs:
        _close_ro_handle(conn, tmp)


class CalibreDB(
    _HydrationMixin,
    _AnnotationsMixin,
    _CategoriesMixin,
    _SearchProviderMixin,
):
    """Read-only interface to Calibre's metadata.db.

    If the database is locked by Calibre, automatically copies it to a
    temporary file and reads from the copy instead.

    Also implements the search.MetadataProvider interface so the search
    engine can resolve expressions against this library.
    """

    #: Seconds a held write lock may delay the lock-escape snapshot before
    #: it fails with an actionable OperationalError (see
    #: :func:`cquarry._db_snapshot._snapshot_copy`;
    #: since 1.29.9 there is no raw file-copy fallback -- a raw main-file
    #: copy can read uncommitted rows). Class attribute so embedders and
    #: tests can tune it.
    SNAPSHOT_LEASH = 10.0

    def __init__(self, db_path: str | os.PathLike[str]):
        db_path = os.path.abspath(os.path.expanduser(db_path))
        if not os.path.exists(db_path):
            raise FileNotFoundError(f"Database not found: {db_path}")
        self.db_path = db_path
        self._source_db_path = os.path.realpath(db_path)
        self._tmp_path: str | None = None
        self._init_caches()

        self.conn = self._open(db_path)
        # A lock-escape snapshot's temp copy must not outlive the instance
        # (issue #198): close() detaches the finalizer; an instance that
        # is simply dropped removes the copy at collection.
        self._snapshot_finalizer = None
        if self._tmp_path is not None:
            self._snapshot_finalizer = weakref.finalize(
                self, _release_snapshot, self.conn, self._tmp_path
            )
        # Lazily acquired sidecar snapshots ride the same ownership model
        # (issue #221): the cell survives refresh (which drains it through
        # _close_sidecars) and the finalizer registers on the first
        # snapshot a sidecar takes.
        self._sidecar_cell: list = []
        self._sidecar_finalizer = None
        # Prime the staleness baseline eagerly (issue #191): the first
        # external write after open must be reportable, so the first poll
        # compares against the state at open instead of priming on
        # itself and swallowing that write.
        self._prime_data_version()

    @classmethod
    def _connection_view(cls, db_path: str, conn: sqlite3.Connection) -> CalibreDB:
        """Use fresh caches on a borrowed connection without owning its lifetime."""
        view = object.__new__(cls)
        view.db_path = db_path
        view._source_db_path = os.path.realpath(db_path)
        view._tmp_path = None
        view.conn = conn
        # The snapshot cell every other path initializes (#198): without
        # it the view's close() hit `self._snapshot_finalizer` as an
        # AttributeError (#386).
        view._snapshot_finalizer = None
        view._init_caches()
        view._sidecar_cell = []
        view._sidecar_finalizer = None
        return view

    def _prime_data_version(self) -> None:
        self._data_version = self.conn.execute("PRAGMA data_version").fetchone()[0]

    def _init_caches(self) -> None:
        """(Re)initialize every lazy cache; __init__ and refresh() share it."""
        self._vl_for_books_cache: dict[int, tuple[str, ...]] | None = None
        self._books_cache: list[dict[str, Any]] | None = None
        # Lazy {id: cached_row} off _books_cache for warm single-book
        # reads (#365); refresh() drops it with the rest.
        self._books_by_id: dict[int, dict[str, Any]] | None = None
        self._all_ids_cache: set[int] | None = None
        self._all_formats_cache: dict[int, list[str]] | None = None
        # Lazy {uuid.lower(): book_id} for get_book_by_uuid (1.30.0,
        # issue #36); refresh() drops it with the rest.
        self._uuid_map: dict[str, int] | None = None

        # Search-engine state (lazily built).
        self._search_engine: SearchEngine | None = None
        self._search_engine_safe: SearchEngine | None = None
        self._search_view: dict[int, dict[str, Any]] | None = None
        self._custom_loc_cache: dict[str, str] | None = None
        self._custom_label_cache: dict[str, dict[str, Any]] | None = None
        self._custom_cols_cache: dict[str, dict[str, Any]] | None = None
        self._custom_val_cache: dict[str, dict[int, Any]] = {}
        self._custom_series_indices: dict[str, dict[int, float]] = {}
        self._composite_rows_cache: dict[int, dict[str, Any]] | None = None
        # Per-book composite row memo (issue #202): never aliased with the
        # whole-library cache; a sweep populates _composite_rows_cache and
        # the single-book memo stops growing (its reads go to the sweep).
        self._composite_single_cache: dict[int, dict[str, Any]] | None = None
        self._composite_eval_stack: set[tuple[int, str]] = set()
        self._comments_cache: dict[int, str] | None = None
        self._pages_col_cache: Any = _UNSET
        self._pages_cache: dict[int, int] | None = None
        self._format_path_index: dict[str, int] | None = None
        # Lazy stored-format-rows map for get_formats_bulk (2.10.0, #139);
        # refresh() drops it with the rest.
        self._format_rows_cache: dict[int, dict[str, dict[str, Any]]] | None = None
        self._unresolved_format_books: set[int] = set()
        # Lazy sidecar-path index for backup_path_index (2.13.0, #152);
        # refresh() drops it with the rest.
        self._backup_path_index: dict[int, str] | None = None
        self._prefs_cache: dict[str, Any] | None = None
        self._cc_schema_cache: dict[str, bool] | None = None
        self._annotations_text_cache: dict[int, str] | None = None
        # PRAGMA data_version at last observation (external_changes_detected).
        self._data_version: int | None = None
        # FTS sidecar (full-text-search.db) connection state; refresh()
        # drops it so sidecar reads re-open against current data.
        self._fts_conn: sqlite3.Connection | None = None
        self._notes_conn: sqlite3.Connection | None = None
        self._notes_tmp_path: str | None = None
        self._fts_tmp_path: str | None = None
        self._fts_missing = False

    def refresh(self) -> None:
        """Drop every cache so subsequent reads re-query the database.

        The coherence boundary for long-lived holders (Hermitage/Carrel keep
        a connection open while Calibre writes externally): caches normally
        populate at different moments, so one connection can contradict
        itself, with ``count_books`` answering from one snapshot and
        ``search`` from another. One ``refresh()`` call clears everything,
        the built search engine and the FTS-sidecar connection included; the
        next read repopulates from current database state.

        One boundary: when the connection itself rides a locked-database
        snapshot copy (see ``_open``), the snapshot is NOT retaken -- the
        next read still answers from the copy taken at open time. Reopen
        the ``CalibreDB`` for truly current data in that situation.
        """
        self._close_sidecars()
        self._init_caches()
        self._prime_data_version()

    def _open(self, db_path: str) -> sqlite3.Connection:
        """Open the database read-only, falling back to a snapshot if locked."""
        conn, self._tmp_path = _open_ro_with_snapshot(
            db_path,
            "SELECT 1 FROM books LIMIT 1",
            prefix="cquarry_",
            leash=self.SNAPSHOT_LEASH,
            locked_notice="NOTE: Database is locked (Calibre is running). Reading from a snapshot copy.",
        )
        assert conn is not None
        return conn

    def _track_sidecar_snapshot(self, conn: sqlite3.Connection, tmp: str) -> None:
        """Issue #221: a sidecar's lock-escape snapshot copy joins the GC
        cell (issue #198's ownership model, registered lazily). refresh()
        and close() drain the cell through _close_sidecars(); a reader
        dropped without close() releases what remains."""
        if self._sidecar_finalizer is None:
            self._sidecar_finalizer = weakref.finalize(
                self, _release_sidecar_cell, self._sidecar_cell
            )
        self._sidecar_cell.append((conn, tmp))

    def _close_sidecars(self) -> None:
        notes = self._notes_conn, self._notes_tmp_path
        fts = self._fts_conn, self._fts_tmp_path
        self._notes_conn = self._notes_tmp_path = None
        self._fts_conn = self._fts_tmp_path = None
        try:
            _close_ro_handle(*notes)
        finally:
            _close_ro_handle(*fts)
        # Drained here rather than re-created so the finalizer's captured
        # cell keeps its identity across refreshes (issue #221).
        self._sidecar_cell.clear()

    def close(self) -> None:
        try:
            _close_ro_handle(self.conn, self._tmp_path)
        finally:
            self._tmp_path = None
            self._close_sidecars()
        # The GC finalizers must not double-close after a real close
        # (issue #198): detach them idempotently (finalize() on a dead or
        # detached finalizer is a no-op).
        if self._snapshot_finalizer is not None:
            self._snapshot_finalizer()
            self._snapshot_finalizer = None
        if self._sidecar_finalizer is not None:
            self._sidecar_finalizer()
            self._sidecar_finalizer = None

    def backup_to(
        self,
        dest: str | os.PathLike[str],
        *,
        leash: float | None | object = _LEASH_DEFAULT,
    ) -> str:
        """Copy the library's ``metadata.db`` to ``dest`` as one consistent
        snapshot, via sqlite3's backup API (1.23).

        A plain file copy of main+``-wal``+``-shm`` can tear when Calibre
        checkpointed mid-copy; the backup API cannot. ``dest`` is created
        or atomically replaced after the copy succeeds and returned as
        the absolute path. The destination must be distinct from the source
        and must have no SQLite journal or WAL sidecars. When this connection rides a locked-database
        snapshot copy, the snapshot is what gets copied -- reopen for a
        copy of the live file. Consumers backing up a library
        (CalibreQuarry's ``--backup`` shape) belong here instead of
        re-deriving the copy.

        ``leash`` (issue #186) bounds the wait when another process holds
        the write lock: the default is :data:`CalibreDB.SNAPSHOT_LEASH`,
        and a trip raises the same actionable ``OperationalError`` as the
        lock-escape snapshot, leaving no temp file beside ``dest``. Pass
        ``leash=None`` explicitly to restore the old unbounded wait.
        """
        dest = os.path.abspath(os.path.expanduser(dest))
        if os.path.isdir(dest):
            raise ValueError(f"backup destination is a directory: {dest}")
        for source in (self._source_db_path, self._tmp_path):
            if source is None:
                continue
            if os.path.realpath(dest) == os.path.realpath(source):
                raise ValueError("backup destination is the source database")
            with contextlib.suppress(FileNotFoundError):
                if os.path.samefile(dest, source):
                    raise ValueError("backup destination is the source database")
        if any(
            os.path.lexists(dest + suffix) for suffix in ("-wal", "-shm", "-journal")
        ):
            raise ValueError("backup destination has SQLite journal or WAL files")
        parent = os.path.dirname(dest)
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".cquarry-backup-", suffix=".db")
        # The sentinel default (review pass): an EXPLICIT leash=None is
        # the documented opt-out from the bounded wait; an omitted leash
        # takes SNAPSHOT_LEASH. Without the sentinel the two were
        # indistinguishable and the docstring's escape hatch was
        # unreachable.
        bound = self.SNAPSHOT_LEASH if leash is _LEASH_DEFAULT else leash
        if bound is not None and (
            isinstance(bound, bool)
            or not isinstance(bound, (int, float))
            or not math.isfinite(bound)
            or bound < 0
        ):
            # A NaN deadline compares False forever, so the leash
            # silently disabled itself instead of erroring (#386).
            raise ValueError("leash must be a finite, non-negative number or None")
        try:
            os.close(fd)
            with contextlib.closing(sqlite3.connect(tmp)) as dst:
                try:
                    _backup_into(self.conn, dst, leash=bound)
                except TimeoutError as exc:
                    raise sqlite3.OperationalError(
                        f"The database write lock was held for longer than "
                        f"the {bound:g} second backup leash; release the "
                        f"lock or pass a longer backup_to(leash=...)"
                    ) from exc
            os.replace(tmp, dest)
        finally:
            _discard_snapshot(tmp)
        return dest

    def external_changes_detected(self) -> bool:
        """True when another connection has committed writes to this
        database file since this connection last looked (1.23), via
        ``PRAGMA data_version``.

        The cheap staleness token: long-lived holders (Hermitage, Carrel)
        poll this between user actions and call :meth:`refresh()` only when
        it answers True, instead of clearing every cache defensively. The
        answer stays True until a :meth:`refresh()` re-primes the baseline,
        so a polling loop cannot miss a change by reading twice. This
        connection's own reads never move the value; on a locked-database
        snapshot connection it can never answer True at all (the copy is
        isolated from the live file), which is exactly the reopen boundary
        :meth:`refresh` documents.
        """
        version = self.conn.execute("PRAGMA data_version").fetchone()[0]
        # The baseline is primed at open and at refresh() (issue #191);
        # the first poll after either compares against that state, so the
        # documented poll-and-refresh-on-True pattern cannot miss a write.
        return version != self._data_version

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()
