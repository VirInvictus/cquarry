"""WritableCalibreDB write_core tests (split from tests/test_write.py, issue #166; method names kept)."""

from _write_fixtures import (
    _make_simple_db,
    _WriteSideFixture,
)

"""Tests for the opt-in write module (cquarry.write).

The fixture recreates the trigger hazards that make blind writes fail against
a real Calibre library: books_insert_trg calls the title_sort() and uuid4()
SQL functions, which only exist after register_udfs().
"""

import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.write import (
    WritableCalibreDB,
    register_udfs,
    title_sort,
)


class TestTitleSort(unittest.TestCase):
    def test_articles_move_to_the_end(self):
        self.assertEqual(
            title_sort("The Three-Body Problem"), "Three-Body Problem, The"
        )
        self.assertEqual(title_sort("A Clockwork Orange"), "Clockwork Orange, A")
        self.assertEqual(title_sort("an echo of things"), "echo of things, an")

    def test_no_article(self):
        self.assertEqual(title_sort("Dune"), "Dune")
        self.assertEqual(title_sort(""), "")


class TestWritableCalibreDB(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        _make_simple_db(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _open_raw(self):
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        return conn

    def _seed_books(self, wdb, *ids):
        for i in ids:
            wdb.conn.execute(
                "INSERT INTO books (id, title) VALUES (?, ?)", (i, f"T{i}")
            )
        wdb.conn.commit()

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            WritableCalibreDB(os.path.join(self.temp_dir, "nope.db"))

    def test_triggers_work_after_udf_registration(self):
        conn = self._open_raw()
        try:
            conn.execute(
                "INSERT INTO books (id, title) VALUES (1, 'The Left Hand of Darkness')"
            )
            row = conn.execute("SELECT sort FROM books WHERE id = 1").fetchone()
            self.assertEqual(row[0], "Left Hand of Darkness, The")
        finally:
            conn.close()

    def test_update_title_bumps_sort_and_last_modified(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1)
            wdb.update_title(1, "The New Title")
        check = self._open_raw()
        try:
            title, sort, lm = check.execute(
                "SELECT title, sort, last_modified FROM books WHERE id = 1"
            ).fetchone()
            self.assertEqual((title, sort), ("The New Title", "New Title, The"))
            self.assertTrue(lm and lm != "None")
        finally:
            check.close()

    def test_add_and_remove_tag_roundtrip(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1, 2)
            self.assertTrue(wdb.add_tag(1, "Audited"))
            # Second add is a no-op.
            self.assertFalse(wdb.add_tag(1, "Audited"))
            self.assertTrue(wdb.add_tag(2, "Audited"))

        check = self._open_raw()
        links = check.execute(
            "SELECT book FROM books_tags_link ORDER BY book"
        ).fetchall()
        tag_count = check.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
        check.close()
        self.assertEqual([r[0] for r in links], [1, 2])
        self.assertEqual(tag_count, 1)

        with WritableCalibreDB(self.db_path) as wdb:
            # Removing from book 1 keeps the tag (still used by book 2).
            self.assertTrue(wdb.remove_tag(1, "Audited"))
            self.assertFalse(wdb.remove_tag(1, "Audited"))
            # Removing the last link prunes the orphaned tag row.
            self.assertTrue(wdb.remove_tag(2, "Audited"))
        check = self._open_raw()
        try:
            self.assertEqual(
                check.execute("SELECT COUNT(*) FROM tags").fetchone()[0], 0
            )
            self.assertEqual(
                check.execute("SELECT COUNT(*) FROM books_tags_link").fetchone()[0], 0
            )
        finally:
            check.close()

    def test_identifier_upsert_and_delete(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1)
            self.assertTrue(wdb.set_identifier(1, "isbn", "9780000000000"))
            # Same value (even different case in the type): no change.
            self.assertFalse(wdb.set_identifier(1, "ISBN", "9780000000000"))
            # Replacement respects UNIQUE(book, type).
            self.assertTrue(wdb.set_identifier(1, "isbn", "9781111111111"))
            # Deletion via None.
            self.assertTrue(wdb.set_identifier(1, "isbn", None))
            self.assertFalse(wdb.set_identifier(1, "isbn", None))
        check = self._open_raw()
        try:
            self.assertEqual(
                check.execute("SELECT COUNT(*) FROM identifiers").fetchone()[0], 0
            )
        finally:
            check.close()

    def test_set_identifiers_batch(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1)
            changed = wdb.set_identifiers(
                1, {"isbn": "9780000000000", "goodreads": "42", "amazon": None}
            )
            self.assertEqual(changed, 2)
        check = self._open_raw()
        try:
            pairs = dict(check.execute("SELECT type, val FROM identifiers").fetchall())
            self.assertEqual(pairs, {"isbn": "9780000000000", "goodreads": "42"})
        finally:
            check.close()

    def test_clean_identifier_parity(self):
        # The 1.18 pin (upstream clean_identifier, db/write.py:118-121):
        # type strips ':' and ','; value maps ',' to '|'.
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1)
            self.assertTrue(wdb.set_identifier(1, " Good:Reads, X ", "123,456"))
            # ':' and ',' are REMOVED, not mapped to space: " Good:Reads, X "
            # cleans to "goodreads x"; the value stores comma-free "123|456".
            self.assertTrue(wdb.clear_identifier(1, "goodreads x"))
            with self.assertRaises(ValueError):
                wdb.set_identifier(1, ":,", "x")  # cleans down to empty
        check = self._open_raw()
        try:
            pairs = dict(check.execute("SELECT type, val FROM identifiers").fetchall())
            # The stored value is Calibre's comma-free shape.
            self.assertEqual(pairs, {})
        finally:
            check.close()

    def test_clear_identifier(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1)
            self.assertTrue(wdb.set_identifier(1, "isbn", "9780000000000"))
            self.assertTrue(wdb.set_identifier(1, "mobi-asin", "B000123456"))
            # The type normalizes exactly like set_identifier.
            self.assertTrue(wdb.clear_identifier(1, " MOBI-ASIN "))
            # Clearing a pair that is already gone is an honest no-op.
            self.assertFalse(wdb.clear_identifier(1, "mobi-asin"))
            # Unknown books raise like every other setter.
            with self.assertRaises(ValueError):
                wdb.clear_identifier(999, "isbn")
        check = self._open_raw()
        try:
            pairs = dict(check.execute("SELECT type, val FROM identifiers").fetchall())
            self.assertEqual(pairs, {"isbn": "9780000000000"})
        finally:
            check.close()


class TestMaintain(unittest.TestCase):
    """maintain() (1.24, Phase 15): vacuum/analyze/integrity_check over the
    library DB and its attached FTS sidecar."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.executemany(
            "INSERT INTO books (id, title) VALUES (?, ?)", [(1, "A"), (2, "B")]
        )
        conn.execute("DELETE FROM books WHERE id = 2")  # free pages to vacuum
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _sidecar(self, with_table=True):
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        if with_table:
            fts.execute(
                "CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,"
                " book INTEGER NOT NULL, format TEXT NOT NULL,"
                " UNIQUE(book, format))"
            )
        fts.commit()
        fts.close()

    def test_maintain_defaults_vacuum_and_analyze_both_dbs(self):
        self._sidecar()
        with WritableCalibreDB(self.db_path) as wdb:
            out = wdb.maintain()
        self.assertTrue(out["vacuumed"])
        self.assertTrue(out["analyzed"])
        self.assertTrue(out["fts_attached"])
        self.assertIsNone(out["integrity_check"])
        self.assertIsNone(out["fts_integrity_check"])

    def test_maintain_integrity_check_reports_ok(self):
        self._sidecar()
        with WritableCalibreDB(self.db_path) as wdb:
            out = wdb.maintain(vacuum=False, analyze=False, integrity_check=True)
        self.assertFalse(out["vacuumed"])
        self.assertEqual(out["integrity_check"], ["ok"])
        self.assertEqual(out["fts_integrity_check"], ["ok"])

    def test_maintain_without_sidecar_degrades(self):
        with WritableCalibreDB(self.db_path) as wdb:
            out = wdb.maintain(integrity_check=True)
        self.assertFalse(out["fts_attached"])
        self.assertEqual(out["integrity_check"], ["ok"])
        self.assertIsNone(out["fts_integrity_check"])

    def test_maintain_include_fts_false_leaves_the_sidecar_alone(self):
        self._sidecar()
        with WritableCalibreDB(self.db_path) as wdb:
            out = wdb.maintain(integrity_check=True, include_fts=False)
        self.assertFalse(out["fts_attached"])
        self.assertIsNone(out["fts_integrity_check"])

    def test_maintain_refuses_inside_batch_and_mid_transaction(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(RuntimeError), wdb.batch():
                wdb.maintain()
            # A caller's raw uncommitted write holds the transaction too.
            wdb.conn.execute("INSERT INTO books (id, title) VALUES (3, 'C')")
            with self.assertRaises(RuntimeError):
                wdb.maintain()


class TestNowStamp(unittest.TestCase):
    def test_now_stamp_matches_calibres_text_shape(self):
        # Calibre stores 'YYYY-MM-DD HH:MM:SS.SSSSSS+00:00' style UTC stamps.
        self.assertRegex(
            WritableCalibreDB._now(),
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{6}\+00:00$",
        )


class TestRemoveBook(unittest.TestCase):
    """remove_book: rows go, orphans prune, queues clean. Zero tests existed
    before the 2026-09-08 sweep flagged it, despite the dynamic-table DELETEs
    and the irreversibility."""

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
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT UNIQUE, link TEXT DEFAULT '');
            CREATE TABLE books_custom_column_1_link (book INTEGER, value INTEGER, UNIQUE(book, value));
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, book INTEGER UNIQUE, value INTEGER);
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE books_pages_link (
                book INTEGER PRIMARY KEY,
                pages INTEGER DEFAULT 0 NOT NULL,
                needs_scan INTEGER NOT NULL DEFAULT 0
            );
            CREATE TRIGGER books_pages_link_create_trigger AFTER INSERT ON books
            BEGIN
                INSERT INTO books_pages_link(book) VALUES (NEW.id);
            END;
            -- The cascade trigger the real schema carries; remove_book cleans
            -- exactly what falls OUTSIDE this trigger.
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
            INSERT INTO authors VALUES (1, 'Shared Author', 'Author, Shared'),
                                       (2, 'Lone Author', 'Author, Lone');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (1, 2), (2, 1);
            INSERT INTO tags (name) VALUES ('Doomed Tag');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1);
            INSERT INTO publishers (name) VALUES ('Doomed Pub');
            INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1);
            INSERT INTO series (name) VALUES ('Doomed Series');
            INSERT INTO books_series_link (book, series) VALUES (1, 1);
            INSERT INTO ratings (rating) VALUES (8);
            INSERT INTO books_ratings_link (book, rating) VALUES (1, 1);
            INSERT INTO languages (lang_code) VALUES ('eng');
            INSERT INTO books_languages_link (book, lang_code) VALUES (1, 1);
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES (1,'aud','Audience','text',1,'{}',1,1);
            INSERT INTO custom_column_1 (value) VALUES ('Rin');
            INSERT INTO books_custom_column_1_link (book, value) VALUES (1, 1);
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES (2,'flag','Flag','bool',1,'{}',0,0);
            INSERT INTO custom_column_2 (book, value) VALUES (1, 1);
            INSERT INTO metadata_dirtied (book) VALUES (1);
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_standalone_file_removal_waits_for_commit(self):
        from contextlib import closing
        from pathlib import Path
        from unittest.mock import patch

        book_dir = Path(self.temp_dir) / "Author/Book (1)"
        book_dir.mkdir(parents=True)
        book_file = book_dir / "book.epub"
        book_file.write_bytes(b"keep me")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE books SET path = 'Author/Book (1)' WHERE id = 1")
        with WritableCalibreDB(self.db_path) as wdb:
            for mode in ("permanent", "trash"):
                with (
                    self.subTest(mode=mode),
                    patch.object(
                        wdb, "_commit", side_effect=sqlite3.OperationalError("busy")
                    ),
                ):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "busy"):
                        wdb.remove_book(1, delete_files=mode)
                    self.assertEqual(book_file.read_bytes(), b"keep me")
                    self.assertTrue(
                        wdb.conn.execute("SELECT 1 FROM books WHERE id = 1").fetchone()
                    )
                    self.assertEqual(wdb._pending_post_commit, [])

    def test_standalone_removal_retains_retry_after_commit(self):
        from contextlib import closing
        from pathlib import Path
        from unittest.mock import patch

        book_dir = Path(self.temp_dir) / "Author/Book (1)"
        book_dir.mkdir(parents=True)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE books SET path = 'Author/Book (1)' WHERE id = 1")
        with WritableCalibreDB(self.db_path) as wdb:
            with (
                patch.object(wdb, "_remove_book_dir", side_effect=OSError("busy")),
                self.assertRaisesRegex(OSError, "busy"),
            ):
                wdb.remove_book(1, delete_files="permanent")
            self.assertIsNone(
                wdb.conn.execute("SELECT 1 FROM books WHERE id = 1").fetchone()
            )
            self.assertTrue(book_dir.is_dir())
            wdb._flush_pending_post_commit()
            self.assertFalse(book_dir.exists())

    def _sql(self, query):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query).fetchall()]
        finally:
            conn.close()

    def test_remove_book_cleans_rows_queues_and_prunes_orphans(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1)
        # The book row and every per-book row are gone...
        self.assertEqual(self._sql("SELECT id FROM books"), [(2,)])
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_authors_link WHERE book=1"), [(0,)]
        )
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_tags_link WHERE book=1"), [(0,)]
        )
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_publishers_link WHERE book=1"), [(0,)]
        )
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_series_link WHERE book=1"), [(0,)]
        )
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_ratings_link WHERE book=1"), [(0,)]
        )
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_languages_link WHERE book=1"), [(0,)]
        )
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_custom_column_1_link WHERE book=1"),
            [(0,)],
        )
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM custom_column_2 WHERE book=1"), [(0,)]
        )
        # ...the dirtied queue entry did not outlive its book...
        self.assertEqual(self._sql("SELECT book FROM metadata_dirtied"), [])
        # ...lone entities pruned, shared ones survive for book 2.
        self.assertEqual(
            self._sql("SELECT name FROM authors ORDER BY id"), [("Shared Author",)]
        )
        self.assertEqual(self._sql("SELECT COUNT(*) FROM tags"), [(0,)])
        self.assertEqual(self._sql("SELECT COUNT(*) FROM publishers"), [(0,)])
        self.assertEqual(self._sql("SELECT COUNT(*) FROM series"), [(0,)])
        self.assertEqual(self._sql("SELECT COUNT(*) FROM ratings"), [(0,)])
        self.assertEqual(self._sql("SELECT COUNT(*) FROM languages"), [(0,)])
        # The Pattern-A value row REMAINS: no trigger purges it on real
        # schemas (fkc_delete_on_* guards the value table, not the links)
        # and upstream's remove leaves it too; set_custom_column's writes
        # prune such orphans instead.
        self.assertEqual(self._sql("SELECT value FROM custom_column_1"), [("Rin",)])

    def test_remove_book_clears_the_fts_queue_for_its_formats(self):
        # The six-lens-audit contract gap: remove_book cleaned
        # metadata_dirtied and annotations_dirtied but never the sidecar's
        # dirtied_formats, while the docstring and API.md claimed the queues
        # are cleaned. Calibre would have re-extracted vanished files.
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?,?,?,?)",
            [(1, "EPUB", 1, "One"), (1, "MOBI", 1, "One"), (2, "EPUB", 1, "Two")],
        )
        conn.commit()
        conn.close()
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            """
        )
        fts.executemany(
            "INSERT INTO dirtied_formats (book, format) VALUES (?, ?)",
            [(1, "EPUB"), (1, "MOBI"), (2, "EPUB")],
        )
        fts.commit()
        fts.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1)
        fts = sqlite3.connect(self.temp_dir + "/full-text-search.db")
        try:
            left = sorted(fts.execute("SELECT book, format FROM dirtied_formats"))
        finally:
            fts.close()
        # The doomed book's entries are gone; the kept book's survive.
        self.assertEqual(left, [(2, "EPUB")])

    def test_remove_book_without_a_sidecar_still_cleans(self):
        # The degrade rule: no sidecar file, no queue to clean, no error.
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1)
        self.assertEqual(self._sql("SELECT id FROM books"), [(2,)])

    def _book_dir(self, book_id, title):
        path = os.path.join(self.temp_dir, f"{title} ({book_id})")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, f"{title} - A.epub"), "w") as f:
            f.write("x")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE books SET path = ? WHERE id = ?", (f"{title} ({book_id})", book_id)
        )
        conn.commit()
        conn.close()
        return path

    def test_delete_files_permanent_removes_the_directory(self):
        book_dir = self._book_dir(1, "Doomed")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1, delete_files="permanent")
        self.assertFalse(os.path.exists(book_dir))
        self.assertEqual(self._sql("SELECT COUNT(*) FROM books"), [(1,)])

    def test_delete_files_trash_moves_into_calthrash(self):
        # Upstream's own trash layout, library-local: the book directory
        # moves whole into .caltrash/b/<id>/ and stays recoverable by hand.
        book_dir = self._book_dir(1, "Doomed")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1, delete_files="trash")
        self.assertFalse(os.path.exists(book_dir))
        trashed = os.path.join(self.temp_dir, ".caltrash", "b", "1")
        self.assertTrue(os.path.isfile(os.path.join(trashed, "Doomed - A.epub")))
        self.assertEqual(self._sql("SELECT COUNT(*) FROM books"), [(1,)])

    def test_delete_files_none_leaves_files_for_the_caller(self):
        book_dir = self._book_dir(1, "Doomed")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1)
        self.assertTrue(os.path.isdir(book_dir))

    def test_delete_files_invalid_mode_raises(self):
        with WritableCalibreDB(self.db_path) as wdb, self.assertRaises(ValueError):
            wdb.remove_book(1, delete_files="yes")

    def test_delete_files_inside_batch_defers_until_commit(self):
        # The removal must land only after the rows COMMIT: a rolled-back
        # pass that deleted files would leave resurrected rows fileless.
        book_dir = self._book_dir(1, "Doomed")
        with (
            self.assertRaises(ValueError),
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
        ):
            wdb.remove_book(1, delete_files="trash")
            wdb.remove_book(999)  # fails the pass
        self.assertTrue(os.path.isdir(book_dir))
        self.assertEqual(self._sql("SELECT COUNT(*) FROM books"), [(2,)])
        with WritableCalibreDB(self.db_path) as wdb, wdb.batch():
            wdb.remove_book(1, delete_files="trash")
        self.assertFalse(os.path.isdir(book_dir))
        self.assertTrue(
            os.path.isdir(os.path.join(self.temp_dir, ".caltrash", "b", "1"))
        )

    def test_remove_book_cleans_the_fk_cascade_tables_the_trigger_misses(self):
        # The audit's HIGH (claim-verified): books_pages_link and
        # book_storage carry ON DELETE CASCADE FKs that upstream's
        # PRAGMA foreign_keys=ON fires but this write connection does not
        # engage, and books_delete_trg covers neither. The stranded pages
        # row (its book column is the PRIMARY KEY) used to make a later
        # move_book_from_trash of the same id abort with IntegrityError.
        # The fixture's create trigger already seeded the pages row (the
        # real schema's shape: every book carries one automatically).
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_pages_link WHERE book = 1"),
            [(1,)],
        )
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1)
        # Book 2's own auto-seeded row legitimately remains; book 1's is gone.
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_pages_link WHERE book = 1"),
            [(0,)],
        )

    def test_remove_then_move_back_from_trash_round_trips(self):
        # The end-to-end shape the stranding broke: trash a book with a
        # pages row, restore it, and the resurrection must not hit the
        # stranded PK.
        book_dir = self._book_dir(1, "Doomed")
        # Calibre's own backup thread writes this sidecar; move_book_from_trash
        # refuses entries without one.
        with open(os.path.join(book_dir, "metadata.opf"), "w") as f:
            f.write(
                "<?xml version='1.0' encoding='utf-8'?>"
                "<package xmlns='http://www.idpf.org/2007/opf' version='2.0' unique-identifier='id'>"
                "<metadata/><guide/></package>"
            )
        # The create trigger's auto-seeded pages row is the strander.
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM books_pages_link WHERE book = 1"),
            [(1,)],
        )
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1, delete_files="trash")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(1)
        # Book 2 was never removed. The fresh sidecar replaces the stale, empty OPF.
        self.assertEqual(self._sql("SELECT COUNT(*) FROM books"), [(2,)])
        self.assertEqual(self._sql("SELECT id FROM books ORDER BY id"), [(1,), (2,)])
        self.assertTrue(Path(self.temp_dir, "Shared Author", "Doomed (1)").is_dir())
        self.assertFalse(os.path.isdir(book_dir))

    def test_remove_book_is_irreversible_second_call_raises(self):
        # Irreversible: the second call sees a book that is not there.
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(1)
            with self.assertRaises(ValueError):
                wdb.remove_book(1)

    def test_remove_book_failure_inside_batch_rolls_back(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
            wdb.batch(),
        ):
            wdb.remove_book(2)  # would prune Shared Author's second link
            wdb.remove_book(999)  # unknown book fails the pass
        self.assertEqual(self._sql("SELECT id FROM books ORDER BY id"), [(1,), (2,)])
        self.assertEqual(
            self._sql("SELECT name FROM authors ORDER BY name"),
            [("Lone Author",), ("Shared Author",)],
        )


