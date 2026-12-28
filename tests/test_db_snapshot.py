"""CalibreDB db_snapshot tests (split from tests/test_db.py, issue #166; method names kept)."""

import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import warnings
from unittest.mock import patch

import test_db_search_provider

from cquarry.db import CalibreDB


def _release_after_probe(holder):
    from cquarry._db_snapshot import _open_snapshot

    def open_snapshot(*args, **kwargs):
        holder.rollback()
        return _open_snapshot(*args, **kwargs)

    return patch("cquarry._db_snapshot._open_snapshot", side_effect=open_snapshot)


class TestRefreshBoundary(test_db_search_provider.TestReadApis):
    """refresh(): the coherence boundary for long-lived holders (the :919
    sweep repro -- caches populate at different moments, so one connection
    contradicts itself after an external write)."""

    def test_refresh_resolves_external_write_contradiction(self):
        # Populate the ids cache, then let Calibre (here: a second
        # connection) add a book behind the handle's back.
        self.assertEqual(self.db.all_ids(), {1, 2})
        self.assertEqual(self.db.count_books(), 2)
        ext = sqlite3.connect(self.db_path)
        try:
            ext.execute(
                "INSERT INTO books (id, title, sort) VALUES (3, 'Later', 'Later')"
            )
            ext.commit()
        finally:
            ext.close()
        # The stale cache answers from before the write.
        self.assertEqual(self.db.all_ids(), {1, 2})
        self.assertEqual(self.db.count_books(), 2)
        self.db.refresh()
        # Everything agrees on current state after the boundary.
        self.assertEqual(self.db.all_ids(), {1, 2, 3})
        self.assertEqual(self.db.count_books(), 3)
        self.assertEqual(self.db.search("Later"), {3})

    def test_refresh_rebuilds_the_search_engine(self):
        # The engine caches custom locations and grouped terms; refresh()
        # must drop it too so preference edits become visible.
        self.db.search("Fic")  # force engine construction
        self.assertIsNotNone(self.db._search_engine)
        self.db.refresh()
        self.assertIsNone(self.db._search_engine)


