"""Consistent SQLite backup/snapshot helpers for read-only CalibreDB access."""

import contextlib
import os
import sqlite3
import time

from cquarry.helpers import db_uri_ro


def _backup_into(
    src_conn: sqlite3.Connection,
    dst: sqlite3.Connection,
    *,
    leash: float | None = None,
    retries: int = 10,
) -> None:
    """One consistent backup-API copy (issue #36.6, executing the logged
    snapshot-retry hardening candidate from the 2026-09-18 watch): step
    128 pages at a time, optionally leashed (raising TimeoutError past
    the deadline -- Python's backup retries a busy source forever, so the
    leash is what bounds a held write lock), and restarting the whole
    backup on transient SQLITE_IOERR / SQLITE_IOERR_SHORT_READ (upstream
    ``_backup_database``'s shape: once a step fails with those the backup
    object is dead, so it restarts; any other error is genuine). The
    destination is removed between retries."""
    for attempt in range(retries):
        deadline = time.monotonic() + leash if leash is not None else None

        def _leash(
            _status: int,
            _remaining: int,
            _total: int,
            _deadline: float | None = deadline,
        ) -> None:
            if _deadline is not None and time.monotonic() > _deadline:
                raise TimeoutError("snapshot backup leash tripped")

        try:
            src_conn.backup(dst, pages=128, progress=_leash)
            return
        except sqlite3.Error as e:
            transient = "IOERR" in str(e) or "disk I/O error" in str(e).lower()
            if attempt >= retries - 1 or not transient:
                raise
            time.sleep(0.2)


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
    deadline = time.monotonic() + leash

    def _leash(_status: int, _remaining: int, _total: int) -> None:
        # Invoked per backup step, busy steps included; raising is how a
        # caller aborts Python's internal busy-retry loop.
        if time.monotonic() > deadline:
            raise TimeoutError("snapshot backup leash tripped")

    src = sqlite3.connect(db_uri_ro(src_path), uri=True)
    dst = sqlite3.connect(tmp)
    failure: Exception | None = None
    try:
        try:
            _backup_into(src, dst, leash=leash)
        except (TimeoutError, sqlite3.Error) as e:
            failure = e
    finally:
        # Close BEFORE discarding: an open handle defeats the unlink on
        # Windows (review pass).
        dst.close()
        src.close()
    if failure is not None:
        _discard_snapshot(tmp)
        if isinstance(failure, TimeoutError):
            raise sqlite3.OperationalError(
                f"Database is locked (Calibre is running) and no consistent "
                f"snapshot could be taken within {leash} seconds; release "
                f"the lock or raise CalibreDB.SNAPSHOT_LEASH"
            ) from failure
        raise sqlite3.OperationalError(
            f"Snapshot backup of {src_path!r} failed ({failure}); the live "
            f"database is untouched -- retry when the writer settles"
        ) from failure


def _discard_snapshot(tmp: str) -> None:
    # The failed snapshot's temp artifacts never leak: no CalibreDB holds
    # them yet (callers set their cleanup paths only after a successful
    # copy), so cleanup happens here.
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            os.unlink(tmp + suffix)
