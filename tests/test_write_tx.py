"""WritableCalibreDB write_tx tests (split from tests/test_write.py, issue #166; method names kept)."""

import test_write_entities
from _write_fixtures import (
    _BATCH3_SCHEMA,
    _JPEG_1295,
)

"""Tests for the opt-in write module (cquarry.write).

The fixture recreates the trigger hazards that make blind writes fail against
a real Calibre library: books_insert_trg calls the title_sort() and uuid4()
SQL functions, which only exist after register_udfs().
"""

import contextlib
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cquarry._write_paths import _QueuedCallback, _QueuedRemoval
from cquarry.write import (
    WritableCalibreDB,
    create_library,
    register_udfs,
)


class TestRollbackOnBaseException(test_write_entities.TestMetadataDirtied):
    """The commit window: BaseException mid-write must not commit a torn edit.

    Setters used to self-heal only on ``Exception`` and ``__exit__`` committed
    unconditionally, so a ``KeyboardInterrupt`` between a setter's SQL
    statements escaped the setter's rollback and was then committed on
    context-manager exit: a link row without its ``metadata_dirtied`` row.
    """

    def _link_count(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM books_tags_link").fetchone()[0]
        finally:
            conn.close()

    def test_keyboardinterrupt_mid_setter_writes_nothing(self):
        # The interrupt lands after the link INSERT but inside _touch_book:
        # exactly the window the old except-Exception paths left open.
        # assertRaises stays outermost so wdb.__exit__ sees the unwind.
        with (
            self.assertRaises(KeyboardInterrupt),
            WritableCalibreDB(self.db_path) as wdb,
        ):
            self._seed_books(wdb, 1)

            def boom(book_id):
                raise KeyboardInterrupt

            wdb._mark_dirty = boom
            wdb.add_tag(1, "Audited")
        self.assertEqual(self._link_count(), 0)
        self.assertEqual(self._dirtied(), [])

    def test_keyboardinterrupt_inside_batch_rolls_back(self):
        # batch()'s finally already rolled back on any exception; pinned now
        # that the setters' own rollback paths see BaseException too.
        with (
            self.assertRaises(KeyboardInterrupt),
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
        ):
            self._seed_books(wdb, 1)
            wdb.add_tag(1, "Audited")
            raise KeyboardInterrupt
        self.assertEqual(self._link_count(), 0)
        self.assertEqual(self._dirtied(), [])

    def test_exit_rolls_back_when_an_exception_is_in_flight(self):
        # An exception in the with-body (after a committed setter) must not
        # be turned into a commit, and must propagate out of __exit__.
        with (
            self.assertRaises(RuntimeError),
            WritableCalibreDB(self.db_path) as wdb,
        ):
            self._seed_books(wdb, 1)
            wdb.add_tag(1, "Committed")  # returned normally: stands
            wdb.conn.execute(
                "INSERT INTO books_tags_link (book, tag) VALUES (1, 999)"
            )  # pending, uncommitted
            raise RuntimeError("caller gave up")
        # The committed setter survives; the pending statement does not.
        self.assertEqual(self._link_count(), 1)
        self.assertEqual(self._dirtied(), [1])

    def test_exit_commit_failure_propagates(self):
        # __exit__ used to suppress sqlite3 errors, silently discarding the
        # transaction; it now propagates like batch()'s exit does.
        with (
            self.assertRaises(sqlite3.ProgrammingError),
            WritableCalibreDB(self.db_path) as wdb,
        ):
            self._seed_books(wdb, 1)
            wdb.update_title(1, "Uncommittable")
            wdb.conn.close()  # the exit commit now has nowhere to go


class _Batch3Fixture(unittest.TestCase):
    """Two laid-out books sharing one author row plus an EPUB on book 1:
    the shapes the FIFO-flush and savepoint tests combine."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(_BATCH3_SCHEMA)
        conn.executemany(
            "INSERT INTO books (id, title, sort, author_sort, path) VALUES (?,?,?,?,?)",
            [
                (1, "Old Title", "Old Title", "alice", "Alice/Old Title (1)"),
                (2, "Doomed", "Doomed", "alice", "Alice/Doomed (2)"),
                (3, "Book One", "Book One", "alice", "Alice/Book One (3)"),
            ],
        )
        conn.execute(
            "INSERT INTO authors (id, name, sort) VALUES (1, 'Alice', 'alice')"
        )
        conn.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, 1)",
            [(1,), (2,), (3,)],
        )
        conn.commit()
        conn.close()
        for rel in ("Alice/Old Title (1)", "Alice/Doomed (2)", "Alice/Book One (3)"):
            os.makedirs(os.path.join(self.temp_dir, rel))
        with open(
            os.path.join(
                self.temp_dir, "Alice/Old Title (1)", "Old Title - alice.epub"
            ),
            "wb",
        ) as f:
            f.write(b"epub bytes")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) "
            "VALUES (1, 'EPUB', 10, 'Old Title - alice')"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def _sql(self, query):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query).fetchall()]
        finally:
            conn.close()


class TestBatchPostCommitOrder(_Batch3Fixture):
    """Issue #16: the post-commit filesystem queue flushes in causal
    (FIFO) order, not type-grouped order. The fixed type order plus
    eager path capture wrote covers into ghost directories and stranded
    trashed books on disk."""

    def test_cover_then_rename_lands_cover_in_final_dir(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.set_cover(1, _JPEG_1295)
            wdb.update_title(1, "New Title")
        old_dir = os.path.join(self.temp_dir, "Alice", "Old Title (1)")
        new_dir = os.path.join(self.temp_dir, "Alice", "New Title (1)")
        self.assertFalse(os.path.exists(old_dir))
        self.assertTrue(os.path.isfile(os.path.join(new_dir, "cover.jpg")))

    def test_reverse_order_rename_then_cover_lands_in_final_dir(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.update_title(1, "New Title")
            wdb.set_cover(1, _JPEG_1295)
        old_dir = os.path.join(self.temp_dir, "Alice", "Old Title (1)")
        new_dir = os.path.join(self.temp_dir, "Alice", "New Title (1)")
        self.assertFalse(os.path.exists(old_dir))
        self.assertTrue(os.path.isfile(os.path.join(new_dir, "cover.jpg")))

    def test_cover_then_author_recase_relays_transitively(self):
        # Both books share the author row; renaming book 2's author
        # re-lays book 1's directory too, and the cover queued earlier
        # in the same batch must ride that re-lay.
        with self._wdb() as wdb, wdb.batch():
            wdb.set_cover(1, _JPEG_1295)
            wdb.set_authors(2, ["ALICE"])
        old_dir = os.path.join(self.temp_dir, "Alice", "Old Title (1)")
        new_dir = os.path.join(self.temp_dir, "ALICE", "Old Title (1)")
        self.assertFalse(os.path.exists(old_dir))
        self.assertTrue(os.path.isfile(os.path.join(new_dir, "cover.jpg")))

    def test_rename_then_trash_moves_renamed_dir_to_trash(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.update_title(2, "Renamed Doomed")
            wdb.remove_book(2, delete_files="trash")
        live = os.path.join(self.temp_dir, "Alice", "Renamed Doomed (2)")
        trash = os.path.join(self.temp_dir, ".caltrash", "b", "2")
        self.assertFalse(os.path.exists(live))
        self.assertTrue(os.path.isdir(trash))

    def test_rename_then_permanent_removes_the_final_dir(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.update_title(2, "Renamed Doomed")
            wdb.remove_book(2, delete_files="permanent")
        self.assertFalse(
            os.path.exists(os.path.join(self.temp_dir, "Alice", "Renamed Doomed (2)"))
        )

    def test_original_format_after_rename_refuses_the_batch(self):
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "separate batch"),
            wdb.batch(),
        ):
            wdb.update_title(1, "New Title")
            wdb.save_original_format(1, "EPUB")
        self.assertEqual(
            self._sql("SELECT title FROM books WHERE id = 1"), [("Old Title",)]
        )
        self.assertEqual(
            self._sql("SELECT format FROM data WHERE book = 1"), [("EPUB",)]
        )

    def test_queued_replacement_refuses_book_removal(self):

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "separate batch"),
            wdb.batch(),
        ):
            wdb.replace_format_file(1, "EPUB", replacement)
            wdb.remove_book(1, delete_files="trash")
        self.assertEqual(
            self._sql("SELECT title FROM books WHERE id = 1"), [("Old Title",)]
        )
        self.assertFalse((Path(self.temp_dir) / ".caltrash").exists())

    def test_original_format_then_rename_keeps_files_in_final_dir(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.save_original_format(1, "EPUB"))
            with wdb.batch():
                wdb.update_title(1, "New Title")
        new_dir = os.path.join(self.temp_dir, "Alice", "New Title (1)")
        # The ORIGINAL row shares the live stem, so the relayout's file
        # renames land both files under the new stem (built from the
        # author row's display name) in the new dir.
        self.assertTrue(os.path.isfile(os.path.join(new_dir, "New Title - Alice.epub")))
        self.assertTrue(
            os.path.isfile(os.path.join(new_dir, "New Title - Alice.original_epub"))
        )
        self.assertEqual(
            self._sql("SELECT name FROM data WHERE book = 1 ORDER BY format"),
            [("New Title - Alice",), ("New Title - Alice",)],
        )


class TestBatchSavepointSemantics(_Batch3Fixture):
    """Issue #18: a setter that fails inside a batch() must not leave its
    partial SQL writes pending for the batch's commit. Every setter runs
    in its own SAVEPOINT inside a batch, so a caught failure discards
    exactly that call's writes and the pass stays usable; no-op early
    returns release their savepoint without poisoning."""

    def test_caught_setter_failure_commits_no_partial_writes(self):
        with self._wdb() as wdb, wdb.batch():
            try:
                # The duplicate-author ValueError raises after the
                # first author's INSERT is already on the wire.
                wdb.set_authors(3, ["Ghost Author", "Ghost Author"])
            except ValueError:
                pass
        self.assertNotIn(("Ghost Author",), self._sql("SELECT name FROM authors"))
        # The failing call changed nothing else either.
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 3"), [("alice",)]
        )
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 3"),
            [(1,)],
        )

    def test_caught_failure_keeps_rest_of_batch_committed(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.add_tag(1, "Keep")
            try:
                wdb.set_authors(3, ["Ghost Author", "Ghost Author"])
            except ValueError:
                pass
            wdb.add_tag(1, "After")
        self.assertEqual(
            self._sql("SELECT name FROM tags ORDER BY name"),
            [("After",), ("Keep",)],
        )
        self.assertNotIn(("Ghost Author",), self._sql("SELECT name FROM authors"))

    def test_failed_release_keeps_the_savepoint_available_for_rollback(self):
        with self._wdb() as wdb, wdb.batch():
            reject_release = True

            def authorize(action, operation, *_args):
                nonlocal reject_release
                if (
                    reject_release
                    and action == sqlite3.SQLITE_SAVEPOINT
                    and operation == "RELEASE"
                ):
                    reject_release = False
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            wdb.conn.set_authorizer(authorize)
            try:
                with self.assertRaises(sqlite3.DatabaseError), wdb._write_tx():
                    wdb.conn.execute("INSERT INTO tags (name) VALUES ('Discard')")
            finally:
                wdb.conn.set_authorizer(None)
        self.assertEqual(self._sql("SELECT name FROM tags"), [])

    def test_recase_partial_touch_rolls_back(self):
        # The re-case variant: iteration 1 re-cases the shared row
        # ALICE-ward before iteration 2's duplicate raises; the caught
        # failure must leave the stored spelling and the other books'
        # author_sort untouched.
        with self._wdb() as wdb, wdb.batch():
            try:
                wdb.set_authors(1, ["ALICE", "alice"])
            except ValueError:
                pass
        self.assertEqual(self._sql("SELECT name FROM authors"), [("Alice",)])
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 2"), [("alice",)]
        )

    def test_noop_setter_release_then_write_commits(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO publishers (id, name, sort) VALUES (1, 'Same', 'Same')"
        )
        conn.execute("INSERT INTO books_publishers_link VALUES (1, 1, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb, wdb.batch():
            # The honest no-op path releases through the failure
            # helper; the batch must stay clean and usable.
            self.assertFalse(wdb.set_publisher(1, "Same"))
            self.assertTrue(wdb.set_publisher(1, "Changed"))
        self.assertEqual(self._sql("SELECT name FROM publishers"), [("Changed",)])
        self.assertEqual(
            self._sql("SELECT book FROM metadata_dirtied ORDER BY book"), [(1,)]
        )

    def test_rollback_drops_queued_post_commit_ops(self):
        # A failed batch keeps dropping every queued fs op (the unchanged
        # contract, now over the single FIFO queue).
        with self._wdb() as wdb, self.assertRaises(RuntimeError), wdb.batch():
            wdb.set_cover(1, _JPEG_1295)
            wdb.update_title(1, "New Title")
            raise RuntimeError("boom")
        self.assertFalse(
            os.path.exists(os.path.join(self.temp_dir, "Alice", "New Title (1)"))
        )
        self.assertFalse(
            os.path.isfile(
                os.path.join(self.temp_dir, "Alice/Old Title (1)", "cover.jpg")
            )
        )

    def test_raw_commit_mid_batch_then_failed_exit_rolls_back_rest(self):
        # The reopen guard (issue #18 review): a raw conn.commit() inside a
        # batch kills the batch transaction, and without the reopen the
        # next savepoint would root its own transaction whose RELEASE
        # auto-commits it -- post-raw-commit writes would survive a failed
        # exit with the whole suite green. The guard restores the old
        # no-op-_commit observable: everything after the raw commit still
        # rolls back.
        with self._wdb() as wdb, self.assertRaises(RuntimeError), wdb.batch():
            wdb.add_tag(1, "Survives")
            wdb.conn.commit()  # the caller's contract violation
            wdb.add_tag(1, "Doomed")
            raise RuntimeError("boom")
        self.assertEqual(self._sql("SELECT name FROM tags"), [("Survives",)])
        self.assertEqual(
            self._sql("SELECT book FROM metadata_dirtied ORDER BY book"), [(1,)]
        )

    def test_retried_flush_requeues_are_idempotent(self):
        # A successful cover write and relayout are consumed. The failed
        # entry stays queued for the next flush.
        wdb = self._wdb().__enter__()
        try:
            with self.assertRaises(OSError), wdb.batch():
                wdb.set_cover(1, _JPEG_1295)
                wdb.update_title(1, "New Title")

                def boom():
                    raise OSError("transient")

                wdb._pending_post_commit.append(_QueuedCallback(boom))
            # The exit flush completed the cover placement and relayout.
            self.assertEqual(len(wdb._pending_post_commit), 1)
            self.assertTrue(
                os.path.isfile(
                    os.path.join(self.temp_dir, "Alice/New Title (1)", "cover.jpg")
                )
            )
            with self.assertRaises(OSError):
                wdb._flush_pending_post_commit()
            # Retrying the remaining entry leaves the cover alone.
            self.assertTrue(
                os.path.isfile(
                    os.path.join(self.temp_dir, "Alice/New Title (1)", "cover.jpg")
                )
            )
            wdb._pending_post_commit.clear()
        finally:
            wdb.__exit__(None, None, None)


class TestBatchFlushFailure(unittest.TestCase):
    """The six-lens-audit corruption: a flush OSError AFTER the commit used
    to skip the batch-state reset (the resets ran after the flushes), so the
    failed pass's directories stayed registered and a LATER failed exit
    rmtreed directories of already-committed books."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT,
                last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER UNIQUE);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT UNIQUE);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
                editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
                is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
            );
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TRIGGER books_delete_trg AFTER DELETE ON books
            BEGIN
                DELETE FROM books_authors_link WHERE book = OLD.id;
                DELETE FROM books_tags_link WHERE book = OLD.id;
                DELETE FROM books_publishers_link WHERE book = OLD.id;
                DELETE FROM books_series_link WHERE book = OLD.id;
                DELETE FROM books_ratings_link WHERE book = OLD.id;
                DELETE FROM books_languages_link WHERE book = OLD.id;
                DELETE FROM data WHERE book = OLD.id;
            END;
            INSERT INTO books (id, title) VALUES (1, 'Doomed'), (2, 'Kept');
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _sql(self, query):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query).fetchall()]
        finally:
            conn.close()

    def _book_dir(self, book_id, title):
        """Give a book a real directory and matching path row."""
        path = os.path.join(self.temp_dir, f"{title} ({book_id})")
        os.makedirs(path)
        with open(os.path.join(path, "book.epub"), "w") as f:
            f.write("x")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE books SET path = ? WHERE id = ?", (f"{title} ({book_id})", book_id)
        )
        conn.commit()
        conn.close()
        return path

    def _new_book_dir(self, book_id):
        row = self._sql(f"SELECT path FROM books WHERE id = {book_id}")[0][0]
        return os.path.join(self.temp_dir, *row.split("/"))

    def test_retry_tail_survives_an_unrelated_failed_batch(self):
        # Issue #172: a committed retry tail (a flush OSError after the
        # COMMIT) used to be wiped by the next unrelated failed batch's
        # queue clear(); the tail is committed work the next flush must
        # still complete.
        from unittest import mock

        self._book_dir(1, "Doomed")
        wdb = WritableCalibreDB(self.db_path)
        with (
            mock.patch.object(
                wdb, "_remove_book_dir", side_effect=OSError("transient")
            ),
            self.assertRaises(OSError),
        ):
            wdb.remove_book(1, delete_files="trash")
        self.assertEqual(len(wdb._pending_post_commit), 1)
        try:
            with wdb.batch():
                raise RuntimeError("unrelated")
        except RuntimeError:
            pass
        # The tail survives the unrelated rollback, and the stranded
        # directory stays until a flush actually moves it.
        self.assertEqual(len(wdb._pending_post_commit), 1)
        doomed = os.path.join(self.temp_dir, "Doomed (1)")
        self.assertTrue(os.path.isdir(doomed))
        # The same handle's next flush completes the committed removal
        # (the retry tail lives on the writer instance).
        wdb._flush_pending_post_commit()
        self.assertFalse(os.path.isdir(doomed))
        self.assertTrue(
            os.path.isdir(os.path.join(self.temp_dir, ".caltrash", "b", "1"))
        )
        wdb.close()

    def test_flush_failure_resets_batch_state_before_propagating(self):
        # add_book registers its directory for the batch's compensation;
        # remove_book queues its file removal; the flush after the COMMIT
        # fails. The state must already be reset when the caller sees the
        # error, or a later failed exit would rmtree the committed book.
        wdb = WritableCalibreDB(self.db_path)
        doomed_dir = self._book_dir(1, "Doomed")

        def disk_full(book_id, book_dir, mode):
            raise OSError("disk full")

        wdb._remove_book_dir = disk_full
        with self.assertRaises(OSError), wdb.batch():
            new_id = wdb.add_book("Added Later", [])
            wdb.remove_book(1, delete_files="permanent")
        # The COMMIT landed before the failing flush: the new row is real
        # and the doomed book's rows are gone (book 2 survives).
        self.assertEqual(
            self._sql("SELECT id FROM books"),
            [(2,), (new_id,)],
        )
        # Reset BEFORE propagating: nothing left registered for a later
        # failed exit to rmtree.
        self.assertEqual(wdb._batch_dirs, [])
        self.assertFalse(wdb._batch_poisoned)
        new_dir = self._new_book_dir(new_id)
        self.assertTrue(os.path.isdir(new_dir))
        # The doomed book's removal is still pending (the flush failed
        # before performing any of it), not silently lost.
        self.assertEqual(
            len([e for e in wdb._pending_post_commit if isinstance(e, _QueuedRemoval)]),
            1,
        )
        # A later FAILED batch must leave the committed book's files alone
        # and keep the committed retry tail for the next flush (issue
        # #172: the old whole-queue clear silently destroyed committed
        # work from earlier batches).
        del wdb._remove_book_dir  # reveal the class's real method again
        with self.assertRaises(RuntimeError), wdb.batch():
            raise RuntimeError("boom")
        self.assertTrue(os.path.isdir(new_dir))
        self.assertEqual(
            len([e for e in wdb._pending_post_commit if isinstance(e, _QueuedRemoval)]),
            1,
        )
        # The same handle's next flush completes the committed removal.
        wdb._flush_pending_post_commit()
        self.assertFalse(os.path.isdir(doomed_dir))
        wdb.close()

    def test_a_failed_flush_retries_cleanly(self):
        # The committed removals stay pending after a failed flush; a retry
        # must skip the directories the first pass already removed (trash
        # mode used to raise on the missing source) and finish the rest.
        wdb = WritableCalibreDB(self.db_path)
        dir1 = self._book_dir(1, "Doomed")
        dir2 = self._book_dir(2, "Kept")
        real = wdb._remove_book_dir
        calls = {"n": 0}

        def flaky(book_id, book_dir, mode):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("transient")
            real(book_id, book_dir, mode)

        wdb._remove_book_dir = flaky
        with self.assertRaises(OSError), wdb.batch():
            wdb.remove_book(1, delete_files="trash")
            wdb.remove_book(2, delete_files="trash")
        self.assertEqual(calls["n"], 2)
        del wdb._remove_book_dir  # reveal the class's real method again
        wdb._flush_pending_post_commit()  # the retry: must not raise
        self.assertEqual(wdb._pending_post_commit, [])
        self.assertFalse(os.path.exists(dir1))
        self.assertFalse(os.path.exists(dir2))
        self.assertEqual(
            sorted(e["book_id"] for e in wdb.list_trash() if e["category"] == "book"),
            [1, 2],
        )
        wdb.close()

    def test_remove_book_dir_is_idempotent(self):
        wdb = WritableCalibreDB(self.db_path)
        try:
            # A directory that is already gone: no move, no rmtree, no
            # trash entry.
            wdb._remove_book_dir(
                9, os.path.join(self.temp_dir, "Unknown", "Gone (9)"), "trash"
            )
            self.assertEqual(wdb.list_trash(), [])
        finally:
            wdb.close()


