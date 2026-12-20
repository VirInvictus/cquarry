"""WritableCalibreDB write_fts tests (split from tests/test_write.py, issue #166; method names kept)."""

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

from cquarry.write import (
    WritableCalibreDB,
)


class TestFtsQueueVerbs(unittest.TestCase):
    """fts_reindex_book / fts_reindex_all / fts_queue_clear (1.24, Phase
    15): pure queue SQL against the sidecar; the index rows themselves
    stay Calibre's."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE books_pages_link (book INTEGER PRIMARY KEY,
                pages INTEGER DEFAULT 0 NOT NULL, needs_scan INTEGER NOT NULL DEFAULT 0);
            INSERT INTO books (id, title, sort) VALUES (1, 'One', 'One'), (2, 'Two', 'Two');
            INSERT INTO data (book, format, uncompressed_size, name) VALUES
                (1, 'EPUB', 10, 'One - X'), (1, 'MOBI', 10, 'One - X'),
                (2, 'EPUB', 10, 'Two - Y');
            INSERT INTO books_pages_link (book, pages, needs_scan) VALUES (1, 100, 0), (2, 50, 0);
            """
        )
        conn.commit()
        conn.close()
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.execute(
            "CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,"
            " book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,"
            " in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format))"
        )
        fts.commit()
        fts.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _fts_rows(self):
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            return sorted(fts.execute("SELECT book, format FROM dirtied_formats"))
        finally:
            fts.close()

    def test_reindex_book_queues_all_catalogued_formats(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.fts_reindex_book(1), 2)
            self.assertEqual(self._fts_rows(), [(1, "EPUB"), (1, "MOBI")])
            # Already-queued pairs do not duplicate.
            self.assertEqual(wdb.fts_reindex_book(1), 0)
            # needs_scan flips only when something was queued.
            check = sqlite3.connect(self.db_path)
            scans = list(check.execute("SELECT book, needs_scan FROM books_pages_link"))
            check.close()
            self.assertEqual(scans, [(1, 1), (2, 0)])

    def test_reindex_book_explicit_formats_and_unknown_book(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.fts_reindex_book(2, ["epub"]), 1)
            self.assertEqual(self._fts_rows(), [(2, "EPUB")])
            with self.assertRaises(ValueError):
                wdb.fts_reindex_book(99)

    def test_reindex_all_sweeps_the_catalog(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.fts_reindex_all(), 3)
            self.assertEqual(self._fts_rows(), [(1, "EPUB"), (1, "MOBI"), (2, "EPUB")])
            self.assertEqual(wdb.fts_reindex_all(), 0)

    def test_queue_clear_variants(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.fts_reindex_all()
            self.assertEqual(wdb.fts_queue_clear(1, "epub"), 1)
            self.assertEqual(self._fts_rows(), [(1, "MOBI"), (2, "EPUB")])
            self.assertEqual(wdb.fts_queue_clear(1), 1)
            self.assertEqual(self._fts_rows(), [(2, "EPUB")])
            self.assertEqual(wdb.fts_queue_clear(), 1)
            self.assertEqual(self._fts_rows(), [])
            self.assertEqual(wdb.fts_queue_clear(), 0)  # honest empty
            with self.assertRaises(ValueError):
                wdb.fts_queue_clear(fmt="EPUB")

    def test_missing_sidecar_degrades_to_zero(self):
        os.unlink(os.path.join(self.temp_dir, "full-text-search.db"))
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.fts_reindex_book(1), 0)
            self.assertEqual(wdb.fts_reindex_all(), 0)
            self.assertEqual(wdb.fts_queue_clear(), 0)

    def test_queue_writes_roll_back_with_the_batch(self):
        with (
            self.assertRaises(ValueError),
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
        ):
            wdb.fts_reindex_all()
            wdb.fts_reindex_book(99)  # unknown book fails the pass
        self.assertEqual(self._fts_rows(), [])


