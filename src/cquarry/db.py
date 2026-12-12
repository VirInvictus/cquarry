"""The read-only Calibre database layer.

:class:`CalibreDB` is the primary public interface: it opens Calibre's
``metadata.db`` strictly read-only (``?mode=ro``, with a lock-escape snapshot
copy when Calibre holds the lock), hydrates book rows over a 6-JOIN cache,
and implements the :class:`cquarry.search.MetadataProvider` protocol so the
search engine evaluates against it directly. This module owns the read-only
contract: it never writes to the database, and the only sanctioned mutation
path lives in the separate, opt-in :mod:`cquarry.write` module (never
imported from here).

Everything the module surfaces rides the lazy caches initialized in
:meth:`CalibreDB._init_caches` (``refresh()`` clears them all); reads degrade
to empty results rather than errors on schemas that predate a table.
"""

import contextlib
import os
import sqlite3
import sys
import tempfile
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
    _discard_snapshot,
    _open_snapshot,
    _snapshot_copy,
)
from cquarry.helpers import db_uri_ro
from cquarry.search import SearchEngine

__all__ = ["CalibreDB", "_backup_into", "_discard_snapshot", "_snapshot_copy"]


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
    #: it fails with an actionable OperationalError (see :func:`_snapshot_copy`;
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
        self.conn.row_factory = sqlite3.Row

    def _init_caches(self) -> None:
        """(Re)initialize every lazy cache; __init__ and refresh() share it."""
        self._vl_cache: dict[str, str] | None = None
        self._vl_for_books_cache: dict[int, tuple[str, ...]] | None = None
        self._books_cache: list[dict[str, Any]] | None = None
        self._all_ids_cache: set[int] | None = None
        self._all_formats_cache: dict[int, list[str]] | None = None
        # Lazy {uuid.lower(): book_id} for get_book_by_uuid (1.30.0,
        # issue #36); refresh() drops it with the rest.
        self._uuid_map: dict[str, int] | None = None

        # Search-engine state (lazily built).
        self._search_engine: SearchEngine | None = None
        self._search_view: dict[int, dict[str, Any]] | None = None
        self._custom_loc_cache: dict[str, str] | None = None
        self._custom_label_cache: dict[str, dict[str, Any]] | None = None
        self._custom_cols_cache: dict[str, dict[str, Any]] | None = None
        self._custom_val_cache: dict[str, dict[int, Any]] = {}
        self._custom_link_cache: dict[str, dict[int, str]] = {}
        self._composite_rows_cache: dict[int, dict[str, Any]] | None = None
        self._composite_eval_stack: set[tuple[int, str]] = set()
        self._comments_cache: dict[int, str] | None = None
        self._pages_col_cache: Any = _UNSET
        self._pages_cache: dict[int, int] | None = None
        self._format_path_index: dict[str, int] | None = None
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
        if self._fts_conn is not None:
            self._fts_conn.close()
        self._fts_conn = None
        if self._notes_conn is not None:
            self._notes_conn.close()
        self._notes_conn = None
        if self._notes_tmp_path:
            _discard_snapshot(self._notes_tmp_path)
            self._notes_tmp_path = None
        self._fts_missing = False
        if self._fts_tmp_path:
            with contextlib.suppress(OSError):
                for suffix in ("", "-wal", "-shm"):
                    os.unlink(self._fts_tmp_path + suffix)
            self._fts_tmp_path = None
        self._init_caches()

    def _open(self, db_path: str) -> sqlite3.Connection:
        """Open the database read-only; fall back to a temp copy if locked."""
        conn = sqlite3.connect(db_uri_ro(db_path), uri=True)
        try:
            conn.execute("SELECT 1 FROM books LIMIT 1")
            return conn
        except sqlite3.OperationalError as e:
            conn.close()
            if "locked" not in str(e).lower():
                raise
        # Calibre has the DB locked — snapshot through the backup API and
        # read from the copy.
        print(
            "NOTE: Database is locked (Calibre is running). "
            "Reading from a snapshot copy.",
            file=sys.stderr,
        )
        conn, self._tmp_path = _open_snapshot(
            db_path, self.SNAPSHOT_LEASH, prefix="cquarry_"
        )
        return conn

    def close(self) -> None:
        self.conn.close()
        if self._notes_conn is not None:
            self._notes_conn.close()
            self._notes_conn = None
        if self._notes_tmp_path:
            _discard_snapshot(self._notes_tmp_path)
            self._notes_tmp_path = None
        if self._fts_conn is not None:
            self._fts_conn.close()
            self._fts_conn = None
        if self._tmp_path:
            with contextlib.suppress(OSError):
                for suffix in ("", "-wal", "-shm"):
                    os.unlink(self._tmp_path + suffix)
            self._tmp_path = None
        if self._fts_tmp_path:
            with contextlib.suppress(OSError):
                for suffix in ("", "-wal", "-shm"):
                    os.unlink(self._fts_tmp_path + suffix)
            self._fts_tmp_path = None

    def backup_to(self, dest: str) -> str:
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
        """
        dest = os.path.abspath(os.path.expanduser(dest))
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
        try:
            os.close(fd)
            with contextlib.closing(sqlite3.connect(tmp)) as dst:
                _backup_into(self.conn, dst)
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
        row = self.conn.execute("PRAGMA data_version").fetchone()
        version = row[0]
        if self._data_version is None:
            self._data_version = version  # first observation primes only
            return False
        return version != self._data_version

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()