class TestLockedDBSnapshot(unittest.TestCase):
    """The locked-database snapshot path (1.23): a README headline feature
    the sweep found untested, including the temp cleanup on close(). Since
    1.29.9 (issue #25) there is NO raw file-copy fallback -- a spilled
    rollback-journal writer makes a raw main-file copy read uncommitted
    rows -- so a lock that outlasts the leash raises an actionable error
    and cleans up its temp artifacts, and a writer releasing in time
    still yields a consistent snapshot."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'Committed')")
        conn.commit()
        conn.close()
        # The holder keeps the lock for the whole test; the backup-API
        # snapshot would wait it out on the production leash (10 s), so the
        # test shortens it to exercise the timeout path instead.
        self._real_leash = CalibreDB.SNAPSHOT_LEASH
        CalibreDB.SNAPSHOT_LEASH = 0.2
        # mkstemp defaults to the global temp dir; pointing it here makes
        # the leak scans real (the review pass's vacuous-assertion catch).
        self._real_tempdir = tempfile.tempdir
        tempfile.tempdir = self.temp_dir

    def tearDown(self):
        tempfile.tempdir = self._real_tempdir
        CalibreDB.SNAPSHOT_LEASH = self._real_leash
        shutil.rmtree(self.temp_dir)

    def _stray_snapshots(self):
        return sorted(p for p in os.listdir(self.temp_dir) if p.startswith("cquarry_"))

    def test_locked_db_past_the_leash_raises_and_cleans_up(self):
        holder = sqlite3.connect(self.db_path)
        holder.execute("CREATE TABLE scratch (x)")
        holder.commit()
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("INSERT INTO scratch VALUES (1)")
        err = io.StringIO()
        with (
            contextlib.redirect_stderr(err),
            self.assertRaises(sqlite3.OperationalError) as caught,
        ):
            CalibreDB(self.db_path)
        # Actionable, not a bare lock error: it names the leash knob.
        message = str(caught.exception)
        self.assertIn("locked", message.lower())
        self.assertIn("SNAPSHOT_LEASH", message)
        self.assertIn("locked", err.getvalue().lower())  # the stderr notice
        # The failed snapshot's temp artifacts never leak (mkstemp's real
        # target, pointed at the test dir so the scan can see it).
        self.assertEqual(self._stray_snapshots(), [])
        holder.rollback()
        holder.close()

    def test_snapshot_succeeds_once_the_writer_releases(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as holder:
            holder.execute("CREATE TABLE scratch (x)")
            holder.commit()
            holder.execute("BEGIN EXCLUSIVE")
            holder.execute("INSERT INTO scratch VALUES (1)")
            err = io.StringIO()
            with (
                patch.object(CalibreDB, "SNAPSHOT_LEASH", self._real_leash),
                _release_after_probe(holder) as snapshot,
                contextlib.redirect_stderr(err),
                CalibreDB(self.db_path) as db,
            ):
                snapshot.assert_called_once()
                self.assertIn("locked", err.getvalue().lower())
                tmp = db._tmp_path
                self.assertIsNotNone(tmp)
                self.assertTrue(os.path.exists(tmp))
                self.assertEqual(db.count_books(), 1)
            self.assertFalse(os.path.exists(tmp))

    def test_fts_sidecar_snapshot_raises_cleanly_when_locked(self):
        # The FTS sidecar rides the same snapshot helper: a held sidecar
        # past the leash raises the same actionable error and leaves no
        # stray cquarry_fts_* artifacts.
        fts_path = os.path.join(self.temp_dir, "full-text-search.db")
        fcon = sqlite3.connect(fts_path)
        fcon.execute(
            "CREATE TABLE books_text (book INTEGER, format TEXT, format_size INTEGER,"
            " format_hash TEXT, searchable_text TEXT, text_size INTEGER,"
            " text_hash TEXT, err_msg TEXT, timestamp TEXT)"
        )
        fcon.commit()
        fcon.close()
        holder = sqlite3.connect(fts_path)
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("INSERT INTO books_text (book, format) VALUES (1, 'EPUB')")
        db = CalibreDB(self.db_path)
        try:
            with self.assertRaises(sqlite3.OperationalError) as caught:
                db._fts_connect()
            self.assertIn("SNAPSHOT_LEASH", str(caught.exception))
        finally:
            self.assertEqual(
                [p for p in os.listdir(self.temp_dir) if p.startswith("cquarry_fts_")],
                [],
            )
            holder.rollback()
            holder.close()
            db.close()


class TestExternalChangesAndBackup(unittest.TestCase):
    """1.23: external_changes_detected() over PRAGMA data_version (the
    cheap staleness token) and the backup-API copy (backup_to)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT, series_index REAL, path TEXT, has_cover INTEGER)"
        )
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'One')")
        # Empty join partners so get_book()'s 6-JOIN works on the copy.
        for ddl in (
            (
                "CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT,"
                " sort TEXT, link TEXT)"
            ),
            (
                "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,"
                " book INTEGER, author INTEGER)"
            ),
            "CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)",
            (
                "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,"
                " book INTEGER, tag INTEGER)"
            ),
            (
                "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,"
                " format TEXT, uncompressed_size INTEGER, name TEXT)"
            ),
            "CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT)",
            (
                "CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY,"
                " book INTEGER, lang_code INTEGER)"
            ),
            "CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)",
            (
                "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,"
                " book INTEGER, series INTEGER)"
            ),
            "CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)",
            (
                "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,"
                " book INTEGER, rating INTEGER)"
            ),
            "CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)",
            (
                "CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY,"
                " book INTEGER, publisher INTEGER)"
            ),
        ):
            conn.execute(ddl)
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_external_changes_flips_after_a_foreign_write(self):
        with CalibreDB(self.db_path) as db:
            self.assertFalse(db.external_changes_detected())
            self.assertFalse(db.external_changes_detected())  # stable
            other = sqlite3.connect(self.db_path)
            other.execute("INSERT INTO books (title) VALUES ('Two')")
            other.commit()
            other.close()
            self.assertTrue(db.external_changes_detected())
            # Level-triggered: it stays True until refresh() re-primes.
            self.assertTrue(db.external_changes_detected())
            db.refresh()
            self.assertFalse(db.external_changes_detected())

    def test_backup_to_copies_the_whole_library(self):
        with CalibreDB(self.db_path) as db:
            dest = os.path.join(self.temp_dir, "backup", "copy.db")
            out = db.backup_to(dest)
            self.assertEqual(out, os.path.abspath(dest))
            with CalibreDB(out) as copy:
                self.assertEqual(copy.count_books(), 1)
                self.assertEqual(copy.get_book(1)["title"], "One")

    def test_backup_rejects_directory_before_sqlite_copy(self):
        with (
            CalibreDB(self.db_path) as db,
            patch("cquarry.db._backup_into") as backup,
            self.assertRaisesRegex(ValueError, "destination is a directory"),
        ):
            db.backup_to(os.path.dirname(self.db_path))
        backup.assert_not_called()

    def test_interrupted_backup_preserves_previous_file(self):
        from pathlib import Path
        from unittest.mock import patch

        dest = Path(self.temp_dir) / "backup.db"
        with contextlib.closing(sqlite3.connect(dest)) as previous:
            previous.execute("CREATE TABLE prior_data (value TEXT)")
        prior_bytes = dest.read_bytes()
        paths_before = set(dest.parent.iterdir())

        def interrupt_copy(_src, target, *, leash=None):
            target.execute("CREATE TABLE partial (value TEXT)")
            raise KeyboardInterrupt

        with (
            CalibreDB(self.db_path) as db,
            patch("cquarry.db._backup_into", side_effect=interrupt_copy),
            self.assertRaises(KeyboardInterrupt),
        ):
            db.backup_to(dest)
        self.assertEqual(dest.read_bytes(), prior_bytes)
        self.assertEqual(set(dest.parent.iterdir()), paths_before)

    def test_backup_cannot_replace_its_source(self):
        from unittest.mock import patch

        with (
            CalibreDB(self.db_path) as db,
            patch("cquarry.db._backup_into") as copy,
            self.assertRaisesRegex(ValueError, "source"),
        ):
            db.backup_to(self.db_path)
        copy.assert_not_called()

    def test_relative_backup_source_is_bound_when_opened(self):
        from pathlib import Path
        from unittest.mock import patch

        other_cwd = Path(self.temp_dir) / "other"
        other_cwd.mkdir()
        with contextlib.chdir(self.temp_dir), CalibreDB("metadata.db") as db:
            with (
                contextlib.chdir(other_cwd),
                patch("cquarry.db._backup_into") as copy,
                self.assertRaisesRegex(ValueError, "source"),
            ):
                db.backup_to(self.db_path)
            copy.assert_not_called()

    def test_snapshot_leash_is_shared_by_io_retries(self):
        from unittest.mock import patch

        from cquarry._db_snapshot import _backup_into

        elapsed = 0.0

        class RetryingSource:
            def backup(self, _dst, *, pages, progress):
                nonlocal elapsed
                elapsed += 0.5
                progress(sqlite3.SQLITE_OK, pages, pages)
                raise sqlite3.OperationalError("disk I/O error")

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        with (
            patch("cquarry._db_snapshot.time.monotonic", lambda: elapsed),
            patch("cquarry._db_snapshot.time.sleep", sleep),
            self.assertRaises(TimeoutError),
        ):
            _backup_into(RetryingSource(), None, leash=1)
        self.assertLess(elapsed, 2)

    def test_failed_snapshot_open_discards_metadata_and_sidecar_temps(self):
        from pathlib import Path
        from unittest.mock import Mock, patch

        root = Path(self.temp_dir)
        notes = root / ".calnotes/notes.db"
        notes.parent.mkdir()
        notes.touch()
        (root / "full-text-search.db").touch()
        with CalibreDB(self.db_path) as db:
            for method, args in (
                (db._open, (self.db_path,)),
                (db._fts_connect, ()),
                (db._notes_connect, ()),
            ):
                paths_before = set(root.iterdir())
                locked = Mock()
                locked.execute.side_effect = sqlite3.OperationalError("database locked")

                def fail_on_snapshot(database, _locked=locked, **_kwargs):
                    if "cquarry_" in database:
                        raise sqlite3.OperationalError("open failed")
                    return _locked

                with (
                    self.subTest(method=method.__name__),
                    patch("tempfile.tempdir", self.temp_dir),
                    patch("cquarry._db_snapshot._snapshot_copy"),
                    patch("sqlite3.connect", side_effect=fail_on_snapshot),
                ):
                    with self.assertRaisesRegex(
                        sqlite3.OperationalError, "open failed"
                    ):
                        method(*args)
                    self.assertEqual(set(root.iterdir()), paths_before)


