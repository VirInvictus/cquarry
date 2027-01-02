"""Consistent SQLite backup/snapshot helpers for read-only CalibreDB access."""

import contextlib
import os
import sqlite3
import sys
import tempfile
import time

from cquarry.helpers import db_uri_ro

_BACKUP_RETRIES = 10


def _backup_into(
    src_conn: sqlite3.Connection,
    dst: sqlite3.Connection,
    *,
    leash: float | None = None,
) -> None:
    """Copy via SQLite, sharing one optional deadline across I/O retries."""
    deadline = time.monotonic() + leash if leash is not None else None

    def check_deadline(*_progress: int) -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("snapshot backup leash tripped")

    for attempt in range(_BACKUP_RETRIES):
        check_deadline()
        try:
            src_conn.backup(dst, pages=128, progress=check_deadline)
            return
        except sqlite3.Error as exc:
            transient = (
                getattr(exc, "sqlite_errorname", "")
                in ("SQLITE_IOERR", "SQLITE_IOERR_SHORT_READ")
                or "IOERR" in str(exc)
                or "disk i/o error" in str(exc).lower()
            )
            if attempt >= _BACKUP_RETRIES - 1 or not transient:
                raise
            check_deadline()
            delay = 0.2 if deadline is None else min(0.2, deadline - time.monotonic())
            time.sleep(max(0.0, delay))


def _snapshot_copy(src_path: str, tmp: str, leash: float = 10.0) -> None:
    """Snapshot a live database into ``tmp`` through sqlite3's backup API.

    The backup API takes one consistent page image (WAL content folded
    in), where a hand-rolled main+``-wal``+``-shm`` copy2 tears when
    Calibre checkpointed mid-copy -- and, worse (issue #25), a
    rollback-journal writer that spills dirty pages into the main file
    before its commit makes a raw main-file copy read UNCOMMITTED rows:
    the old leash fallback to that raw trio could serve a catalog mixing
    committed and pending titles with a clean integrity check. Since
    1.29.9 there is no raw fallback: a backup that trips the leash (or
    fails) cleans up its temp artifacts and raises an actionable
    ``sqlite3.OperationalError`` instead -- release the lock or raise
    ``CalibreDB.SNAPSHOT_LEASH`` when Calibre legitimately holds long
    transactions.
    """
    started = time.monotonic()
    try:
        with (
            contextlib.closing(
                sqlite3.connect(db_uri_ro(src_path), uri=True, timeout=0.25)
            ) as src,
            contextlib.closing(sqlite3.connect(tmp)) as dst,
        ):
            # A short busy timeout (issue #187): the default 5 s handler
            # used to run INSIDE the first backup step before the leash
            # clock could see it, so a sub-5s leash still waited 10 s and
            # the message reported the leash instead of the elapsed time.
            _backup_into(src, dst, leash=leash)
    except BaseException as exc:
        _discard_snapshot(tmp)
        if isinstance(exc, TimeoutError):
            elapsed = time.monotonic() - started
            raise sqlite3.OperationalError(
                f"Database is locked (Calibre is running) and no consistent "
                f"snapshot could be taken within {elapsed:.1f} seconds "
                f"(leash {leash:g}); release the lock or raise "
                f"CalibreDB.SNAPSHOT_LEASH"
            ) from exc
        if isinstance(exc, sqlite3.Error):
            raise sqlite3.OperationalError(
                f"Snapshot backup of {src_path!r} failed ({exc}); the live "
                f"database is untouched. Retry when the writer settles."
            ) from exc
        raise


def _open_snapshot(
    src_path: str, leash: float, *, prefix: str
) -> tuple[sqlite3.Connection, str]:
    """Return an open read-only snapshot and its path, or clean up on failure."""
    fd, tmp = tempfile.mkstemp(suffix=".db", prefix=prefix)
    try:
        os.close(fd)
        _snapshot_copy(src_path, tmp, leash)
        return sqlite3.connect(db_uri_ro(tmp), uri=True), tmp
    except BaseException:
        _discard_snapshot(tmp)
        raise


def _discard_snapshot(tmp: str) -> None:
    # The failed snapshot's temp artifacts never leak: no CalibreDB holds
    # them yet (callers set their cleanup paths only after a successful
    # copy), so cleanup happens here.
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(OSError):
            os.unlink(tmp + suffix)


def _open_ro_with_snapshot(
    path: str,
    probe_sql: str,
    *,
    prefix: str,
    leash: float,
    locked_notice: str | None = None,
    optional: bool = False,
) -> tuple[sqlite3.Connection | None, str | None]:
    """Open and probe a read-only SQLite handle, snapshotting on a held lock."""
    conn = None
    started = time.monotonic()
    # Precise typed error for the misleading open shape (issue #197): a
    # directory path used to surface as a bare `disk I/O error`.
    if os.path.isdir(path):
        raise IsADirectoryError(f"Database path is a directory: {path}")
    try:
        # The probe rides the same short busy timeout as the snapshot
        # source (issue #187), so the leash governs the whole wait.
        conn = sqlite3.connect(db_uri_ro(path), uri=True, timeout=0.25)
        conn.execute(probe_sql)
    except sqlite3.OperationalError as exc:
        _close_ro_handle(conn, None)
        # A read-only connection cannot roll back a hot journal, so a
        # crash-left journal surfaces as `disk I/O error` or `attempt to
        # write a readonly database` (SQLite wants to recover before
        # reading; issue #197). A WRITER-held lock is the normal locked
        # path below; the precise hot-journal message beats both bare
        # texts.
        message = str(exc).lower()
        if "locked" not in message and (
            "i/o error" in message or "readonly database" in message
        ):
            if optional:
                # The sidecar probes degrade to empty by contract (#197
                # review pass): a hot journal on full-text-search.db or
                # notes.db must not turn those reads into hard errors.
                return None, None
            raise sqlite3.OperationalError(
                f"{path} could not be read read-only ({str(exc).strip()}): "
                f"a hot rollback journal is present -- Calibre was "
                f"interrupted mid-write or is still running. Open Calibre "
                f"and let it recover, or close Calibre before reading "
                f"with cquarry."
            ) from exc
        if "locked" not in message:
            if optional:
                return None, None
            raise
    except sqlite3.DatabaseError:
        # A non-OperationalError DatabaseError -- "file is not a database"
        # from a truncated or non-SQLite sidecar file -- is the PARENT
        # class, so it escaped every guard above and crashed reads of
        # optional sidecars instead of degrading (#386; fulltext.py
        # already tolerates it). Same rule as the shapes above: an
        # optional=True sidecar degrades to None, the primary catalogue
        # keeps raising. Lock/busy are OperationalErrors and never land
        # here, so the snapshot path stays theirs.
        _close_ro_handle(conn, None)
        if optional:
            return None, None
        raise
    except BaseException:
        _close_ro_handle(conn, None)
        raise
    else:
        conn.row_factory = sqlite3.Row
        return conn, None
    if locked_notice is not None:
        print(locked_notice, file=sys.stderr)
    # The probe wait already burned part of the leash (issue #187): the
    # snapshot gets whatever remains, so the total stays within the bound.
    remaining = max(0.0, leash - (time.monotonic() - started))
    conn, snapshot = _open_snapshot(path, remaining, prefix=prefix)
    conn.row_factory = sqlite3.Row
    return conn, snapshot


def _close_ro_handle(conn: sqlite3.Connection | None, snapshot: str | None) -> None:
    """Close a SQLite connection and discard all of its snapshot files."""
    try:
        if conn is not None:
            conn.close()
    finally:
        if snapshot is not None:
            _discard_snapshot(snapshot)