class _WriteSideTests:
    """The phase-6 expansion tests; composed into TestWriteSideExpansion
    so they run exactly once against the plain fixture."""

    def test_set_authors_relinks_and_recomputes_author_sort(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_authors(1, ["Ann Leckie", "Zed A. Writer"]))
        conn = sqlite3.connect(self.db_path)
        names = [
            r[0]
            for r in conn.execute(
                "SELECT a.name FROM books_authors_link l JOIN authors a "
                "ON a.id=l.author WHERE l.book=1 ORDER BY l.id"
            )
        ]
        asort = conn.execute("SELECT author_sort FROM books WHERE id=1").fetchone()[0]
        newsort = conn.execute(
            "SELECT sort FROM authors WHERE name='Ann Leckie'"
        ).fetchone()[0]
        others = conn.execute(
            "SELECT COUNT(*) FROM books_authors_link WHERE book=2"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(names, ["Ann Leckie", "Zed A. Writer"])
        # 1.26: new authors follow upstream's creation path -- flipped sort,
        # comma stored as the legacy pipe in the name column.
        self.assertEqual(asort, "Leckie, Ann & Writer, Zed A.")
        self.assertEqual(newsort, "Leckie, Ann")
        self.assertEqual(
            self._sql2("SELECT name FROM authors WHERE name LIKE 'Ann%'"),
            [("Ann Leckie",)],
        )
        self.assertEqual(others, 1)  # shared author survives for book 2

    def test_set_authors_noop_returns_false(self):
        with self._wdb() as wdb:
            self.assertFalse(wdb.set_authors(1, ["Zed A. Writer"]))

    def test_set_authors_empty_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_authors(1, [])

    def test_set_series_and_clear(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_series(1, "Imperial Radch", 3))
            self.assertFalse(wdb.set_series(1, "Imperial Radch", 3))
            self.assertTrue(wdb.set_series(1, "Imperial Radch", 4))
            self.assertTrue(wdb.set_series(1, None))
        conn = sqlite3.connect(self.db_path)
        idx = conn.execute("SELECT series_index FROM books WHERE id=1").fetchone()[0]
        count = conn.execute("SELECT COUNT(*) FROM series").fetchone()[0]
        conn.close()
        self.assertEqual(idx, 1.0)  # the no-series value, never NULL
        self.assertEqual(count, 0)  # orphaned series pruned

    def test_set_publisher_roundtrip(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_publisher(1, "Orbit"))
            # 1.28 (issue #6): a case-different spelling re-cases the shared
            # row (upstream allow_case_change=True), it is not a no-op.
            self.assertTrue(wdb.set_publisher(1, "orbit"))
            self.assertFalse(wdb.set_publisher(1, "orbit"))
            self.assertEqual(self._sql2("SELECT name FROM publishers"), [("orbit",)])
            self.assertTrue(wdb.set_publisher(1, None))
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM publishers"), [(0,)]
        )  # orphan pruned

    def test_set_series_and_publisher_empty_strings_clear(self):
        # 1.29.2 (issue #15): upstream's single_text adapter turns an
        # empty/whitespace-only value into None -- clearing the link, never
        # INSERTing a ghost entity row with an empty name.
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_series(1, "Imperial Radch", 2))
            self.assertTrue(wdb.set_publisher(1, "Orbit"))
            self.assertTrue(wdb.set_series(1, "  "))
            self.assertTrue(wdb.set_publisher(1, ""))
            self.assertFalse(wdb.set_series(1, None))  # already cleared
            self.assertFalse(wdb.set_publisher(1, " \t "))  # already cleared
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM series"), [(0,)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM publishers"), [(0,)])
        self.assertEqual(
            self._sql2("SELECT series_index FROM books WHERE id=1"), [(1.0,)]
        )

    def test_set_series_and_publisher_collapse_whitespace_runs(self):
        # The same adapter's normalize half (upstream normalize_whitespace):
        # interior breaking-whitespace runs collapse; the non-breaking
        # spaces are preserved.
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_series(1, "Imperial \t Radch"))
            self.assertTrue(wdb.set_publisher(1, "Daw \n Books"))
        self.assertEqual(self._sql2("SELECT name FROM series"), [("Imperial Radch",)])
        self.assertEqual(self._sql2("SELECT name FROM publishers"), [("Daw Books",)])
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_publisher(1, "Daw\u00a0Books"))
        self.assertEqual(self._sql2("SELECT name FROM publishers"), [("Daw\xa0Books",)])

    def test_set_rating_dedups_unique_rows(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_rating(1, 4))
            self.assertTrue(wdb.set_rating(2, 4))  # same stars -> same row
            self.assertFalse(wdb.set_rating(2, 4))
            self.assertTrue(wdb.set_rating(1, None))
        self.assertEqual(self._sql2("SELECT rating FROM ratings"), [(8,)])

    def test_invalid_ratings_preserve_existing_rating(self):
        with self._wdb() as wdb:
            wdb.set_rating(1, 3)
            for stars in (-0.2, 5.2, float("nan"), float("inf")):
                with self.subTest(stars=stars), self.assertRaises(ValueError):
                    wdb.set_rating(1, stars)
        self.assertEqual(self._sql2("SELECT rating FROM ratings"), [(6,)])

    def test_series_indices_must_be_finite(self):
        with self._wdb() as wdb:
            wdb.set_series(1, "Saga", 2)
            for index in (float("nan"), float("inf")):
                with self.subTest(index=index):
                    with self.assertRaises(ValueError):
                        wdb.set_series(1, "Another Saga", index)
                    with self.assertRaises(ValueError):
                        wdb.set_series_index(1, index)
        self.assertEqual(self._sql2("SELECT name FROM series"), [("Saga",)])

    def test_identifier_set_rejects_invalid_mapping_atomically(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_identifiers(1, {"isbn": "1234567890", "": "empty type"})
        self.assertEqual(self._sql2("SELECT type, val FROM identifiers"), [])

    def test_removing_books_without_a_custom_columns_table(self):
        with self._wdb() as wdb:
            wdb.conn.execute("DROP TABLE custom_columns")
            wdb.remove_book(1)
        self.assertEqual(self._sql2("SELECT id FROM books WHERE id = 1"), [])

    def test_set_rating_out_of_range_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_rating(1, 9.5)

    def test_set_languages_canonicalizes_names(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_languages(1, ["English", "fre"]))
        codes = self._sql2(
            "SELECT l.lang_code FROM books_languages_link bl "
            "JOIN languages l ON l.id=bl.lang_code WHERE bl.book=1 "
            "ORDER BY bl.item_order"
        )
        self.assertEqual(codes, [("eng",), ("fre",)])

    def test_set_languages_writes_item_order(self):
        # Calibre orders a book's languages by item_order; the writer used
        # to leave every row at 0 and hand ordering to the tiebreaker.
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_languages(1, ["English", "fre"]))
            self.assertTrue(wdb.set_languages(1, ["fre", "English"]))  # reorder
        self.assertEqual(
            self._sql2(
                "SELECT l.lang_code, bl.item_order FROM books_languages_link bl "
                "JOIN languages l ON l.id=bl.lang_code WHERE bl.book=1 "
                "ORDER BY bl.item_order"
            ),
            [("fre", 0), ("eng", 1)],
        )

    def test_set_languages_compares_the_stored_item_order(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_languages(1, ["eng", "fre"]))
            wdb.conn.execute(
                "UPDATE books_languages_link SET item_order = 1 - item_order WHERE book = 1"
            )
            wdb.conn.execute("DELETE FROM metadata_dirtied WHERE book = 1")
            wdb.conn.commit()

            with CalibreDB(self.db_path) as db:
                self.assertEqual(db.get_book(1)["languages"], ["fre", "eng"])

            self.assertTrue(wdb.set_languages(1, ["eng", "fre"]))
            self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])
            with CalibreDB(self.db_path) as db:
                self.assertEqual(db.get_book(1)["languages"], ["eng", "fre"])

            wdb.conn.execute("DELETE FROM metadata_dirtied WHERE book = 1")
            wdb.conn.commit()
            self.assertFalse(wdb.set_languages(1, ["eng", "fre"]))
            self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [])

    def test_set_languages_falls_back_to_link_ids_without_item_order(self):
        with self._wdb() as wdb:
            wdb.conn.execute("ALTER TABLE books_languages_link DROP COLUMN item_order")
            wdb.conn.commit()

            self.assertTrue(wdb.set_languages(1, ["eng", "fre"]))
            self.assertFalse(wdb.set_languages(1, ["eng", "fre"]))
            self.assertTrue(wdb.set_languages(1, ["fre", "eng"]))
            with CalibreDB(self.db_path) as db:
                self.assertEqual(db.get_book(1)["languages"], ["fre", "eng"])

    def test_set_comments_upsert_and_clear(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_comments(1, "<p>Wise words.</p>"))
            self.assertFalse(wdb.set_comments(1, "<p>Wise words.</p>"))
            self.assertTrue(wdb.set_comments(1, "<p>Changed.</p>"))
            self.assertTrue(wdb.set_comments(1, None))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM comments"), [(0,)])

    def test_set_custom_column_enumeration_validated(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#status", "Read"))
            self.assertFalse(wdb.set_custom_column(1, "#status", "Read"))
            with self.assertRaises(ValueError):
                wdb.set_custom_column(1, "#status", "Not In Enum")

    def test_set_custom_column_bool_tristate(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#liked", True))
            self.assertTrue(wdb.set_custom_column(1, "#liked", False))
            self.assertTrue(wdb.set_custom_column(1, "#liked", None))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM custom_column_2"), [(0,)])

    def test_set_custom_column_not_editable_raises(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE custom_columns SET editable=0 WHERE label='status'")
        conn.commit()
        conn.close()
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_custom_column(1, "#status", "Read")

    # The hardening tests seed their own columns in-test (rather than in
    # setUp) so the TestWriteSideExpansion subclasses that re-run these
    # methods against other schemas stay valid.

    def _add_rating_column(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_column_4 (
                id INTEGER PRIMARY KEY, value INTEGER UNIQUE, link TEXT DEFAULT ''
            );
            CREATE TABLE books_custom_column_4_link (
                book INTEGER, value INTEGER, UNIQUE(book, value)
            );
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES
                (4,'myrat','My Rat','rating',1,'{}',0,1);
            """
        )
        conn.commit()
        conn.close()

    def _add_datetime_column(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_column_5 (
                id INTEGER PRIMARY KEY, book INTEGER UNIQUE, value TIMESTAMP
            );
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES
                (5,'when','When','datetime',1,'{}',0,0);
            """
        )
        conn.commit()
        conn.close()

    def test_custom_rating_column_takes_stars_and_purges_zero(self):
        # The stored scale is Calibre's internal 0-10 (4 stars = 8), shared
        # across books via UNIQUE(value); 0 stars means unrated, matching
        # Calibre's purge of 0-rating rows. Raw values used to land as-is.
        self._add_rating_column()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#myrat", 4))
            self.assertTrue(wdb.set_custom_column(2, "#myrat", 4))  # shares row
            self.assertFalse(wdb.set_custom_column(2, "#myrat", 4))
            with self.assertRaises(ValueError):
                wdb.set_custom_column(1, "#myrat", 5.5)
            with self.assertRaises(ValueError):
                wdb.set_custom_column(1, "#myrat", -1)
        self.assertEqual(self._sql2("SELECT value FROM custom_column_4"), [(8,)])
        self.assertEqual(
            self._sql2("SELECT book FROM books_custom_column_4_link ORDER BY book"),
            [(1,), (2,)],
        )
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#myrat", 0))  # clear
            self.assertFalse(wdb.set_custom_column(1, "#myrat", 0))
        # Book 2's link (and its shared value row) survive.
        self.assertEqual(
            self._sql2("SELECT book FROM books_custom_column_4_link"), [(2,)]
        )

    def test_custom_datetime_column_normalizes_like_set_pubdate(self):
        # Datetime columns store the same ISO-in-UTC TEXT set_pubdate
        # writes; a naive datetime used to land as str() without an offset.
        self._add_datetime_column()
        with self._wdb() as wdb:
            # A naive spelling is taken as UTC, exactly like set_pubdate.
            self.assertTrue(wdb.set_custom_column(1, "#when", "2014-03-01T12:30:00"))
            self.assertTrue(
                wdb.set_custom_column(2, "#when", datetime(1991, 10, 1, tzinfo=UTC))
            )
        self.assertEqual(
            self._sql2("SELECT book, value FROM custom_column_5 ORDER BY book"),
            [
                (1, "2014-03-01 12:30:00+00:00"),
                (2, "1991-10-01 00:00:00+00:00"),
            ],
        )

    def _add_single_text_column(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_column_6 (
                id INTEGER PRIMARY KEY, value TEXT UNIQUE NOT NULL, link TEXT DEFAULT ''
            );
            CREATE TABLE books_custom_column_6_link (
                book INTEGER, value INTEGER, UNIQUE(book, value)
            );
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES
                (6,'shelf','Shelf','text',1,'{}',0,1);
            """
        )
        conn.commit()
        conn.close()

    def _add_series_column(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_column_7 (
                id INTEGER PRIMARY KEY, value TEXT UNIQUE NOT NULL, link TEXT DEFAULT ''
            );
            CREATE TABLE books_custom_column_7_link (
                book INTEGER, value INTEGER, extra REAL, UNIQUE(book, value)
            );
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES
                (7,'myseries','My Series','series',1,'{}',0,1);
            """
        )
        conn.commit()
        conn.close()

    def test_single_text_column_collapses_whitespace(self):
        # Calibre 9.16's single_text adapter (upstream db/write.py) collapses
        # whitespace runs and reduces a whitespace-only value to None, which
        # clears; cquarry used to store the caller's bytes verbatim.
        self._add_single_text_column()
        with self._wdb() as wdb:
            self.assertTrue(
                wdb.set_custom_column(1, "#shelf", "  Hovering\r\n over   the\tTower  ")
            )
            # A messier spelling of the stored value is an honest no-op.
            self.assertFalse(
                wdb.set_custom_column(1, "#shelf", "Hovering over the Tower")
            )
        self.assertEqual(
            self._sql2("SELECT value FROM custom_column_6"),
            [("Hovering over the Tower",)],
        )
        with self._wdb() as wdb:
            # "Doe, John" stays one value; single interior spaces survive.
            self.assertTrue(wdb.set_custom_column(1, "#shelf", "Doe,  John"))
            self.assertTrue(wdb.set_custom_column(1, "#shelf", "   \n  "))  # clear
            self.assertFalse(wdb.set_custom_column(1, "#shelf", "\t"))  # already clear
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM custom_column_6"), [(0,)])
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM books_custom_column_6_link"), [(0,)]
        )

    def test_series_column_value_collapses_whitespace(self):
        self._add_series_column()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#myseries", "The  First   Cycle"))
        self.assertEqual(
            self._sql2("SELECT value FROM custom_column_7"), [("The First Cycle",)]
        )
        # The series-index seeding rides the same write, untouched.
        self.assertEqual(
            self._sql2("SELECT book, extra FROM books_custom_column_7_link"),
            [(1, 1.0)],
        )

    def test_single_text_preserves_non_breaking_spaces(self):
        # Calibre 9.17 reverted 9.16's plain str.split() collapse: the three
        # non-breaking spaces survive interior runs, ends still strip.
        self._add_single_text_column()
        with self._wdb() as wdb:
            self.assertTrue(
                wdb.set_custom_column(
                    1, "#shelf", "  Hovering\r\n over\xa0 the\tTower  "
                )
            )
        self.assertEqual(
            self._sql2("SELECT value FROM custom_column_6"),
            [("Hovering over\xa0 the Tower",)],
        )
        with self._wdb() as wdb:
            # Figure space and narrow no-break space survive too; a trailing
            # NBSP is end whitespace and strips away.
            self.assertTrue(wdb.set_custom_column(1, "#shelf", "A\u2007B\u202fC\xa0"))
        self.assertEqual(
            self._sql2("SELECT value FROM custom_column_6"), [("A\u2007B\u202fC",)]
        )

    def test_enumeration_non_breaking_space_normalizes_before_validating(self):
        # Adapt-before-validate with 9.17's NBSP preservation: breaking
        # whitespace normalizes onto the listed value, but an NBSP spelling
        # matches no listed value and still raises.
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#status", "  To   Read "))
            with self.assertRaises(ValueError):
                wdb.set_custom_column(1, "#status", "To\xa0 Read")

    def test_multi_valued_items_preserve_non_breaking_spaces(self):
        self._add_multi_text_column()
        with self._wdb() as wdb:
            self.assertTrue(
                wdb.set_custom_column(1, "#crowd", ["Beta\xa0 Readers", "  Rin  "])
            )
        values = sorted(v for (v,) in self._sql2("SELECT value FROM custom_column_8"))
        self.assertEqual(values, ["Beta\xa0 Readers", "Rin"])
        # An end-NBSP spelling of an existing value collapses onto it and
        # dedupes away (both write verbs normalize identically).
        with self._wdb() as wdb:
            self.assertEqual(
                wdb.add_custom_column_values(1, "#crowd", ["Beta\xa0 Readers "]), 0
            )

    def test_enumeration_value_collapses_whitespace(self):
        # Enumeration rides the same single_text adapter upstream, adapted
        # BEFORE validation: a double-spaced spelling of a listed value
        # normalizes and passes, a whitespace-only value clears (None).
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#status", "  To   Read "))
            self.assertFalse(wdb.set_custom_column(1, "#status", "To Read"))  # no-op
        self.assertEqual(
            self._sql2("SELECT value FROM custom_column_1"), [("To Read",)]
        )
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#status", "   \n"))  # clear
            self.assertFalse(wdb.set_custom_column(1, "#status", " "))  # already clear
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM custom_column_1"), [(0,)])

    def _add_multi_text_column(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_column_8 (
                id INTEGER PRIMARY KEY, value TEXT UNIQUE NOT NULL, link TEXT DEFAULT ''
            );
            CREATE TABLE books_custom_column_8_link (
                book INTEGER, value INTEGER, UNIQUE(book, value)
            );
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES
                (8,'crowd','Crowd','text',1,'{}',1,1);
            """
        )
        conn.commit()
        conn.close()

    def test_multi_valued_column_items_collapse_whitespace(self):
        # Upstream's multiple_text adapter has always collapsed each item;
        # cquarry stripped only until 1.26.2. The bare string stays ONE
        # value, collapsed, never comma-split; set_custom_column is
        # replace-only, so the final bare-string pass replaces the list.
        self._add_multi_text_column()
        with self._wdb() as wdb:
            self.assertTrue(
                wdb.set_custom_column(
                    1, "#crowd", ["  Influencer\r\n Kings ", "Beta   Readers"]
                )
            )
            self.assertFalse(
                wdb.set_custom_column(
                    1, "#crowd", ["  Influencer\r\n Kings ", "Beta\tReaders "]
                )
            )  # honest no-op: messy spellings collapse to the stored order
        self.assertEqual(
            sorted(v for (v,) in self._sql2("SELECT value FROM custom_column_8")),
            ["Beta Readers", "Influencer Kings"],
        )
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#crowd", "Doe,  John"))
        self.assertEqual(
            self._sql2("SELECT value FROM custom_column_8"), [("Doe, John",)]
        )
        # The replaced list's value rows pruned with their links.
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM custom_column_8"), [(1,)])

    def test_add_custom_column_values_collapses_whitespace(self):
        self._add_multi_text_column()
        with self._wdb() as wdb:
            self.assertEqual(wdb.add_custom_column_values(1, "#crowd", ["  Rin  "]), 1)
            # A messy spelling of an existing value collapses to it and
            # dedupes away.
            self.assertEqual(wdb.add_custom_column_values(1, "#crowd", ["Rin   "]), 0)
        self.assertEqual(self._sql2("SELECT value FROM custom_column_8"), [("Rin",)])

    def test_custom_column_unknown_datatype_raises(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_column_6 (
                id INTEGER PRIMARY KEY, book INTEGER UNIQUE, value TEXT
            );
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES
                (6,'weird','Weird','weird',1,'{}',0,0);
            """
        )
        conn.commit()
        conn.close()
        # Unknown datatypes used to be silently accepted and stringified.
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_custom_column(1, "#weird", "anything")

    def test_custom_enumeration_empty_values_rejects_everything(self):
        # An enumeration whose enum_values is empty accepts nothing; the
        # validation used to be skipped entirely for that shape (upstream
        # silently drops the write instead, which is no better).
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_column_6 (
                id INTEGER PRIMARY KEY, value TEXT UNIQUE, link TEXT DEFAULT ''
            );
            CREATE TABLE books_custom_column_6_link (
                book INTEGER, value INTEGER, UNIQUE(book, value)
            );
            INSERT INTO custom_columns (id, label, name, datatype, editable, display, is_multiple, normalized) VALUES
                (6,'gap','Gap','enumeration',1,'{}',0,1);
            """
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_custom_column(1, "#gap", "Read")

    def test_none_entries_are_skipped_not_stringified(self):
        # A None inside a value list used to become the literal string
        # 'None' in both the replace and the append path.
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#audience", ["Rin", None]))
            self.assertEqual(
                wdb.add_custom_column_values(1, "#audience", ["Brandon", None]), 1
            )
        self.assertEqual(
            self._sql2(
                "SELECT c.value FROM books_custom_column_3_link l "
                "JOIN custom_column_3 c ON c.id = l.value WHERE l.book = 1 "
                "ORDER BY c.id"
            ),
            [("Rin",), ("Brandon",)],
        )
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM custom_column_3 WHERE value = 'None'"),
            [(0,)],
        )

    def test_bare_string_is_one_value_not_a_comma_split(self):
        # "Doe, John" used to round-trip as two phantom values: the write
        # side comma-split bare strings and the read side comma-joined and
        # re-split. A bare string is now exactly one stored value; lists
        # carry multiple values.
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "#audience", "Doe, John"))
        self.assertEqual(
            self._sql2("SELECT value FROM custom_column_3"), [("Doe, John",)]
        )
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM books_custom_column_3_link"), [(1,)]
        )

    def test_add_format_negative_size_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.add_format(1, "EPUB", "oldtitle", -1)

    def test_set_rating_zero_is_unrated_not_a_zero_row(self):
        # Calibre maps 0 to unrated (no row); a 0-rating link used to land
        # and show up as a spurious Tag Browser entry.
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_rating(1, 4))
            self.assertTrue(wdb.set_rating(1, 0))  # clears
            self.assertFalse(wdb.set_rating(1, 0))  # already unrated
            self.assertFalse(wdb.set_rating(2, 0))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM ratings"), [(0,)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_ratings_link"), [(0,)])

    def test_set_format_replaces_in_one_transaction(self):
        # The bindery install_format composition, promoted: remove+add of a
        # format row with no window where the book has no data row.
        with self._wdb() as wdb:
            self.assertTrue(wdb.add_format(1, "EPUB", "oldtitle", 1024))
            self.assertTrue(wdb.set_format(1, "EPUB", "newtitle", 2048))
            self.assertFalse(wdb.set_format(1, "EPUB", "newtitle", 2048))
            self.assertTrue(wdb.set_format(1, "epub", "NewTitle", 4096))
            with self.assertRaises(ValueError):
                wdb.set_format(1, "EPUB", "x", -5)
        self.assertEqual(
            self._sql2(
                "SELECT format, name, uncompressed_size FROM data WHERE book = 1"
            ),
            [("EPUB", "NewTitle", 4096)],
        )
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_add_remove_format_and_has_cover(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.add_format(1, "EPUB", "oldtitle", 2048))
            with self.assertRaises(ValueError):
                wdb.add_format(1, "epub", "dupe", 1)  # case-insensitive clash
            self.assertTrue(wdb.remove_format(1, "EPUB"))
            self.assertFalse(wdb.remove_format(1, "EPUB"))
            self.assertTrue(wdb.set_has_cover(1, True))
            self.assertFalse(wdb.set_has_cover(1, True))
            self.assertTrue(wdb.set_has_cover(1, False))

    def test_format_name_carrying_extension_raises(self):
        # Issue #9, live case 11305: set_format(1, "EPUB", "<stem>.epub")
        # stored the double-extended row, so reconcile-style readers built
        # "<stem>.epub.epub" and reported the book unreadable. data.name is
        # the stem; both row setters refuse the format's own extension.
        with self._wdb() as wdb:
            with self.assertRaises(ValueError):
                wdb.add_format(1, "EPUB", "oldtitle.epub", 1024)
            with self.assertRaises(ValueError):
                wdb.set_format(1, "EPUB", "OldTitle - Author.epub", 1024)
            with self.assertRaises(ValueError):
                wdb.set_format(1, "epub", "oldtitle.EPUB", 1024)
            # A dotted stem that is not the format's extension stays legal.
            self.assertTrue(wdb.add_format(1, "EPUB", "Anon.2023", 1024))
            # ORIGINAL_<FMT> rows refuse their own .original_<ext> spelling.
            with self.assertRaises(ValueError):
                wdb.add_format(1, "ORIGINAL_EPUB", "oldtitle.original_epub", 1)
            self.assertTrue(wdb.add_format(1, "ORIGINAL_EPUB", "Anon.2023", 1))
        self.assertEqual(
            self._sql2("SELECT format, name FROM data WHERE book = 1 ORDER BY format"),
            [("EPUB", "Anon.2023"), ("ORIGINAL_EPUB", "Anon.2023")],
        )


class TestWriteSideExpansion(_WriteSideFixture, _WriteSideTests, unittest.TestCase):
    """The phase-6 expansion tests, run once against the plain fixture."""


class TestBatchContext(_WriteSideFixture, unittest.TestCase):
    """batch() defers every setter's commit: one transaction per curation pass.

    The 2026-08-27 phase-3 import committed ~45 mutations as 45 separate
    transactions; a crash mid-pass left a half-curated batch. A batch makes
    the whole pass atomic while every setter keeps its signature.
    """

    def test_batch_commits_once_on_success(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.add_tag(1, "Audited")
            wdb.update_title(1, "New Name")
        self.assertEqual(
            self._sql2("SELECT title FROM books WHERE id=1"), [("New Name",)]
        )
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(1,)])
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_batch_rolls_back_everything_on_failure(self):
        with self._wdb() as wdb, self.assertRaises(ValueError), wdb.batch():
            wdb.add_tag(1, "Audited")
            wdb.update_title(2, "Renamed")
            wdb.add_tag(999, "Never")  # unknown book raises mid-batch
        self.assertEqual(self._sql2("SELECT title FROM books WHERE id=2"), [("Other",)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(0,)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])

    def test_nested_batches_join_one_transaction(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.add_tag(1, "A")
            with wdb.batch():
                wdb.add_tag(1, "B")
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(2,)])

    def test_inner_failure_caught_by_outer_still_rolls_back(self):
        # An inner batch's exception, caught by the outer block, used to be
        # swallowed into a commit (the local ok flag only saw the outer's
        # clean yield). The poisoned flag makes the failure stick: the whole
        # pass rolls back, including writes made before and after the inner
        # segment, because that segment's partial writes are still pending.
        with self._wdb() as wdb, wdb.batch():
            wdb.add_tag(1, "Keep")
            try:
                with wdb.batch():
                    wdb.add_tag(1, "Temp")
                    raise ValueError("inner gave up")
            except ValueError:
                pass
            wdb.update_title(1, "Renamed")  # must not survive the outer exit
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(0,)])
        self.assertEqual(
            self._sql2("SELECT title FROM books WHERE id=1"), [("Old Title",)]
        )
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])

    def test_batch_recovers_after_a_rolled_back_pass(self):
        # The poisoned flag clears at the outermost exit: the NEXT batch on
        # the same handle commits normally.
        with self._wdb() as wdb:
            with wdb.batch():
                try:
                    with wdb.batch():
                        raise ValueError("poison once")
                except ValueError:
                    pass
            with wdb.batch():
                wdb.add_tag(1, "Fine")
        self.assertEqual(self._sql2("SELECT name FROM tags ORDER BY id"), [("Fine",)])

    def test_setter_outside_batch_unchanged(self):
        # The commit boundary only moves inside batch(); bare calls commit
        # per method exactly as before (update_title returns None by design).
        with self._wdb() as wdb:
            self.assertTrue(wdb.add_tag(1, "Solo"))
            wdb.update_title(1, "Solo Title")
        self.assertEqual(
            self._sql2("SELECT title FROM books WHERE id=1"), [("Solo Title",)]
        )
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(1,)])

    def test_transaction_alias_is_batch(self):
        # Pre-1.7.0 call shape (the name a 2026-08-29 phase-3 import reached
        # for). Identity at the API level; the failure twin below still
        # exercises the alias end to end.
        with self._wdb() as wdb, self.assertWarnsRegex(DeprecationWarning, "Use batch"):
            self.assertIs(type(wdb.transaction()), type(wdb.batch()))

    def test_transaction_alias_rolls_back_on_failure(self):
        with (
            self._wdb() as wdb,
            self.assertWarns(DeprecationWarning),
            self.assertRaises(ValueError),
            wdb.transaction(),
        ):
            wdb.add_tag(1, "Audited")
            wdb.add_tag(999, "Never")  # unknown book raises mid-batch
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(0,)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])


class TestBatchSetComments(_WriteSideFixture, unittest.TestCase):
    """set_comments' changed flag stays honest inside a batch, in every
    ordering.

    Pinned by the 2026-09-26 ninth-wave incident: a curation script
    reported ``set_comments`` returning False inside its batch and the
    report was filed against the setter. The actual cause was the
    caller's own loop-variable rebinding (a ``for b in SERIES_CLEAR:``
    nested inside ``for b in IDS:`` re-called ``set_comments`` on one
    already-written book 24 times); an exhaustive ordering fuzz (2,914
    scenarios) found no setter defect. These tests enforce the
    exoneration so a real regression cannot hide behind the anecdote.
    """

    def _store_comment(self, text, book_id=1):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO comments (book, text) VALUES (?, ?)", (book_id, text)
            )
            conn.commit()
        finally:
            conn.close()

    def test_in_batch_set_comments_lands_and_returns_true(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.add_tag(1, "Curated")
            wdb.set_pubdate(1, "1902-01-01")
            self.assertTrue(wdb.set_comments(1, "<p>House voice.</p>"))
        self.assertEqual(
            self._sql2("SELECT text FROM comments WHERE book=1"),
            [("<p>House voice.</p>",)],
        )

    def test_series_clear_then_set_comments_in_one_batch(self):
        # The exact ordering the incident blamed: the clear runs first,
        # the comment still writes and reports changed.
        self.assertTrue(self._sql2("SELECT COUNT(*) FROM series") == [(0,)])
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_series(1, "Invented Series"))
        with self._wdb() as wdb, wdb.batch():
            self.assertTrue(wdb.set_series(1, None))
            self.assertTrue(wdb.set_comments(1, "<p>After the clear.</p>"))
        self.assertEqual(
            self._sql2("SELECT text FROM comments WHERE book=1"),
            [("<p>After the clear.</p>",)],
        )

    def test_unchanged_comment_returns_false_in_batch(self):
        self._store_comment("<p>Already stored.</p>")
        with self._wdb() as wdb, wdb.batch():
            self.assertFalse(wdb.set_comments(1, "<p>Already stored.</p>"))
        self.assertEqual(
            self._sql2("SELECT text FROM comments WHERE book=1"),
            [("<p>Already stored.</p>",)],
        )

    def test_repeat_call_in_batch_is_true_then_honest_false(self):
        # The incident's misread shape: a loop that calls the setter twice
        # on the same book sees True once, then False for the repeats --
        # that False is already-so, not a dropped write.
        with self._wdb() as wdb, wdb.batch():
            self.assertTrue(wdb.set_comments(1, "<p>Once.</p>"))
            self.assertFalse(wdb.set_comments(1, "<p>Once.</p>"))
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM comments WHERE book=1"), [(1,)]
        )

    def test_rolled_back_batch_then_fresh_handle_rerun_lands(self):
        # A rolled-back earlier batch must not poison a later pass: the
        # rerun (fresh handle, the fresh-process shape) writes and reports
        # changed.
        self._store_comment("<p>Survives the rollback.</p>")
        with (
            self._wdb() as wdb,
            self.assertRaises(RuntimeError),
            wdb.batch(),
        ):
            self.assertTrue(wdb.set_comments(1, "<p>Lost.</p>"))
            raise RuntimeError("boom")
        self.assertEqual(
            self._sql2("SELECT text FROM comments WHERE book=1"),
            [("<p>Survives the rollback.</p>",)],
        )
        with WritableCalibreDB(self.db_path) as wdb, wdb.batch():
            self.assertTrue(wdb.set_comments(1, "<p>Lands now.</p>"))
        self.assertEqual(
            self._sql2("SELECT text FROM comments WHERE book=1"),
            [("<p>Lands now.</p>",)],
        )


class TestSetWriteConveniences(_WriteSideFixture, unittest.TestCase):
    """Phase-11 set-write conveniences: clear_tags, add_custom_column_values,
    clear_rating. The link-table fixture carries UNIQUE(book, value), the
    shape CalibreQuarry's set-write tests will mirror."""

    def _audience(self, book=1):
        return self._sql2(
            "SELECT c.value FROM books_custom_column_3_link l "
            "JOIN custom_column_3 c ON c.id=l.value WHERE l.book=? "
            "ORDER BY c.id",
            (book,),
        )

    def test_clear_tags_returns_count_and_prunes_orphans(self):
        with self._wdb() as wdb:
            wdb.add_tag(1, "Fic")
            wdb.add_tag(1, "Audited")
            wdb.add_tag(2, "Fic")  # shared: survives book 1's clear
            self.assertEqual(wdb.clear_tags(1), 2)
            self.assertEqual(wdb.clear_tags(1), 0)  # honest no-op
        self.assertEqual(self._sql2("SELECT name FROM tags"), [("Fic",)])
        self.assertEqual(self._sql2("SELECT tag FROM books_tags_link WHERE book=1"), [])

    def test_clear_tags_touches_book_and_queues_only_on_change(self):
        with self._wdb() as wdb:
            wdb.add_tag(1, "Fic")
            before = self._sql2("SELECT last_modified FROM books WHERE id=1")[0][0]
            self.assertEqual(wdb.clear_tags(1), 1)
            after = self._sql2("SELECT last_modified FROM books WHERE id=1")[0][0]
            self.assertNotEqual(after, before)
            wdb.clear_tags(2)  # untagged already: nothing queued
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_clear_tags_unknown_book_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.clear_tags(999)

    def test_add_custom_column_values_appends_beside_existing(self):
        # The motivating case: #audience "Rin" already set, "Brandon" joins.
        with self._wdb() as wdb:
            wdb.set_custom_column(1, "#audience", "Rin")
            self.assertEqual(
                wdb.add_custom_column_values(1, "#audience", ["Brandon"]), 1
            )
            # Re-appending a value the book already carries is a no-op.
            self.assertEqual(
                wdb.add_custom_column_values(1, "#audience", ["Brandon"]), 0
            )
        self.assertEqual(self._audience(), [("Rin",), ("Brandon",)])

    def test_add_custom_column_values_dedupes_and_counts_honestly(self):
        with self._wdb() as wdb:
            self.assertEqual(
                wdb.add_custom_column_values(1, "#audience", ["Rin", "Rin", "Brandon"]),
                2,
            )
            # One already present, one genuinely new.
            self.assertEqual(
                wdb.add_custom_column_values(1, "#audience", ["Brandon", "New"]), 1
            )
            # A second book shares the value row instead of duplicating it:
            # the count stays at three and UNIQUE(value) holds.
            self.assertEqual(wdb.add_custom_column_values(2, "#audience", ["Rin"]), 1)
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM custom_column_3"), [(3,)])
        self.assertEqual(self._audience(2), [("Rin",)])

    def test_add_custom_column_values_rejects_replace_only_surfaces(self):
        with self._wdb() as wdb:
            # Single-valued (enumeration) and direct-storage (bool) columns
            # have a value to replace, not a set to append to.
            with self.assertRaises(ValueError):
                wdb.add_custom_column_values(1, "#status", ["Read"])
            with self.assertRaises(ValueError):
                wdb.add_custom_column_values(1, "#liked", ["Yes"])
            # A bare string is ambiguous for an append (wrong type, not a
            # bad value).
            with self.assertRaises(TypeError):
                wdb.add_custom_column_values(1, "#audience", "Brandon")
            with self.assertRaises(ValueError):
                wdb.add_custom_column_values(1, "#nope", ["x"])
            with self.assertRaises(ValueError):
                wdb.add_custom_column_values(999, "#audience", ["x"])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM custom_column_3"), [(0,)])

    def test_add_custom_column_values_noop_touches_nothing(self):
        with self._wdb() as wdb:
            wdb.add_custom_column_values(1, "#audience", ["Rin"])
            before = self._sql2("SELECT last_modified FROM books WHERE id=1")[0][0]
            wdb.add_custom_column_values(1, "#audience", ["Rin"])
            after = self._sql2("SELECT last_modified FROM books WHERE id=1")[0][0]
            self.assertEqual(after, before)
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_clear_rating_alias_deletes_link_and_prunes(self):
        with self._wdb() as wdb:
            wdb.set_rating(1, 4)
            wdb.set_rating(2, 4)  # shares the ratings row (UNIQUE(rating))
            self.assertTrue(wdb.clear_rating(1))
            self.assertFalse(wdb.clear_rating(1))  # already unrated
            self.assertEqual(self._sql2("SELECT rating FROM ratings"), [(8,)])
            self.assertTrue(wdb.clear_rating(2))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM ratings"), [(0,)])

    def test_new_setters_inside_batch_rollback_atomically(self):
        with self._wdb() as wdb, self.assertRaises(ValueError), wdb.batch():
            wdb.add_tag(1, "Temp")
            wdb.add_custom_column_values(1, "#audience", ["Rin"])
            wdb.clear_rating(1)
            wdb.clear_tags(999)  # unknown book raises mid-batch
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(0,)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM custom_column_3"), [(0,)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])


class TestPassthroughSetters(_WriteSideFixture, unittest.TestCase):
    """C.6: set_author_sort / set_title_sort / set_timestamp (1.19)."""

    def test_author_sort_override_sticks_until_recomputed(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_author_sort(1, "Writer, Zed A. B."))
            self.assertFalse(wdb.set_author_sort(1, "Writer, Zed A. B."))
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 1")[0][0],
            "Writer, Zed A. B.",
        )
        # set_authors recomputes OVER the override -- documented interplay.
        with self._wdb() as wdb:
            wdb.set_authors(1, ["Zed A. Writer"])
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 1")[0][0],
            "Writer, Zed A.",
        )

    def test_title_sort_override_does_not_recompute(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_title_sort(1, "Custom Sort, A"))
        self.assertEqual(
            self._sql2("SELECT sort FROM books WHERE id = 1")[0][0],
            "Custom Sort, A",
        )

    def test_empty_sort_values_raise(self):
        with self._wdb() as wdb:
            with self.assertRaises(ValueError):
                wdb.set_author_sort(1, "   ")
            with self.assertRaises(ValueError):
                wdb.set_title_sort(1, "")

    def test_timestamp_normalizes_like_pubdate(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_timestamp(1, "2024-03-05"))
            self.assertFalse(wdb.set_timestamp(1, "2024-03-05T00:00:00+00:00"))
            self.assertTrue(wdb.set_timestamp(1, None))
        value = self._sql2("SELECT timestamp FROM books WHERE id = 1")[0][0]
        self.assertTrue(value.startswith("0101-01-01"))
        with self._wdb() as wdb:
            wdb.set_timestamp(1, None)
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied WHERE book = 1")[0][0], 1
        )