class TestOpenErrorPrecision(unittest.TestCase):
    """Issue #197: a directory path raises IsADirectoryError naming the
    path, and a hot-journal db surfaces the journal in the message
    instead of a bare disk I/O error."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)

    def test_directory_path_raises_is_a_directory(self):

        from cquarry.db import CalibreDB

        with self.assertRaises(IsADirectoryError):
            CalibreDB(self.temp_dir)

    def test_hot_journal_surfaces_in_the_message(self):
        import os
        import sqlite3

        from cquarry.db import CalibreDB

        db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.commit()
        conn.close()
        # A crash-left journal: a reader cannot roll it back, so the
        # read-only open used to surface as `disk I/O error`.
        with open(db_path + "-journal", "wb") as f:
            f.write(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" * 4)
        try:
            CalibreDB(db_path)
            self.fail("expected OperationalError")
        except sqlite3.OperationalError as exc:
            self.assertIn("journal", str(exc).lower())
            self.assertIn("Calibre", str(exc))


class TestSnapshotGcFinalizer(unittest.TestCase):
    """Issue #198: a lock-escape snapshot's temp copy must not outlive an
    instance that is dropped without close()."""

    def test_dropped_instance_removes_the_snapshot_copy(self):
        import gc

        from cquarry.write import create_library

        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        db_path = create_library(temp_dir)
        with contextlib.closing(sqlite3.connect(db_path)) as holder:
            holder.execute("BEGIN EXCLUSIVE")
            with _release_after_probe(holder) as snapshot:
                db = CalibreDB(db_path)
            snapshot.assert_called_once()
        tmp = db._tmp_path
        self.assertIsNotNone(tmp, "expected a lock-escape snapshot")
        self.assertTrue(os.path.exists(tmp))
        del db
        gc.collect()
        self.assertFalse(os.path.exists(tmp))


class TestSidecarSnapshotGcFinalizer(unittest.TestCase):
    """Issue #221: a lazily acquired sidecar snapshot must not outlive a
    reader dropped without close() -- the #198 ownership model extended
    to the FTS and notes sidecars."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)

    def _sidecar_library(self, sidecar: str) -> None:
        """A scratch library whose minimal FTS sidecar holds one known row."""
        from cquarry.write import create_library

        create_library(self.temp_dir)
        conn = sqlite3.connect(sidecar)
        conn.execute(
            "CREATE TABLE books_text (book INTEGER, format TEXT, format_size INTEGER, "
            "format_hash TEXT, searchable_text TEXT, text_size INTEGER, text_hash TEXT, "
            "err_msg TEXT, timestamp TEXT)"
        )
        conn.execute(
            "INSERT INTO books_text (book, format, searchable_text) "
            "VALUES (1, 'EPUB', 'known text')"
        )
        conn.commit()
        conn.close()

    def _lock_sidecar(self, sidecar: str, seconds: float):
        """Hold BEGIN EXCLUSIVE on the sidecar in a subprocess for a short
        window, returning once the lock is really held (the reader's own
        probes race the subprocess start; the snapshot retry needs the
        window to cover the 250 ms probe but release before the leash)."""
        import subprocess
        import sys

        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3,time,sys;"
                    "c=sqlite3.connect(sys.argv[1],isolation_level=None);"
                    f"c.execute('BEGIN EXCLUSIVE');time.sleep({seconds});"
                    "c.execute('COMMIT')"
                ),
                sidecar,
            ]
        )
        self.addCleanup(holder.kill)
        self.addCleanup(holder.wait)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            probe = sqlite3.connect(
                "file:" + sidecar + "?mode=ro", uri=True, timeout=0.05
            )
            try:
                probe.execute("SELECT 1 FROM books_text LIMIT 1")
            except sqlite3.OperationalError:
                return holder
            finally:
                probe.close()
            time.sleep(0.05)
        self.fail("the sidecar lock never settled")

    def test_dropped_reader_removes_the_fts_snapshot_copy(self):
        import gc

        sidecar = os.path.join(self.temp_dir, "full-text-search.db")
        self._sidecar_library(sidecar)
        self._lock_sidecar(sidecar, 1.5)
        db = CalibreDB(os.path.join(self.temp_dir, "metadata.db"))
        row = db.get_book_text(1, "EPUB")
        self.assertEqual(row["searchable_text"], "known text")
        # Positive proof the snapshot exists before checking the cleanup.
        tmp = db._fts_tmp_path
        self.assertIsNotNone(tmp, "expected a lock-escape sidecar snapshot")
        self.assertTrue(os.path.exists(tmp))
        # The probe deliberately drops the reader without close(): the
        # finalizer is the thing under test. That leaves db.conn to
        # CPython's GC, whose ResourceWarning is expected here, not a
        # leak (issue #255: isolate it so the warning-enabled suite
        # stays clean).
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            del db
            gc.collect()
        self.assertFalse(os.path.exists(tmp))

    def test_refresh_and_close_recycle_reopened_sidecar_snapshots(self):
        sidecar = os.path.join(self.temp_dir, "full-text-search.db")
        self._sidecar_library(sidecar)
        self._lock_sidecar(sidecar, 1.5)
        db = CalibreDB(os.path.join(self.temp_dir, "metadata.db"))
        self.assertIsNotNone(db.get_book_text(1, "EPUB"))
        first = db._fts_tmp_path
        self.assertIsNotNone(first)
        self.assertTrue(os.path.exists(first))
        db.refresh()
        self.assertFalse(os.path.exists(first))
        # A second lock window takes a fresh copy; explicit close removes it.
        self._lock_sidecar(sidecar, 1.5)
        self.assertIsNotNone(db.get_book_text(1, "EPUB"))
        second = db._fts_tmp_path
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        db.close()
        self.assertFalse(os.path.exists(second))


class TestCorruptSidecarDegradation386(unittest.TestCase):
    """Issue #386: a truncated or non-SQLite optional sidecar file
    degrades to the missing-sidecar answer instead of a raw
    sqlite3.DatabaseError crash."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        from cquarry.write import create_library

        create_library(self.temp_dir)

    def test_corrupt_fts_sidecar_reads_degrade(self):
        sidecar = os.path.join(self.temp_dir, "full-text-search.db")
        with open(sidecar, "wb") as handle:
            handle.write(b"NOT A SQLITE DB")
        db = CalibreDB(os.path.join(self.temp_dir, "metadata.db"))
        try:
            self.assertIsNone(db.get_book_text(1, "EPUB"))
        finally:
            db.close()

    def test_corrupt_notes_sidecar_reads_degrade(self):
        notes_dir = os.path.join(self.temp_dir, ".calnotes")
        os.makedirs(notes_dir)
        with open(os.path.join(notes_dir, "notes.db"), "wb") as handle:
            handle.write(b"ALSO NOT A DATABASE")
        db = CalibreDB(os.path.join(self.temp_dir, "metadata.db"))
        try:
            self.assertEqual(db.get_entity_notes(1, "tags"), [])
        finally:
            db.close()