class TestFtsDirtying(unittest.TestCase):
    """C.4: format writes keep Calibre's FTS index and page counts honest
    (dirtied_formats queue + books_pages_link.needs_scan)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE books_pages_link (book INTEGER PRIMARY KEY,
                pages INTEGER DEFAULT 0 NOT NULL, needs_scan INTEGER NOT NULL DEFAULT 0);
            """
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (1, 'One', 'One')")
        conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) "
            "VALUES (1, 'EPUB', 10, 'One - X')"
        )
        conn.execute(
            "INSERT INTO books_pages_link (book, pages, needs_scan) VALUES (1, 100, 0)"
        )
        conn.commit()
        conn.close()
        # The sidecar (plain tables; the FTS5 machinery is irrelevant here).
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            CREATE TABLE books_text (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, timestamp REAL NOT NULL,
                format TEXT NOT NULL COLLATE NOCASE, format_hash TEXT NOT NULL,
                format_size INTEGER DEFAULT 0, searchable_text TEXT DEFAULT '',
                text_size INTEGER DEFAULT 0, text_hash TEXT DEFAULT '',
                err_msg TEXT DEFAULT '', UNIQUE(book, format));
            INSERT INTO books_text (book, timestamp, format, format_hash,
                searchable_text) VALUES (1, 1700000000.0, 'EPUB', 'h1', 'old text');
            """
        )
        fts.commit()
        fts.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _fts(self):
        conn = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        conn.row_factory = sqlite3.Row
        return conn

    def _pages(self):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT needs_scan FROM books_pages_link WHERE book = 1"
            ).fetchone()
            return row[0]
        finally:
            conn.close()

    def test_set_format_queues_reextraction_and_pages_scan(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_format(1, "epub", "One - X", 99))
        fts = self._fts()
        row = fts.execute("SELECT book, format FROM dirtied_formats").fetchone()
        fts.close()
        self.assertEqual((row["book"], row["format"]), (1, "EPUB"))
        self.assertEqual(self._pages(), 1)

    def test_add_format_queues_too(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.add_format(1, "MOBI", "One - X", 5))
        fts = self._fts()
        fmts = {r["format"] for r in fts.execute("SELECT format FROM dirtied_formats")}
        fts.close()
        self.assertEqual(fmts, {"MOBI"})

    def test_remove_format_clears_the_queue_but_not_books_text(self):
        # Pre-seed a queue entry as if extraction were pending.
        fts = self._fts()
        fts.execute("INSERT INTO dirtied_formats (book, format) VALUES (1, 'EPUB')")
        fts.commit()
        fts.close()
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.remove_format(1, "EPUB"))
        fts = self._fts()
        self.assertEqual(
            fts.execute("SELECT COUNT(*) FROM dirtied_formats").fetchone()[0], 0
        )
        # The tokenizer trap: the stale text row is Calibre's own to clean.
        self.assertEqual(
            fts.execute("SELECT COUNT(*) FROM books_text").fetchone()[0], 1
        )
        fts.close()

    def test_identical_set_format_still_queues_the_swap(self):
        # Issue #29: the identical-row (same name, same size) path is the
        # file-replacement half -- a same-byte-size repair changed the
        # bytes on disk -- so the FTS extraction queue and the pages
        # rescan flag land even though the ROW write is skipped and the
        # return stays False.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertFalse(wdb.set_format(1, "EPUB", "One - X", 10))
        fts = self._fts()
        self.assertEqual(
            fts.execute("SELECT COUNT(*) FROM dirtied_formats").fetchone()[0], 1
        )
        fts.close()
        self.assertEqual(self._pages(), 1)

    def test_failed_batch_rolls_the_sidecar_back(self):
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(RuntimeError), wdb.batch():
            wdb.set_format(1, "EPUB", "Repaired - X", 123)
            raise RuntimeError("boom")
        wdb.close()
        fts = self._fts()
        self.assertEqual(
            fts.execute("SELECT COUNT(*) FROM dirtied_formats").fetchone()[0], 0
        )
        fts.close()
        self.assertEqual(self._pages(), 0)

    def test_no_sidecar_degrades_queue_but_still_queues_pages_rescan(self):
        # 1.29.2 (issue #14): the pages rescan is independent of the FTS
        # sidecar -- without full-text-search.db the extraction queue
        # degrades to a no-op, but needs_scan must still flip (it used to
        # ride behind the FTS-attach gate and silently never happened).
        os.remove(os.path.join(self.temp_dir, "full-text-search.db"))
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_format(1, "EPUB", "One - X", 42))
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM data WHERE book = 1").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT needs_scan FROM books_pages_link WHERE book = 1"
                ).fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_add_format_without_sidecar_still_queues_pages_rescan(self):
        os.remove(os.path.join(self.temp_dir, "full-text-search.db"))
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.add_format(1, "MOBI", "One - X", 5))
        self.assertEqual(self._pages(), 1)


class TestRefreshFormatSizes(unittest.TestCase):
    """Issue #35: sync data.uncompressed_size against disk."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, series_index REAL, path TEXT);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            INSERT INTO books (id, title, sort, path) VALUES
                (1, 'One', 'One', 'A/One (1)');
            INSERT INTO data (book, format, uncompressed_size, name) VALUES
                (1, 'EPUB', 4, 'One - A');
            """
        )
        conn.commit()
        conn.close()
        book_dir = os.path.join(self.temp_dir, "A", "One (1)")
        os.makedirs(book_dir)
        with open(os.path.join(book_dir, "One - A.epub"), "wb") as f:
            f.write(b"0123456789")  # 10 bytes, row says 4

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_syncs_stale_sizes(self):
        wdb = WritableCalibreDB(self.db_path)
        self.assertEqual(wdb.refresh_format_sizes(), 1)
        row = wdb.conn.execute(
            "SELECT uncompressed_size FROM data WHERE book = 1"
        ).fetchone()
        self.assertEqual(row[0], 10)
        # Idempotent: a second pass changes nothing.
        self.assertEqual(wdb.refresh_format_sizes(), 0)
        wdb.close()

    def test_syncs_lowercase_format(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute("UPDATE data SET format = 'epub' WHERE id = 1")
            wdb.conn.commit()

            self.assertEqual(wdb.refresh_format_sizes(), 1)
            fmt, size = wdb.conn.execute(
                "SELECT format, uncompressed_size FROM data WHERE id = 1"
            ).fetchone()
            self.assertEqual((fmt, size), ("epub", 10))

    def test_skips_missing_format_codes(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.executemany(
                "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, ?, ?)",
                [(1, None, 3, "Null format"), (1, "", 5, "Empty format")],
            )
            wdb.conn.commit()

            self.assertEqual(wdb.refresh_format_sizes(), 1)
            rows = wdb.conn.execute("SELECT uncompressed_size FROM data ORDER BY id")
            self.assertEqual([row[0] for row in rows], [10, 3, 5])