class TestUuid4FreshPerCall(unittest.TestCase):
    """uuid4 is registered non-deterministic on purpose (L2.4): a
    deterministic SQL function may return a reused value within one
    statement, and a UUID must be fresh on every trigger call."""

    def test_two_inserts_get_distinct_values(self):
        temp_dir = tempfile.mkdtemp()
        db_path = os.path.join(temp_dir, "metadata.db")
        _make_simple_db(db_path)
        try:
            with WritableCalibreDB(db_path) as wdb:
                wdb.conn.execute("INSERT INTO books (title) VALUES ('A')")
                wdb.conn.execute("INSERT INTO books (title) VALUES ('B')")
                wdb.conn.commit()
                vals = [
                    r[0] for r in wdb.conn.execute("SELECT last_modified FROM books")
                ]
            self.assertEqual(len(set(vals)), 2)
        finally:
            shutil.rmtree(temp_dir)


class TestSeriesClearAgainstNotNullSchema(unittest.TestCase):
    """set_series(book, None) / remove_entity_everywhere("series", ...)
    against the REAL library schema: books.series_index is declared
    ``REAL NOT NULL DEFAULT 1.0`` there, so writing NULL raised
    IntegrityError (the 2026-09-16 math/classics phase 3 field find).
    Calibre's no-series state is index 1.0 with no link row."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT, series_index REAL NOT NULL DEFAULT 1.0, path TEXT, has_cover INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,
                book INTEGER, series INTEGER, UNIQUE(book));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,
                book INTEGER, rating INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY,
                book INTEGER, publisher INTEGER);
            INSERT INTO books (id, title, series_index) VALUES (1, 'One', 4.0);
            INSERT INTO books (id, title, series_index) VALUES (2, 'Two', 2.0);
            INSERT INTO series (id, name) VALUES (1, 'Wing');
            INSERT INTO books_series_link (book, series) VALUES (1, 1), (2, 1);
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_set_series_none_survives_not_null_index(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_series(1, None))
            self.assertEqual(
                wdb.conn.execute(
                    "SELECT series_index FROM books WHERE id = 1"
                ).fetchone()[0],
                1.0,
            )
            self.assertIsNone(
                wdb.conn.execute(
                    "SELECT 1 FROM books_series_link WHERE book = 1"
                ).fetchone()
            )
            self.assertEqual(
                [r[0] for r in wdb.conn.execute("SELECT book FROM metadata_dirtied")],
                [1],
            )

    def test_remove_series_everywhere_survives_not_null_index(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.remove_entity_everywhere("series", "Wing"), 2)
            self.assertEqual(
                [
                    r[0]
                    for r in wdb.conn.execute(
                        "SELECT series_index FROM books ORDER BY id"
                    )
                ],
                [1.0, 1.0],
            )
            self.assertEqual(
                wdb.conn.execute("SELECT COUNT(*) FROM series").fetchone()[0], 0
            )

    def test_clear_composes_inside_a_batch(self):
        with WritableCalibreDB(self.db_path) as wdb, wdb.batch():
            wdb.set_series(1, None)
            wdb.set_series(2, None)
        with closing(sqlite3.connect(self.db_path)) as check:
            self.assertEqual(
                [
                    r[0]
                    for r in check.execute("SELECT series_index FROM books ORDER BY id")
                ],
                [1.0, 1.0],
            )
            self.assertEqual(
                check.execute("SELECT COUNT(*) FROM books_series_link").fetchone()[0],
                0,
            )


class TestSetPages(unittest.TestCase):
    """set_pages: the page-count row writer (1.25, Phase 17 item 15)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT);
            CREATE TABLE books_pages_link (
                book INTEGER PRIMARY KEY,
                pages INTEGER DEFAULT 0 NOT NULL,
                algorithm INTEGER DEFAULT 0 NOT NULL,
                format TEXT DEFAULT '' NOT NULL COLLATE NOCASE,
                format_size INTEGER DEFAULT 0 NOT NULL,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                needs_scan INTEGER NOT NULL DEFAULT 0 CHECK(needs_scan IN (0, 1))
            );
            CREATE TABLE metadata_dirtied (
                id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book)
            );
            INSERT INTO books (id, title) VALUES (1, 'One');
            INSERT INTO books_pages_link (book, pages, algorithm, format, format_size, needs_scan)
                VALUES (1, 100, 4, 'EPUB', 1234, 1);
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

    def test_replace_row_and_clear_needs_scan(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(
                wdb.set_pages(1, 321, algorithm=4, format="epub", format_size=2000)
            )
        self.assertEqual(
            self._sql(
                "SELECT pages, algorithm, format, format_size, needs_scan FROM books_pages_link WHERE book=1"
            ),
            [(321, 4, "EPUB", 2000, 0)],
        )
        self.assertEqual(self._sql("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_fresh_row_for_a_book_without_one(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO books (id, title) VALUES (2, 'Two')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_pages(2, 55))
        self.assertEqual(
            self._sql("SELECT pages, needs_scan FROM books_pages_link WHERE book=2"),
            [(55, 0)],
        )

    def test_identical_row_with_clean_flag_is_honest_noop(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE books_pages_link SET needs_scan = 0 WHERE book = 1")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertFalse(
                wdb.set_pages(1, 100, algorithm=4, format="EPUB", format_size=1234)
            )

    def test_pending_scan_always_rewrites(self):
        # needs_scan=1 means the stored count is stale; an equal value still
        # lands so the flag clears.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(
                wdb.set_pages(1, 100, algorithm=4, format="EPUB", format_size=1234)
            )
        self.assertEqual(
            self._sql("SELECT needs_scan FROM books_pages_link WHERE book=1"), [(0,)]
        )

    def test_negative_pages_and_unknown_book_raise(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.set_pages(1, -1)
            with self.assertRaises(ValueError):
                wdb.set_pages(999, 10)

    def test_schema_predating_the_table_raises(self):
        path2 = os.path.join(self.temp_dir, "old.db")
        conn = sqlite3.connect(path2)
        conn.executescript(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " timestamp TEXT, last_modified TEXT, path TEXT);"
            "INSERT INTO books (id, title) VALUES (1, 'Old');"
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(path2) as wdb, self.assertRaises(ValueError):
            wdb.set_pages(1, 10)


class TestPagesDirtyQueue(unittest.TestCase):
    """Issue #35: mark_for_pages_recount / pages_needs_scan manage the
    needs_scan flag upstream's rescan waits on."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, series_index REAL, path TEXT);
            CREATE TABLE books_pages_link (book INTEGER PRIMARY KEY,
                pages INTEGER DEFAULT 0 NOT NULL, needs_scan INTEGER NOT NULL DEFAULT 0);
            INSERT INTO books (id, title, sort) VALUES (1, 'One', 'One'), (2, 'Two', 'Two');
            INSERT INTO books_pages_link (book, pages, needs_scan) VALUES (1, 100, 0), (2, 200, 0);
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_mark_single_and_list(self):
        wdb = WritableCalibreDB(self.db_path)
        self.assertEqual(wdb.mark_for_pages_recount(1), 1)
        self.assertEqual(wdb.pages_needs_scan(), [1])
        # Book 1 is already queued (needs_scan = 1): only book 2 is NEWLY
        # queued, per the documented "number newly queued" contract
        # (issue #176 -- the old assert baked the overcount in).
        self.assertEqual(wdb.mark_for_pages_recount([1, 2]), 1)
        self.assertEqual(wdb.pages_needs_scan(), [1, 2])
        # A fully queued set is an honest zero.
        self.assertEqual(wdb.mark_for_pages_recount([1, 2]), 0)
        wdb.close()

    def test_bool_ids_are_refused(self):
        # bool is an int subclass: True used to queue book 1 silently
        # (issue #176).
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(TypeError):
            wdb.mark_for_pages_recount(True)
        with self.assertRaises(TypeError):
            wdb.mark_for_pages_recount([True])
        self.assertEqual(wdb.pages_needs_scan(), [])
        wdb.close()

    def test_missing_rows_and_schema(self):
        wdb = WritableCalibreDB(self.db_path)
        # Book 99 has no pages row: nothing to flag.
        self.assertEqual(wdb.mark_for_pages_recount(99), 0)
        wdb.close()
        # A schema predating the table raises from the write verb and
        # answers [] from the read verb.
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE books_pages_link")
        conn.commit()
        conn.close()
        wdb = WritableCalibreDB(self.db_path)
        self.assertEqual(wdb.pages_needs_scan(), [])
        with self.assertRaises(ValueError):
            wdb.mark_for_pages_recount(1)
        wdb.close()