class _KiCommitProxy:
    """Forwards everything to a real connection; commit() raises
    KeyboardInterrupt either before the real commit runs (after=False) or
    right after it succeeded (after=True). sqlite3.Connection.commit is
    read-only, so the injection rides a forwarding proxy (the review-pass
    gate tests)."""

    def __init__(self, real, after):
        self._real = real
        self._after = after

    def commit(self):
        if not self._after:
            raise KeyboardInterrupt
        self._real.commit()
        raise KeyboardInterrupt

    def __getattr__(self, name):
        return getattr(self._real, name)


class TestFailedBatchCommit(unittest.TestCase):
    """Issues #24 and #28: a REAL SQLITE_BUSY at the outermost commit must
    end the pass exactly like a failed one (SQL undone, queued fs work
    dropped, add_book's directories compensated), and a savepoint rollback
    inside a batch must discard the fs ops its setter queued (the queue
    watermark), never flush them against resurrected rows."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT,
                last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER UNIQUE);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT UNIQUE);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
                editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
                is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
            );
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TRIGGER books_delete_trg AFTER DELETE ON books
            BEGIN
                DELETE FROM books_authors_link WHERE book = OLD.id;
                DELETE FROM books_tags_link WHERE book = OLD.id;
                DELETE FROM books_publishers_link WHERE book = OLD.id;
                DELETE FROM books_series_link WHERE book = OLD.id;
                DELETE FROM books_ratings_link WHERE book = OLD.id;
                DELETE FROM books_languages_link WHERE book = OLD.id;
                DELETE FROM data WHERE book = OLD.id;
            END;
            INSERT INTO books (id, title) VALUES (1, 'Doomed'), (2, 'Kept');
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _sql(self, query):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query).fetchall()]
        finally:
            conn.close()

    def _book_path(self, book_id):
        return self._sql(f"SELECT path FROM books WHERE id = {book_id}")[0][0]

    def _book_dir(self, book_id):
        return os.path.join(self.temp_dir, *self._book_path(book_id).split("/"))

    def _seed_epub(self, payload=b"EPUBPAYLOAD"):
        src = os.path.join(self.temp_dir, "seed.epub")
        with open(src, "wb") as f:
            f.write(payload)
        return src

    def _hold_shared_lock(self):
        """An independent reader holding SHARED: BEGIN + SELECT in DELETE
        journal mode. The writer's RESERVED (its BEGIN IMMEDIATE) coexists
        with SHARED, so the batch body proceeds; only the COMMIT's
        EXCLUSIVE promotion blocks."""
        reader = sqlite3.connect(self.db_path)
        reader.execute("BEGIN")
        reader.execute("SELECT id FROM books").fetchall()
        return reader

    def test_failed_commit_unwound_compensates_like_a_failed_batch(self):
        # Issue #24, case 1: the commit exception unwinds both contexts.
        wdb = WritableCalibreDB(self.db_path)
        wdb.conn.execute("PRAGMA busy_timeout=0")
        reader = self._hold_shared_lock()
        try:
            with (
                self.assertRaises(sqlite3.OperationalError),
                wdb,
                wdb.batch(),
            ):
                new_id = wdb.add_book(
                    "Commit Failure", ["Audit"], formats=[self._seed_epub()]
                )
                # Inside the batch the queue and dirs are still live
                # (the compensation has not run yet); only the SQL
                # is pending.
                self.assertEqual(len(wdb._batch_dirs), 1)
            # The compensation ran during the unwind (the connection closes
            # with the writer context, so the state probes come from disk).
            expected_dir = os.path.join(
                self.temp_dir, "Audit", f"Commit Failure ({new_id})"
            )
            self.assertEqual(
                self._sql("SELECT id FROM books WHERE title = 'Commit Failure'"), []
            )
            self.assertFalse(os.path.exists(expected_dir))
            self.assertEqual(wdb._pending_post_commit, [])
            self.assertEqual(wdb._savepoint_stack, [])
        finally:
            reader.rollback()
            reader.close()
        # Books 1/2 survive untouched.
        self.assertEqual(
            self._sql("SELECT id FROM books WHERE id IN (1, 2) ORDER BY id"),
            [(1,), (2,)],
        )

    def test_failed_commit_caught_inside_writer_cannot_publish_through_exit(self):
        # Issue #24, case 2: the caller catches the commit error INSIDE the
        # writer context and exits normally. The old shape left the pass's
        # SQL pending and the context exit's bare _commit() published it --
        # the book row committed with has_cover=1 while its deferred cover
        # never landed. The failed pass must be dead: rollback + queue drop
        # at the batch exit, so the context exit commits nothing.
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
        wdb = WritableCalibreDB(self.db_path)
        wdb.conn.execute("PRAGMA busy_timeout=0")
        reader = self._hold_shared_lock()
        caught = None
        new_id = None
        try:
            with wdb:
                try:
                    with wdb.batch():
                        new_id = wdb.add_book(
                            "Commit Failure", ["Audit"], formats=[self._seed_epub()]
                        )
                        wdb.set_cover(new_id, png)
                except sqlite3.OperationalError as e:
                    caught = e
                # Still inside the writer context: the failed pass must be
                # fully dead already, so the context exit's bare _commit()
                # runs against a rolled-back, queue-less connection.
                self.assertFalse(wdb.conn.in_transaction)
                self.assertEqual(wdb._pending_post_commit, [])
                self.assertEqual(wdb._savepoint_stack, [])
        finally:
            reader.rollback()
            reader.close()
        self.assertIsNotNone(caught)
        expected_dir = os.path.join(
            self.temp_dir, "Audit", f"Commit Failure ({new_id})"
        )
        self.assertEqual(
            self._sql("SELECT id FROM books WHERE title = 'Commit Failure'"), []
        )
        self.assertFalse(os.path.exists(expected_dir))
        wdb.close()

    def test_savepoint_rollback_discards_its_setters_queued_fs_ops(self):
        # Issue #28: setter 1 queues a relayout then fails; the caught
        # failure's savepoint rollback must trim the queue back to the
        # watermark, so the batch's commit never moves book 1's directory.
        wdb = WritableCalibreDB(self.db_path)
        b1 = wdb.add_book("Anchor", ["Audit"])
        b2 = wdb.add_book("Keeper", ["Audit"])
        anchor_dir = self._book_dir(b1)
        keeper_dir = self._book_dir(b2)
        self.assertTrue(os.path.isdir(anchor_dir))
        orig_commit = wdb._commit

        def fail_once():
            wdb._commit = orig_commit
            raise sqlite3.OperationalError(
                "simulated failure after the relayout queued"
            )

        wdb._commit = fail_once
        with wdb.batch():
            with self.assertRaises(sqlite3.OperationalError):
                wdb.update_title(b1, "Ghost Title")
            wdb.update_title(b2, "Keeper Renamed")
        self.assertEqual(wdb._savepoint_stack, [])
        # Book 1: rows AND directory stay at the old spelling.
        self.assertEqual(
            self._sql(f"SELECT title, path FROM books WHERE id = {b1}"),
            [("Anchor", f"Audit/Anchor ({b1})")],
        )
        self.assertTrue(os.path.isdir(anchor_dir))
        self.assertFalse(
            os.path.exists(os.path.join(self.temp_dir, "Audit", f"Ghost Title ({b1})"))
        )
        # Book 2: the clean setter's rename went through end to end.
        self.assertEqual(
            self._sql(f"SELECT title, path FROM books WHERE id = {b2}"),
            [("Keeper Renamed", f"Audit/Keeper Renamed ({b2})")],
        )
        self.assertTrue(
            os.path.isdir(
                os.path.join(self.temp_dir, "Audit", f"Keeper Renamed ({b2})")
            )
        )
        self.assertFalse(os.path.exists(keeper_dir))
        wdb.close()

    def test_savepoint_rollback_keeps_earlier_setters_queue_entries(self):
        # Issue #28's other half: an EARLIER clean setter's queued relayout
        # survives a later setter's caught failure and still flushes at the
        # batch commit.
        wdb = WritableCalibreDB(self.db_path)
        b1 = wdb.add_book("First", ["Audit"])
        b2 = wdb.add_book("Doomed", ["Audit"])
        first_dir = self._book_dir(b1)
        orig_commit = wdb._commit

        def fail_once():
            wdb._commit = orig_commit
            raise sqlite3.OperationalError("simulated failure after queueing")

        with wdb.batch():
            # The FIRST setter must succeed (it is the entry the test
            # protects), so the poison lands only on the second call.
            wdb.update_title(b1, "Renamed First")
            wdb._commit = fail_once
            with self.assertRaises(sqlite3.OperationalError):
                wdb.update_title(b2, "Ghost Second")
        # The first rename flushed (its op predates the failing savepoint).
        self.assertTrue(
            os.path.isdir(os.path.join(self.temp_dir, "Audit", f"Renamed First ({b1})"))
        )
        self.assertFalse(os.path.exists(first_dir))
        # The failing setter's rename did not.
        self.assertEqual(
            self._sql(f"SELECT title, path FROM books WHERE id = {b2}"),
            [("Doomed", f"Audit/Doomed ({b2})")],
        )
        self.assertTrue(os.path.isdir(self._book_dir(b2)))
        self.assertEqual(wdb._savepoint_stack, [])
        wdb.close()

    def test_precommit_install_error_undoes_changes_without_transaction(self):
        with WritableCalibreDB(self.db_path) as wdb:
            stage = Path(self.temp_dir, "staged")
            self.assertFalse(wdb.conn.in_transaction)

            def install(_cleanup, undo):
                stage.write_bytes(b"fixture")
                undo.callback(stage.unlink)

            def fail(_cleanup, _undo):
                raise ValueError("install failed")

            wdb._pending_file_changes.extend(
                [SimpleNamespace(install=install), SimpleNamespace(install=fail)]
            )
            with self.assertRaisesRegex(ValueError, "install failed"):
                wdb._commit_file_changes()
            self.assertFalse(stage.exists())

    def test_keyboardinterrupt_before_the_commit_compensates(self):
        # The gate's other half: BaseException breadth is deliberate. A
        # Ctrl-C BEFORE the commit ran (in_transaction True) is a failed
        # pass and compensates, the same rule the setters' BaseException
        # rollbacks follow.
        wdb = WritableCalibreDB(self.db_path)
        wdb.conn = _KiCommitProxy(wdb.conn, after=False)
        with self.assertRaises(KeyboardInterrupt), wdb.batch():
            new_id = wdb.add_book("Vanished", ["Audit"], formats=[self._seed_epub()])
            expected_dir = os.path.join(self.temp_dir, "Audit", f"Vanished ({new_id})")
        self.assertEqual(self._sql("SELECT id FROM books WHERE title = 'Vanished'"), [])
        self.assertFalse(os.path.exists(expected_dir))
        self.assertEqual(wdb._pending_post_commit, [])
        self.assertEqual(wdb._batch_dirs, [])
        self.assertEqual(wdb._savepoint_stack, [])
        wdb.close()

    def test_keyboardinterrupt_after_a_landed_commit_keeps_committed_books(self):
        # Review pass on #24: the ungated compensation arm rmtree'd
        # committed books' directories when an async exception was
        # delivered after the commit's C call returned (in_transaction
        # False). The gate skips compensation then: rows and files agree,
        # and the committed pass's retry tail stays queued (1.20.1).
        wdb = WritableCalibreDB(self.db_path)
        wdb.conn = _KiCommitProxy(wdb.conn, after=True)
        d2 = os.path.join(self.temp_dir, "Doomed (2)")
        os.makedirs(d2)
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE books SET path = 'Doomed (2)' WHERE id = 2")
        conn.commit()
        conn.close()
        with self.assertRaises(KeyboardInterrupt), wdb.batch():
            new_id = wdb.add_book("Survivor", ["Audit"], formats=[self._seed_epub()])
            expected_dir = os.path.join(self.temp_dir, "Audit", f"Survivor ({new_id})")
            wdb.remove_book(2, delete_files="permanent")
        # The commit LANDED: both rows are as committed ...
        self.assertEqual(
            self._sql(f"SELECT id, title FROM books WHERE id = {new_id}"),
            [(new_id, "Survivor")],
        )
        self.assertEqual(self._sql("SELECT id FROM books WHERE id = 2"), [])
        # ... the new book's directory SURVIVES (no compensation ran) ...
        self.assertTrue(os.path.isdir(expected_dir))
        self.assertTrue(
            os.path.isfile(os.path.join(expected_dir, "Survivor - Audit.epub"))
        )
        # ... book 2's removal is still pending for a retried flush ...
        self.assertEqual(
            len([e for e in wdb._pending_post_commit if isinstance(e, _QueuedRemoval)]),
            1,
        )
        self.assertTrue(os.path.isdir(d2))
        # ... and the batch state reset as always.
        self.assertEqual(wdb._batch_dirs, [])
        self.assertEqual(wdb._savepoint_stack, [])
        wdb.close()


class TestTrashSymlinkContainment(unittest.TestCase):
    """Issue #170: the bulk trash verbs must refuse a symlinked .caltrash
    root or category the same way the single-entry verbs already do
    through _contained_path, and must never follow a symlinked entry.
    The outside canary must survive every refused call byte-identical."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        self.trash = os.path.join(lib, ".caltrash")
        self.outside = os.path.join(self.temp_dir, "outside_important")
        self.canary = os.path.join(self.outside, "victim", "important.txt")
        os.makedirs(os.path.dirname(self.canary))
        with open(self.canary, "wb") as f:
            f.write(b"DO NOT DELETE")

    def _canary_intact(self):
        with open(self.canary, "rb") as f:
            self.assertEqual(f.read(), b"DO NOT DELETE")

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def test_expire_trash_refuses_symlinked_category(self):
        os.makedirs(self.trash)
        os.symlink(self.outside, os.path.join(self.trash, "b"))
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.expire_trash(0)
        self._canary_intact()

    def test_expire_trash_refuses_symlinked_root(self):
        os.symlink(self.outside, self.trash)
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.expire_trash(0)
        self._canary_intact()

    def test_empty_trash_refuses_symlinked_category(self):
        os.makedirs(self.trash)
        os.symlink(self.outside, os.path.join(self.trash, "f"))
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.empty_trash()
        self._canary_intact()

    def test_empty_trash_refuses_symlinked_root(self):
        os.symlink(self.outside, self.trash)
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.empty_trash()
        self._canary_intact()

    def test_symlinked_entry_is_never_followed_or_removed(self):
        os.makedirs(os.path.join(self.trash, "b"))
        os.symlink(self.outside, os.path.join(self.trash, "b", "9"))
        with self._wdb() as wdb:
            # Neither the expiry sweep nor the entry inventory sees the
            # linked directory as a trash entry (upstream's
            # follow_symlinks=False); nothing outside is touched.
            self.assertEqual(wdb.list_trash(), [])
            self.assertEqual(wdb.expire_trash(0), 0)
        self._canary_intact()
        self.assertTrue(os.path.islink(os.path.join(self.trash, "b", "9")))


class TestBatchAutoRollbackPoisoning(unittest.TestCase):
    """Issue #171: when SQLite auto-rolls back the whole transaction
    under a batch (the SQLITE_FULL/IOERR class), the savepoint release
    must not mask the original error, and a caller who catches it must
    find the batch poisoned: no commit, no queued filesystem flush, both
    metadata.db and the book directory left in their pre-batch state."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        epub = os.path.join(self.temp_dir, "a.epub")
        with open(epub, "wb") as f:
            f.write(b"EPUB-BYTES")
        with WritableCalibreDB(self.db_path) as wdb:
            self.book_id = wdb.add_book(
                "Original Title", ["Test Author"], formats=[epub]
            )

    @staticmethod
    def _auto_rollback_conn(real):
        class AutoRollbackConn:
            def __init__(self, real):
                self._real = real
                self._triggered = False

            def __getattr__(self, name):
                return getattr(self._real, name)

            def execute(self, sql, *args):
                if not self._triggered and "INSERT INTO comments" in sql:
                    self._triggered = True
                    self._real.rollback()
                    raise sqlite3.OperationalError("database or disk is full")
                return self._real.execute(sql, *args)

        return AutoRollbackConn(real)

    def _assert_pre_batch_state(self, db_path, book_id, old_dir):
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                "SELECT title, path FROM books WHERE id=?", (book_id,)
            ).fetchone()
        self.assertEqual(row[0], "Original Title")
        self.assertTrue(os.path.isdir(old_dir))
        self.assertFalse(
            os.path.isdir(os.path.join(os.path.dirname(old_dir), "Renamed Title (1)"))
        )

    def test_caught_auto_rollback_poisons_and_flushes_nothing(self):
        with WritableCalibreDB(self.db_path) as wdb:
            old_dir = wdb.book_dir_path(self.book_id)
            real_conn = wdb.conn
            wdb.conn = self._auto_rollback_conn(real_conn)
            try:
                caught = None
                with wdb.batch():
                    wdb.update_title(self.book_id, "Renamed Title")
                    try:
                        wdb.set_comments(self.book_id, "trigger auto-rollback")
                    except sqlite3.OperationalError as exc:
                        caught = exc
                    # The ORIGINAL error surfaced, not "no such savepoint",
                    # and the poison must stick while the batch is still
                    # open (the outermost exit resets the flag after its
                    # rollback).
                    self.assertIsNotNone(caught)
                    self.assertIn("disk is full", str(caught))
                    self.assertNotIn("no such savepoint", str(caught))
                    self.assertTrue(wdb._batch_poisoned)
            finally:
                wdb.conn = real_conn
        self._assert_pre_batch_state(self.db_path, self.book_id, old_dir)

    def test_uncaught_auto_rollback_propagates_the_real_error(self):
        with WritableCalibreDB(self.db_path) as wdb:
            old_dir = wdb.book_dir_path(self.book_id)
            real_conn = wdb.conn
            wdb.conn = self._auto_rollback_conn(real_conn)
            try:
                with (
                    self.assertRaisesRegex(sqlite3.OperationalError, "disk is full"),
                    wdb.batch(),
                ):
                    wdb.update_title(self.book_id, "Renamed Title")
                    wdb.set_comments(self.book_id, "trigger auto-rollback")
                self.assertEqual(wdb._pending_post_commit, [])
            finally:
                wdb.conn = real_conn
        self._assert_pre_batch_state(self.db_path, self.book_id, old_dir)

    def test_commit_after_auto_rollback_poisons_instead_of_releasing(self):
        # The commit half of #171: a setter body that suppresses a severe
        # sqlite3.Error around its write returns normally with the savepoint
        # gone; _commit() must skip the impossible RELEASE, trim the queues
        # to their batch-entry watermarks, and poison the pass.
        with WritableCalibreDB(self.db_path) as wdb:
            with wdb.batch():
                wdb.conn.execute("SAVEPOINT cq_sp_probe")
                wdb._savepoint_stack.append(
                    (
                        "cq_sp_probe",
                        len(wdb._pending_post_commit),
                        len(wdb._pending_file_changes),
                    )
                )
                wdb.conn.rollback()  # SQLite killed the transaction under us
                wdb._commit()  # must not raise "no such savepoint"
                self.assertTrue(wdb._batch_poisoned)
                self.assertEqual(wdb._savepoint_stack, [])
            self.assertEqual(wdb._pending_post_commit, [])
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT title FROM books WHERE id=?", (self.book_id,)
            ).fetchone()
        self.assertEqual(row[0], "Original Title")
