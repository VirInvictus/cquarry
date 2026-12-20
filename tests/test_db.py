import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import UTC

from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB


class TestListBooks(unittest.TestCase):
    """list_books: the paginated, sorted listing over cached rows (1.10)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        rows = [
            (1, "Zebra", "Zebra, A", "2021-01-01", None, 1.0),
            (2, "Mango", "Mango", "2020-05-01", "1990-06-01", 2.0),
            (3, "apple", "Apple", "2022-12-31", "1988-01-01", None),
        ]
        author_sorts = {1: "Beta, A", 2: "Alpha, B", 3: None}
        for bid, title, sort, ts, pub, sidx in rows:
            conn.execute(
                "INSERT INTO books (id, title, sort, author_sort, timestamp,"
                " pubdate, series_index, path, has_cover)"
                " VALUES (?,?,?,?,?,?,?,?,1)",
                (bid, title, sort, author_sorts[bid], ts, pub, sidx, f"p{bid}"),
            )
        conn.execute(
            "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, series INTEGER)"
        )
        conn.execute("CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT)")
        for table in (
            "authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT)",
            "books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER)",
            "tags (id INTEGER PRIMARY KEY, name TEXT)",
            "books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER)",
            (
                "data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,"
                " uncompressed_size INTEGER, name TEXT)"
            ),
            "publishers (id INTEGER PRIMARY KEY, name TEXT)",
            "languages (id INTEGER PRIMARY KEY, lang_code TEXT)",
            "books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER)",
            "books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER)",
            "comments (id INTEGER PRIMARY KEY, book INTEGER, text TEXT)",
            "identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT)",
            (
                "annotations (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,"
                " user_type TEXT, user TEXT, timestamp TEXT, annot_id TEXT,"
                " annot_type TEXT, annot_data TEXT, searchable_text TEXT)"
            ),
            "books_pages_link (id INTEGER PRIMARY KEY, book INTEGER, pages INTEGER, algorithm TEXT)",
            "library_id (id INTEGER PRIMARY KEY, uuid TEXT)",
        ):
            conn.execute(f"CREATE TABLE {table}")
        # ratings: book 2 rated 8, book 3 rated 4, book 1 unrated
        conn.execute("CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)")
        conn.execute("INSERT INTO ratings (id, rating) VALUES (1, 8), (2, 4)")
        conn.execute(
            "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, rating INTEGER)"
        )
        conn.executemany(
            "INSERT INTO books_ratings_link (id, book, rating) VALUES (?, ?, ?)",
            [(1, 2, 1), (2, 3, 2)],
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def _ids(self, rows):
        return [r["id"] for r in rows]

    def test_default_sort_is_calibre_title_sort(self):
        rows = self.db.list_books()
        self.assertEqual(self._ids(rows), [3, 2, 1])  # Apple, Mango, Zebra A→

    def test_ids_filter_ignores_id_order(self):
        rows = self.db.list_books(ids=[1, 3])
        self.assertEqual(self._ids(rows), [3, 1])
        self.assertEqual(self.db.list_books(ids=[999]), [])

    def test_sort_keys_and_descending(self):
        self.assertEqual(
            self._ids(self.db.list_books(sort="timestamp", descending=True)),
            [3, 1, 2],
        )
        self.assertEqual(
            self._ids(self.db.list_books(sort="pubdate")), [3, 2, 1]
        )  # None (book 1) sorts last either way
        self.assertEqual(
            self._ids(self.db.list_books(sort="rating", descending=True)), [2, 3, 1]
        )
        self.assertEqual(
            self._ids(self.db.list_books(sort="series_index")), [1, 2, 3]
        )  # book 3's None last

    def test_offset_and_limit(self):
        self.assertEqual(self._ids(self.db.list_books(offset=1, limit=1)), [2])
        self.assertEqual(len(self.db.list_books(offset=2)), 1)

    def test_ids_sort_preserves_the_caller_order(self):
        # The 1.21 ids-order mode: a caller that carries its own ordering
        # (relevance rank, shelf order) gets its sequence back verbatim.
        # (Retires Carrel-calibre-web's preserve_order re-sort shim.)
        self.assertEqual(
            self._ids(self.db.list_books(ids=[2, 3, 1], sort="ids")), [2, 3, 1]
        )
        self.assertEqual(self._ids(self.db.list_books(ids=[3, 1], sort="ids")), [3, 1])

    def test_ids_sort_edges(self):
        # A duplicated id keeps its first slot; unknown ids are skipped;
        # empty ids are an empty page; descending reverses the sequence;
        # offset/limit slice after the ordering.
        self.assertEqual(
            self._ids(self.db.list_books(ids=[3, 3, 1], sort="ids")), [3, 1]
        )
        self.assertEqual(self._ids(self.db.list_books(ids=[999, 2], sort="ids")), [2])
        self.assertEqual(self.db.list_books(ids=[], sort="ids"), [])
        self.assertEqual(
            self._ids(self.db.list_books(ids=[1, 3, 2], sort="ids", descending=True)),
            [2, 3, 1],
        )
        self.assertEqual(
            self._ids(self.db.list_books(ids=[1, 2, 3], sort="ids", offset=1, limit=1)),
            [2],
        )

    def test_ids_sort_validation(self):
        with self.assertRaises(ValueError):
            self.db.list_books(sort="ids")  # requires ids
        with self.assertRaises(ValueError):
            self.db.list_books(ids=[1], sort=("ids", "title"))  # stands alone

    def test_multi_key_sort_with_one_direction(self):
        # The authaz shape: author_sort primary, series name then series
        # index tie-breaking, one direction for all keys. Book 3 has no
        # author_sort value here, so it sinks last regardless.
        rows = self.db.list_books(
            sort=("author_sort", "series", "series_index"), descending=False
        )
        # author_sort asc: Alpha (2) then Beta (1); NULL author_sort sinks
        # last regardless of direction.
        self.assertEqual([r["id"] for r in rows], [2, 1, 3])
        rows = self.db.list_books(
            sort=("author_sort", "series", "series_index"), descending=True
        )
        self.assertEqual([r["id"] for r in rows], [1, 2, 3])

    def test_multi_key_sort_keeps_missing_dates_last_in_both_directions(self):
        from unittest.mock import patch

        rows = [
            {"id": 1, "pubdate": "0101-01-01", "title_sort": "Z"},
            {"id": 2, "pubdate": "2020-01-01", "title_sort": "Z"},
            {"id": 3, "pubdate": "2020-01-01", "title_sort": "A"},
            {"id": 4, "pubdate": None, "title_sort": "A"},
            {"id": 5, "pubdate": "2020-01-01", "title_sort": "Z"},
        ]
        with patch.object(self.db, "get_all_books", return_value=rows):
            self.assertEqual(
                self._ids(self.db.list_books(sort=("pubdate", "sort"))), [3, 2, 5, 4, 1]
            )
            self.assertEqual(
                self._ids(
                    self.db.list_books(sort=("pubdate", "sort"), descending=True)
                ),
                [2, 5, 3, 1, 4],
            )

    def test_mixed_directions_on_hydrated_rows(self):
        self.assertEqual(
            self._ids(self.db.list_books(sort=["-series_index", "+sort"])),
            [2, 1, 3],
        )

    def test_mix_sort_directions_and_keep_missing_values_last(self):
        from unittest.mock import patch

        rows = [
            {"id": 1, "rating": 8, "title_sort": "Z", "pubdate": "0101-01-01"},
            {"id": 2, "rating": 8, "title_sort": "A", "pubdate": "2020-05-07"},
            {"id": 3, "rating": None, "title_sort": "B", "pubdate": None},
            {"id": 4, "rating": 4, "title_sort": "C", "pubdate": "2020-05-07"},
        ]
        with patch.object(self.db, "get_all_books", return_value=rows):
            self.assertEqual(
                self._ids(self.db.list_books(sort=["-rating", "sort"])), [2, 1, 4, 3]
            )
            self.assertEqual(
                self._ids(
                    self.db.list_books(sort=["rating", "+sort"], descending=True)
                ),
                [2, 1, 4, 3],
            )
            self.assertEqual(
                self._ids(self.db.list_books(sort=["-pubdate", "+sort"])), [2, 4, 3, 1]
            )
            self.assertEqual(
                self._ids(self.db.list_books(sort="+rating", descending=True)),
                [4, 1, 2, 3],
            )
        for sort in ("-", "+ids", "-ids", ("-rating", "--sort"), (1,)):
            with self.subTest(sort=sort), self.assertRaises(ValueError):
                self.db.list_books(sort=sort)

    def test_sort_key_actually_sorts_against_insertion_order(self):
        # Regression (v1.11.1): the public "sort" key maps to the row's
        # title_sort field; when it silently missed, the sort no-oped and
        # the test only passed because the cache arrives title-sorted.
        # Here the INSERTION order (1, 2, 3) differs from the title order.
        rows = self.db.list_books(sort="title")
        # Folded order (issue #182): the case-insensitive keys sort
        # apple(3) < mango(2) < zebra(1) instead of the raw code-point
        # [2, 1, 3] the old assertion baked in.
        self.assertEqual([r["id"] for r in rows], [3, 2, 1])
        rows = self.db.list_books(sort="sort", descending=True)
        self.assertEqual([r["id"] for r in rows], [1, 2, 3])

    def test_unknown_key_in_sequence_raises(self):
        with self.assertRaises(ValueError):
            self.db.list_books(sort=("sort", "nope"))

    def test_empty_key_sequence_raises(self):
        with self.assertRaises(ValueError):
            self.db.list_books(sort=())

    def test_unknown_sort_key_raises(self):
        with self.assertRaises(ValueError):
            self.db.list_books(sort="nope")

    def test_negative_offset_raises(self):
        with self.assertRaises(ValueError):
            self.db.list_books(offset=-1)


class TestCalibreDB(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT, series_index REAL, path TEXT, has_cover INTEGER)"
        )
        self.conn.execute(
            "INSERT INTO books (id, title, sort, author_sort, timestamp, pubdate, last_modified, series_index, path, has_cover) VALUES (1, 'Book 1', 'Book 1', 'Author', '2020-01-01', '2020-01-01', '2020-01-01', 1.0, 'path1', 1)"
        )
        self.conn.execute(
            "INSERT INTO books (id, title, sort, author_sort, timestamp, pubdate, last_modified, series_index, path, has_cover) VALUES (2, 'Book 2', 'Book 2', 'Author', '2020-02-01', '2020-02-01', '2020-02-01', 2.0, 'path2', 0)"
        )
        self.conn.execute(
            "CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT)"
        )
        self.conn.execute(
            "INSERT INTO authors (id, name, sort, link) VALUES (1, 'Author', 'Author', '')"
        )
        self.conn.execute(
            "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER)"
        )
        self.conn.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", [(1,), (2,)]
        )
        self.conn.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
        self.conn.execute(
            "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER)"
        )
        self.conn.execute(
            "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT)"
        )
        # A real format file on disk so get_format_path can verify it.
        os.makedirs(os.path.join(self.temp_dir, "path1"))
        with open(os.path.join(self.temp_dir, "path1", "BookOne.epub"), "wb") as f:
            f.write(b"EPUB")
        self.conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name)"
            " VALUES (1, 'EPUB', 2048, 'BookOne')"
        )
        # Book 2 has a catalogued PDF whose file is absent from disk.
        self.conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name)"
            " VALUES (2, 'PDF', 4096, 'BookTwo')"
        )
        self.conn.execute(
            "CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER, text TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT)"
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.temp_dir)

    def test_get_all_books(self):
        db = CalibreDB(self.db_path)
        books = db.get_all_books()
        self.assertEqual(len(books), 2)
        self.assertEqual(books[0]["title"], "Book 1")
        self.assertEqual(books[0]["authors"], ["Author"])
        db.close()


class TestSingleEntityAndPaths(TestCalibreDB):
    """Phase 1 APIs: get_book / search_books / get_format_path."""

    def test_has_format_reads_catalogue_rows_case_insensitively(self):
        with CalibreDB(self.db_path) as db:
            self.assertTrue(db.has_format(1, "epub"))
            self.assertTrue(db.has_format(2, "PDF"))
            self.assertFalse(db.has_format(1, "PDF"))
            self.assertFalse(db.has_format(999, "EPUB"))

    def test_cold_search_reads_hydrated_identifiers_uuid_and_data_once(self):
        import re

        self.conn.execute("ALTER TABLE books ADD COLUMN uuid TEXT")
        self.conn.execute("UPDATE books SET uuid = 'book-uuid' WHERE id = 1")
        self.conn.execute("INSERT INTO identifiers VALUES (1, 1, 'isbn', '123')")
        self.conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) VALUES (1, 'AZW3', NULL, 'BookOne')"
        )
        self.conn.execute("UPDATE data SET uncompressed_size = NULL WHERE book = 2")
        self.conn.commit()
        with CalibreDB(self.db_path) as db:
            statements = []
            db.conn.set_trace_callback(statements.append)
            self.assertEqual(db.search("title:Book"), {1, 2})
            self.assertEqual(db.search("identifiers:isbn:=123"), {1})
            self.assertEqual(db.search("uuid:=book-uuid"), {1})
            rows = db.get_all_books()
            self.assertEqual(rows[0]["formats"], ["EPUB", "AZW3"])
            self.assertEqual(rows[0]["size"], 2048)
            self.assertIsNone(rows[1]["size"])
        self.assertEqual(
            sum(bool(re.search(r"\bFROM data\b", sql)) for sql in statements), 1
        )
        self.assertEqual(sum("FROM identifiers" in sql for sql in statements), 1)
        self.assertEqual(
            sum(sql.startswith("SELECT id, uuid FROM books") for sql in statements), 1
        )

    def test_hydration_works_without_format_sizes(self):
        self.conn.execute("ALTER TABLE data DROP COLUMN uncompressed_size")
        self.conn.commit()
        with CalibreDB(self.db_path) as db:
            rows = db.get_all_books()
            self.assertEqual(rows[0]["formats"], ["EPUB"])
            self.assertEqual(rows[1]["formats"], ["PDF"])
            self.assertIsNone(rows[0]["size"])
            self.assertIsNone(rows[1]["size"])

    def test_get_book_single_record(self):
        db = CalibreDB(self.db_path)
        book = db.get_book(1)
        self.assertIsNotNone(book)
        self.assertEqual(book["title"], "Book 1")
        self.assertEqual(book["authors"], ["Author"])
        self.assertEqual(book["formats"], ["EPUB"])
        self.assertIsNone(db.get_book(999))
        db.close()

    def test_search_books_hydrates_matches_only(self):
        db = CalibreDB(self.db_path)
        hits = db.search_books("authors:Author and id:<2")
        self.assertEqual([b["id"] for b in hits], [1])
        self.assertEqual(db.search_books("title:Nothing"), [])
        db.close()

    def test_get_format_path_resolves_and_verifies(self):
        db = CalibreDB(self.db_path)
        path = db.get_format_path(1, "EPUB")
        self.assertTrue(os.path.exists(path))
        self.assertTrue(path.endswith(os.path.join("path1", "BookOne.epub")))
        db.close()

    def test_get_format_path_unverified_allows_missing_files(self):
        db = CalibreDB(self.db_path)
        path = db.get_format_path(2, "PDF", verify=False)
        self.assertFalse(os.path.exists(path))
        self.assertTrue(path.endswith(".pdf"))
        with self.assertRaises(ValueError):
            db.get_format_path(2, "EPUB")  # no EPUB row for book 2
        with self.assertRaises(ValueError):
            db.get_format_path(999, "EPUB")
        db.close()

    def test_pathless_book_has_no_cover_or_format_index_entry(self):
        self.conn.execute("UPDATE books SET path = '' WHERE id = 1")
        self.conn.commit()
        with CalibreDB(self.db_path) as db:
            self.assertIsNone(db.get_cover_path(1, verify=False))
            self.assertIsNone(db.read_backup(1))
            self.assertNotIn(1, db.format_path_index().values())
            with self.assertRaises(ValueError):
                db.get_format_path(1, "EPUB", verify=False)

    def test_empty_format_stem_is_not_indexed(self):
        self.conn.execute("UPDATE data SET name = '' WHERE book = 1")
        self.conn.commit()
        with CalibreDB(self.db_path) as db:
            self.assertNotIn(1, db.format_path_index().values())
            with self.assertRaises(ValueError):
                db.get_formats(1)

    def test_preferences_defaults_without_rows(self):
        db = CalibreDB(self.db_path)
        self.assertEqual(db.get_saved_searches(), {})
        self.assertEqual(db.get_vl_ui_state(), {"hidden": [], "order": {}})
        db.close()


class TestPhase2Extractors(unittest.TestCase):
    """Annotations / reading positions / plugin data / conversion profiles."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT);
            INSERT INTO books VALUES (1, 'Annotated');
            CREATE TABLE annotations (
                id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                user_type TEXT, user TEXT, timestamp REAL,
                annot_id TEXT, annot_type TEXT, annot_data TEXT
            );
            INSERT INTO annotations VALUES
                (1, 1, 'EPUB', 'local', 'reader', 1750000000,
                 'a1', 'highlight', '{"text": "wise words"}');
            CREATE TABLE last_read_positions (
                id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL,
                format TEXT NOT NULL COLLATE NOCASE,
                user TEXT NOT NULL,
                device TEXT NOT NULL,
                cfi TEXT NOT NULL,
                epoch REAL NOT NULL,
                pos_frac REAL NOT NULL DEFAULT 0,
                UNIQUE(user, device, book, format)
            );
            INSERT INTO last_read_positions (book, format, user, device, cfi, epoch, pos_frac)
            VALUES
                (1, 'EPUB', 'reader', 'kobo', 'epubcfi(/6/4)', 1750000000, 0.42),
                (1, 'EPUB', 'reader', 'phone', 'epubcfi(/6/9)', 1750000100, 0.90);
            CREATE TABLE books_plugin_data (book INTEGER, name TEXT, val TEXT);
            INSERT INTO books_plugin_data VALUES
                (1, 'wordcount', '98000'),
                (1, 'goodreads_id', '12345');
            CREATE TABLE conversion_options (book INTEGER, format TEXT, data BLOB);
            INSERT INTO conversion_options VALUES (1, 'EPUB', X'000102');
            CREATE TABLE metadata_dirtied (
                id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                UNIQUE(book)
            );
            INSERT INTO metadata_dirtied (book) VALUES (7), (3);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_annotations_decode_json_payload(self):
        notes = self.db.get_annotations(1)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["annot_type"], "highlight")
        self.assertEqual(notes[0]["annot_data"], {"text": "wise words"})

    def test_reading_positions(self):
        # Real schema columns only: format/user/device/cfi/epoch/pos_frac.
        rows = self.db.get_last_read_positions(1)
        by_device = {r["device"]: r for r in rows}
        self.assertAlmostEqual(by_device["kobo"]["pos_frac"], 0.42)
        # Most-recent device is whatever has the highest epoch.
        latest = max(rows, key=lambda r: r["epoch"])
        self.assertEqual(latest["device"], "phone")
        self.assertAlmostEqual(latest["pos_frac"], 0.90)
        self.assertEqual(self.db.get_last_read_positions(999), [])

    def test_plugin_data_filters_by_name(self):
        counts = self.db.get_plugin_data(name="wordcount")
        self.assertEqual(counts, [{"book": 1, "name": "wordcount", "val": "98000"}])
        self.assertEqual(len(self.db.get_plugin_data()), 2)

    def test_conversion_profiles_surface_raw_blob(self):
        profs = self.db.get_conversion_profiles()
        self.assertEqual(profs[0]["format"], "EPUB")
        self.assertEqual(profs[0]["data_size"], 3)

    def test_dirtied_books_sorted_and_unique(self):
        # Seeded 7, 3, 7 — INSERT OR IGNORE in real libraries keeps it unique,
        # but the reader must not care: sorted ids, duplicates collapsed.
        self.assertEqual(self.db.get_dirtied_books(), [3, 7])

    def test_dirtied_books_missing_table_returns_empty(self):
        bare = os.path.join(self.temp_dir, "bare.db")
        conn = sqlite3.connect(bare)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        db = CalibreDB(bare)
        try:
            self.assertEqual(db.get_dirtied_books(), [])
        finally:
            db.close()


_SCHEMA_V27 = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
    timestamp TEXT, pubdate TEXT, has_cover INT, last_modified TEXT,
    series_index REAL DEFAULT 1.0, path TEXT, uuid TEXT);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT);
CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT, name TEXT, uncompressed_size INT);
CREATE TABLE identifiers (book INT, type TEXT, val TEXT);
CREATE TABLE comments (book INT, text TEXT);
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple BOOL);
CREATE TABLE books_pages_link (
    book INTEGER NOT NULL, pages INTEGER, algorithm TEXT, format TEXT,
    format_size INTEGER, timestamp TEXT, needs_scan BOOLEAN DEFAULT 0 NOT NULL);
CREATE TABLE library_id (id INTEGER PRIMARY KEY CHECK (id = 1), uuid TEXT NOT NULL);
"""


def _make_library(tmp, *, with_native_pages=True, with_custom_pages=False):
    con = sqlite3.connect(os.path.join(tmp, "metadata.db"))
    con.executescript(_SCHEMA_V27)
    con.executemany(
        "INSERT INTO books (id,title,sort,path,has_cover) VALUES (?,?,?,?,?)",
        [
            (1, "Thick Book", "Thick Book", "Author A/Thick Book (1)", 1),
            (2, "Png Cover", "Png Cover", "Author A/Png Cover (2)", 1),
            (3, "Bare Book", "Bare Book", "Author A/Bare Book (3)", 0),
        ],
    )
    con.execute("INSERT INTO authors VALUES (1, 'Author A', 'A, Author')")
    con.executemany(
        "INSERT INTO books_authors_link (book, author) VALUES (?, 1)",
        [(1,), (2,), (3,)],
    )
    con.executemany(
        "INSERT INTO data (book, format, name, uncompressed_size) VALUES (?,?,?,?)",
        [(1, "EPUB", "thick", 2048), (2, "EPUB", "pngcov", 4096)],
    )
    if with_native_pages:
        con.executemany(
            "INSERT INTO books_pages_link (book, pages, algorithm) VALUES (?,?, 'demo')",
            [(1, 512)],
        )
    if with_custom_pages:
        con.execute(
            "INSERT INTO custom_columns (label,name,datatype,is_multiple) "
            "VALUES ('pages','Pages','int',0)"
        )
        cid = con.execute(
            "SELECT id FROM custom_columns WHERE label='pages'"
        ).fetchone()[0]
        con.execute(
            f"CREATE TABLE custom_column_{cid} "
            "(id INTEGER PRIMARY KEY, book INT, value INT, link TEXT DEFAULT '')"
        )
        con.execute(f"INSERT INTO custom_column_{cid} (book, value) VALUES (2, 333)")
    con.commit()
    con.close()
    return os.path.join(tmp, "metadata.db")


class TestCommentsAccess(TestCalibreDB):
    """Rows deliberately omit comment text (it can be huge).

    get_book(include_comments=True) and get_comments() are the two
    sanctioned reads; anything rendering must pass strip_html() first.
    """

    def _seed_comment(self):
        self.conn.execute("INSERT INTO comments (book, text) VALUES (1, '<p>Hi</p>')")
        self.conn.commit()

    def test_get_book_omits_comments_by_default(self):
        self._seed_comment()
        db = CalibreDB(self.db_path)
        self.assertNotIn("comments", db.get_book(1))
        db.close()

    def test_get_book_include_comments(self):
        self._seed_comment()
        db = CalibreDB(self.db_path)
        book = db.get_book(1, include_comments=True)
        self.assertEqual(book["comments"], "<p>Hi</p>")
        db.close()

    def test_get_comments_bulk_and_single(self):
        self._seed_comment()
        db = CalibreDB(self.db_path)
        self.assertEqual(db.get_comments(), {1: "<p>Hi</p>"})
        self.assertEqual(db.get_comments(1), {1: "<p>Hi</p>"})
        self.assertEqual(db.get_comments(2), {})
        db.close()

    def test_get_comments_absent_table_degrades(self):
        self.conn.execute("DROP TABLE comments")
        self.conn.commit()
        db = CalibreDB(self.db_path)
        self.assertEqual(db.get_comments(), {})
        self.assertEqual(db.get_comments(1), {})
        db.close()


class TestNativePages(unittest.TestCase):
    """Calibre manages page counts natively in books_pages_link; the custom
    column labelled 'pages' remains the fallback for older schemas."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_native_pages_in_rows_and_search(self):
        db = CalibreDB(_make_library(self.temp_dir))
        try:
            rows = {b["id"]: b for b in db.get_all_books()}
            self.assertEqual(rows[1]["pages"], 512)
            self.assertIsNone(rows[2]["pages"])
            self.assertEqual(db.search("pages:>400"), {1})
            self.assertEqual(db.field(1, "pages"), 512)
            self.assertEqual(db.get_book(1)["pages"], 512)
        finally:
            db.close()

    def test_custom_column_fallback_when_native_absent(self):
        subdir = os.path.join(self.temp_dir, "fallback")
        os.makedirs(subdir)
        db = CalibreDB(
            _make_library(subdir, with_native_pages=False, with_custom_pages=True)
        )
        try:
            rows = {b["id"]: b for b in db.get_all_books()}
            self.assertIsNone(rows[1]["pages"])  # no native row
            self.assertEqual(rows[2]["pages"], 333)  # from #pages column
            self.assertEqual(db.search("pages:>300"), {2})
        finally:
            db.close()

    def test_native_wins_over_custom_column(self):
        subdir = os.path.join(self.temp_dir, "both")
        os.makedirs(subdir)
        db = CalibreDB(
            _make_library(subdir, with_native_pages=True, with_custom_pages=True)
        )
        try:
            rows = {b["id"]: b for b in db.get_all_books()}
            self.assertEqual(rows[1]["pages"], 512)  # native, not the column
        finally:
            db.close()


class TestLibraryUuidAndFormats(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = _make_library(self.temp_dir)
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO library_id (uuid) VALUES ('lib-uuid-1234')")
        con.commit()
        con.close()
        # Real files so verify= paths resolve.
        d1 = os.path.join(self.temp_dir, "Author A", "Thick Book (1)")
        os.makedirs(d1)
        with open(os.path.join(d1, "cover.jpg"), "wb") as f:
            f.write(b"jpeg")
        d2 = os.path.join(self.temp_dir, "Author A", "Png Cover (2)")
        os.makedirs(d2)
        with open(os.path.join(d2, "cover.png"), "wb") as f:
            f.write(b"png")
        os.makedirs(os.path.join(self.temp_dir, "Author A", "Bare Book (3)"))
        self._extra = os.path.join(self.temp_dir, "extra.db")
        con = sqlite3.connect(self._extra)
        con.execute("CREATE TABLE books (id INTEGER PRIMARY KEY)")
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_library_uuid_roundtrip(self):
        db = CalibreDB(self.db_path)
        try:
            self.assertEqual(db.get_library_uuid(), "lib-uuid-1234")
        finally:
            db.close()

    def test_library_uuid_missing_everything_is_none(self):
        db = CalibreDB(self._extra)
        try:
            self.assertIsNone(db.get_library_uuid())
        finally:
            db.close()

    def test_get_formats_shape(self):
        db = CalibreDB(self.db_path)
        try:
            fmts = db.get_formats(1)
            self.assertIn("EPUB", fmts)
            entry = fmts["EPUB"]
            self.assertEqual(entry["size_bytes"], 2048)
            self.assertEqual(entry["name"], "thick")
            self.assertTrue(
                entry["path"].endswith(
                    os.path.join("Author A", "Thick Book (1)", "thick.epub")
                )
            )
            self.assertEqual(db.get_formats(999), {})
        finally:
            db.close()

    def test_get_cover_path_variants(self):
        db = CalibreDB(self.db_path)
        try:
            c1 = db.get_cover_path(1)
            self.assertTrue(c1 and c1.endswith("cover.jpg"))
            # Issue #10: cover.jpg only, like upstream's COVER_FILE_NAME --
            # a legacy cover.png (pre-1.28.3 set_cover) resolves None, the
            # GUI's own answer, instead of a file Calibre cannot display.
            self.assertIsNone(db.get_cover_path(2))
            self.assertIsNone(db.get_cover_path(3))  # neither file exists
            unverified = db.get_cover_path(3, verify=False)
            self.assertTrue(unverified.endswith("cover.jpg"))
            with self.assertRaises(ValueError):
                db.get_cover_path(999)
        finally:
            db.close()


_SCHEMA_V28 = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
    timestamp TEXT, pubdate TEXT, has_cover INT, last_modified TEXT,
    series_index REAL DEFAULT 1.0, path TEXT, uuid TEXT);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, link TEXT);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT, link TEXT);
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT, name TEXT, uncompressed_size INT);
CREATE TABLE identifiers (book INT, type TEXT, val TEXT);
CREATE TABLE comments (book INT, text TEXT);
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
CREATE TABLE annotations (
    id INTEGER PRIMARY KEY, book INT, format TEXT, user_type TEXT, user TEXT,
    timestamp TEXT, annot_id TEXT, annot_type TEXT, annot_data TEXT,
    searchable_text TEXT
);
CREATE TABLE custom_columns (
    id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT,
    editable BOOL, display TEXT, is_multiple BOOL DEFAULT 0,
    normalized BOOL DEFAULT 0
);
CREATE TABLE custom_column_1 (
    id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT ''
);
CREATE TABLE books_custom_column_1_link (book INT, value INT);
CREATE TABLE custom_column_9 (
    id INTEGER PRIMARY KEY, value INTEGER UNIQUE, link TEXT DEFAULT ''
);
CREATE TABLE books_custom_column_9_link (book INT, value INT);
CREATE TABLE custom_column_3 (
    id INTEGER PRIMARY KEY, value TEXT UNIQUE, link TEXT DEFAULT ''
);
CREATE TABLE books_custom_column_3_link (book INT, value INT);
"""


class TestReadSideV14(unittest.TestCase):
    """Author/entity secondary columns, custom-column display config, the
    generic preferences accessor, grouped-search expansion and the
    ``annotations:`` location."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        con = sqlite3.connect(os.path.join(self.temp_dir, "metadata.db"))
        con.executescript(_SCHEMA_V28)
        con.executemany(
            "INSERT INTO books (id,title,sort,path) VALUES (?,?,?,?)",
            [
                (1, "Ancillary Justice", "Ancillary Justice", "a/aj (1)"),
                (2, "Dune", "Dune", "b/dune (2)"),
            ],
        )
        # Author with true sort key and an author-page URL; second author bare.
        con.executemany(
            "INSERT INTO authors VALUES (?,?,?,?)",
            [
                (1, "Ann Leckie", "Leckie, Ann", "https://example.com/leckie"),
                (2, "Frank Herbert", "", ""),
            ],
        )
        con.executemany(
            "INSERT INTO books_authors_link (book,author) VALUES (?,?)",
            [(1, 1), (2, 2)],
        )
        con.execute("INSERT INTO tags (name, link) VALUES ('Fic.SciFi', '')")
        con.executemany(
            "INSERT INTO books_tags_link (book,tag) VALUES (?,1)", [(1,), (2,)]
        )
        con.execute(
            "INSERT INTO publishers (name,sort,link) VALUES ('Orbit','','https://orbit')"
        )
        con.execute("INSERT INTO books_publishers_link (book,publisher) VALUES (1,1)")
        # Enumeration column with display config (enum values + colors).
        display_json = (
            '{"enum_values": ["Read", "Reading"], "enum_colors": {"Read": "#00ff00"}}'
        )
        con.execute(
            "INSERT INTO custom_columns VALUES "
            "(1,'status','Status','enumeration',1,?,0,1)",
            (display_json,),
        )
        con.execute("INSERT INTO custom_column_1 (value) VALUES ('Read')")
        con.execute("INSERT INTO books_custom_column_1_link VALUES (1,1)")
        # Rating column: Calibre stores custom ratings on the same 0-10
        # internal scale as builtin ratings (4 stars = 8).
        con.execute(
            "INSERT INTO custom_columns VALUES (9,'myrat','My Rat','rating',1,'{}',0,1)"
        )
        con.execute("INSERT INTO custom_column_9 (value) VALUES (8)")
        con.execute("INSERT INTO books_custom_column_9_link VALUES (1,1)")
        # Multi-valued text column: a comma inside a stored value is part
        # of the value, not a separator.
        con.execute(
            "INSERT INTO custom_columns VALUES (3,'crew','Crew','text',1,'{}',1,1)"
        )
        con.execute("INSERT INTO custom_column_3 (value) VALUES ('Doe, John')")
        con.execute("INSERT INTO custom_column_3 (value) VALUES ('Rin')")
        con.executemany(
            "INSERT INTO books_custom_column_3_link (book, value) VALUES (?, ?)",
            [(1, 1), (1, 2)],
        )
        # Annotations feed the annotations: location.
        con.execute(
            "INSERT INTO annotations (book, format, searchable_text, annot_data) "
            "VALUES (1, 'EPUB', 'the night dye was still wet on her hands', '{}')"
        )
        # Preferences exercising the typed accessor.
        prefs = {
            "grouped_search_terms": {"People": ["authors", "series"]},
            "user_categories": {"Favorites": [{"name": "Fic.SciFi", "label": ":tags"}]},
            "tag_browser_category_order": ["authors", "tags"],
            "tag_browser_hidden_categories": ["languages"],
            "field_metadata": {"#status": {"datatype": "enumeration", "colnum": 1}},
            "plain_note": "just a string",
        }
        for key, val in prefs.items():
            con.execute(
                "INSERT INTO preferences (key,val) VALUES (?,?)",
                (key, json.dumps(val)),
            )
        con.commit()
        con.close()
        self.db = CalibreDB(os.path.join(self.temp_dir, "metadata.db"))

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_author_sort_and_link_parallel_arrays(self):
        b = self.db.get_book(1)
        self.assertEqual(b["authors"], ["Ann Leckie"])
        self.assertEqual(b["author_sorts"], ["Leckie, Ann"])
        self.assertEqual(b["author_links"], ["https://example.com/leckie"])
        row = {x["id"]: x for x in self.db.get_all_books()}[2]
        self.assertEqual(row["author_sorts"], [""])  # author has no sort set

    def test_get_entities_shapes(self):
        authors = self.db.get_entities("authors")
        leckie = next(a for a in authors if a["name"] == "Ann Leckie")
        self.assertEqual(leckie["count"], 1)
        self.assertEqual(leckie["sort"], "Leckie, Ann")
        self.assertEqual(leckie["link"], "https://example.com/leckie")
        tags = self.db.get_entities("tags")
        self.assertEqual(tags[0]["name"], "Fic.SciFi")
        self.assertEqual(tags[0]["count"], 2)
        pubs = self.db.get_entities("publishers")
        self.assertEqual(pubs[0]["link"], "https://orbit")

    def test_custom_column_display_config(self):
        cols = self.db.get_custom_columns()
        status = cols["Status"]
        self.assertTrue(status["editable"])
        self.assertTrue(status["normalized"])
        self.assertEqual(status["display"]["enum_values"], ["Read", "Reading"])
        self.assertEqual(status["display"]["enum_colors"], {"Read": "#00ff00"})

    def test_custom_rating_column_surfaces_stars(self):
        # Custom ratings share the builtin rating's internal 0-10 scale;
        # field() surfaces stars so a cc and the builtin compare alike in
        # the engine (the writer's star input mirrors set_rating).
        self.assertEqual(self.db.field(1, "#myrat"), 4.0)
        self.assertIsNone(self.db.field(2, "#myrat"))
        self.assertEqual(self.db.search("#myrat:4"), {1})
        self.assertEqual(self.db.search("#myrat:false"), {2})

    def test_multi_valued_custom_column_keeps_native_lists(self):
        # "Doe, John" is ONE stored value; the old join-on-load and
        # re-split-on-use round-trip turned it into phantom values Doe and
        # John, and count/exact searches lied about the stored data.
        self.assertEqual(self.db.load_custom_column("#crew"), {1: ["Doe, John", "Rin"]})
        self.assertEqual(self.db.field(1, "#crew"), ["Doe, John", "Rin"])
        # Count operator sees two values, not three phantom ones.
        self.assertEqual(self.db.search("#crew:#=2"), {1})
        # Exact match against the full stored value; "=Doe" matches nothing.
        self.assertEqual(self.db.search('#crew:"=Doe, John"'), {1})
        self.assertEqual(self.db.search('#crew:"=Doe"'), set())
        self.assertEqual(self.db.search("#crew:Doe"), {1})  # substring still works

    def test_custom_column_dual_resolution(self):
        # #label, bare label, and display name all reach the same record and
        # load the same values (the write module has taken #label all along).
        by_name = self.db.load_custom_column("Status")
        self.assertEqual(by_name, {1: "Read"})
        self.assertEqual(self.db.load_custom_column("#status"), by_name)
        self.assertEqual(self.db.load_custom_column("status"), by_name)
        # find_custom_column returns the record itself; the label side is
        # case-insensitive and #-prefixed keys never fall through to names.
        rec = self.db.find_custom_column("#STATUS")
        self.assertEqual(rec["label"], "status")
        self.assertIsNone(self.db.find_custom_column("#nope"))
        with self.assertRaises(ValueError):
            self.db.load_custom_column("#nope")

    def test_custom_column_display_name_wins_over_label(self):
        # A bare key matching both a display name and a *different* column's
        # label resolves to the display name: the historical key keeps
        # precedence for backward compatibility.
        con = sqlite3.connect(os.path.join(self.temp_dir, "metadata.db"))
        try:
            # The existing column is label='status', name='Status'; add one
            # whose display name is 'status' so the bare key is ambiguous.
            # Only custom_columns matters: find_custom_column reads metadata.
            con.execute(
                "INSERT INTO custom_columns VALUES "
                "(2,'other','status','text',1,'{}',0,0)"
            )
            con.commit()
        finally:
            con.close()
        rec = self.db.find_custom_column("status")
        self.assertEqual(rec["label"], "other")
        # The #-prefixed form still reaches the original column unambiguously.
        self.assertEqual(self.db.find_custom_column("#status")["label"], "status")

    def test_preferences_accessor(self):
        self.assertEqual(self.db.get_preference("plain_note"), "just a string")
        self.assertEqual(
            self.db.get_preference("user_categories"),
            {"Favorites": [{"name": "Fic.SciFi", "label": ":tags"}]},
        )
        self.assertIsNone(self.db.get_preference("missing"))
        self.assertEqual(self.db.get_preference("missing", 7), 7)

    def test_typed_preference_helpers(self):
        fm = self.db.get_field_metadata()
        self.assertEqual(fm["#status"]["colnum"], 1)
        self.assertEqual(
            self.db.get_grouped_search_terms(), {"People": ["authors", "series"]}
        )
        self.assertIn("Favorites", self.db.get_user_categories())
        state = self.db.get_tag_browser_state()
        self.assertEqual(state["order"], ["authors", "tags"])
        self.assertEqual(state["hidden"], ["languages"])

    def test_grouped_search_expansion(self):
        # People covers authors AND series: Leckie matches via authors,
        # Herbert via authors; "dune" is a title and matches neither member.
        self.assertEqual(self.db.search("People:leckie"), {1})
        self.assertEqual(self.db.search("people:herbert"), {2})
        self.assertEqual(self.db.search("People:dune"), set())
        # Union semantics: a term matching either member finds both books.
        both = self.db.search("(People:leckie or People:herbert)")
        self.assertEqual(both, {1, 2})

    def test_grouped_search_false_inverts(self):
        self.assertEqual(self.db.search("People:false"), set())
        self.assertEqual(self.db.search("not People:false"), {1, 2})

    def test_annotations_location_search(self):
        self.assertEqual(self.db.search('annotations:"dye was still wet"'), {1})
        self.assertEqual(self.db.search("annotations:wet"), {1})
        self.assertEqual(self.db.search("annotations:true"), {1})
        self.assertNotIn(1, self.db.search("annotations:false"))

    def test_bare_terms_do_not_scan_annotations(self):
        # Calibre's all-location excludes annotation text; 'wet' lives only
        # in an annotation, so a bare term must not match book 1 through it.
        self.assertEqual(self.db.search("wet"), set())


_SCHEMA_V16 = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
    timestamp TEXT, pubdate TEXT, has_cover INT, last_modified TEXT,
    series_index REAL DEFAULT 1.0, path TEXT, uuid TEXT);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, link TEXT);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT, link TEXT);
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT,
    item_order INT NOT NULL DEFAULT 0);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT, link TEXT DEFAULT '');
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT, name TEXT,
    uncompressed_size INT);
CREATE TABLE identifiers (book INT, type TEXT, val TEXT);
CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT,
    datatype TEXT, editable BOOL, display TEXT, is_multiple BOOL DEFAULT 0,
    normalized BOOL DEFAULT 0);
CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
CREATE TABLE books_custom_column_2_link (book INT, value INT);
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
CREATE TABLE feeds (id INTEGER PRIMARY KEY, title TEXT, script TEXT);
CREATE TABLE annotations_dirtied (id INTEGER PRIMARY KEY, book INT, UNIQUE(book));
CREATE VIEW tag_browser_tags AS SELECT
    id, name,
    (SELECT COUNT(id) FROM books_tags_link WHERE tag=tags.id) count,
    (SELECT AVG(ratings.rating) FROM books_tags_link AS tl,
            books_ratings_link AS bl, ratings
     WHERE tl.tag=tags.id AND bl.book=tl.book AND ratings.id = bl.rating
       AND ratings.rating <> 0) avg_rating,
    name AS sort
 FROM tags;
CREATE VIEW tag_browser_filtered_tags AS SELECT
    id, name,
    (SELECT COUNT(id) FROM books_tags_link WHERE tag=tags.id
       AND books_list_filter(book)) count,
    0.0 AS avg_rating,
    name AS sort
 FROM tags;
CREATE VIEW tag_browser_custom_column_2 AS SELECT
    id, value,
    (SELECT COUNT(id) FROM books_custom_column_2_link
      WHERE value=custom_column_2.id) count,
    0.0 AS avg_rating,
    value AS sort
 FROM custom_column_2;
CREATE VIEW tag_browser_series AS SELECT
    id, name,
    (SELECT COUNT(id) FROM books_series_link WHERE series=series.id) count,
    0.0 AS avg_rating,
    (title_sort(name)) AS sort
 FROM series;
CREATE VIEW tag_browser_ratings AS SELECT
    id, rating,
    (SELECT COUNT(id) FROM books_ratings_link WHERE rating=ratings.id) count,
    0.0 AS avg_rating,
    rating AS sort
 FROM ratings;
"""


class TestReadSideV16(unittest.TestCase):
    """Completeness mining: feeds, annotations_dirtied, tag_browser views,
    the ratings entity kind, row-shape parity, and language item_order."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(path)
        con.executescript(_SCHEMA_V16)
        con.executemany(
            "INSERT INTO books (id,title,sort,path,uuid) VALUES (?,?,?,?,?)",
            [
                (1, "Alpha", "Alpha", "a/alpha (1)", "uuid-1"),
                (2, "Beta", "Beta", "b/beta (2)", None),
            ],
        )
        con.execute("INSERT INTO authors (name) VALUES ('A. Author')")
        con.executemany(
            "INSERT INTO books_authors_link (book,author) VALUES (?,1)", [(1,), (2,)]
        )
        con.executemany(
            "INSERT INTO tags (id,name) VALUES (?,?)", [(1, "Fic"), (2, "Solo")]
        )
        con.executemany(
            "INSERT INTO books_tags_link (book,tag) VALUES (?,1)", [(1,), (2,)]
        )
        # Two languages where link-id order deliberately contradicts item_order.
        con.executemany(
            "INSERT INTO languages (id,lang_code) VALUES (?,?)",
            [(1, "eng"), (2, "fra")],
        )
        con.executemany(
            "INSERT INTO books_languages_link (id,book,lang_code,item_order) VALUES (?,?,?,?)",
            [(1, 1, 2, 1), (2, 1, 1, 0)],
        )
        # Ratings: rating 4 shared by both books, rating 2 on book 2 only.
        con.executemany(
            "INSERT INTO ratings (id,rating,link) VALUES (?,?,?)",
            [(1, 4, ""), (2, 2, "https://x")],
        )
        con.executemany(
            "INSERT INTO books_ratings_link (book,rating) VALUES (?,?)",
            [(1, 1), (2, 1), (2, 2)],
        )
        con.execute(
            "INSERT INTO data (book,format,name,uncompressed_size) VALUES (1,'EPUB','alpha',1024)"
        )
        con.execute("INSERT INTO identifiers (book,type,val) VALUES (1,'isbn','123')")
        con.execute(
            "INSERT INTO custom_columns VALUES (2,'status','Status','enumeration',1,'{}',0,1)"
        )
        con.execute("INSERT INTO custom_column_2 (value) VALUES ('Read')")
        con.execute("INSERT INTO books_custom_column_2_link VALUES (1,1)")
        con.execute("INSERT INTO series (id,name) VALUES (1,'The Culture')")
        con.execute("INSERT INTO books_series_link (book,series) VALUES (2,1)")
        con.executemany(
            "INSERT INTO feeds (title,script) VALUES (?,?)",
            [("Zed Feed", "z"), ("Abc Feed", "a")],
        )
        con.executemany(
            "INSERT INTO annotations_dirtied (book) VALUES (?)", [(2,), (1,)]
        )
        con.commit()
        con.close()
        self.db = CalibreDB(path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def _old_schema_db(self):
        path = os.path.join(self.temp_dir, "old.db")
        con = sqlite3.connect(path)
        con.executescript(_SCHEMA_V28)
        con.commit()
        con.close()
        return CalibreDB(path)

    def test_get_feeds_sorted_nocase(self):
        feeds = self.db.get_feeds()
        self.assertEqual([f["title"] for f in feeds], ["Abc Feed", "Zed Feed"])
        self.assertEqual(feeds[0]["script"], "a")

    def test_get_annotations_dirtied_books(self):
        self.assertEqual(self.db.get_annotations_dirtied_books(), [1, 2])

    def test_get_tag_browser_counts(self):
        counts = self.db.get_tag_browser_counts()
        # The filtered_* view (books_list_filter) must be skipped; native and
        # custom views read, custom rekeyed to the #label location. The
        # series view's title_sort() dependency is satisfied locally and the
        # ratings view's rating-column spelling is handled.
        self.assertEqual(set(counts), {"tags", "#status", "series", "ratings"})
        fic = next(r for r in counts["tags"] if r["name"] == "Fic")
        self.assertEqual(fic["count"], 2)
        # AVG over the joined rows: book 1 rated 4, book 2 rated 4 AND 2.
        self.assertEqual(fic["avg_rating"], 10 / 3)
        solo = next(r for r in counts["tags"] if r["name"] == "Solo")
        self.assertEqual(solo["count"], 0)
        self.assertIsNone(solo["avg_rating"])
        self.assertEqual(
            counts["#status"],
            [{"id": 1, "name": "Read", "count": 1, "avg_rating": 0.0, "sort": "Read"}],
        )
        self.assertEqual(
            counts["series"],
            [
                {
                    "id": 1,
                    "name": "The Culture",
                    "count": 1,
                    "avg_rating": 0.0,
                    "sort": "Culture, The",
                }
            ],
        )
        self.assertEqual(
            [(r["name"], r["count"]) for r in counts["ratings"]], [("2", 1), ("4", 2)]
        )

    def test_get_tag_browser_counts_degrades_without_views(self):
        db = self._old_schema_db()
        try:
            self.assertEqual(db.get_tag_browser_counts(), {})
        finally:
            db.close()

    def test_get_feeds_and_dirtied_degrade_without_tables(self):
        db = self._old_schema_db()
        try:
            self.assertEqual(db.get_feeds(), [])
            self.assertEqual(db.get_annotations_dirtied_books(), [])
        finally:
            db.close()

    def test_ratings_entity_kind(self):
        ratings = self.db.get_entities("ratings")
        self.assertEqual(
            [(r["name"], r["count"]) for r in ratings],
            [("2", 1), ("4", 2)],  # numeric order, half-star int as text
        )
        self.assertEqual(ratings[0]["link"], "https://x")
        with self.assertRaises(ValueError):
            self.db.get_entities("nope")

    def test_row_shape_parity_between_get_book_and_get_all_books(self):
        row = {b["id"]: b for b in self.db.get_all_books()}[1]
        book = self.db.get_book(1)
        self.assertEqual(sorted(row.keys()), sorted(book.keys()))
        for key in ("size", "uuid", "identifiers", "pages", "languages"):
            self.assertEqual(row[key], book[key], key)
        self.assertEqual(row["uuid"], "uuid-1")
        self.assertIsNone(self.db.get_book(2)["uuid"] or None)
        self.assertEqual(book["identifiers"], {"isbn": "123"})
        self.assertEqual(row["size"], 1024)

    def test_languages_ordered_by_item_order(self):
        # Link ids say fra(1), eng(2); item_order says eng first.
        self.assertEqual(self.db.get_book(1)["languages"], ["eng", "fra"])
        row = {b["id"]: b for b in self.db.get_all_books()}[1]
        self.assertEqual(row["languages"], ["eng", "fra"])

    def test_languages_old_schema_falls_back_to_link_order(self):
        db = self._old_schema_db()
        try:
            con = sqlite3.connect(db.db_path)
            con.execute("INSERT INTO books (id,title) VALUES (1,'Old Book')")
            con.executemany(
                "INSERT INTO languages (id,lang_code) VALUES (?,?)",
                [(1, "eng"), (2, "fra")],
            )
            con.executemany(
                "INSERT INTO books_languages_link (id,book,lang_code) VALUES (?,?,?)",
                [(1, 1, 2), (2, 1, 1)],  # fra first by link id
            )
            con.commit()
            con.close()
            self.assertEqual(db.get_book(1)["languages"], ["fra", "eng"])
        finally:
            db.close()


class TestDossierAndPathIndex(unittest.TestCase):
    """Phase 9: get_book_dossier (the composed deep fetch) and the
    format-path index (every catalogued format path → book id)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        con = sqlite3.connect(os.path.join(self.temp_dir, "metadata.db"))
        con.executescript(_SCHEMA_V27)
        # Extractor tables the dossier composes; empty ones degrade to [].
        con.executescript(
            """
            CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INT,
                format TEXT, user_type TEXT, user TEXT, timestamp TEXT,
                annot_id TEXT, annot_type TEXT, annot_data TEXT,
                searchable_text TEXT);
            CREATE TABLE last_read_positions (id INTEGER PRIMARY KEY, book INT,
                format TEXT, user TEXT, device TEXT, cfi TEXT, epoch INT,
                pos_frac REAL);
            CREATE TABLE books_plugin_data (book INT, name TEXT, val TEXT);
            CREATE TABLE conversion_options (book INT, format TEXT, data BLOB);
            """
        )
        con.executemany(
            "INSERT INTO books (id,title,sort,path,has_cover) VALUES (?,?,?,?,?)",
            [(1, "Dossier Book", "Dossier Book", "Auth/Dossier Book (1)", 1)],
        )
        con.execute("INSERT INTO authors VALUES (1, 'Auth', 'Auth, A')")
        con.execute("INSERT INTO books_authors_link (book, author) VALUES (1, 1)")
        con.execute(
            "INSERT INTO data (book, format, name, uncompressed_size)"
            " VALUES (1, 'EPUB', 'dossier', 2048)"
        )
        con.execute(
            "INSERT INTO comments (book, text) VALUES (1, '<p>Deep &amp; rich.</p>')"
        )
        con.execute(
            "INSERT INTO annotations (book, format, searchable_text, annot_data)"
            " VALUES (1, 'EPUB', 'a highlight', '{}')"
        )
        con.execute(
            "INSERT INTO last_read_positions (book, format, user, device, cfi,"
            " epoch, pos_frac) VALUES (1, 'EPUB', 'brandon', 'kobo', 'cfi/2', 7, 0.5)"
        )
        con.execute(
            "INSERT INTO books_plugin_data (book, name, val) VALUES (1, 'wordcount', '99000')"
        )
        con.execute(
            "INSERT INTO conversion_options (book, format, data) VALUES (1, 'EPUB', X'00')"
        )
        # A Pattern-B int custom column.
        con.execute(
            "INSERT INTO custom_columns (id, label, name, datatype, is_multiple)"
            " VALUES (1, 'pages_orig', 'Original Pages', 'int', 0)"
        )
        con.execute("CREATE TABLE custom_column_1 (book INT, value INT)")
        con.execute("INSERT INTO custom_column_1 (book, value) VALUES (1, 611)")
        # A cover file on disk so the dossier's cover_path resolves.
        os.makedirs(os.path.join(self.temp_dir, "Auth", "Dossier Book (1)"))
        with open(
            os.path.join(self.temp_dir, "Auth", "Dossier Book (1)", "cover.jpg"), "wb"
        ) as f:
            f.write(b"\xff\xd8fake")
        con.commit()
        con.close()
        self.db = CalibreDB(os.path.join(self.temp_dir, "metadata.db"))

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_dossier_composes_everything(self):
        d = self.db.get_book_dossier(1)
        self.assertIsNotNone(d)
        self.assertEqual(d["book"]["title"], "Dossier Book")
        self.assertEqual(
            d["cover_path"],
            os.path.join(self.temp_dir, "Auth", "Dossier Book (1)", "cover.jpg"),
        )
        self.assertEqual(d["formats"]["EPUB"]["name"], "dossier")
        self.assertEqual(
            d["custom_columns"],
            {
                "#pages_orig": {
                    "name": "Original Pages",
                    "datatype": "int",
                    "value": 611,
                }
            },
        )
        self.assertEqual(len(d["annotations"]), 1)
        self.assertEqual(d["reading_positions"][0]["device"], "kobo")
        self.assertEqual(d["plugin_data"][0]["name"], "wordcount")
        self.assertEqual(len(d["conversion_overrides"]), 1)
        self.assertNotIn("comments", d)

    def test_dossier_comments_flag(self):
        d = self.db.get_book_dossier(1, include_comments=True)
        self.assertEqual(d["comments"]["html"], "<p>Deep &amp; rich.</p>")
        self.assertEqual(d["comments"]["plain"], "Deep & rich.")

    def test_dossier_unknown_book_is_none(self):
        self.assertIsNone(self.db.get_book_dossier(999))

    def test_format_path_index_and_lookup(self):
        idx = self.db.format_path_index()
        expected = os.path.join(
            self.temp_dir, "Auth", "Dossier Book (1)", "dossier.epub"
        )
        self.assertEqual(idx[os.path.normcase(os.path.normpath(expected))], 1)
        # Reverse lookup survives redundant separators and dot segments.
        noisy = os.path.join(
            self.temp_dir, "Auth", ".", "Dossier Book (1)", "", "dossier.epub"
        )
        self.assertEqual(self.db.find_book_by_path(noisy), 1)
        # A relative spelling resolves against the process cwd only via
        # abspath — a nonexistent absolute path just misses.
        self.assertIsNone(self.db.find_book_by_path("/nowhere/thick.epub"))

    def test_format_path_index_pins_posix_case_semantics(self):
        # The docstrings' "differently-cased spellings" tolerance holds only
        # where normcase folds case (Windows). On POSIX normcase is the
        # identity, so a different-case spelling must NOT resolve; bindery
        # re-normalizes with resolve().lower() for its own lookups.
        if os.name != "posix":
            self.skipTest("POSIX-only case semantics")
        exact = os.path.join(self.temp_dir, "Auth", "Dossier Book (1)", "dossier.epub")
        self.assertEqual(self.db.find_book_by_path(exact), 1)
        wrong_case = os.path.join(
            self.temp_dir, "auth", "DOSSIER BOOK (1)", "DOSSIER.EPUB"
        )
        self.assertIsNone(self.db.find_book_by_path(wrong_case))


class TestReadApis(unittest.TestCase):
    """Six documented read APIs the 2026-09-08 sweep found untested."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT,
                last_modified TEXT, series_index REAL, path TEXT,
                has_cover INTEGER
            );
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,
                book INTEGER, tag INTEGER);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY,
                book INTEGER, type TEXT, val TEXT);
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,
                book INTEGER, series INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT,
                sort TEXT, link TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,
                book INTEGER, author INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY,
                book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,
                book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY,
                book INTEGER, lang_code INTEGER);
            INSERT INTO books (id, title, sort, path) VALUES
                (1, 'Alpha', 'Alpha', 'p1'), (2, 'Beta', 'Beta', 'p2');
            INSERT INTO data (book, format, uncompressed_size, name) VALUES
                (1, 'EPUB', 1000, 'a'), (1, 'MOBI', 500, 'b'),
                (2, 'EPUB', 10, 'c');
            INSERT INTO tags (name) VALUES ('Fic'), ('Lonesome');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 1);
            INSERT INTO identifiers (book, type, val) VALUES (1, 'isbn', '123');
            INSERT INTO preferences (key, val) VALUES
                ('virtual_libraries', '{"Wing": "tags:Fic"}');
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_get_format_stats(self):
        self.assertEqual(
            self.db.get_format_stats(),
            {
                "EPUB": {"count": 2, "bytes": 1010},
                "MOBI": {"count": 1, "bytes": 500},
            },
        )

    def test_get_identifiers(self):
        self.assertEqual(self.db.get_identifiers(1), {"isbn": "123"})
        self.assertEqual(self.db.get_identifiers(2), {})

    def test_count_books_raw_then_cached(self):
        # Before any cache populates the count comes from SQL; afterwards
        # from the all-ids cache. Both agree.
        self.assertEqual(self.db.count_books(), 2)
        self.db.get_all_books()
        self.assertEqual(self.db.count_books(), 2)
        self.db.all_ids()
        self.assertEqual(self.db.count_books(), 2)

    def test_get_virtual_libraries(self):
        self.assertEqual(self.db.get_virtual_libraries(), {"Wing": "tags:Fic"})
        # Cached: the same dict comes back on the second call.
        self.assertIs(self.db.get_virtual_libraries(), self.db.get_virtual_libraries())

    def test_get_all_tags(self):
        self.assertEqual(self.db.get_all_tags(), ["Fic", "Lonesome"])

    def test_get_tag_counts_includes_zero_count_tags(self):
        # LEFT JOIN semantics: a tag held by no book still reports 0.
        self.assertEqual(self.db.get_tag_counts(), [("Fic", 2), ("Lonesome", 0)])


class TestCorruptPrefsAndDegradation(unittest.TestCase):
    """The :913 sweep findings: a corrupt or non-dict preferences payload
    used to crash every read touching it, and get_book()/search() crashed
    on ancient schemas where get_all_books() degrades gracefully."""

    def _build(self, prefs, with_identifiers=True, with_comments=True):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        tables = [
            (
                "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
                " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
                " series_index REAL, path TEXT, has_cover INTEGER)"
            ),
            "CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT)",
            "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER)",
            "CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT)",
            "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER)",
            "CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)",
            "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER)",
            "CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT)",
            "CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER)",
            "CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)",
            "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER)",
            "CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT)",
            "CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER)",
            (
                "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format"
                " TEXT, uncompressed_size INTEGER, name TEXT)"
            ),
            "CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT)",
        ]
        if with_identifiers:
            tables.append(
                "CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER,"
                " type TEXT, val TEXT)"
            )
        if with_comments:
            tables.append(
                "CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER, text TEXT)"
            )
        for ddl in tables:
            conn.execute(ddl)
        conn.execute("INSERT INTO books (id, title, sort) VALUES (1, 'T', 'T')")
        for key, val in prefs.items():
            conn.execute("INSERT INTO preferences (key, val) VALUES (?, ?)", (key, val))
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_corrupt_virtual_libraries_degrades_to_empty(self):
        self._build({"virtual_libraries": "not json {"})
        self.assertEqual(self.db.get_virtual_libraries(), {})
        with self.assertRaises(ValueError):
            self.db.resolve_vl("Anything")  # unknown, not a crash

    def test_non_dict_saved_searches_degrade_to_empty(self):
        self._build({"saved_searches": "[1, 2, 3]"})
        self.assertEqual(self.db.get_saved_searches(), {})

    def test_search_works_with_corrupt_prefs(self):
        self._build({"virtual_libraries": "corrupt", "saved_searches": "also corrupt"})
        self.assertEqual(self.db.search("T"), {1})

    def test_missing_identifiers_and_comments_tables_degrade(self):
        self._build({}, with_identifiers=False, with_comments=False)
        book = self.db.get_book(1)
        self.assertEqual(book["identifiers"], {})
        self.assertEqual(self.db.field(1, "comments"), "")
        self.assertEqual(self.db.search("T"), {1})  # the search view builds
        self.assertEqual(self.db.get_identifiers(1), {})


class TestReadSidePapercuts(unittest.TestCase):
    """The :925 sweep list: sentinel pubdate sorts dateless, duplicate
    ratings links do not fan rows out."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT,
                last_modified TEXT, series_index REAL, path TEXT,
                has_cover INTEGER
            );
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                uncompressed_size INTEGER, name TEXT);
            INSERT INTO books (id, title, sort, pubdate) VALUES
                (1, 'Sentinel', 'Sentinel', '0101-01-01 00:00:00+00:00'),
                (2, 'Real', 'Real', '1990-06-01 00:00:00+00:00');
            INSERT INTO ratings (rating) VALUES (8);
            -- duplicate links: the shape old schemas allow
            INSERT INTO books_ratings_link (book, rating) VALUES (1, 1), (1, 1);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_sentinel_pubdate_sorts_as_dateless(self):
        # The 0101-01-01 sentinel used to sort as a real early date, so
        # undated books came FIRST on descending pubdate.
        rows = self.db.list_books(sort="pubdate")
        self.assertEqual([r["id"] for r in rows], [2, 1])
        rows = self.db.list_books(sort="pubdate", descending=True)
        self.assertEqual([r["id"] for r in rows], [2, 1])

    def test_duplicate_ratings_links_do_not_fan_out_rows(self):
        self.assertEqual(len(self.db.get_all_books()), 2)
        self.assertIsNone(self.db.get_all_books()[0]["rating"])


class TestDupScreeningAndExport(unittest.TestCase):
    """find_candidate_duplicates and export_rows: the promoted APIs the
    2026-09-09 decision round approved."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT,
                last_modified TEXT, series_index REAL, path TEXT,
                has_cover INTEGER
            );
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                uncompressed_size INTEGER, name TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
                editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
                is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
            );
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT UNIQUE, link TEXT DEFAULT '');
            CREATE TABLE books_custom_column_1_link (book INTEGER, value INTEGER, UNIQUE(book, value));
            INSERT INTO books (id, title, sort, path) VALUES
                (1, 'The Capital: A Critique', 'Capital, The', 'p1'),
                (2, 'capital', 'capital', 'p2'),
                (3, 'Other Work', 'Other Work', 'p3');
            INSERT INTO authors (name) VALUES ('Karl Marx'), ('Someone Else');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (2, 1), (3, 2);
            INSERT INTO identifiers (book, type, val) VALUES (1, 'isbn', '978-0-00-000000-0');
            INSERT INTO custom_columns VALUES (1,'crew','Crew','text',1,'{}',1,1);
            INSERT INTO custom_column_1 (value) VALUES ('Doe, John');
            INSERT INTO books_custom_column_1_link VALUES (1, 1);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_isbn_rule_wins_and_tolerates_separators(self):
        self.assertEqual(
            self.db.find_candidate_duplicates(
                "Unrelated", ["Nobody"], isbn="9780000000000"
            ),
            [{"id": 1, "matched_by": "isbn"}],
        )
        # Hyphenated query against the hyphenated stored value.
        self.assertEqual(
            self.db.find_candidate_duplicates("X", ["Y"], isbn="978-0-00-000000-0"),
            [{"id": 1, "matched_by": "isbn"}],
        )

    def test_title_author_rule_normalizes(self):
        # Article and subtitle scrubbing: 'The Capital: A Critique' and
        # 'capital' normalize to the same key; first author must match too.
        self.assertEqual(
            self.db.find_candidate_duplicates("Capital: Reviewed", ["Karl Marx"]),
            [
                {"id": 1, "matched_by": "title_author"},
                {"id": 2, "matched_by": "title_author"},
            ],
        )
        self.assertEqual(
            self.db.find_candidate_duplicates("capital", ["Someone Else"]),
            [],
        )

    def test_export_rows_flatten_custom_columns(self):
        rows = {r["id"]: r for r in self.db.export_rows()}
        self.assertEqual(rows[1]["#crew"], ["Doe, John"])
        # Uniform key set: a book without a value carries None, not a
        # missing key, so CSV writers get stable columns.
        self.assertIsNone(rows[2]["#crew"])
        # The standard flat fields ride along.
        self.assertEqual(rows[1]["title"], "The Capital: A Critique")
        self.assertEqual(rows[1]["identifiers"], {"isbn": "978-0-00-000000-0"})
        # ids filter and custom-column opt-out.
        filtered = self.db.export_rows(ids={3}, include_custom=False)
        self.assertEqual([r["id"] for r in filtered], [3])
        self.assertNotIn("#crew", filtered[0])


class TestRefreshBoundary(TestReadApis):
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
        # The holder must be usable from the releaser thread
        # (check_same_thread=False); its default would silently kill the
        # thread on the first touch and never release the lock. The
        # release lands at ~6s: after the probe's own 5s busy window has
        # failed into the snapshot path (so a snapshot is actually taken)
        # and well before the 10s leash.
        holder = sqlite3.connect(self.db_path, check_same_thread=False)
        holder.execute("CREATE TABLE scratch (x)")
        holder.commit()
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("INSERT INTO scratch VALUES (1)")
        CalibreDB.SNAPSHOT_LEASH = 10.0
        thread_errors: list[Exception] = []

        def release_soon():
            try:
                # 6s: after the probe's own 5s busy window has failed into
                # the snapshot path, well before the 10s leash.
                time.sleep(6.0)
                holder.rollback()
                holder.close()
            except Exception as e:  # surfaced below, never silent
                thread_errors.append(e)

        releaser = threading.Thread(target=release_soon)
        releaser.start()
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                db = CalibreDB(self.db_path)
            self.assertEqual(thread_errors, [])
            self.assertIsNotNone(db._tmp_path)  # the snapshot exists
            tmp = db._tmp_path
            self.assertTrue(os.path.exists(tmp))
            self.assertEqual(db.count_books(), 1)  # committed state only
            db.close()
            self.assertFalse(os.path.exists(tmp))  # cleaned up on close
        finally:
            releaser.join()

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


class TestPageMetadata(unittest.TestCase):
    """get_page_metadata: the books_pages_link auxiliary columns (1.18)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT)"
        )
        conn.executemany(
            "INSERT INTO books (id, title, sort) VALUES (?,?,?)",
            [(1, "One", "One"), (2, "Two", "Two")],
        )
        # The native table's real shape (upstream schema_upgrades.py:853-862).
        conn.execute(
            "CREATE TABLE books_pages_link ("
            " book INTEGER PRIMARY KEY, pages INTEGER DEFAULT 0 NOT NULL,"
            " algorithm INTEGER DEFAULT 0 NOT NULL,"
            " format TEXT DEFAULT '' NOT NULL COLLATE NOCASE,"
            " format_size INTEGER DEFAULT 0 NOT NULL,"
            " timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
            " needs_scan INTEGER NOT NULL DEFAULT 0 CHECK(needs_scan IN (0, 1)))"
        )
        conn.executemany(
            "INSERT INTO books_pages_link (book, pages, algorithm, format,"
            " format_size, timestamp, needs_scan) VALUES (?,?,?,?,?,?,?)",
            [
                (2, 312, 1, "EPUB", 456789, "2024-05-01 10:00:00", 1),
                (1, 200, 0, "", 0, "2024-01-02 03:04:05", 0),
            ],
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_full_rows_keyed_by_book(self):
        meta = self.db.get_page_metadata()
        self.assertEqual(list(meta), [1, 2])  # ascending id order
        self.assertEqual(
            meta[2],
            {
                "book": 2,
                "pages": 312,
                "algorithm": 1,
                "format": "EPUB",
                "format_size": 456789,
                "timestamp": "2024-05-01 10:00:00",
                "needs_scan": True,
            },
        )
        self.assertFalse(meta[1]["needs_scan"])

    def test_scoped_to_one_book(self):
        meta = self.db.get_page_metadata(book_id=2)
        self.assertEqual(list(meta), [2])

    def test_schema_without_the_table_degrades(self):
        other = os.path.join(self.temp_dir, "lib2")
        os.makedirs(other)
        bare = sqlite3.connect(os.path.join(other, "metadata.db"))
        bare.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        bare.commit()
        bare.close()
        with CalibreDB(os.path.join(other, "metadata.db")) as db:
            self.assertEqual(db.get_page_metadata(), {})


class TestFTSSidecar(unittest.TestCase):
    """The full-text-search.db sidecar reads (1.18): get_book_text,
    get_text_extractions, search_book_text over the plain books_text table."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        conn.executemany(
            "INSERT INTO books (id, title, sort, series_index, path,"
            " has_cover) VALUES (?,?,?,?,?,0)",
            [
                (1, "Zebra", "Zebra", 1.0, "Zebra (1)"),
                (2, "Mango", "Mango", 1.0, "Mango (2)"),
            ],
        )
        conn.commit()
        conn.close()
        # The sidecar: the plain books_text table (upstream fts_sqlite.sql
        # shape, sans the FTS5 virtual tables, which stdlib sqlite cannot
        # even create without Calibre's custom tokenizer).
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (
                id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
                format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE,
                UNIQUE(book, format)
            );
            CREATE TABLE books_text (
                id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL,
                timestamp REAL NOT NULL,
                format TEXT NOT NULL COLLATE NOCASE,
                format_hash TEXT NOT NULL COLLATE NOCASE,
                format_size INTEGER NOT NULL DEFAULT 0,
                searchable_text TEXT NOT NULL DEFAULT '',
                text_size INTEGER NOT NULL DEFAULT 0,
                text_hash TEXT NOT NULL COLLATE NOCASE DEFAULT '',
                err_msg TEXT DEFAULT '',
                UNIQUE(book, format)
            );
            """
        )
        fts.execute(
            "INSERT INTO books_text (book, timestamp, format, format_hash,"
            " format_size, searchable_text, text_size, text_hash, err_msg)"
            " VALUES (1, 1700000000.0, 'EPUB', 'h1', 100, 'The quick cafe', 14,"
            " 't1', '')"
        )
        fts.execute(
            "INSERT INTO books_text (book, timestamp, format, format_hash,"
            " format_size, searchable_text, text_size, text_hash, err_msg)"
            " VALUES (1, 1700000001.0, 'MOBI', 'h2', 200, '', 0, '',"
            " 'This book has DRM')"
        )
        fts.execute(
            "INSERT INTO books_text (book, timestamp, format, format_hash,"
            " format_size, searchable_text, text_size, text_hash, err_msg)"
            " VALUES (2, 1700000002.0, 'EPUB', 'h3', 300, 'Le cafe au lait',"
            " 15, 't3', '')"
        )
        fts.commit()
        fts.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_get_book_text_full_row(self):
        row = self.db.get_book_text(1, "EPUB")
        self.assertIsNotNone(row)
        self.assertEqual(row["book"], 1)
        self.assertEqual(row["format"], "EPUB")
        self.assertEqual(row["searchable_text"], "The quick cafe")
        self.assertEqual(row["format_size"], 100)
        self.assertEqual(row["format_hash"], "h1")
        self.assertEqual(row["text_size"], 14)
        self.assertEqual(row["text_hash"], "t1")
        self.assertEqual(row["err_msg"], "")

    def test_get_book_text_fmt_case_insensitive(self):
        self.assertEqual(self.db.get_book_text(1, "epub")["format"], "EPUB")
        self.assertEqual(
            self.db.get_book_text(1, "Mobi")["err_msg"], "This book has DRM"
        )

    def test_get_book_text_misses_return_none(self):
        self.assertIsNone(self.db.get_book_text(1, "AZW3"))  # no such row
        self.assertIsNone(self.db.get_book_text(99, "EPUB"))  # no such book
        self.assertIsNone(self.db.get_book_text(2, "MOBI"))

    def test_get_book_text_without_sidecar(self):
        other = os.path.join(self.temp_dir, "lib2")
        os.makedirs(other)
        os.link(self.db_path, os.path.join(other, "metadata.db"))
        with CalibreDB(os.path.join(other, "metadata.db")) as db:
            self.assertIsNone(db.get_book_text(1, "EPUB"))
            self.assertEqual(db.get_text_extractions(), [])
            self.assertEqual(db.search_book_text("cafe"), {})

    def test_get_text_extractions_omit_the_text(self):
        rows = self.db.get_text_extractions()
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["book"] for r in rows], [1, 1, 2])  # sorted
        self.assertNotIn("searchable_text", rows[0])
        self.assertEqual(
            [(r["format"], r["err_msg"]) for r in rows if r["book"] == 1],
            [("EPUB", ""), ("MOBI", "This book has DRM")],
        )

    def test_get_text_extractions_scoped_to_one_book(self):
        rows = self.db.get_text_extractions(book_id=2)
        self.assertEqual([r["format"] for r in rows], ["EPUB"])

    def test_search_book_text_folds_case_and_accents(self):
        hits = self.db.search_book_text("CAFE")
        self.assertEqual(hits, {1: {"EPUB"}, 2: {"EPUB"}})
        # Folded accents: 'café' IS 'cafe' after folding, so the accent
        # discriminator is the surrounding text ('café au' only fits book 2).
        self.assertEqual(self.db.search_book_text("café au"), {2: {"EPUB"}})
        self.assertEqual(self.db.search_book_text("quick cafe"), {1: {"EPUB"}})

    def test_search_book_text_uses_an_iterable_cursor(self):
        from unittest.mock import patch

        class Sidecar:
            def execute(self, sql, params):
                return iter(
                    (
                        {
                            "book": 1,
                            "format": "epub",
                            "searchable_text": "a searchable passage",
                        },
                        {
                            "book": 2,
                            "format": "pdf",
                            "searchable_text": "a searchable passage",
                        },
                    )
                )

        with (
            CalibreDB(self.db_path) as db,
            patch.object(db, "_fts_connect", return_value=Sidecar()),
        ):
            self.assertEqual(db.search_book_text("searchable", ids={1}), {1: {"EPUB"}})

    def test_search_book_text_filters(self):
        self.assertEqual(self.db.search_book_text("cafe", fmt="mobi"), {})
        self.assertEqual(self.db.search_book_text("cafe", ids={1}), {1: {"EPUB"}})
        self.assertEqual(self.db.search_book_text("nomatch"), {})

    def test_search_book_text_empty_query_raises(self):
        with self.assertRaises(ValueError):
            self.db.search_book_text("")

    def test_get_dirtied_formats_lists_the_queue(self):
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executemany(
            "INSERT INTO dirtied_formats (book, format) VALUES (?, ?)",
            [(2, "epub"), (1, "MOBI"), (1, "epub")],
        )
        fts.commit()
        fts.close()
        # Sorted by book then format, formats uppercased as stored.
        self.assertEqual(
            self.db.get_dirtied_formats(), [(1, "EPUB"), (1, "MOBI"), (2, "EPUB")]
        )

    def test_get_dirtied_formats_empty_without_queue_or_sidecar(self):
        # A sidecar with no queue rows yet...
        self.assertEqual(self.db.get_dirtied_formats(), [])
        # ...and no sidecar at all.
        other = os.path.join(self.temp_dir, "lib2")
        os.makedirs(other)
        os.link(self.db_path, os.path.join(other, "metadata.db"))
        db = CalibreDB(os.path.join(other, "metadata.db"))
        try:
            self.assertEqual(db.get_dirtied_formats(), [])
        finally:
            db.close()

    def test_refresh_rediscovers_a_late_sidecar(self):
        other = os.path.join(self.temp_dir, "lib3")
        os.makedirs(other)
        os.link(self.db_path, os.path.join(other, "metadata.db"))
        db = CalibreDB(os.path.join(other, "metadata.db"))
        try:
            self.assertIsNone(db.get_book_text(1, "EPUB"))  # cached as absent
            os.link(
                os.path.join(self.temp_dir, "full-text-search.db"),
                os.path.join(other, "full-text-search.db"),
            )
            db.refresh()
            self.assertEqual(db.get_book_text(1, "EPUB")["format"], "EPUB")
        finally:
            db.close()


class TestCustomSeriesIndex(unittest.TestCase):
    """`#label_index` made real for custom series columns, plus the
    normalized value-table `link` column read (1.18, roadmap A.3/A.6)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " series_index REAL)"
        )
        conn.executemany(
            "INSERT INTO books (id, title, sort, series_index) VALUES (?,?,?,1.0)",
            [(1, "One", "One"), (2, "Two", "Two"), (3, "Three", "Three")],
        )
        conn.execute(
            "CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT,"
            " name TEXT, datatype TEXT, is_multiple INTEGER, editable INTEGER,"
            " display TEXT, normalized INTEGER)"
        )
        # 'mys': the custom series column. 'foo_index': a REAL column whose
        # exact label collides with the derived-token spelling.
        conn.executemany(
            "INSERT INTO custom_columns VALUES (?,?,?,?,?,'{}',0,1)",
            [
                (1, "mys", "My Series", "series", 0),
                (2, "foo_index", "F", "text", 0),
            ],
        )
        conn.executescript(
            """
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT,
                link TEXT NOT NULL DEFAULT '');
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY,
                book INTEGER, value INTEGER, extra FLOAT);
            CREATE TABLE books_custom_column_2_link (id INTEGER PRIMARY KEY,
                book INTEGER, value INTEGER);
            """
        )
        conn.executemany(
            "INSERT INTO custom_column_1 (id, value, link) VALUES (?,?,?)",
            [(1, "Dawn", "https://example.com/1"), (2, "Day", ""), (3, "Dusk", "")],
        )
        # Book ids: index 1.5, 3.5; book 3's row carries a NULL extra.
        conn.executemany(
            "INSERT INTO books_custom_column_1_link (book, value, extra)"
            " VALUES (?,?,?)",
            [(1, 1, 1.5), (2, 2, 3.5), (3, 3, None)],
        )
        conn.executemany(
            "INSERT INTO custom_column_2 (id, value) VALUES (?,?)", [(1, "X")]
        )
        conn.execute(
            "INSERT INTO books_custom_column_2_link (book, value) VALUES (1, 1)"
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_field_serves_the_series_index(self):
        self.assertEqual(self.db.field(1, "#mys_index"), 1.5)
        self.assertEqual(self.db.field(2, "#mys_index"), 3.5)
        self.assertIsNone(self.db.field(3, "#mys_index"))  # NULL extra
        self.assertIsNone(self.db.field(99, "#mys_index"))

    def test_search_over_the_index_location(self):
        # The engine already registered `#mys_index` as a float location;
        # this is the search that silently matched nothing before the fix.
        self.assertEqual(self.db.search("#mys_index:>2"), {2})
        self.assertEqual(self.db.search("#mys_index:1.5"), {1})
        self.assertEqual(self.db.search("#mys_index:true"), {1, 2})
        self.assertEqual(self.db.search("#mys_index:false"), {3})

    def test_load_custom_column_shape_unchanged(self):
        self.assertEqual(
            self.db.load_custom_column("#mys"),
            {1: "Dawn", 2: "Day", 3: "Dusk"},
        )

    def test_exact_label_wins_over_the_derived_token(self):
        # A real column literally labeled `foo_index` resolves to itself.
        self.assertEqual(self.db.field(1, "#foo_index"), "X")
        self.assertEqual(self.db.search("#foo_index:X"), {1})

    def test_custom_column_links(self):
        with self.assertWarnsRegex(DeprecationWarning, "get_all_link_maps_for_book"):
            self.assertEqual(
                self.db.custom_column_links("#mys"), {1: "https://example.com/1"}
            )
        # Empty-string and NULL links are both absent; direct-storage
        # columns have no links at all.
        with self.assertWarns(DeprecationWarning):
            self.assertEqual(self.db.custom_column_links("#foo_index"), {})
        # Unknown column: empty, never an error.
        with self.assertWarns(DeprecationWarning):
            self.assertEqual(self.db.custom_column_links("#nope"), {})
        self.assertFalse(hasattr(self.db, "_custom_link_cache"))

    def test_ancient_link_table_without_extra_degrades(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_column_9 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_9_link (id INTEGER PRIMARY KEY,
                book INTEGER, value INTEGER);
            INSERT INTO custom_columns VALUES (9, 'old', 'Old', 'series',
                0, 1, '{}', 1);
            INSERT INTO custom_column_9 (id, value) VALUES (1, 'Ancient');
            INSERT INTO books_custom_column_9_link (book, value) VALUES (1, 1);
            """
        )
        conn.commit()
        conn.close()
        self.db.refresh()
        self.assertIsNone(self.db.field(1, "#old_index"))
        self.assertEqual(self.db.field(1, "#old"), "Ancient")


class TestPrecedentTags(unittest.TestCase):
    """precedent_tags: the tag-by-precedent suggestion read (1.22).

    Promoted verbatim from CalibreQuarry's run.py phase-3 prompt, which
    had grown the only raw four-table JOIN in a consumer: an engine read
    belongs here. Two deltas from the promoted form, both deliberate:
    results are ORDER BY name (the original relied on SQLite's arbitrary
    DISTINCT order) and the limit is a parameter (was a hardcoded 12).
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,
                book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,
                book INTEGER, tag INTEGER);
            INSERT INTO authors VALUES (1, 'Herbert, Frank'),
                (2, 'herbert, frank'), (3, 'Austen, Jane');
            INSERT INTO books VALUES (1), (2), (3);
            INSERT INTO books_authors_link VALUES (1, 1, 1), (2, 2, 2),
                (3, 3, 3);
            INSERT INTO tags VALUES (1, 'Fic.SciFi'), (2, 'Dune'),
                (3, 'Fic.Classic');
            INSERT INTO books_tags_link VALUES (1, 1, 1), (2, 1, 2),
                (3, 2, 2), (4, 3, 3);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_distinct_tags_across_an_authors_books(self):
        self.assertEqual(
            self.db.precedent_tags(["Herbert, Frank"]), ["Dune", "Fic.SciFi"]
        )

    def test_author_match_is_case_insensitive(self):
        # Both spellings link books carrying Dune; NOCASE resolves them
        # to the same author set (the promoted JOIN's COLLATE NOCASE).
        self.assertEqual(
            self.db.precedent_tags(["HERBERT, FRANK"]), ["Dune", "Fic.SciFi"]
        )

    def test_unknown_author_yields_nothing(self):
        self.assertEqual(self.db.precedent_tags(["Nobody, Alice"]), [])

    def test_empty_authors_short_circuits(self):
        self.assertEqual(self.db.precedent_tags([]), [])

    def test_limit_caps_the_result(self):
        self.assertEqual(self.db.precedent_tags(["Herbert, Frank"], limit=1), ["Dune"])


class TestResidueReads(TestCalibreDB):
    """The Carrel residue trio (1.24, Phase 14): get_book_by_uuid (the
    Calibre-Companion endpoint shape), get_entity_book_ids (the id-set half
    of get_entities), get_all_formats (the bulk formats map)."""

    def setUp(self):
        super().setUp()
        self.conn.execute("ALTER TABLE books ADD COLUMN uuid TEXT")
        self.conn.execute("UPDATE books SET uuid = ? WHERE id = 1", ("uuid-one",))
        self.conn.execute(
            "INSERT INTO tags (name) VALUES ('Fiction'), ('Fiction.Scifi'), ('Fiction.Scifi.Space'), ('History')"
        )
        for book, tag in ((1, 1), (1, 2), (1, 3), (2, 4)):
            self.conn.execute(
                "INSERT INTO books_tags_link (book, tag) VALUES (?, ?)", (book, tag)
            )
        self.conn.execute(
            "INSERT INTO series (id, name, sort) VALUES (1, 'Wing Series', 'Wing Series')"
        )
        self.conn.execute("INSERT INTO books_series_link (book, series) VALUES (2, 1)")
        self.conn.execute(
            "INSERT INTO publishers (id, name, sort) VALUES (1, 'Small Press', 'Small Press')"
        )
        self.conn.execute(
            "INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1)"
        )
        self.conn.commit()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def test_get_book_by_uuid(self):
        row = self.db.get_book_by_uuid("uuid-one")
        self.assertIsNotNone(row)
        self.assertEqual(row["id"], 1)
        self.assertEqual(row["title"], "Book 1")
        # Case-insensitive, trimmed; unknown is None; blank is None.
        self.assertEqual(self.db.get_book_by_uuid("  UUID-ONE ")["id"], 1)
        self.assertIsNone(self.db.get_book_by_uuid("uuid-nope"))
        self.assertIsNone(self.db.get_book_by_uuid(""))
        self.assertIsNone(self.db.get_book_by_uuid(None))

    def test_get_book_by_uuid_duplicate_rows_first_wins(self):
        # Review pass on #36: the old SQL fetchone returned the lowest
        # rowid among duplicate-uuid rows (corrupt/hand-built tables only;
        # real libraries have unique uuids). The lazy map preserves that:
        # first row wins, the later duplicate never overrides.
        self.conn.execute("UPDATE books SET uuid = ? WHERE id = 2", ("dup",))
        self.conn.execute("UPDATE books SET uuid = ? WHERE id = 1", ("dup",))
        self.conn.commit()
        # The rows were hydrated before the updates: refresh() is the
        # documented coherence boundary for long-lived holders.
        self.db.refresh()
        row = self.db.get_book_by_uuid("dup")
        self.assertIsNotNone(row)
        self.assertEqual(row["id"], 1)

    def test_get_entity_book_ids_tags_are_anchored_subtrees(self):
        # 'Fiction' covers the tag and its whole subtree; 'History' is exact.
        self.assertEqual(self.db.get_entity_book_ids("tags", "Fiction"), {1})
        self.assertEqual(self.db.get_entity_book_ids("tags", "Fiction.Scifi"), {1})
        self.assertEqual(
            self.db.get_entity_book_ids("tags", "fiction.scifi.space"), {1}
        )
        self.assertEqual(self.db.get_entity_book_ids("tags", "History"), {2})
        self.assertEqual(self.db.get_entity_book_ids("tags", "Fict"), set())

    def test_get_entity_book_ids_other_kinds(self):
        self.assertEqual(self.db.get_entity_book_ids("authors", "author"), {1, 2})
        self.assertEqual(self.db.get_entity_book_ids("series", "wing series"), {2})
        self.assertEqual(self.db.get_entity_book_ids("publishers", "Nobody"), set())
        # The publisher row key is singular on the hydrated rows
        # (_BOOK_SELECT projects ``p.name as publisher``); the plural kind
        # used to miss every book (issue #13). Case-insensitive, like the
        # other kinds.
        self.assertEqual(self.db.get_entity_book_ids("publishers", "Small Press"), {1})
        self.assertEqual(self.db.get_entity_book_ids("publishers", "small press"), {1})
        with self.assertRaises(ValueError):
            self.db.get_entity_book_ids("ratings", "4")
        with self.assertRaises(ValueError):
            self.db.get_entity_book_ids("nope", "x")
        self.assertEqual(self.db.get_entity_book_ids("tags", ""), set())

    def test_get_all_formats(self):
        # The base fixture catalogues EPUB for book 1 and PDF for book 2.
        self.assertEqual(self.db.get_all_formats(), {1: ["EPUB"], 2: ["PDF"]})
        from unittest.mock import patch

        # Return a fresh result without re-deriving the cached format map.
        with patch.object(
            self.db, "get_all_books", side_effect=AssertionError("cache miss")
        ):
            self.assertEqual(self.db.get_all_formats(), {1: ["EPUB"], 2: ["PDF"]})
        # refresh() clears the map with everything else.
        self.conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name)"
            " VALUES (1, 'MOBI', 10, 'BookOne')"
        )
        self.conn.commit()
        self.db.refresh()
        self.assertEqual(self.db.get_all_formats(), {1: ["EPUB", "MOBI"], 2: ["PDF"]})


class TestFacetCounts(TestCalibreDB):
    def test_duplicate_locations_dedupe(self):
        # Review pass on #36: the single-pass shape shares one counts dict
        # per location; a repeated location must dedupe, not double-tally.
        single = self.db.facet_counts_for_ids(None, ["tags"])
        duped = self.db.facet_counts_for_ids(None, ["tags", "tags"])
        self.assertEqual(single, duped)

    """facet_counts / facet_counts_for_ids (1.24, Phase 14): per-value
    counts over a restricted result set, the seam Phase 18's restricted
    tag browser reuses."""

    def setUp(self):
        super().setUp()
        # Book 1: Author / Scifi + Space opera tags / series / rated 5
        # stars; book 2: Author / History tag / no series / unrated.
        self.conn.execute(
            "INSERT INTO tags (id, name) VALUES (1, 'Scifi'), (2, 'Scifi.Space'), (3, 'History')"
        )
        self.conn.execute(
            "INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (1, 2), (2, 3)"
        )
        self.conn.execute("INSERT INTO ratings (id, rating) VALUES (1, 10)")
        self.conn.execute("INSERT INTO books_ratings_link (book, rating) VALUES (1, 1)")
        self.conn.execute(
            "UPDATE books SET series_index = 1.0, path = 'x' WHERE id IN (1, 2)"
        )
        self.conn.execute(
            "INSERT INTO series (id, name, sort) VALUES (1, 'Wing Series', 'Wing')"
        )
        self.conn.execute("INSERT INTO books_series_link (book, series) VALUES (1, 1)")
        self.conn.commit()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def test_counts_are_restricted_to_the_result_set(self):
        facets = self.db.facet_counts("authors:Author")
        self.assertEqual(facets["authors"], [("Author", 2)])
        self.assertEqual(
            facets["tags"], [("History", 1), ("Scifi", 1), ("Scifi.Space", 1)]
        )
        self.assertEqual(facets["series"], [("Wing Series", 1)])
        self.assertEqual(facets["publisher"], [])
        self.assertEqual(facets["rating"], [(5.0, 1)])

    def test_restriction_changes_the_answer(self):
        everything = self.db.facet_counts_for_ids(None)
        self.assertEqual(
            everything["tags"], [("History", 1), ("Scifi", 1), ("Scifi.Space", 1)]
        )
        only_one = self.db.facet_counts_for_ids({1})
        self.assertEqual(only_one["tags"], [("Scifi", 1), ("Scifi.Space", 1)])
        self.assertEqual(only_one["series"], [("Wing Series", 1)])

    def test_locations_restrict_and_unknown_raises(self):
        facets = self.db.facet_counts_for_ids(None, locations=("tags",))
        self.assertEqual(list(facets), ["tags"])
        with self.assertRaises(ValueError):
            self.db.facet_counts_for_ids(None, locations=("title",))
        with self.assertRaises(ValueError):
            self.db.facet_counts_for_ids(None, locations=("#nope",))

    def test_custom_column_facet_by_label(self):
        self.conn.execute(
            "INSERT INTO custom_columns (id, label, name, datatype, is_multiple)"
            " VALUES (1, 'aud', 'Audience', 'text', 0)"
        )
        self.conn.execute(
            "CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, book INTEGER UNIQUE, value TEXT)"
        )
        self.conn.execute(
            "INSERT INTO custom_column_1 (book, value) VALUES (1, 'Adults')"
        )
        self.conn.commit()
        self.db.refresh()
        facets = self.db.facet_counts_for_ids(None, locations=("#aud",))
        self.assertEqual(facets["#aud"], [("Adults", 1)])


class TestCustomColumnIdCastAndComposite(unittest.TestCase):
    """L2.5/L2.12: a corrupt store's TEXT custom_columns.id must never
    reach f-string SQL raw (the Wave-13 quoted-identifier defense's
    siblings), and composite columns read as a documented empty (computed,
    not stored) instead of a stderr warning from a failed table probe."""

    def _make(self, col_id, datatype="text", storage=True):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, has_cover INTEGER,"
            " last_modified TEXT, series_index REAL, path TEXT)"
        )
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'One')")
        conn.execute(
            "CREATE TABLE custom_columns (id TEXT PRIMARY KEY, label TEXT,"
            " name TEXT, datatype TEXT, is_multiple INTEGER)"
        )
        conn.execute(
            "INSERT INTO custom_columns VALUES (?, 'aud', 'Audience', ?, 1)",
            (col_id, datatype),
        )
        if storage:
            conn.execute(
                "CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, value TEXT)"
            )
            conn.execute("INSERT INTO custom_column_2 (value) VALUES ('Youth')")
            conn.execute(
                "CREATE TABLE books_custom_column_2_link (id INTEGER PRIMARY KEY,"
                " book INTEGER, value INTEGER, UNIQUE(book, value))"
            )
            conn.execute(
                "INSERT INTO books_custom_column_2_link (book, value) VALUES (1, 1)"
            )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_numeric_text_id_still_resolves(self):
        self._make("2")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.load_custom_column("#aud"), {1: ["Youth"]})

    def test_non_numeric_text_id_raises_clean_valueerror(self):
        self._make("2; DROP TABLE books")
        with CalibreDB(self.db_path) as db:
            self.assertRaises(ValueError, db.load_custom_column, "#aud")

    def test_composite_column_reads_as_documented_empty(self):
        self._make("3", datatype="composite", storage=False)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.load_custom_column("#aud"), {})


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


class TestAnnotationsDecoded(unittest.TestCase):
    """1.23: the decoded renderer-facing annotation view; the
    annotations: location keeps answering from the bulk text map."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.executemany(
            "INSERT INTO books (id, title) VALUES (?, ?)", [(1, "One"), (2, "Two")]
        )
        conn.execute(
            "CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT, user_type TEXT, user TEXT, timestamp TEXT,"
            " annot_id TEXT, annot_type TEXT, annot_data TEXT,"
            " searchable_text TEXT)"
        )
        conn.executemany(
            "INSERT INTO annotations (book, format, annot_id, annot_type,"
            " annot_data, searchable_text) VALUES (?, 'EPUB', ?, ?, ?, ?)",
            [
                (
                    1,
                    "a1",
                    "highlight",
                    (
                        '{"type": "highlight", "highlighted_text": "quoted words",'
                        ' "notes": "a note", "style": {"kind": "color", "which": "yellow"},'
                        ' "start_cfi": "epubcfi(/4)", "end_cfi": "epubcfi(/4/2)",'
                        ' "spine_index": 3, "spine_name": "chapter1"}'
                    ),
                    "quoted words\x1f a note",
                ),
                (1, "a2", "bookmark", '{"type": "bookmark", "title": "Mark"}', "Mark"),
                (2, "a3", "highlight", "not-json", "raw text"),
            ],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_decoded_view_projects_renderer_fields(self):
        with CalibreDB(self.db_path) as db:
            rows = db.get_annotations_decoded(1)
        self.assertEqual(
            rows,
            [
                {
                    "book": 1,
                    "format": "EPUB",
                    "kind": "highlight",
                    "annot_id": "a1",
                    "timestamp": None,
                    "text": "quoted words",
                    "notes": "a note",
                    "title": None,
                },
                {
                    "book": 1,
                    "format": "EPUB",
                    "kind": "bookmark",
                    "annot_id": "a2",
                    "timestamp": None,
                    "text": None,
                    "notes": None,
                    "title": "Mark",
                },
            ],
        )

    def test_decoded_view_reads_real_highlight_payloads(self):
        # Issue #34.1: the reader now takes the passage from
        # `highlighted_text`, Calibre's real JSON key -- the old bare
        # `text` probe read None on every real highlight while the
        # synthetic fixture happened to carry `text`.
        with CalibreDB(self.db_path) as db:
            rows = db.get_annotations_decoded(1)
        self.assertEqual(rows[0]["text"], "quoted words")
        self.assertEqual(rows[0]["notes"], "a note")

    def test_decoded_view_survives_unparseable_payloads(self):
        with CalibreDB(self.db_path) as db:
            rows = db.get_annotations_decoded(2)
        self.assertEqual(rows[0]["kind"], "highlight")
        self.assertIsNone(rows[0]["text"])
        self.assertIsNone(rows[0]["notes"])

    def test_decoded_view_scopes_and_defaults(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(len(db.get_annotations_decoded()), 3)
            self.assertEqual(db.get_annotations_decoded(99), [])

    def test_annotations_search_still_answers_from_the_text(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search("annotations:quoted"), {1})
            self.assertEqual(db.search("annotations:mark"), {1})
            self.assertEqual(db.search("annotations:true"), {1, 2})
            self.assertEqual(db.search("annotations:false"), set())


class TestCoverBytesAndFreshness(unittest.TestCase):
    """get_cover_bytes / get_cover_last_modified: the web-frontend half (1.25)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = _make_library(self.temp_dir)
        d1 = os.path.join(self.temp_dir, "Author A", "Thick Book (1)")
        os.makedirs(d1)
        with open(os.path.join(d1, "cover.jpg"), "wb") as f:
            f.write(b"jpeg-bytes")
        d2 = os.path.join(self.temp_dir, "Author A", "Png Cover (2)")
        os.makedirs(d2)
        with open(os.path.join(d2, "cover.png"), "wb") as f:
            f.write(b"png-bytes")
        os.makedirs(os.path.join(self.temp_dir, "Author A", "Bare Book (3)"))

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_cover_bytes_roundtrip_and_legacy_png_reads_none(self):
        # Issue #10: cover.jpg only. A legacy png-only book reads as None
        # (the GUI's answer) rather than bytes Calibre can never display.
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_cover_bytes(1), b"jpeg-bytes")
            self.assertIsNone(db.get_cover_bytes(2))

    def test_cover_bytes_none_without_file(self):
        with CalibreDB(self.db_path) as db:
            self.assertIsNone(db.get_cover_bytes(3))

    def test_cover_bytes_unknown_book_raises(self):
        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            db.get_cover_bytes(999)

    def test_cover_last_modified_is_aware_utc_or_none(self):

        with CalibreDB(self.db_path) as db:
            stamp = db.get_cover_last_modified(1)
            self.assertIsNotNone(stamp)
            self.assertEqual(stamp.tzinfo, UTC)
            self.assertIsNone(db.get_cover_last_modified(3))

    def test_cover_last_modified_unknown_book_raises(self):
        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            db.get_cover_last_modified(999)

    def test_cover_bytes_follow_the_file_when_it_changes(self):
        d1 = os.path.join(self.temp_dir, "Author A", "Thick Book (1)")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_cover_bytes(1), b"jpeg-bytes")
        with open(os.path.join(d1, "cover.jpg"), "wb") as f:
            f.write(b"replaced")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_cover_bytes(1), b"replaced")


class TestInverseLibraryMaps(unittest.TestCase):
    """virtual_libraries_for_books: the inverse VL map (1.25, Phase 16)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1, display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 0);
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
            INSERT INTO books (id, title, sort, path, has_cover) VALUES
                (1, 'Alpha Book', 'Alpha Book', 'A/Alpha (1)', 0),
                (2, 'Beta Book', 'Beta Book', 'A/Beta (2)', 0),
                (3, 'Gamma Book', 'Gamma Book', 'A/Gamma (3)', 0);
            INSERT INTO authors (id, name, sort) VALUES (1, 'Ann Alpha', 'Alpha, Ann');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (2, 1);
            INSERT INTO tags (id, name) VALUES (1, 'Alpha'), (2, 'Beta');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 1), (2, 2);
            INSERT INTO preferences (key, val) VALUES ('virtual_libraries', ?), ('virtual_libraries2', NULL);
            """
        )
        # Three wings: two healthy, one whose expression references a missing
        # target (the per-name fault-isolation case).
        vl_json = '{"Alpha Wing": "tags:Alpha", "Beta Wing": "tags:Beta", "Broken": "vl:\\"Missing\\""}'
        con.execute(
            "UPDATE preferences SET val = ? WHERE key = 'virtual_libraries'",
            (vl_json,),
        )
        con.execute("DELETE FROM preferences WHERE key = 'virtual_libraries2'")
        # A composite custom column (no storage) so the inverse user-category
        # map can prove composite members fall out as no match, not an error.
        con.execute(
            "INSERT INTO custom_columns (id,label,name,datatype,is_multiple) "
            "VALUES (1,'comp','Composite','composite',0)"
        )
        uc_json = (
            '{"Favorites": [["Alpha", "tags"], ["Ann Alpha", "authors"]], '
            '"Comp Cat": [["x", "#comp"]], '
            '"Nowhere": [["Ghost", "publisher"]]}'
        )
        con.execute(
            "INSERT INTO preferences (key, val) VALUES ('user_categories', ?)",
            (uc_json,),
        )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_map_names_the_wings_per_book(self):
        result = self.db.virtual_libraries_for_books()
        self.assertEqual(result[1], ("Alpha Wing",))
        self.assertEqual(result[2], ("Alpha Wing", "Beta Wing"))
        self.assertEqual(result[3], ())

    def test_restriction_answers_only_the_asked_ids(self):
        result = self.db.virtual_libraries_for_books([3, 999])
        self.assertEqual(result, {3: (), 999: ()})

    def test_broken_wing_is_skipped_with_a_warning(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = self.db.virtual_libraries_for_books()
        self.assertNotIn("Broken", result[1])
        self.assertIn("Broken", err.getvalue())

    def test_refresh_picks_up_preference_changes(self):
        self.assertEqual(self.db.virtual_libraries_for_books()[1], ("Alpha Wing",))
        self.assertFalse(self.db.external_changes_detected())  # prime the baseline
        con = sqlite3.connect(self.db_path)
        con.execute(
            "UPDATE preferences SET val = ? WHERE key = 'virtual_libraries'",
            ('{"Gamma Wing": "title:Gamma"}',),
        )
        con.commit()
        con.close()
        self.assertTrue(self.db.external_changes_detected())
        self.db.refresh()
        result = self.db.virtual_libraries_for_books()
        self.assertEqual(result[3], ("Gamma Wing",))
        self.assertEqual(result[1], ())


class TestInverseUserCategories(TestInverseLibraryMaps):
    """user_categories_for_books: the inverse @Name map (1.25, Phase 16).

    Rides TestInverseLibraryMaps' fixture (books 1/2 tagged+authored, book 3
    bare; a composite column and three user categories defined)."""

    def test_members_list_what_each_book_holds(self):
        result = self.db.user_categories_for_books()
        self.assertEqual(
            result[1]["Favorites"], [["Alpha", "tags"], ["Ann Alpha", "authors"]]
        )
        self.assertEqual(
            result[2]["Favorites"], [["Alpha", "tags"], ["Ann Alpha", "authors"]]
        )
        # Book 3 holds nothing anywhere, but every category key is present.
        self.assertEqual(result[3], {"Favorites": [], "Comp Cat": [], "Nowhere": []})

    def test_restriction_answers_only_the_asked_ids(self):
        result = self.db.user_categories_for_books([3])
        self.assertEqual(list(result), [3])
        self.assertEqual(result[3]["Favorites"], [])

    def test_composite_member_matches_nothing_without_erroring(self):
        result = self.db.user_categories_for_books([1, 2])
        self.assertEqual(result[1]["Comp Cat"], [])
        self.assertEqual(result[2]["Comp Cat"], [])

    def test_unknown_member_location_matches_nothing(self):
        result = self.db.user_categories_for_books([1])
        self.assertEqual(result[1]["Nowhere"], [])

    def test_agrees_with_the_name_search_location(self):
        # The documented construction guarantee: the members this inverse map
        # lists are exactly the books @Name:<category> matches.
        for book_id in (1, 2, 3):
            for ucat in ("Favorites", "Nowhere"):
                listed = {
                    name
                    for name, _loc in self.db.user_categories_for_books([book_id])[
                        book_id
                    ][ucat]
                }
                if listed:
                    self.assertIn(book_id, self.db.search(f"@{ucat}:true"))
                else:
                    self.assertNotIn(book_id, self.db.search(f"@{ucat}:true"))


class TestFormatHashAndMetadata(unittest.TestCase):
    """format_hash / format_metadata: the file-changed detector pair (1.25)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = _make_library(self.temp_dir)
        d1 = os.path.join(self.temp_dir, "Author A", "Thick Book (1)")
        os.makedirs(d1)
        self.epub = os.path.join(d1, "thick.epub")
        with open(self.epub, "wb") as f:
            f.write(b"EPUB-CONTENTS-v1")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_hash_is_the_file_sha256(self):
        import hashlib

        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.format_hash(1, "EPUB"),
                hashlib.sha256(b"EPUB-CONTENTS-v1").hexdigest(),
            )
            self.assertEqual(db.format_hash(1, "epub"), db.format_hash(1, "EPUB"))

    def test_hash_follows_a_file_swap(self):
        with CalibreDB(self.db_path) as db:
            before = db.format_hash(1, "EPUB")
        with open(self.epub, "wb") as f:
            f.write(b"EPUB-CONTENTS-v2")
        with CalibreDB(self.db_path) as db:
            self.assertNotEqual(db.format_hash(1, "EPUB"), before)

    def test_hash_errors_follow_get_format_path(self):
        with CalibreDB(self.db_path) as db:
            with self.assertRaises(ValueError):
                db.format_hash(1, "MOBI")  # not catalogued
            with self.assertRaises(ValueError):
                db.format_hash(999, "EPUB")  # unknown book

    def test_format_metadata_reports_disk_facts(self):
        from datetime import UTC

        with CalibreDB(self.db_path) as db:
            meta = db.format_metadata(1, "EPUB")
            self.assertEqual(meta["path"], self.epub)
            self.assertEqual(meta["size"], len(b"EPUB-CONTENTS-v1"))
            self.assertEqual(meta["mtime"].tzinfo, UTC)


class TestFormatsBulk(unittest.TestCase):
    """get_formats_bulk: stored per-format rows for many books (#139).

    The fixture pins the two values the API must never confuse: the
    STORED ``data.uncompressed_size`` (what the reader returns) and the
    file's real byte count on disk (what only format_metadata measures).
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        conn.executemany(
            "INSERT INTO books (id, title, sort, path, has_cover) VALUES (?,?,?,?,1)",
            [
                (1, "Multi Book", "Multi Book", "Auth A/Multi Book (1)"),
                (2, "Solo Book", "Solo Book", "Auth A/Solo Book (2)"),
                (3, "Bare Book", "Bare Book", "Auth A/Bare Book (3)"),
                (4, "Poison Book", "Poison Book", "Auth A/Poison Book (4)"),
            ],
        )
        conn.execute(
            "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,"
            " uncompressed_size INTEGER, name TEXT)"
        )
        conn.executemany(
            "INSERT INTO data (book, format, name, uncompressed_size) VALUES (?,?,?,?)",
            [
                (1, "EPUB", "multi", 1111),
                (1, "PDF", "multi", 2222),
                (1, "MOBI", "multi", 3333),
                (2, "epub", "solo", 4444),
                # A NULL format value and an unresolvable catalogued name:
                # both rows must be skipped, not raised over.
                (2, None, "solo", 1),
                (4, "EPUB", "", 5555),
            ],
        )
        conn.commit()
        conn.close()
        # Book 1's EPUB exists with a byte count that deliberately differs
        # from the stored 1111; book 2's file does not exist at all.
        d1 = os.path.join(self.temp_dir, "Auth A", "Multi Book (1)")
        os.makedirs(d1)
        self.epub = os.path.join(d1, "multi.epub")
        with open(self.epub, "wb") as f:
            f.write(b"x" * 100)

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_bulk_mirrors_per_book_reader(self):
        with CalibreDB(self.db_path) as db:
            bulk = db.get_formats_bulk()
            # Formatless book 3 and poison-named book 4 are absent.
            self.assertEqual(set(bulk), {1, 2})
            for book_id in bulk:
                self.assertEqual(bulk[book_id], db.get_formats(book_id))
            self.assertEqual(sorted(bulk[1]), ["EPUB", "MOBI", "PDF"])
            # Lowercase-catalogued rows key uppercase, like the per-book read;
            # the NULL-format row is skipped.
            self.assertEqual(sorted(bulk[2]), ["EPUB"])

    def test_unresolvable_rows_skipped_not_raised(self):
        # The bulk contract is "paths where available": book 4's empty
        # catalogued name is skipped wholesale (the book drops out), while
        # the per-book reader raises for its own book's row.
        with CalibreDB(self.db_path) as db:
            self.assertNotIn(4, db.get_formats_bulk())
            with self.assertRaises(ValueError):
                db.get_formats(4)
            # A scoped selection still answers over a library that carries
            # the poison row.
            self.assertEqual(db.get_formats_bulk([4]), {})
            self.assertEqual(sorted(db.get_formats_bulk([1, 4])), [1])

    def test_outer_map_copied_on_return(self):
        # Mutating the returned outer map must not corrupt later reads
        # (get_all_books's copy-the-container direction; inner per-book
        # maps are shared, like get_all_books's rows).
        with CalibreDB(self.db_path) as db:
            whole = db.get_formats_bulk()
            whole.clear()
            self.assertEqual(sorted(db.get_formats_bulk()), [1, 2])
            scoped = db.get_formats_bulk([1])
            scoped.clear()
            self.assertIn(1, db.get_formats_bulk([1]))

    def test_stored_size_not_disk_size(self):
        with CalibreDB(self.db_path) as db:
            rows = db.get_formats_bulk()
        self.assertEqual(rows[1]["EPUB"]["size_bytes"], 1111)
        # The on-disk file is a different size; the file's presence must not
        # sway the stored answer.
        self.assertEqual(os.path.getsize(self.epub), 100)
        self.assertEqual(rows[1]["EPUB"]["path"], self.epub)
        # No file on disk still reads the stored count.
        self.assertEqual(rows[2]["EPUB"]["size_bytes"], 4444)
        self.assertEqual(
            rows[2]["EPUB"]["path"],
            os.path.join(self.temp_dir, "Auth A", "Solo Book (2)", "solo.epub"),
        )

    def test_scoped_selection(self):
        with CalibreDB(self.db_path) as db:
            whole = db.get_formats_bulk()
            self.assertEqual(db.get_formats_bulk([1]), {1: whole[1]})
            self.assertEqual(db.get_formats_bulk([2, 1]), {1: whole[1], 2: whole[2]})
            self.assertEqual(db.get_formats_bulk([1, 999]), {1: whole[1]})
            self.assertEqual(db.get_formats_bulk([999]), {})
            self.assertEqual(db.get_formats_bulk([]), {})

    def test_query_count_and_cache(self):
        with CalibreDB(self.db_path) as db:
            statements: list[str] = []
            db.conn.set_trace_callback(statements.append)
            db.get_formats_bulk()
            self.assertEqual(len(statements), 1)
            db.conn.set_trace_callback(None)
            # Warm cache: whole-library and scoped repeats read nothing.
            statements.clear()
            db.conn.set_trace_callback(statements.append)
            db.get_formats_bulk()
            db.get_formats_bulk([1])
            self.assertEqual(len(statements), 0)
            db.conn.set_trace_callback(None)
            db.refresh()
            statements.clear()
            db.conn.set_trace_callback(statements.append)
            db.get_formats_bulk([2])
            self.assertEqual(len(statements), 1)
            db.conn.set_trace_callback(None)

    def test_legacy_schema_size_none(self):
        legacy = os.path.join(self.temp_dir, "legacy", "metadata.db")
        os.makedirs(os.path.dirname(legacy))
        conn = sqlite3.connect(legacy)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        conn.execute(
            "INSERT INTO books (id, title, sort, path) VALUES (1, 'T', 'T', 'a/T (1)')"
        )
        conn.execute(
            "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,"
            " name TEXT)"
        )
        conn.execute("INSERT INTO data (book, format, name) VALUES (1, 'EPUB', 't')")
        conn.commit()
        conn.close()
        with CalibreDB(legacy) as db:
            bulk = db.get_formats_bulk()
            self.assertEqual(bulk[1]["EPUB"]["size_bytes"], None)
            self.assertEqual(bulk[1], db.get_formats(1))


class TestBackupPathIndex(unittest.TestCase):
    """backup_path_index: one-query sidecar path map (#152).

    The fixture pins the parity the issue asks for: every mapped path is
    one the per-book reader reads bytes from, and every book the per-book
    reader answers None for (no directory, no sidecar yet, no path at all)
    or raises for (escaped path) is absent from the map.
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        conn.executemany(
            "INSERT INTO books (id, title, sort, path, has_cover) VALUES (?,?,?,?,1)",
            [
                (1, "Backed Book", "Backed Book", "Auth A/Backed Book (1)"),
                (2, "Pending Book", "Pending Book", "Auth A/Pending Book (2)"),
                (3, "Bare Book", "Bare Book", "Auth A/Bare Book (3)"),
                (4, "Poison Book", "Poison Book", "../Escape (4)"),
                (5, "Pathless Book", "Pathless Book", ""),
            ],
        )
        conn.commit()
        conn.close()
        # Book 1's directory carries the sidecar Calibre's backup thread
        # writes; book 2's directory exists but the sidecar has not been
        # written yet; book 3 has no directory at all; book 4's catalogued
        # path escapes the library; book 5 is catalogued pathless.
        d1 = os.path.join(self.temp_dir, "Auth A", "Backed Book (1)")
        os.makedirs(d1)
        self.opf1 = os.path.join(d1, "metadata.opf")
        with open(self.opf1, "wb") as f:
            f.write(b"<opf>book one</opf>")
        os.makedirs(os.path.join(self.temp_dir, "Auth A", "Pending Book (2)"))

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_index_mirrors_per_book_reader(self):
        with CalibreDB(self.db_path) as db:
            index = db.backup_path_index()
            self.assertEqual(index, {1: self.opf1})
            # Every mapped path is one the per-book reader reads bytes
            # from; every absent book is one the per-book reader answers
            # None for.
            for book_id, path in index.items():
                with open(path, "rb") as f:
                    self.assertEqual(db.read_backup(book_id), f.read())
            for absent in (2, 3, 5):
                self.assertIsNone(db.read_backup(absent))
            # The escaped path is the divergence case: the per-book reader
            # raises for its own book's invalid row; the index omits it.
            self.assertNotIn(4, db.backup_path_index())
            with self.assertRaises(ValueError):
                db.read_backup(4)

    def test_scoped_selection(self):
        with CalibreDB(self.db_path) as db:
            whole = db.backup_path_index()
            self.assertEqual(db.backup_path_index([1]), {1: whole[1]})
            self.assertEqual(db.backup_path_index([1, 999]), {1: whole[1]})
            self.assertEqual(db.backup_path_index([999]), {})
            self.assertEqual(db.backup_path_index([]), {})
            # Absent-by-sidecar and absent-by-path books stay absent when
            # selected explicitly.
            self.assertEqual(db.backup_path_index([2, 3, 4, 5]), {})

    def test_outer_map_copied_on_return(self):
        with CalibreDB(self.db_path) as db:
            whole = db.backup_path_index()
            whole.clear()
            self.assertEqual(db.backup_path_index(), {1: self.opf1})
            scoped = db.backup_path_index([1])
            scoped.clear()
            self.assertIn(1, db.backup_path_index([1]))

    def test_query_count_and_cache(self):
        with CalibreDB(self.db_path) as db:
            statements: list[str] = []
            db.conn.set_trace_callback(statements.append)
            db.backup_path_index()
            # One books query for the whole pass, the issue's own ask.
            self.assertEqual(len(statements), 1)
            self.assertIn("books", statements[0])
            db.conn.set_trace_callback(None)
            # Warm cache: whole-library and scoped repeats read nothing.
            statements.clear()
            db.conn.set_trace_callback(statements.append)
            db.backup_path_index()
            db.backup_path_index([1])
            self.assertEqual(len(statements), 0)
            db.conn.set_trace_callback(None)
            db.refresh()
            statements.clear()
            db.conn.set_trace_callback(statements.append)
            db.backup_path_index([2])
            self.assertEqual(len(statements), 1)
            db.conn.set_trace_callback(None)

    def test_sidecar_written_after_cache_needs_refresh(self):
        # The stat rides the cache build, not the query: a sidecar written
        # after the map was built stays unmapped until refresh() drops the
        # cache, the documented coherence boundary.
        pending = os.path.join(
            self.temp_dir, "Auth A", "Pending Book (2)", "metadata.opf"
        )
        with CalibreDB(self.db_path) as db:
            self.assertNotIn(2, db.backup_path_index())
            with open(pending, "wb") as f:
                f.write(b"<opf>late</opf>")
            self.assertNotIn(2, db.backup_path_index())
            db.refresh()
            self.assertEqual(db.backup_path_index(), {1: self.opf1, 2: pending})


class TestBooksByDateBuckets(unittest.TestCase):
    """books_by_year / books_by_month over any date field (1.25, Phase 16)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1, display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 0);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, book INTEGER, value TEXT, link TEXT DEFAULT '');
            INSERT INTO books (id, title, sort, path, has_cover, pubdate, timestamp) VALUES
                (1, 'One', 'One', 'a/1', 0, '1991-10-01 00:00:00+00:00', '2020-01-15 00:00:00+00:00'),
                (2, 'Two', 'Two', 'a/2', 0, '1991-03-05 00:00:00+00:00', '2021-07-02 00:00:00+00:00'),
                (3, 'Three', 'Three', 'a/3', 0, NULL, '2020-01-15 00:00:00+00:00'),
                (4, 'Sentinel', 'Sentinel', 'a/4', 0, '0101-01-01 00:00:00+00:00', '2019-12-31 00:00:00+00:00');
            INSERT INTO custom_columns (id,label,name,datatype,is_multiple) VALUES (1,'acquired','Acquired','datetime',0);
            INSERT INTO custom_column_1 (book, value) VALUES
                (1, '2022-05-05 00:00:00+00:00'), (2, '2022-05-05 00:00:00+00:00');
            """
        )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_pubdate_years_skip_null_and_sentinel(self):
        result = self.db.books_by_year()
        self.assertEqual(result, {1991: {1, 2}})

    def test_timestamp_years(self):
        result = self.db.books_by_year("timestamp")
        self.assertEqual(result, {2019: {4}, 2020: {1, 3}, 2021: {2}})

    def test_month_buckets_key_on_tuples(self):
        result = self.db.books_by_month("timestamp")
        self.assertEqual(
            result,
            {
                (2019, 12): {4},
                (2020, 1): {1, 3},
                (2021, 7): {2},
            },
        )

    def test_custom_date_column_by_label(self):
        result = self.db.books_by_year("#acquired")
        self.assertEqual(result, {2022: {1, 2}})

    def test_restriction_narrows_the_buckets(self):
        result = self.db.books_by_year("timestamp", ids=[1, 4])
        self.assertEqual(result, {2019: {4}, 2020: {1}})

    def test_unknown_and_non_date_fields_raise(self):
        with self.assertRaises(ValueError):
            self.db.books_by_year("nope")
        with self.assertRaises(ValueError):
            self.db.books_by_year("title")


class TestNextSeriesNum(unittest.TestCase):
    """get_next_series_num_for: the preference-aware next number (1.25)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1, display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 0);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER, extra REAL);
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
            INSERT INTO books (id, title, sort, path, has_cover, series_index) VALUES
                (1, 'A1', 'A1', 'a/1', 0, 1.0), (2, 'A2', 'A2', 'a/2', 0, 3.0),
                (3, 'A5', 'A5', 'a/3', 0, 5.0), (4, 'B1', 'B1', 'a/4', 0, 1.0),
                (5, 'Other', 'Other', 'a/5', 0, 9.0);
            INSERT INTO series (id, name) VALUES (1, 'Radch'), (2, 'Vorkosigan');
            INSERT INTO books_series_link (book, series) VALUES (1, 1), (2, 1), (3, 1), (4, 2);
            INSERT INTO custom_columns (id,label,name,datatype,is_multiple) VALUES (1,'myseries','My Series','series',0);
            INSERT INTO custom_column_1 (id, value) VALUES (1, 'Saga'), (2, 'Cosmere');
            INSERT INTO books_custom_column_1_link (book, value, extra) VALUES
                (1, 1, 2.0), (3, 1, 4.0), (4, 2, 1.0);
            """
        )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def _set_pref(self, value):
        con = sqlite3.connect(self.db_path)
        con.execute("DELETE FROM preferences WHERE key = 'series_index_auto_increment'")
        con.execute(
            "INSERT INTO preferences (key, val) VALUES ('series_index_auto_increment', ?)",
            (value,),
        )
        con.commit()
        con.close()
        self.db.refresh()

    def test_default_next_is_max_plus_one(self):
        self.assertEqual(self.db.get_next_series_num_for("Radch"), 6.0)
        self.assertEqual(self.db.get_next_series_num_for("Vorkosigan"), 2.0)

    def test_last_free_prefers_gaps_below_a_fractional_maximum(self):
        self._set_pref('"last_free"')
        for indices, expected in (((1.0, 3.0, 3.5), 2.0), ((1.0, 2.0, 2.5), 3.0)):
            with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
                conn.executemany(
                    "UPDATE books SET series_index = ? WHERE id = ?",
                    zip(indices, (1, 2, 3), strict=True),
                )
            self.db.refresh()
            self.assertEqual(self.db.get_next_series_num_for("Radch"), expected)

    def test_unknown_series_and_numeric_pref(self):
        self.assertEqual(self.db.get_next_series_num_for("Ghost Series"), 1.0)
        self._set_pref("7")
        self.assertEqual(self.db.get_next_series_num_for("Ghost Series"), 7.0)
        self.assertEqual(self.db.get_next_series_num_for("Radch"), 7.0)

    def test_next_first_free_next_free_last_free(self):
        self._set_pref('"next"')
        self.assertEqual(self.db.get_next_series_num_for("Radch"), 6.0)
        self._set_pref('"first_free"')
        self.assertEqual(self.db.get_next_series_num_for("Radch"), 2.0)
        self._set_pref('"next_free"')
        self.assertEqual(self.db.get_next_series_num_for("Radch"), 2.0)
        self._set_pref('"last_free"')
        self.assertEqual(self.db.get_next_series_num_for("Radch"), 4.0)

    def test_free_gaps_at_high_series_indices(self):
        from unittest.mock import patch

        def next_for(values):
            rows = [
                {"id": i, "series": "Large", "series_index": value}
                for i, value in enumerate(values, 1)
            ]
            with patch.object(self.db, "get_all_books", return_value=rows):
                return self.db.get_next_series_num_for("Large")

        self._set_pref('"next_free"')
        self.assertEqual(next_for([10000, float("inf"), float("nan")]), 10001.0)
        self._set_pref('"first_free"')
        self.assertEqual(next_for(range(1, 10000)), 10000.0)
        self._set_pref('"next"')
        self.assertEqual(next_for([float("nan"), float("-inf")]), 1.0)

    def test_undefined_datetimes_have_no_date_bucket(self):
        from datetime import datetime

        self.assertIsNone(self.db._date_bucket(datetime(101, 1, 1, tzinfo=UTC), 1))
        self.assertIsNone(self.db._date_bucket(datetime(100, 1, 1, tzinfo=UTC), 2))
        self.assertEqual(
            self.db._date_bucket(datetime(2024, 2, 1, tzinfo=UTC), 2), (2024, 2)
        )

    def test_case_insensitive_series_match(self):
        self.assertEqual(self.db.get_next_series_num_for("radch"), 6.0)

    def test_current_indices_map(self):
        self.assertEqual(
            self.db.get_next_series_num_for("Radch", current_indices=True),
            {1: 1.0, 2: 3.0, 3: 5.0},
        )

    def test_custom_series_column(self):
        self.assertEqual(
            self.db.get_next_series_num_for("Saga", field="#myseries"), 5.0
        )
        self.assertEqual(
            self.db.get_next_series_num_for(
                "Saga", field="#myseries", current_indices=True
            ),
            {1: 2.0, 3: 4.0},
        )

    def test_derived_series_field_accepts_uppercase_label(self):
        self.assertEqual(self.db.field(1, "#MYSERIES_INDEX"), 2.0)

    def test_non_series_field_raises(self):
        with self.assertRaises(ValueError):
            self.db.get_next_series_num_for("x", field="#myseries_index")
        with self.assertRaises(ValueError):
            self.db.get_next_series_num_for("x", field="title")


class TestAnnotationConveniences(unittest.TestCase):
    """get_annotations_filtered and the users/types/styles discoveries
    (1.25, Phase 16)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            INSERT INTO books (id, title, sort, path, has_cover) VALUES
                (1, 'One', 'One', 'a/1', 0), (2, 'Two', 'Two', 'a/2', 0);
            CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, user_type TEXT, user TEXT, timestamp TEXT,
                annot_id TEXT, annot_type TEXT, annot_data TEXT, searchable_text TEXT);
            INSERT INTO annotations (id, book, format, user_type, user, timestamp, annot_id, annot_type, annot_data) VALUES
                (1, 1, 'EPUB', 'local', 'viewer', '2024-01-01T00:00:00+00:00', 'a1', 'highlight',
                 '{"type": "highlight", "text": "quoted passage", "notes": "a note", "style": {"kind": "color", "which": "yellow"}}'),
                (2, 1, 'EPUB', 'local', 'viewer', '2024-01-02T00:00:00+00:00', 'a2', 'highlight',
                 '{"type": "highlight", "text": "second passage", "style": {"kind": "color", "which": "green"}}'),
                (3, 1, 'EPUB', 'web', 'reader', '2024-01-03T00:00:00+00:00', 'a3', 'bookmark',
                 '{"type": "bookmark", "title": "Chapter 2"}'),
                (4, 2, 'EPUB', 'local', 'viewer', '2024-01-05T00:00:00+00:00', 'a4', 'highlight',
                 '{"removed": true, "timestamp": "2024-01-05T00:00:00+00:00", "type": "highlight", "uuid": "a4"}');
            """
        )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_filter_by_user_and_kind(self):
        rows = self.db.get_annotations_filtered(user="reader")
        self.assertEqual([r["annot_id"] for r in rows], ["a3"])
        rows = self.db.get_annotations_filtered(kind="highlight", book_id=1)
        self.assertEqual([r["annot_id"] for r in rows], ["a1", "a2"])

    def test_exports_preserve_legacy_annotation_override(self):
        class RestrictedReader(CalibreDB):
            def get_annotations(self, book_id=None, *, sort_by_cfi=False):
                return [
                    row
                    for row in super().get_annotations(book_id, sort_by_cfi=sort_by_cfi)
                    if row["book"] == 1
                ]

        reader = RestrictedReader(self.db_path)
        self.addCleanup(reader.close)
        self.assertIn("Chapter 2", reader.export_annotations_markdown())
        self.assertEqual(
            [
                row["annot_id"]
                for row in reader.get_annotations_filtered(include_removed=True)
            ],
            ["a1", "a2", "a3"],
        )
        collection = reader.export_annotations_collection()
        self.assertEqual({row["book_id"] for row in collection["annotations"]}, {1})

    def test_removed_skeletons_hidden_by_default(self):
        rows = self.db.get_annotations_filtered(book_id=2)
        self.assertEqual(rows, [])
        rows = self.db.get_annotations_filtered(book_id=2, include_removed=True)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["removed"])
        self.assertIsNone(rows[0]["text"])

    def test_style_filter_matches_the_whole_dict(self):
        rows = self.db.get_annotations_filtered(
            style={"kind": "color", "which": "yellow"}
        )
        self.assertEqual([r["annot_id"] for r in rows], ["a1"])
        # A partial dict still requires every key it names.
        rows = self.db.get_annotations_filtered(style={"kind": "color"})
        self.assertEqual([r["annot_id"] for r in rows], ["a1", "a2"])

    def test_zero_annotation_limit_returns_no_rows(self):
        self.assertTrue(self.db.get_annotations_filtered())
        self.assertEqual(self.db.get_annotations_filtered(limit=0), [])

    def test_limit_applies_after_filtering(self):
        rows = self.db.get_annotations_filtered(kind="highlight", limit=1)
        self.assertEqual([r["annot_id"] for r in rows], ["a1"])

    def test_rows_carry_user_and_removed(self):
        row = self.db.get_annotations_filtered(user="reader")[0]
        self.assertEqual(row["user_type"], "web")
        self.assertFalse(row["removed"])

    def test_discovery_reads(self):
        self.assertEqual(
            self.db.get_annotation_users(), [("local", "viewer"), ("web", "reader")]
        )
        self.assertEqual(self.db.get_annotation_types(), ["bookmark", "highlight"])
        self.assertEqual(
            self.db.get_annotation_styles(),
            [
                {"kind": "color", "which": "green"},
                {"kind": "color", "which": "yellow"},
            ],
        )


class TestReadBackup(unittest.TestCase):
    """read_backup: Calibre's stored sidecar OPF, readable (1.25)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = _make_library(self.temp_dir)
        d1 = os.path.join(self.temp_dir, "Author A", "Thick Book (1)")
        os.makedirs(d1)
        with open(os.path.join(d1, "metadata.opf"), "wb") as f:
            f.write(b"<?xml version='1.0'?><metadata/>")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_roundtrip_the_stored_bytes(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.read_backup(1), b"<?xml version='1.0'?><metadata/>")

    def test_none_without_the_file_or_the_directory(self):
        with CalibreDB(self.db_path) as db:
            self.assertIsNone(db.read_backup(2))  # no dir, no file
            self.assertIsNone(db.read_backup(3))  # dir exists, no backup yet

    def test_unknown_book_raises(self):
        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            db.read_backup(999)


class TestSmallerReads(unittest.TestCase):
    """size_stats, is_fts_enabled, the per-book link map, and the
    last-read-position filters (1.25, Phase 16's XS tail)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = _make_library(self.temp_dir)
        con = sqlite3.connect(self.db_path)
        # The v27 fixture schema predates entity link columns; add them.
        con.execute("ALTER TABLE authors ADD COLUMN link TEXT")
        con.execute("ALTER TABLE publishers ADD COLUMN link TEXT")
        # authors.link populated for the link-map read.
        con.execute("UPDATE authors SET link = 'https://example.com/author-a'")
        con.execute(
            "INSERT INTO publishers (id, name, link) VALUES (1, 'Orbit', 'https://example.com/orbit')"
        )
        con.execute("INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1)")
        # link-carrying custom column: value-table link for book 1's value.
        con.execute(
            "INSERT INTO custom_columns (id,label,name,datatype,is_multiple) "
            "VALUES (1,'src','Source','text',0)"
        )
        con.execute(
            "CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '')"
        )
        con.execute(
            "INSERT INTO custom_column_1 (id, value, link) VALUES (1, 'GR', 'https://example.com/gr')"
        )
        con.execute(
            "CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER)"
        )
        con.execute(
            "INSERT INTO books_custom_column_1_link (book, value) VALUES (1, 1)"
        )
        # Reading positions for the filter read.
        con.execute(
            "CREATE TABLE last_read_positions (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT, user TEXT, device TEXT, cfi TEXT, epoch REAL, pos_frac REAL)"
        )
        con.executemany(
            "INSERT INTO last_read_positions (book, format, user, device, cfi, epoch, pos_frac) VALUES (?,?,?,?,?,?,?)",
            [
                (1, "EPUB", "viewer", "kobo", "epub.cfi/4", 1700000000, 0.4),
                (1, "EPUB", "viewer", "kindle", "epub.cfi/12", 1710000000, 0.8),
                (1, "PDF", "viewer", "kobo", "pdf.cfi/2", 1690000000, 0.1),
                (2, "EPUB", "other", "kobo", "epub.cfi/1", 1680000000, 0.05),
            ],
        )
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_size_stats_reports_main_and_sidecar(self):
        with CalibreDB(self.db_path) as db:
            stats = db.get_size_stats()
            self.assertGreater(stats["main"], 0)
            self.assertEqual(stats["fts"], 0)  # no sidecar in this fixture
            self.assertEqual(stats["notes"], 0)

    def test_size_stats_reports_notes_sidecar_bytes(self):
        root = os.path.join(self.temp_dir, ".calnotes")
        os.mkdir(root)
        with open(os.path.join(root, "notes.db"), "wb") as f:
            f.write(b"notes metadata")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_size_stats()["notes"], len(b"notes metadata"))

    def test_is_fts_enabled_reads_the_preference(self):
        with CalibreDB(self.db_path) as db:
            self.assertFalse(db.is_fts_enabled())
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO preferences (key, val) VALUES ('fts_enabled', 'true')")
        con.commit()
        con.close()
        with CalibreDB(self.db_path) as db:
            self.assertTrue(db.is_fts_enabled())

    def test_link_map_covers_builtin_and_custom(self):
        with CalibreDB(self.db_path) as db:
            links = db.get_all_link_maps_for_book(1)
            self.assertEqual(
                links["authors"], {"Author A": "https://example.com/author-a"}
            )
            self.assertEqual(links["publisher"], {"Orbit": "https://example.com/orbit"})
            self.assertEqual(links["#src"], {"GR": "https://example.com/gr"})
            self.assertEqual(
                links.get("tags"), None if not links.get("tags") else links["tags"]
            )
            # Book 3 shares Author A (and thus that link) but nothing else.
            self.assertEqual(
                db.get_all_link_maps_for_book(3),
                {"authors": {"Author A": "https://example.com/author-a"}},
            )

    def test_position_filters(self):
        with CalibreDB(self.db_path) as db:
            rows = db.get_last_read_positions(1, fmt="epub")
            self.assertEqual(len(rows), 2)  # format filter is case-insensitive
            self.assertEqual(db.get_last_read_positions(1, limit=0), [])
            rows = db.get_last_read_positions(1, order_by="epoch", limit=1)
            self.assertEqual(rows[0]["device"], "kindle")  # most recent first
            rows = db.get_last_read_positions(1, order_by="pos_frac", limit=1)
            self.assertEqual(rows[0]["pos_frac"], 0.8)
            rows = db.get_last_read_positions(user="other")
            self.assertEqual([r["book"] for r in rows], [2])


class TestOrderedVlNames(unittest.TestCase):
    """ordered_virtual_library_names: the promoted sidebar-order helper
    (1.25; Carrel/Hermitage carried near-identical private copies)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = _make_library(self.temp_dir)
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            INSERT INTO preferences (key, val) VALUES
                ('virtual_libraries', '{"Beta Wing": "title:Beta", "Alpha Wing": "title:Alpha", "Gamma Wing": "title:Gamma", "New Wing": "title:New"}'),
                ('virt_libs_hidden', '["gamma wing"]'),
                ('virt_libs_order', '{"Alpha Wing": 1, "Beta Wing": 0, "Gamma Wing": "not-a-number"}');
            """
        )
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_stored_order_first_then_alphabetical(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.ordered_virtual_library_names(),
                ["Beta Wing", "Alpha Wing", "New Wing"],
            )

    def test_hidden_dropped_unless_asked(self):
        with CalibreDB(self.db_path) as db:
            self.assertIn(
                "Gamma Wing", db.ordered_virtual_library_names(include_hidden=True)
            )
            self.assertNotIn("Gamma Wing", db.ordered_virtual_library_names())

    def test_unparseable_position_ranks_with_unknowns(self):
        with CalibreDB(self.db_path) as db:
            names = db.ordered_virtual_library_names(include_hidden=True)
            # Gamma's stored order is 'not-a-number': it ranks after the
            # known positions, alphabetically among the unknowns.
            self.assertEqual(
                names,
                ["Beta Wing", "Alpha Wing", "Gamma Wing", "New Wing"],
            )


class TestTagRollupIds(unittest.TestCase):
    """tag_rollup_ids: the id-set sibling of helpers.tag_rollup (1.25)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = _make_library(self.temp_dir)
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            DELETE FROM books_tags_link;
            DELETE FROM tags;
            INSERT INTO tags (id, name) VALUES (1, 'Fic.Fantasy.Epic'), (2, 'Fic.SciFi'), (3, 'NonFic');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 2), (3, 3);
            """
        )
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_implied_prefixes_accumulate_descendants(self):
        with CalibreDB(self.db_path) as db:
            rolled = db.tag_rollup_ids()
            self.assertEqual(rolled["Fic"], frozenset({1, 2}))
            self.assertEqual(rolled["Fic.Fantasy"], frozenset({1}))
            self.assertEqual(rolled["Fic.Fantasy.Epic"], frozenset({1}))
            self.assertEqual(rolled["NonFic"], frozenset({3}))
            self.assertEqual(len(rolled["Fic"]), len(db.tag_rollup_ids()["Fic"]))

    def test_counts_agree_with_the_counts_only_rollup(self):
        from cquarry.helpers import tag_rollup

        with CalibreDB(self.db_path) as db:
            by_ids = {k: len(v) for k, v in db.tag_rollup_ids().items()}
            counts = tag_rollup(dict(db.get_tag_counts()))
            self.assertEqual(by_ids, counts)

    def test_restriction_narrows_the_sets(self):
        with CalibreDB(self.db_path) as db:
            rolled = db.tag_rollup_ids(ids=[2])
            self.assertEqual(
                rolled, {"Fic": frozenset({2}), "Fic.SciFi": frozenset({2})}
            )


class TestGetCategories(unittest.TestCase):
    """get_categories: the restricted tag browser (1.25, Phase 18)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            INSERT INTO books (id, title, sort, path, has_cover) VALUES
                (1, 'Alpha', 'Alpha', 'a/1', 0), (2, 'Beta', 'Beta', 'a/2', 0),
                (3, 'Gamma', 'Gamma', 'a/3', 0);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            INSERT INTO authors (id, name, sort) VALUES (1, 'Ann Leckie', 'Leckie, Ann'), (2, 'Zed Writer', 'Writer, Zed');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (2, 1), (3, 2);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            INSERT INTO tags (id, name) VALUES (1, 'Fic.Fantasy'), (2, 'Fic.SciFi'), (3, 'NonFic');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 2), (2, 3), (3, 2);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            INSERT INTO series (id, name, sort) VALUES (1, 'Radch', 'Radch');
            INSERT INTO books_series_link (book, series) VALUES (1, 1), (2, 1);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            INSERT INTO publishers (id, name, sort) VALUES (1, 'Orbit', 'Orbit');
            INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            INSERT INTO ratings (id, rating) VALUES (1, 8), (2, 4);
            INSERT INTO books_ratings_link (book, rating) VALUES (1, 1), (3, 2);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            INSERT INTO languages (id, lang_code) VALUES (1, 'eng');
            INSERT INTO books_languages_link (book, lang_code) VALUES (1, 1), (2, 1);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            INSERT INTO data (book, format, name, uncompressed_size) VALUES
                (1, 'EPUB', 'alpha', 10), (2, 'EPUB', 'beta', 10), (3, 'PDF', 'gamma', 10);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1, display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 0);
            INSERT INTO custom_columns (id, label, name, datatype, is_multiple, normalized) VALUES
                (1, 'status', 'Status', 'enumeration', 0, 1),
                (2, 'pages', 'Pages', 'int', 0, 0),
                (3, 'comp', 'Composite', 'composite', 0, 0);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
            INSERT INTO custom_column_1 (id, value) VALUES (1, 'Read'), (2, 'To Read');
            INSERT INTO books_custom_column_1_link (book, value) VALUES (1, 1), (2, 1), (3, 2);
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, book INTEGER, value INT, link TEXT DEFAULT '');
            INSERT INTO custom_column_2 (book, value) VALUES (1, 321), (3, 55);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT);
            """
        )
        # The real views, verbatim shapes, so the agreement test has teeth.
        con.executescript(
            """
            CREATE VIEW tag_browser_authors AS SELECT
                id, name,
                (SELECT COUNT(id) FROM books_authors_link WHERE author=authors.id) count,
                (SELECT AVG(ratings.rating) FROM books_authors_link AS tl,
                      books_ratings_link AS bl, ratings
                 WHERE tl.author=authors.id AND bl.book=tl.book AND
                 ratings.id = bl.rating AND ratings.rating <> 0) avg_rating,
                sort AS sort FROM authors;
            CREATE VIEW tag_browser_tags AS SELECT
                id, name,
                (SELECT COUNT(id) FROM books_tags_link WHERE tag=tags.id) count,
                (SELECT AVG(ratings.rating) FROM books_tags_link AS tl,
                      books_ratings_link AS bl, ratings
                 WHERE tl.tag=tags.id AND bl.book=tl.book AND
                 ratings.id = bl.rating AND ratings.rating <> 0) avg_rating,
                name AS sort FROM tags;
            CREATE VIEW tag_browser_ratings AS SELECT
                id, rating,
                (SELECT COUNT(id) FROM books_ratings_link WHERE rating=ratings.id) count,
                (SELECT AVG(ratings.rating) FROM books_ratings_link AS tl,
                      books_ratings_link AS bl, ratings
                 WHERE tl.rating=ratings.id AND bl.book=tl.book AND
                 ratings.id = bl.rating AND ratings.rating <> 0) avg_rating,
                rating AS sort FROM ratings;
            """
        )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_categories_and_counts_agree_with_the_views(self):
        cats = self.db.get_categories()
        views = self.db.get_tag_browser_counts()
        # The views key the ratings category 'ratings' (the entity table's
        # name); nodes there name the internal 0-10 text.
        for key, view_key in (
            ("authors", "authors"),
            ("tags", "tags"),
            ("rating", "ratings"),
        ):
            by_name = {n["name"]: n for n in cats[key]}
            for row in views[view_key]:
                name = row["name"]
                if view_key == "ratings":
                    # The views name the internal 0-10 text; nodes surface
                    # stars, the documented naming difference.
                    name = f"{int(name) / 2:g}"
                self.assertIn(name, by_name, f"{key}:{name} missing from categories")
                self.assertEqual(by_name[name]["count"], row["count"], f"{key}:{name}")
                if view_key == "ratings":
                    # Upstream's ratings view averages over an uncorrelated
                    # cross join: every row carries the same value (verified
                    # identical on the live library). Its avg column is an
                    # artifact, so only the counts are held to agreement.
                    continue
                if row["avg_rating"] is None:
                    self.assertIsNone(by_name[name]["avg_rating"])
                else:
                    self.assertAlmostEqual(
                        by_name[name]["avg_rating"], row["avg_rating"] / 2.0
                    )

    def test_whole_library_nodes(self):
        cats = self.db.get_categories()
        self.assertEqual(
            [n["name"] for n in cats["authors"]], ["Ann Leckie", "Zed Writer"]
        )  # sort column order
        tag_names = {n["name"]: n for n in cats["tags"]}
        self.assertEqual(tag_names["Fic.SciFi"]["count"], 2)
        self.assertEqual(tag_names["Fic.Fantasy"]["count"], 1)
        # Descending by stars, Calibre's default rating-category order.
        self.assertEqual([n["name"] for n in cats["rating"]], ["4", "2"])
        self.assertEqual({n["name"] for n in cats["formats"]}, {"EPUB", "PDF"})
        self.assertEqual(cats["#status"][0]["name"], "Read")
        self.assertEqual(cats["#status"][1]["name"], "To Read")
        # Direct-storage customs (int/float/bool/datetime/comments) are NOT
        # categories -- upstream's is_category rule is `normalized` (the
        # 1.25 boundary error the 1.26 audit corrected).
        self.assertNotIn("#pages", cats)
        # The identifiers category: one node per identifier key.
        self.assertIn("identifiers", cats)

    def test_node_shape_and_expression_roundtrip(self):
        cats = self.db.get_categories()
        fantasy = next(n for n in cats["tags"] if n["name"] == "Fic.Fantasy")
        self.assertEqual(fantasy["id_set"], {1})
        self.assertEqual(fantasy["search_expression"], 'tags:="Fic.Fantasy"')
        self.assertEqual(self.db.search(fantasy["search_expression"]), {1})
        leckie = next(n for n in cats["authors"] if n["name"] == "Ann Leckie")
        self.assertEqual(leckie["id_set"], {1, 2})
        self.assertEqual(self.db.search(leckie["search_expression"]), {1, 2})
        self.assertEqual(leckie["sort"], "Leckie, Ann")
        # avg_rating in stars: author 1's books are rated 4 stars (book 1)
        # and unrated (book 2), so the mean is 4.0.
        self.assertEqual(leckie["avg_rating"], 4.0)
        stars = cats["rating"][0]  # descending: 4 stars first
        self.assertEqual(stars["name"], "4")
        self.assertEqual(stars["id_set"], {1})
        self.assertEqual(stars["search_expression"], "rating:=4")

    def test_restriction_narrows_and_drops_unheld_values(self):
        cats = self.db.get_categories(book_ids=[1])
        self.assertEqual([n["name"] for n in cats["authors"]], ["Ann Leckie"])
        self.assertEqual([n["name"] for n in cats["tags"]], ["Fic.Fantasy"])
        self.assertEqual([n["name"] for n in cats["formats"]], ["EPUB"])
        self.assertEqual([n["name"] for n in cats["rating"]], ["4"])

    def test_empty_restriction_answers_empty_categories(self):
        cats = self.db.get_categories(book_ids=[])
        self.assertTrue(all(nodes == [] for nodes in cats.values()))

    def test_composite_and_comments_columns_stay_out(self):
        cats = self.db.get_categories()
        self.assertNotIn("#comp", cats)
        self.assertNotIn("#nothere", cats)

    def test_custom_enum_ids_and_agreement_with_facet_counts(self):
        cats = self.db.get_categories()
        read_node = next(n for n in cats["#status"] if n["name"] == "Read")
        self.assertEqual(read_node["id"], 1)  # the value-table id
        self.assertEqual(read_node["id_set"], {1, 2})
        # facet_counts over the same restriction agrees node-for-node.
        facets = self.db.facet_counts_for_ids([1, 2], locations=["#status"])
        facet_counts = dict(facets["#status"])
        for node in cats["#status"]:
            if node["id_set"] <= {1, 2}:
                self.assertEqual(facet_counts.get(node["name"]), node["count"])

    def test_identifier_category_nodes_roundtrip(self):
        # 1.26: the identifiers category (upstream IdentifiersField's
        # shape) -- one node per identifier key, id None, the keypair
        # presence form as its expression.
        con = sqlite3.connect(self.db_path)
        con.executemany(
            "INSERT INTO identifiers (book, type, val) VALUES (?, ?, ?)",
            [
                (1, "isbn", "9781841499789"),
                (2, "isbn", "9780345453748"),
                (3, "goodreads", "5"),
            ],
        )
        con.commit()
        con.close()
        self.db.refresh()
        cats = self.db.get_categories()
        idents = {n["name"]: n for n in cats["identifiers"]}
        self.assertEqual(set(idents), {"isbn", "goodreads"})
        self.assertEqual(idents["isbn"]["id_set"], {1, 2})
        self.assertEqual(idents["goodreads"]["id_set"], {3})
        self.assertIsNone(idents["isbn"]["id"])
        self.assertEqual(idents["isbn"]["search_expression"], "identifiers:=isbn:true")
        self.assertEqual(self.db.search(idents["isbn"]["search_expression"]), {1, 2})

    def test_expression_values_escape_quotes_and_backslashes(self):
        # The audit's P0: values containing quotes/backslashes produced
        # mis-lexing expressions. The builder now escapes both.
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO tags (id, name) VALUES (9, 'He said \"hi\"')")
        con.execute("INSERT INTO books_tags_link (book, tag) VALUES (1, 9)")
        con.commit()
        con.close()
        self.db.refresh()
        node = next(n for n in self.db.get_categories()["tags"] if "hi" in n["name"])
        self.assertEqual(node["search_expression"], 'tags:="He said \\"hi\\""')
        self.assertEqual(self.db.search(node["search_expression"]), {1})

    def test_search_expression_agrees_for_every_node(self):
        # The construction guarantee, swept across every node of the
        # whole-library browser: searching a node's expression returns
        # exactly that node's id set.
        for key, nodes in self.db.get_categories().items():
            for node in nodes:
                self.assertEqual(
                    self.db.search(node["search_expression"]),
                    set(node["id_set"]),
                    f"{key}:{node['name']}",
                )


class TestBookStorageRead(unittest.TestCase):
    """get_book_storage: the read half of the book_storage table (1.26)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            INSERT INTO books (id, title) VALUES (1, 'One');
            CREATE TABLE book_storage (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                user_type TEXT NOT NULL, user TEXT NOT NULL,
                timestamp REAL NOT NULL, data TEXT NOT NULL DEFAULT '{}',
                UNIQUE(book, format, user_type, user));
            INSERT INTO book_storage (book, format, user_type, user, timestamp, data)
                VALUES (1, 'EPUB', 'local', 'viewer', 1700000000.0, '{"position": "0.42"}');
            """
        )
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_roundtrip_reassembles_upstreams_shape(self):
        with CalibreDB(self.db_path) as db:
            entry = db.get_book_storage(1, "epub")
            self.assertEqual(entry["timestamp"], 1700000000.0)
            self.assertEqual(entry["data"], {"position": "0.42"})
            self.assertIsNone(db.get_book_storage(1, "MOBI"))
            self.assertIsNone(db.get_book_storage(2, "EPUB"))

    def test_invalid_payload_answers_none_like_upstream(self):
        con = sqlite3.connect(self.db_path)
        con.execute(
            "UPDATE book_storage SET data = ? WHERE book = 1",
            (json.dumps({"wrapped": {"inner": 1}}),),
        )
        con.commit()
        con.close()
        # A non-str->str map fails upstream's validation; the viewer answers
        # None and so does this read.
        with CalibreDB(self.db_path) as db:
            self.assertIsNone(db.get_book_storage(1, "EPUB"))

    def test_corrupt_timestamp_answers_none(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE book_storage SET timestamp = 'unknown'")
            conn.commit()
        with CalibreDB(self.db_path) as db:
            self.assertIsNone(db.get_book_storage(1, "EPUB"))

    def test_missing_table_answers_none(self):
        path2 = os.path.join(self.temp_dir, "old.db")
        con = sqlite3.connect(path2)
        con.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        con.commit()
        con.close()
        with CalibreDB(path2) as db:
            self.assertIsNone(db.get_book_storage(1, "EPUB"))


# ------------------------------------------------------------------
# The v1.29.3 read-side wave (issues #20-#23). One fixture carries all
# four: author rows in both storage spellings (the piped create shape,
# the verbatim-comma rename shape), a series column with a real
# `<label>_index` twin, a second series column for the derived-index
# path, comments in the builtin table and a comments-typed column, and
# a multi-valued text column with per-value links.
# ------------------------------------------------------------------

_SCHEMA_1293 = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
    timestamp TEXT, pubdate TEXT, has_cover INT, last_modified TEXT,
    series_index REAL DEFAULT 1.0, path TEXT, uuid TEXT);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, link TEXT);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT, link TEXT);
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT,
    item_order INT NOT NULL DEFAULT 0);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT, link TEXT DEFAULT '');
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT, name TEXT,
    uncompressed_size INT);
CREATE TABLE identifiers (book INT, type TEXT, val TEXT);
CREATE TABLE comments (id INTEGER PRIMARY KEY, book INT, text TEXT);
CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT,
    datatype TEXT, editable BOOL, display TEXT, is_multiple BOOL DEFAULT 0,
    normalized BOOL DEFAULT 0);
CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INT,
    value INT, extra REAL);
CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, book INT, value INT);
CREATE TABLE custom_column_3 (id INTEGER PRIMARY KEY, book INT, value TEXT);
CREATE TABLE custom_column_4 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
CREATE TABLE books_custom_column_4_link (id INTEGER PRIMARY KEY, book INT, value INT);
CREATE TABLE custom_column_5 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
CREATE TABLE books_custom_column_5_link (id INTEGER PRIMARY KEY, book INT,
    value INT, extra REAL);
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
CREATE TABLE library_id (id INTEGER PRIMARY KEY, uuid TEXT);
"""


class _ReadSide1293(unittest.TestCase):
    """The shared v1.29.3 read-side fixture. Carries no tests itself."""

    def setUp(self):
        self.temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = self.enterContext(contextlib.closing(sqlite3.connect(self.db_path)))
        con.executescript(_SCHEMA_1293)
        con.executemany(
            "INSERT INTO books (id,title,sort,path) VALUES (?,?,?,?)",
            [
                (
                    1,
                    "Ancillary Justice",
                    "Ancillary Justice",
                    "Leckie, Ann/Ancillary Justice (1)",
                ),
                (2, "Provenance", "Provenance", "Cherryh, C. J./Provenance (2)"),
                (
                    3,
                    "Counting Heads",
                    "Counting Heads",
                    "Gibson, William/Counting Heads (3)",
                ),
            ],
        )
        # Author rows in BOTH storage spellings: the piped create shape
        # (book 1) and the verbatim-comma rename shape (book 3).
        con.executemany(
            "INSERT INTO authors (id,name,sort,link) VALUES (?,?,?,?)",
            [
                (1, "Leckie| Ann", "Leckie, Ann", ""),
                (2, "C. J. Cherryh", "Cherryh, C. J.", ""),
                (3, "Gibson, William", "Gibson, William", ""),
            ],
        )
        con.executemany(
            "INSERT INTO books_authors_link (book,author) VALUES (?,?)",
            [(1, 1), (2, 2), (3, 3)],
        )
        con.execute(
            "INSERT INTO tags (id,name,link) VALUES (1,'SciFi','https://scifi.example')"
        )
        con.execute("INSERT INTO books_tags_link (book,tag) VALUES (1,1)")
        con.executemany(
            "INSERT INTO comments (book,text) VALUES (?,?)",
            [(1, "<p>comments one</p>"), (2, "<p>comments two</p>")],
        )
        con.execute("INSERT INTO identifiers (book,type,val) VALUES (1,'isbn','123')")
        # Custom columns: 1 series 'myseries', 2 int 'myseries_index' (the
        # real twin), 3 comments 'notes', 4 multi text 'topics', 5 series
        # 'saga' (no twin, so #saga_index stays the derived float).
        con.executemany(
            "INSERT INTO custom_columns (id,label,name,datatype,editable,display,"
            "is_multiple,normalized) VALUES (?,?,?,?,?,?,?,?)",
            [
                (1, "myseries", "My Series", "series", 1, "{}", 0, 1),
                (2, "myseries_index", "Real Index", "int", 1, "{}", 0, 0),
                (3, "notes", "Notes", "comments", 1, "{}", 0, 0),
                (4, "topics", "Topics", "text", 1, "{}", 1, 1),
                (5, "saga", "Saga", "series", 1, "{}", 0, 1),
            ],
        )
        con.executemany(
            "INSERT INTO custom_column_1 (id,value,link) VALUES (?,?,?)",
            [(1, "Saga", ""), (2, "Imperial Radch", "")],
        )
        con.executemany(
            "INSERT INTO books_custom_column_1_link (book,value,extra) VALUES (?,?,?)",
            [(1, 1, 1.0), (2, 1, 30.0)],
        )
        con.execute("INSERT INTO custom_column_2 (book,value) VALUES (1,999)")
        con.executemany(
            "INSERT INTO custom_column_3 (book,value) VALUES (?,?)",
            [(1, "<p>note one</p>"), (2, "<p>note two</p>")],
        )
        con.executemany(
            "INSERT INTO custom_column_4 (id,value,link) VALUES (?,?,?)",
            [
                (1, "Math", "https://math.example"),
                (2, "Physics", "https://physics.example"),
                (3, "Film", ""),
            ],
        )
        con.executemany(
            "INSERT INTO books_custom_column_4_link (book,value) VALUES (?,?)",
            [(1, 1), (1, 2), (1, 3), (3, 3)],
        )
        con.executemany(
            "INSERT INTO custom_column_5 (id,value,link) VALUES (?,?,?)",
            [(1, "Alpha Saga", ""), (2, "Beta Saga", "")],
        )
        con.executemany(
            "INSERT INTO books_custom_column_5_link (book,value,extra) VALUES (?,?,?)",
            [(1, 1, 1.0), (2, 1, 30.0), (3, 2, 2.0)],
        )
        con.commit()


class TestCatalogueReadRegressions(_ReadSide1293):
    def _update(self, statement, params=()):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(statement, params)

    def test_custom_series_ignores_real_index_collision_and_refreshes(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_next_series_num_for("Saga", "#myseries"), 31.0)
            self.assertEqual(db.field(1, "#myseries_index"), 999)
            self.assertEqual(db.search("#myseries_index:>100"), {1})
            self.assertEqual(
                db.get_next_series_num_for("Saga", "#myseries", True), {1: 1.0, 2: 30.0}
            )
            self._update(
                "UPDATE books_custom_column_1_link SET extra = 7 WHERE book = 2"
            )
            db.refresh()
            self.assertEqual(db.get_next_series_num_for("Saga", "#myseries"), 8.0)

    def test_mixed_case_catalogue_labels_and_literal_presence_words(self):
        self._update("UPDATE custom_columns SET label = 'NoTeS' WHERE id = 3")
        self._update("UPDATE books SET title = 'True Story' WHERE id = 1")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search("#notes:one"), {1})
            self.assertEqual(db.field(1, "#notes"), "<p>note one</p>")
            self.assertEqual(db.search(r"title:\true"), {1})
            self.assertEqual(db.search(r"\true"), {1})

    def test_virtual_library_preference_validation_and_name_padding(self):
        from cquarry.search import ParseException

        self._update(
            "INSERT INTO preferences (key, val) VALUES ('virtual_libraries', ?)",
            (json.dumps({"BadVal": 12, " Spaced ": "id:2", " A ": 'vl:"A"'}),),
        )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.resolve_vl(" Spaced "), {2})
            with self.assertRaisesRegex(ParseException, "Invalid.*expression"):
                db.search("vl:BadVal")
            with self.assertRaisesRegex(ParseException, "Recursive"):
                db.search('vl:" A "')

    def test_corrupt_user_category_members_return_empty_entries(self):
        self._update(
            "INSERT INTO preferences (key, val) VALUES ('user_categories', ?)",
            (json.dumps({"bad": 123, "worse": [["member", ["invalid"]]]}),),
        )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.user_categories_for_books([1]), {1: {"bad": [], "worse": []}}
            )

    def test_facets_count_each_normalized_author_once(self):
        self._update("UPDATE authors SET name = 'Leckie, Ann' WHERE id = 3")
        self._update("INSERT INTO books_authors_link (book, author) VALUES (1, 3)")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.facet_counts_for_ids({1}, ["authors"]),
                {"authors": [("Leckie, Ann", 1)]},
            )

    def test_bulk_formats_normalize_case_and_keep_the_cache_private(self):
        self._update("INSERT INTO data (book, format, name) VALUES (1, 'epub', 'Book')")
        with CalibreDB(self.db_path) as db:
            got = db.get_all_formats()
            self.assertEqual(got[1], ["EPUB"])
            got[1].clear()
            got.clear()
            self.assertEqual(db.get_all_formats()[1], ["EPUB"])

    def test_identical_book_titles_match_across_unicode_normalization(self):
        self._update("UPDATE books SET title = 'Café' WHERE id = 1")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.find_identical_books("Cafe\u0301", ["Leckie, Ann"]), {1}
            )


class TestPipedAuthorLookups(_ReadSide1293):
    """Read-side pipe handling (issue #23): author rows stored in
    Calibre's piped create shape must answer the display (comma)
    spelling everywhere, while the hydrated rows themselves stay raw."""

    def test_search_matches_display_form(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search('authors:="Leckie, Ann"'), {1})
            self.assertEqual(db.search("authors:Leckie"), {1})
            # The bare-term sweep sees the display names too.
            self.assertEqual(db.search("Leckie"), {1})
            # The verbatim-comma storage spelling keeps matching.
            self.assertEqual(db.search('authors:="Gibson, William"'), {3})

    def test_piped_query_matches_nothing_like_upstream(self):
        with CalibreDB(self.db_path) as db:
            # The grammar sees display names only (upstream's AuthorsTable
            # unserializes the pipe on load), so the pipe spelling is not
            # a query form; pinning that boundary against over-normalizing.
            self.assertEqual(db.search('authors:="Leckie| Ann"'), set())

    def test_duplicate_screening_unpipes_both_sides(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.find_candidate_duplicates("Ancillary Justice", ["Leckie, Ann"]),
                [{"id": 1, "matched_by": "title_author"}],
            )
            # The piped spelling answers too (callers holding raw rows).
            self.assertEqual(
                db.find_candidate_duplicates("Ancillary Justice", ["Leckie| Ann"]),
                [{"id": 1, "matched_by": "title_author"}],
            )

    def test_entity_lookup_matches_both_spellings(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_entity_book_ids("authors", "Leckie, Ann"), {1})
            self.assertEqual(db.get_entity_book_ids("authors", "Leckie| Ann"), {1})

    def test_precedent_tags_matches_both_spellings(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.precedent_tags(["Leckie, Ann"]), ["SciFi"])
            self.assertEqual(db.precedent_tags(["Leckie| Ann"]), ["SciFi"])

    def test_categories_authors_nodes_display_and_roundtrip(self):
        with CalibreDB(self.db_path) as db:
            nodes = db.get_categories()["authors"]
            by_name = {n["name"]: n for n in nodes}
            self.assertIn("Leckie, Ann", by_name)
            self.assertEqual(by_name["Leckie, Ann"]["id_set"], frozenset({1}))
            # Every node's expression reproduces its own id set.
            for node in nodes:
                self.assertEqual(
                    db.search(node["search_expression"]), set(node["id_set"])
                )

    def test_rows_stay_raw_piped(self):
        with CalibreDB(self.db_path) as db:
            row = next(b for b in db.get_all_books() if b["id"] == 1)
            self.assertEqual(row["authors"], ["Leckie| Ann"])

    def test_facet_authors_display_form(self):
        with CalibreDB(self.db_path) as db:
            facets = db.facet_counts_for_ids(None, locations=["authors"])
            self.assertEqual(
                facets["authors"],
                [("C. J. Cherryh", 1), ("Gibson, William", 1), ("Leckie, Ann", 1)],
            )


class TestDerivedSeriesIndexCache(_ReadSide1293):
    """Derived `#<series>_index` cache handling (issue #20): the collision
    guard must probe the bare label, and the derived path must load its
    base column once instead of once per book."""

    def test_real_index_column_survives_series_load(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(1, "#myseries_index"), 999)
            db.load_custom_column("My Series")
            self.assertEqual(db.field(1, "#myseries_index"), 999)
            self.assertEqual(db.search("#myseries_index:=999"), {1})

    def test_derived_index_values_unchanged(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(2, "#saga_index"), 30.0)
            self.assertEqual(db.search("#saga_index:>5"), {2})
            self.assertEqual(db.search("#saga:Alpha"), {1, 2})

    def test_derived_index_loads_its_column_once(self):
        with CalibreDB(self.db_path) as db:
            db.get_all_books()
            joins = []

            def trace(sql):
                if "custom_column_5" in sql and "JOIN" in sql:
                    joins.append(sql)

            db.conn.set_trace_callback(trace)
            try:
                self.assertEqual(db.search("#saga_index:>5"), {2})
            finally:
                db.conn.set_trace_callback(None)
            self.assertEqual(len(joins), 1)


class TestReadQueryCounts(_ReadSide1293):
    """Constant query counts over the cached rows (issue #21): the
    per-book probes in get_categories / export_rows / the comments
    sweep were N+1s scaling with the library."""

    def test_get_categories_reads_hydrated_identifiers(self):
        with CalibreDB(self.db_path) as db:
            db.get_all_books()
            hits = []

            def trace(sql):
                if "FROM identifiers WHERE book" in sql:
                    hits.append(sql)

            db.conn.set_trace_callback(trace)
            try:
                cats = db.get_categories()
            finally:
                db.conn.set_trace_callback(None)
            self.assertEqual(hits, [])
            # The behavior stays: book 1's isbn still builds its node.
            self.assertEqual([n["name"] for n in cats["identifiers"]], ["isbn"])

    def test_export_rows_loads_the_column_schema_once(self):
        with CalibreDB(self.db_path) as db:
            db.get_all_books()
            hits = []

            def trace(sql):
                if "FROM custom_columns" in sql:
                    hits.append(sql)

            db.conn.set_trace_callback(trace)
            try:
                rows = db.export_rows()
            finally:
                db.conn.set_trace_callback(None)
            # At most one schema read regardless of book count: the warm
            # cache may even answer with zero.
            self.assertLessEqual(len(hits), 1)
            row = next(r for r in rows if r["id"] == 1)
            self.assertEqual(row["#myseries_index"], 999)

    def test_bare_search_bulk_loads_comments_once(self):
        with CalibreDB(self.db_path) as db:
            db.get_all_books()
            bulk, per_book = [], []

            def trace(sql):
                if "SELECT book, text FROM comments" in sql:
                    bulk.append(sql)
                elif "FROM comments WHERE book" in sql:
                    per_book.append(sql)

            db.conn.set_trace_callback(trace)
            try:
                self.assertEqual(db.search("zzznomatch"), set())
            finally:
                db.conn.set_trace_callback(None)
            self.assertEqual(len(bulk), 1)
            self.assertEqual(per_book, [])

    def test_comments_location_bulk_loads_once(self):
        with CalibreDB(self.db_path) as db:
            db.get_all_books()
            bulk, per_book = [], []

            def trace(sql):
                if "SELECT book, text FROM comments" in sql:
                    bulk.append(sql)
                elif "FROM comments WHERE book" in sql:
                    per_book.append(sql)

            db.conn.set_trace_callback(trace)
            try:
                self.assertEqual(db.search('comments:"comments one"'), {1})
            finally:
                db.conn.set_trace_callback(None)
            self.assertEqual(len(bulk), 1)
            self.assertEqual(per_book, [])

    def test_get_book_comments_stays_lazy(self):
        with CalibreDB(self.db_path) as db:
            bulk = []

            def trace(sql):
                if "SELECT book, text FROM comments" in sql:
                    bulk.append(sql)

            db.conn.set_trace_callback(trace)
            try:
                b = db.get_book(1, include_comments=True)
            finally:
                db.conn.set_trace_callback(None)
            self.assertEqual(b["comments"], "<p>comments one</p>")
            self.assertEqual(bulk, [])

    def test_custom_comments_column_bulk_loads_once(self):
        with CalibreDB(self.db_path) as db:
            db.get_all_books()
            bulk, per_book = [], []

            def trace(sql):
                flat = " ".join(sql.split())
                if "FROM custom_column_3" in flat:
                    (per_book if "WHERE book" in flat else bulk).append(sql)

            db.conn.set_trace_callback(trace)
            try:
                rows = db.export_rows()
            finally:
                db.conn.set_trace_callback(None)
            self.assertEqual(len(bulk), 1)
            self.assertEqual(per_book, [])
            row = next(r for r in rows if r["id"] == 2)
            self.assertEqual(row["#notes"], "<p>note two</p>")

    def test_dossier_comments_stay_lazy(self):
        with CalibreDB(self.db_path) as db:
            bulk, per_book = [], []

            def trace(sql):
                flat = " ".join(sql.split())
                if "FROM custom_column_3" in flat:
                    (per_book if "WHERE book" in flat else bulk).append(sql)

            db.conn.set_trace_callback(trace)
            try:
                d = db.get_book_dossier(1)
            finally:
                db.conn.set_trace_callback(None)
            # A one-book dossier reads its own row, never the column table
            # (the trace callback reports parameters expanded).
            self.assertEqual(bulk, [])
            self.assertEqual(len(per_book), 1)
            self.assertIn("WHERE book", per_book[0])
            self.assertEqual(d["custom_columns"]["#notes"]["value"], "<p>note one</p>")


class TestPerValueLinkMaps(_ReadSide1293):
    """Per-value link maps (issue #22): a multi-valued normalized
    column's links must land on their own values, never collapse onto
    the last-seen URL; the {book_id: url} seam keeps its shape."""

    def test_multi_valued_links_stay_per_value(self):
        with CalibreDB(self.db_path) as db:
            maps = db.get_all_link_maps_for_book(1)
            self.assertEqual(
                maps["#topics"],
                {"Math": "https://math.example", "Physics": "https://physics.example"},
            )

    def test_unlinked_value_is_omitted(self):
        with CalibreDB(self.db_path) as db:
            # Book 3 holds 'Film', whose value row carries no link, and
            # its other fields are unlinked too.
            self.assertEqual(db.get_all_link_maps_for_book(3), {})

    def test_custom_column_links_contract_untouched(self):
        with CalibreDB(self.db_path) as db:
            # The frozen {book_id: url} seam keeps its collapsed shape while
            # warning about deprecation; load_custom_column no longer probes
            # custom_column_N's schema for links.
            seen_sql: list[str] = []
            db.conn.set_trace_callback(seen_sql.append)
            try:
                db.load_custom_column("Topics")
            finally:
                db.conn.set_trace_callback(None)
            self.assertFalse(
                any("PRAGMA table_info(custom_column_" in q for q in seen_sql),
                seen_sql,
            )
            with self.assertWarnsRegex(
                DeprecationWarning, "get_all_link_maps_for_book"
            ):
                self.assertEqual(
                    db.custom_column_links("Topics"), {1: "https://physics.example"}
                )

    def test_builtin_link_fields_still_mapped(self):
        with CalibreDB(self.db_path) as db:
            maps = db.get_all_link_maps_for_book(1)
            self.assertEqual(maps["tags"], {"SciFi": "https://scifi.example"})

    def test_author_link_keys_display_form(self):
        # Give book 1's piped-stored author row a link.
        con = sqlite3.connect(self.db_path)
        con.execute("UPDATE authors SET link = 'https://leckie.example' WHERE id = 1")
        con.commit()
        con.close()
        with CalibreDB(self.db_path) as db:
            maps = db.get_all_link_maps_for_book(1)
            self.assertEqual(maps["authors"], {"Leckie, Ann": "https://leckie.example"})

    def test_link_column_less_value_table_degrades(self):
        # A normalized column whose value table predates the link column
        # skips the field instead of raising (the PRAGMA-probe outcome the
        # old path produced).
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            INSERT INTO custom_columns (id,label,name,datatype,editable,display,
                is_multiple,normalized) VALUES (6,'era','Era','text',1,'{}',0,1);
            CREATE TABLE custom_column_6 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_6_link (id INTEGER PRIMARY KEY,
                book INT, value INT);
            INSERT INTO custom_column_6 (id,value) VALUES (1,'Golden Age');
            INSERT INTO books_custom_column_6_link (book,value) VALUES (1,1);
            """
        )
        con.commit()
        con.close()
        with CalibreDB(self.db_path) as db:
            maps = db.get_all_link_maps_for_book(1)
            self.assertNotIn("#era", maps)


class TestAnnotationStyles(unittest.TestCase):
    """Issue #34.3: the styles reader folds in custom highlight styles
    (type=custom, keyed by friendly_name or which) and preserves their
    arbitrary fields, instead of dropping both via the bare kind/which
    probe."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'One')")
        conn.execute(
            "CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT, user_type TEXT, user TEXT, timestamp TEXT,"
            " annot_id TEXT, annot_type TEXT, annot_data TEXT,"
            " searchable_text TEXT)"
        )
        conn.executemany(
            "INSERT INTO annotations (book, format, annot_id, annot_type,"
            " annot_data, searchable_text) VALUES (1, 'EPUB', ?, 'highlight', ?, ?)",
            [
                (
                    "a1",
                    (
                        '{"type": "highlight", "highlighted_text": "one",'
                        ' "style": {"kind": "color", "which": "yellow",'
                        ' "light": "#fff59d"}}'
                    ),
                    "one",
                ),
                (
                    "a2",
                    (
                        '{"type": "highlight", "highlighted_text": "two",'
                        ' "style": {"kind": "color", "which": "yellow",'
                        ' "light": "#fff59d"}}'
                    ),
                    "two",
                ),
                (
                    "a3",
                    (
                        '{"type": "highlight", "highlighted_text": "three",'
                        ' "style": {"type": "custom", "friendly_name": "Omnibus set",'
                        ' "which": "omni", "background-color": "#123456"}}'
                    ),
                    "three",
                ),
                (
                    "a4",
                    (
                        '{"type": "highlight", "highlighted_text": "four",'
                        ' "style": {"type": "custom", "which": "plain"}}'
                    ),
                    "four",
                ),
            ],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_builtin_styles_keep_kind_and_which(self):
        with CalibreDB(self.db_path) as db:
            styles = db.get_annotation_styles()
        self.assertIn({"kind": "color", "which": "yellow", "light": "#fff59d"}, styles)

    def test_custom_styles_fold_in_keyed_custom(self):
        # The custom style keyed by friendly_name; arbitrary fields ride.
        with CalibreDB(self.db_path) as db:
            styles = db.get_annotation_styles()
        self.assertIn(
            {
                "kind": "custom",
                "which": "Omnibus set",
                "background-color": "#123456",
            },
            styles,
        )

    def test_custom_without_friendly_name_uses_which(self):
        with CalibreDB(self.db_path) as db:
            styles = db.get_annotation_styles()
        self.assertIn({"kind": "custom", "which": "plain"}, styles)

    def test_removed_tombstone_contributes_no_style(self):
        # Review pass: upstream's discovery filters removed annotations
        # ($.removed IS NULL); a tombstone retaining its style dict must
        # not leak into the legend.
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO annotations (book, format, annot_id, annot_type,"
            " annot_data, searchable_text) VALUES (1, 'EPUB', 'a5',"
            " 'highlight', ?, 'gone')",
            (
                (
                    '{"removed": true, "type": "highlight",'
                    ' "style": {"kind": "color", "which": "yellow"}}'
                ),
            ),
        )
        conn.commit()
        conn.close()
        with CalibreDB(self.db_path) as db:
            self.assertEqual(len(db.get_annotation_styles()), 3)

    def test_duplicates_dedupe_and_output_stays_sorted(self):
        with CalibreDB(self.db_path) as db:
            styles = db.get_annotation_styles()
        self.assertEqual(len(styles), 3)
        self.assertEqual(
            styles,
            sorted(styles, key=lambda s: (s["kind"], s["which"])),
        )


class TestSchemaVersion(unittest.TestCase):
    """Issue #35: PRAGMA user_version + application_id capability reads."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_answers_user_version_and_magic(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA user_version = 28")
        conn.execute("PRAGMA application_id = 1667329129")  # 0x63616c69 'cali'
        conn.commit()
        conn.close()
        db = CalibreDB(self.db_path)
        # The books probe needs a books table -- fine. But CalibreDB would
        # fail on the missing links; use the raw pragma path on a db whose
        # open succeeded.
        try:
            self.assertEqual(db.schema_version(), 28)
        finally:
            db.close()

    def test_uninitialized_answers_none(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
        conn.close()
        db = CalibreDB(self.db_path)
        try:
            self.assertIsNone(db.schema_version())
        finally:
            db.close()


class TestAnnotationsFts(unittest.TestCase):
    """Issue #35 (Brandon's recorded reversal): the annotations_fts tables
    use SQLite's BUILT-IN tokenizers, so they are queryable outside
    Calibre -- unlike full-text-search.db's custom tokenizer."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT);
            CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, user_type TEXT, user TEXT, timestamp TEXT,
                annot_id TEXT, annot_type TEXT, annot_data TEXT,
                searchable_text TEXT);
            CREATE VIRTUAL TABLE annotations_fts USING fts5(searchable_text,
                content='annotations', content_rowid='id',
                tokenize='unicode61 remove_diacritics 2');
            CREATE VIRTUAL TABLE annotations_fts_stemmed USING fts5(searchable_text,
                content='annotations', content_rowid='id',
                tokenize='porter unicode61 remove_diacritics 2');
            CREATE TRIGGER annotations_fts_insert_trg AFTER INSERT ON annotations
            BEGIN
                INSERT INTO annotations_fts(rowid, searchable_text)
                    VALUES (NEW.id, NEW.searchable_text);
                INSERT INTO annotations_fts_stemmed(rowid, searchable_text)
                    VALUES (NEW.id, NEW.searchable_text);
            END;
            INSERT INTO annotations (id, book, format, annot_id, annot_type,
                annot_data, searchable_text) VALUES
                (1, 1, 'EPUB', 'a1', 'highlight',
                 '{"type": "highlight"}',
                 'the mind is its own place and in itself'),
                (2, 1, 'EPUB', 'a2', 'highlight',
                 '{"type": "highlight"}',
                 'can make a heaven of hell, a hell of heaven'),
                (3, 2, 'EPUB', 'a3', 'bookmark',
                 '{"type": "bookmark"}', 'chapter twelve notes');
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_collection_merge_search_and_tombstone(self):
        from contextlib import closing

        from cquarry.write import WritableCalibreDB

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executescript("""
                INSERT INTO books VALUES (1, 'One'), (2, 'Two');
                CREATE TABLE data (book INTEGER, format TEXT);
                INSERT INTO data VALUES (1, 'EPUB'), (2, 'EPUB');
                CREATE TABLE annotations_dirtied (id INTEGER PRIMARY KEY, book INTEGER UNIQUE);
                CREATE TRIGGER fts_test_update AFTER UPDATE ON annotations BEGIN
                    INSERT INTO annotations_fts(annotations_fts, rowid, searchable_text)
                        VALUES ('delete', OLD.id, OLD.searchable_text);
                    INSERT INTO annotations_fts_stemmed(annotations_fts_stemmed, rowid, searchable_text)
                        VALUES ('delete', OLD.id, OLD.searchable_text);
                    INSERT INTO annotations_fts(rowid, searchable_text) VALUES (NEW.id, NEW.searchable_text);
                    INSERT INTO annotations_fts_stemmed(rowid, searchable_text) VALUES (NEW.id, NEW.searchable_text);
                END;
            """)
        sample = {
            "type": "highlight",
            "uuid": "roundtrip",
            "timestamp": "2026-12-15T15:03:12.123456+00:00",
            "highlighted_text": "Rare quartz",
            "notes": "A second occurrence",
        }
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.merge_annotations(1, "epub", [sample])["imported"], 1)
            self.assertEqual(wdb.merge_annotations(1, "EPUB", [sample])["unchanged"], 1)
            with self.assertRaisesRegex(RuntimeError, "abort"), wdb.batch():
                wdb.merge_annotations(2, "EPUB", [sample])
                raise RuntimeError("abort")
        with CalibreDB(self.db_path) as db:
            results = db.search_annotations(
                "quartz",
                book_ids=[1, 2],
                annotation_type="highlight",
                user="viewer",
                include_snippets=True,
                highlight_start="[",
                highlight_end="]",
            )
            self.assertEqual(len(results), 1)
            self.assertIn("[quartz]", results[0]["snippet"])
            self.assertEqual(db.get_annotations_dirtied_books(), [1])
            self.assertIn(
                "Rare quartz", db.export_annotations_markdown(book_ids=[1, 2])
            )
            collection = db.export_annotations_collection(book_ids=[1], user="viewer")
            self.assertEqual(collection["annotations"][0]["uuid"], "roundtrip")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.merge_annotations(2, "EPUB", collection)["imported"], 1
            )
            self.assertEqual(wdb.delete_annotations([results[0]["id"]]), 1)
            self.assertEqual(wdb.delete_annotations([results[0]["id"]]), 0)
            self.assertEqual(wdb.merge_annotations(1, "EPUB", [sample])["unchanged"], 1)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search_annotations("quartz", book_ids=[1]), [])
            self.assertEqual(
                len(db.get_annotations_filtered(book_ids=[2], user="viewer")), 1
            )
            self.assertEqual(len(db.search_annotations("quartz", book_ids=[2])), 1)

    def test_search_matches_and_ranks(self):
        db = CalibreDB(self.db_path)
        try:
            rows = db.search_annotations("heaven")
            self.assertEqual([r["id"] for r in rows], [2])
            self.assertEqual(rows[0]["annot_data"], '{"type": "highlight"}')
            rows = db.search_annotations("heaven OR mind")
            self.assertEqual(len(rows), 2)  # ranked, best first
            self.assertIn("rank", rows[0])
            # book scoping
            self.assertEqual(
                [r["id"] for r in db.search_annotations("heaven", book_id=2)], []
            )
            # stemmed table matches plural/derived forms the raw table misses
            self.assertEqual(
                [r["id"] for r in db.search_annotations("heavens", stemmed=False)], []
            )
            self.assertEqual(
                [r["id"] for r in db.search_annotations("heavens", stemmed=True)], [2]
            )
        finally:
            db.close()

    def test_reindex_restores_external_content_indexes(self):
        # Since 2.17.0 (issue #160) book_ids scopes the rebuild itself:
        # in-scope books come back, out-of-scope books stay unindexed.
        tables = ("annotations_fts", "annotations_fts_stemmed")
        for book_ids, count, restored in (
            (None, 3, True),
            ([1], 2, False),
            ([1, 2], 3, True),
            ([], 0, False),
            ([99], 0, False),
        ):
            with self.subTest(book_ids=book_ids):
                with WritableCalibreDB(self.db_path) as writer:
                    for table in tables:
                        writer.conn.execute(
                            f"INSERT INTO {table}({table}) VALUES('delete-all')"
                        )
                    writer.conn.commit()
                    self.assertEqual(writer.reindex_annotations(book_ids), count)
                    if restored:
                        # The strict integrity-check compares the whole
                        # index against the content table, so it can only
                        # pass once every annotated book is back.
                        for table in tables:
                            writer.conn.execute(
                                f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)"
                            )
                with CalibreDB(self.db_path) as db:
                    expected = [3] if restored else []
                    for stemmed in (True, False):
                        self.assertEqual(
                            [
                                row["id"]
                                for row in db.search_annotations(
                                    "twelve", stemmed=stemmed
                                )
                            ],
                            expected,
                        )

    def test_reindex_scoped_pass_is_idempotent(self):
        # The scoped pass on an in-sync index takes the delete+reinsert
        # branch per row and leaves both indexes strict-clean (issue #160).
        with WritableCalibreDB(self.db_path) as writer:
            self.assertEqual(writer.reindex_annotations([1]), 2)
            self.assertEqual(writer.reindex_annotations([1, 99]), 2)
            for table in ("annotations_fts", "annotations_fts_stemmed"):
                writer.conn.execute(
                    f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)"
                )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                [row["id"] for row in db.search_annotations("heaven")], [2]
            )
            self.assertEqual(
                [row["id"] for row in db.search_annotations("twelve")], [3]
            )

    def test_reindex_scoped_rebuilds_mixed_presence(self):
        # One pass over a book with one indexed row and one missing row
        # exercises the delete and insert branches together (issue #160).
        with WritableCalibreDB(self.db_path) as writer:
            for table in ("annotations_fts", "annotations_fts_stemmed"):
                writer.conn.execute(
                    f"INSERT INTO {table}({table}, rowid, searchable_text) "
                    "VALUES('delete', 2, 'can make a heaven of hell, a hell of heaven')"
                )
            writer.conn.commit()
            self.assertEqual(writer.reindex_annotations([1]), 2)
            for table in ("annotations_fts", "annotations_fts_stemmed"):
                writer.conn.execute(
                    f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)"
                )
        with CalibreDB(self.db_path) as db:
            self.assertEqual([row["id"] for row in db.search_annotations("mind")], [1])
            self.assertEqual(
                [row["id"] for row in db.search_annotations("heaven")], [2]
            )
            self.assertEqual(
                [row["id"] for row in db.search_annotations("twelve")], [3]
            )

    def test_reindex_scoped_without_docsize_shadow_degrades_to_full_rebuild(self):
        # columnsize=0 removes the docsize shadow, so per-row presence is
        # unknowable and reinserting an indexed row would corrupt the
        # index: the scoped call must degrade to the library-wide rebuild
        # (issue #160 guard).
        tables = ("annotations_fts", "annotations_fts_stemmed")
        with WritableCalibreDB(self.db_path) as writer:
            for table, tokenizer in (
                ("annotations_fts", "unicode61"),
                ("annotations_fts_stemmed", "porter unicode61"),
            ):
                writer.conn.execute(f"DROP TABLE {table}")
                writer.conn.execute(
                    f"CREATE VIRTUAL TABLE {table} USING fts5("
                    "searchable_text, content='annotations', content_rowid='id', "
                    f"tokenize='{tokenizer} remove_diacritics 2', columnsize=0)"
                )
            for table in tables:
                writer.conn.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
            writer.conn.commit()
            self.assertEqual(writer.reindex_annotations([1]), 2)
            # an empty in-scope set on the same schema is a clean no-op,
            # not a probe of the missing docsize table (issue #160)
            self.assertEqual(writer.reindex_annotations([99]), 0)
        with CalibreDB(self.db_path) as db:
            # the degradation rebuilds library-wide, so book 2 heals too
            self.assertEqual(
                [row["id"] for row in db.search_annotations("twelve")], [3]
            )
            self.assertEqual(
                [row["id"] for row in db.search_annotations("heaven")], [2]
            )

    def test_reindex_requires_both_fts_tables(self):
        with WritableCalibreDB(self.db_path) as writer:
            writer.conn.execute("DROP TABLE annotations_fts_stemmed")
            writer.conn.commit()
            with self.assertRaises(ValueError):
                writer.reindex_annotations()

    def test_count_and_empty_query(self):
        db = CalibreDB(self.db_path)
        try:
            self.assertEqual(db.annotation_search_count("heaven"), 1)
            self.assertEqual(db.annotation_search_count("heaven", book_id=2), 0)
            self.assertEqual(db.search_annotations("   "), [])
            self.assertEqual(db.annotation_search_count(""), 0)
        finally:
            db.close()


class TestEntityNotes(unittest.TestCase):
    """Issue #35 (Brandon's recorded reversal): the .calnotes/notes.db
    sidecar reads -- get_entity_notes, schema-guarded both sides."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        os.makedirs(os.path.join(self.temp_dir, ".calnotes"))
        nconn = sqlite3.connect(os.path.join(self.temp_dir, ".calnotes", "notes.db"))
        nconn.executescript(
            """
            CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT,
                item INTEGER NOT NULL, colname TEXT NOT NULL,
                doc TEXT NOT NULL DEFAULT '', searchable_text TEXT DEFAULT '',
                ctime REAL DEFAULT 0, mtime REAL DEFAULT 0,
                UNIQUE(item, colname));
            INSERT INTO notes (item, colname, doc) VALUES
                (1, 'authors', 'Author notes here'),
                (1, 'series', 'Series notes'),
                (2, 'authors', 'Other author');
            """
        )
        nconn.commit()
        nconn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_reads_all_and_scopes(self):
        db = CalibreDB(self.db_path)
        try:
            notes = db.get_entity_notes()
            self.assertEqual(len(notes), 3)
            scoped = db.get_entity_notes(item=1)
            self.assertEqual(
                [(n["item"], n["colname"]) for n in scoped],
                [(1, "authors"), (1, "series")],
            )
            one = db.get_entity_notes(item=2, colname="authors")
            self.assertEqual(one[0]["doc"], "Other author")
        finally:
            db.close()

    def test_scope_by_column_without_item(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                [n["item"] for n in db.get_entity_notes(colname="authors")], [1, 2]
            )

    def test_cleans_snapshot_on_refresh_and_close(self):
        from pathlib import Path

        for method in ("refresh", "close"):
            with self.subTest(method=method), CalibreDB(self.db_path) as db:
                snapshot = Path(self.temp_dir) / "notes-copy.db"
                paths = [
                    Path(str(snapshot) + suffix) for suffix in ("", "-wal", "-shm")
                ]
                for path in paths:
                    path.touch()
                db._notes_tmp_path = str(snapshot)
                db._notes_conn = sqlite3.connect(":memory:")
                getattr(db, method)()
                self.assertIsNone(db._notes_tmp_path)
                self.assertFalse(any(path.exists() for path in paths))
                if method == "refresh":
                    self.assertEqual(len(db.get_entity_notes()), 3)

    def test_relative_and_home_paths_keep_lazy_sidecar_access(self):
        from pathlib import Path
        from unittest.mock import patch

        other = Path(self.temp_dir) / "other"
        other.mkdir()
        with patch.dict(
            os.environ, {"HOME": self.temp_dir, "USERPROFILE": self.temp_dir}
        ):
            for path in ("metadata.db", "~/metadata.db", Path("metadata.db")):
                with (
                    self.subTest(path=path),
                    contextlib.chdir(self.temp_dir),
                    CalibreDB(path) as db,
                    contextlib.chdir(other),
                ):
                    self.assertEqual(db.db_path, self.db_path)
                    self.assertEqual(len(db.get_entity_notes()), 3)

    def test_optional_notes_table_is_retried_when_it_appears(self):
        notes_path = os.path.join(self.temp_dir, ".calnotes", "notes.db")
        with contextlib.closing(sqlite3.connect(notes_path)) as writer:
            writer.execute("DROP TABLE notes")
            writer.commit()
            with CalibreDB(self.db_path) as db:
                self.assertEqual(db.get_entity_notes(), [])
                writer.executescript(
                    "CREATE TABLE notes(item INTEGER, colname TEXT, doc TEXT, ctime REAL, mtime REAL);"
                    "INSERT INTO notes VALUES (1, 'authors', 'New note', 0, 0);"
                )
                self.assertEqual(db.get_entity_notes(item=1)[0]["doc"], "New note")

    def test_cleanup_discards_sidecars_even_if_snapshot_file_is_gone(self):
        from pathlib import Path

        for method in ("refresh", "close"):
            with self.subTest(method=method), CalibreDB(self.db_path) as db:
                snapshot = Path(self.temp_dir) / "fts-copy.db"
                artifacts = [
                    Path(str(snapshot) + suffix) for suffix in ("-wal", "-shm")
                ]
                for artifact in artifacts:
                    artifact.touch()
                db._fts_tmp_path = str(snapshot)
                db._fts_conn = sqlite3.connect(":memory:")
                getattr(db, method)()
                self.assertIsNone(db._fts_tmp_path)
                self.assertFalse(any(path.exists() for path in artifacts))

    def test_linked_resources_use_real_note_schema(self):
        from pathlib import Path

        root = Path(self.temp_dir) / ".calnotes"
        with contextlib.closing(sqlite3.connect(root / "notes.db")) as conn:
            conn.executescript(
                """
                CREATE TABLE resources (hash TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL);
                CREATE TABLE notes_resources_link (id INTEGER PRIMARY KEY, note INTEGER, resource TEXT);
                INSERT INTO resources VALUES
                    ('xxh64:abcdef0123456789', 'cover.png'),
                    ('xxh64:0123456789abcdef', 'missing.png'),
                    ('xxh64:bacedf0123456789', 'unlinked.png');
                INSERT INTO notes_resources_link (note, resource) VALUES
                    (1, 'xxh64:abcdef0123456789'), (1, 'xxh64:0123456789abcdef'),
                    (2, 'xxh64:bacedf0123456789');
                """
            )
        attachment = root / "resources" / "ab" / "xxh64-abcdef0123456789"
        attachment.parent.mkdir(parents=True)
        attachment.write_bytes(b"cover")
        with CalibreDB(self.db_path) as db:
            uri = "calres://xxh64/abcdef0123456789?placement=01234567-89ab-cdef-0123-456789abcdef"
            self.assertEqual(db.get_note_resource_path(uri), str(attachment))
            self.assertEqual(
                db.get_note_resource_path("xxh64:abcdef0123456789"), str(attachment)
            )
            self.assertIsNone(db.get_note_resource_path("xxh64:0123456789abcdef"))
            self.assertEqual(
                db.get_entity_note_resources(1, "authors"),
                [
                    {
                        "hash": "xxh64:abcdef0123456789",
                        "name": "cover.png",
                        "path": str(attachment),
                    },
                    {
                        "hash": "xxh64:0123456789abcdef",
                        "name": "missing.png",
                        "path": None,
                    },
                ],
            )
            self.assertEqual(db.get_entity_note_resources(2, "authors"), [])
            self.assertEqual(len(db.get_entity_note_resources(1, "series")), 1)

    def test_resources_degrade_on_older_notes_schema_and_validate_ids(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_entity_note_resources(1, "authors"), [])
            self.assertIsNone(db.get_note_resource_path("xxh64:abcdef0123456789"))
            for value in (
                "xxh64:../book",
                "xxh64:a",
                "xxh64:xx",
                r"xxh64:ab\cd",
                "calres://xxh64/ab/cd",
                "calres://xxh64/ab?placement=bad",
            ):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    db.get_note_resource_path(value)

    def test_note_resource_lookup_rejects_linked_shards_and_files(self):
        from pathlib import Path

        folder = Path(self.temp_dir) / ".calnotes" / "resources"
        folder.mkdir()
        ordinary = folder / "visible"
        ordinary.mkdir()
        shard = folder / "ab"
        resource = "xxh64-abcdef0123456789"
        with CalibreDB(self.db_path) as db:
            shard.symlink_to(ordinary, target_is_directory=True)
            with self.assertRaises(ValueError):
                db.get_note_resource_path("xxh64:abcdef0123456789")
            shard.unlink()
            shard.mkdir()
            original = shard / "attachment"
            original.write_bytes(b"fixture")
            (shard / resource).symlink_to(original)
            with self.assertRaises(ValueError):
                db.get_note_resource_path("xxh64:abcdef0123456789")

    def test_resources_refuse_linked_directories(self):
        from pathlib import Path

        root = Path(self.temp_dir)
        (root / "elsewhere").mkdir()
        (root / ".calnotes" / "resources").symlink_to(
            root / "elsewhere", target_is_directory=True
        )
        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            db.get_note_resource_path("xxh64:abcdef0123456789")

    def test_absent_sidecar_degrades_to_empty(self):
        shutil.rmtree(os.path.join(self.temp_dir, ".calnotes"))
        db = CalibreDB(self.db_path)
        try:
            self.assertEqual(db.get_entity_notes(), [])
        finally:
            db.close()


class TestPrefDecodeAndBackup(unittest.TestCase):
    """Issue #35: __class__-tagged pref values revive; the backup JSON
    reads on the read side and writes on the write side."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute(
            "CREATE TABLE preferences (key TEXT PRIMARY KEY, val TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO preferences (key, val) VALUES (?, ?)",
            (
                "tags_plugin_restart_required",
                '{"__class__": "set", "__value__": ["a", "b"]}',
            ),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_set_values_revive(self):
        db = CalibreDB(self.db_path)
        try:
            self.assertEqual(
                db.get_preference("tags_plugin_restart_required"), {"a", "b"}
            )
        finally:
            db.close()

    def test_backup_read(self):
        with open(
            os.path.join(self.temp_dir, "metadata_db_prefs_backup.json"), "wb"
        ) as f:
            f.write(b'{"library_uuid": "abc"}')
        db = CalibreDB(self.db_path)
        try:
            self.assertEqual(db.metadata_db_prefs_backup(), {"library_uuid": "abc"})
        finally:
            db.close()

    def test_malformed_preferences_preserve_raw_values(self):
        bad = {
            "no_value": {"__class__": "set"},
            "unhashable": {"__class__": "set", "__value__": [[]]},
            "non_string_date": {"__class__": "datetime.datetime", "__value__": 12},
            "bad_bytes": {"__class__": "bytearray", "__value__": "ab!"},
        }
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.executemany(
                "INSERT INTO preferences (key, val) VALUES (?, ?)",
                [(key, json.dumps(value)) for key, value in bad.items()],
            )
            conn.commit()
        path = os.path.join(self.temp_dir, "metadata_db_prefs_backup.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(bad, f)
        with CalibreDB(self.db_path) as db:
            for key, value in bad.items():
                self.assertEqual(db.get_preference(key), value)
            self.assertEqual(db.metadata_db_prefs_backup(), bad)

    def test_non_dict_backup_returns_none(self):
        path = os.path.join(self.temp_dir, "metadata_db_prefs_backup.json")
        with CalibreDB(self.db_path) as db:
            for value in ([], "text"):
                with self.subTest(value=value):
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(value, f)
                    self.assertIsNone(db.metadata_db_prefs_backup())

    def test_backup_read_absent_is_none(self):
        db = CalibreDB(self.db_path)
        try:
            self.assertIsNone(db.metadata_db_prefs_backup())
        finally:
            db.close()

    def test_backup_write_round_trip(self):
        wdb = WritableCalibreDB(self.db_path)
        wdb.write_metadata_db_prefs_backup()
        wdb.close()
        db = CalibreDB(self.db_path)
        try:
            data = db.metadata_db_prefs_backup()
            self.assertIsInstance(data, dict)
            self.assertIn("tags_plugin_restart_required", data)
        finally:
            db.close()


class TestBulkHelperTrio(unittest.TestCase):
    """Issue #35: tags_older_than, find_identical_books,
    get_plugin_data_for_book."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        # The proven hydration schema (mirrors TestIntegrity's fixture so
        # get_all_books' 6-JOIN works).
        c = conn
        c.execute(
            "CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER,"
            " type TEXT, val TEXT)"
        )
        c.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        c.executemany(
            "INSERT INTO books (id, title, sort, author_sort, timestamp,"
            " pubdate, last_modified, series_index, path, has_cover)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    "Old Book",
                    "Old Book",
                    "Alice",
                    "2020-01-01T00:00:00+00:00",
                    "2020-01-01",
                    "2020-01-01",
                    1.0,
                    "A/Old Book (1)",
                    0,
                ),
                (
                    2,
                    "The Old Book",
                    "Old Book",
                    "Alice",
                    "2025-06-01T00:00:00+00:00",
                    "2025-06-01",
                    "2025-06-01",
                    2.0,
                    "A/The Old Book (2)",
                    0,
                ),
                (
                    3,
                    "Unrelated",
                    "Unrelated",
                    "Bob",
                    "2025-06-01T00:00:00+00:00",
                    "2025-06-01",
                    "2025-06-01",
                    3.0,
                    "B/Unrelated (3)",
                    0,
                ),
            ],
        )
        c.execute("CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute("INSERT INTO authors (id, name) VALUES (1, 'Alice'), (2, 'Bob')")
        c.execute(
            "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, author INTEGER)"
        )
        c.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, ?)",
            [(1, 1), (2, 1), (3, 2)],
        )
        c.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute("INSERT INTO tags (id, name) VALUES (1, 'temp-tag')")
        c.execute(
            "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, tag INTEGER)"
        )
        c.executemany(
            "INSERT INTO books_tags_link (book, tag) VALUES (?, 1)", [(1,), (2,)]
        )
        c.execute("CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT)")
        c.execute(
            "CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0)"
        )
        c.execute("INSERT INTO languages (id, lang_code) VALUES (1, 'eng')")
        c.execute("INSERT INTO books_languages_link (book, lang_code) VALUES (1, 1)")
        c.execute("CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)")
        c.execute(
            "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, rating INTEGER)"
        )
        c.execute("CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)")
        c.execute(
            "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, series INTEGER)"
        )
        c.execute(
            "CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)"
        )
        c.execute(
            "CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, publisher INTEGER)"
        )
        c.execute(
            "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,"
            " uncompressed_size INTEGER, name TEXT)"
        )
        c.execute(
            "CREATE TABLE books_plugin_data (id INTEGER PRIMARY KEY, book INTEGER,"
            " name TEXT, val TEXT)"
        )
        c.execute(
            "INSERT INTO books_plugin_data (book, name, val) VALUES"
            " (1, 'reader', '{\"position\": 0.5}')"
        )
        c.execute(
            "INSERT INTO books_plugin_data (book, name, val) VALUES"
            " (1, 'broken', 'not json')"
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_tags_older_than(self):
        # Book 1's 2020 timestamp is older than a 2025-06 cutoff minus 365
        # days; book 2's June 2025 stamp is not.
        import calendar

        cutoff_now = calendar.timegm((2026, 1, 1, 0, 0, 0))
        self.assertEqual(self.db.tags_older_than("temp-tag", 365, now=cutoff_now), {1})
        self.assertEqual(
            self.db.tags_older_than("temp-tag", 200, now=cutoff_now), {1, 2}
        )

    def test_find_identical_books_fuzzy_and_authors(self):
        # 'The Old Book' fuzzy-matches 'Old Book' (first word may differ),
        # author Alice present on both.
        self.assertEqual(self.db.find_identical_books("Old Book", ["Alice"]), {1, 2})
        self.assertEqual(
            self.db.find_identical_books("Old Book", ["Alice"], fuzzy_title=False), {1}
        )
        self.assertEqual(self.db.find_identical_books("Unrelated", ["Alice"]), set())
        # Language filter: book 2 has no language row -> excluded.
        self.assertEqual(
            self.db.find_identical_books("Old Book", ["Alice"], language="eng"), {1}
        )

    def test_identical_book_lookup_is_symmetric_for_articles(self):
        for prefix in ("The", "A", "An"):
            with self.subTest(article=prefix):
                with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
                    conn.execute(
                        "UPDATE books SET title = ? WHERE id = 2",
                        (f"{prefix} Old Book",),
                    )
                    conn.commit()
                self.db.refresh()
                self.assertEqual(
                    self.db.find_identical_books(f"{prefix} Old Book", ["Alice"]),
                    {1, 2},
                )
                self.assertEqual(
                    self.db.find_identical_books("Old Book", ["Alice"]), {1, 2}
                )
                self.assertEqual(self.db.find_identical_books("Old Book", []), set())

    @unittest.skipUnless(hasattr(time, "tzset"), "requires time.tzset")
    def test_naive_tag_timestamp_uses_utc(self):
        import calendar
        from unittest.mock import patch

        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE books SET timestamp = '2020-01-01T00:00:00' WHERE id=1"
            )
            conn.commit()
        self.db.refresh()
        try:
            with patch.dict(os.environ, {"TZ": "EST5"}):
                time.tzset()
                self.assertEqual(
                    self.db.tags_older_than(
                        "temp-tag", 0, now=calendar.timegm((2020, 1, 1, 1, 0, 0))
                    ),
                    {1},
                )
        finally:
            time.tzset()

    def test_plugin_data_bulk_skips_broken_json(self):
        data = self.db.get_plugin_data_for_book(1)
        self.assertEqual(data, {"reader": {"position": 0.5}})
        self.assertEqual(self.db.get_plugin_data_for_book(2), {})


class TestCompositeTemplate(unittest.TestCase):
    """Issue #35 (Brandon's recorded reversal): the minimal read-only
    template evaluator."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, last_modified TEXT, path TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                uncompressed_size INTEGER, name TEXT);
            INSERT INTO books (id, title, sort, series_index, path) VALUES
                (1, 'Old Book', 'Old Book', 2.0, 'A/Old Book (1)');
            INSERT INTO authors (id, name) VALUES (1, 'Alice');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1);
            INSERT INTO tags (id, name) VALUES (1, 'Fic'), (2, 'Sci');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (1, 2);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_field_and_literal(self):
        self.assertEqual(
            self.db.composite_value(1, "{title} by unknown"), "Old Book by unknown"
        )

    def test_multivalued_joins_with_commas(self):
        self.assertEqual(self.db.composite_value(1, "{tags}"), "Fic, Sci")

    def test_ifempty_function(self):
        self.assertEqual(
            self.db.composite_value(1, "{series}{ifempty(series, 'No Series')}"),
            "No Series",
        )

    def test_strcat_and_switch(self):
        self.assertEqual(
            self.db.composite_value(1, "{strcat(title, '!', '!')}"), "Old Book!!"
        )
        self.assertEqual(
            self.db.composite_value(1, "{switch(title, 'Old Book', 'FOUND', 'OTHER')}"),
            "FOUND",
        )

    def test_list_union(self):
        self.assertEqual(
            self.db.composite_value(1, "{list_union(tags, authors, '|')}"),
            "Fic|Sci|Alice",
        )

    def test_template_union_literals_and_date_and_index_formats(self):
        from cquarry.template import evaluate_template

        row = {
            "tags": ["SciFi"],
            "series": "",
            "pubdate": "2024-06-15 00:00:00+00:00",
            "series_index": 2.0,
        }
        self.assertEqual(
            evaluate_template("{list_union(tags, 'Featured', ', ')}", row),
            "SciFi, Featured",
        )
        self.assertEqual(
            evaluate_template("{list_union(series, tags, ', ')}", row), "SciFi"
        )
        self.assertEqual(evaluate_template("{pubdate:%Y}", row), "2024")
        self.assertEqual(evaluate_template("{series_index:>04d}", row), "0002")
        self.assertEqual(
            evaluate_template("{pubdate:%Y}", {"pubdate": "0101-01-01 00:00:00+00:00"}),
            "",
        )

    def test_format_spec(self):
        self.assertEqual(self.db.composite_value(1, "{series_index:06.1f}"), "0002.0")

    def test_unknown_field_renders_empty(self):
        self.assertEqual(self.db.composite_value(1, "[{nonexistent}]"), "[]")

    def test_unbalanced_braces_raise_template_error(self):
        from cquarry.template import TemplateError

        with self.assertRaises(TemplateError):
            self.db.composite_value(1, "{unclosed")

    def test_template_default_union_and_literal_values(self):
        from cquarry.template import TemplateError, evaluate_template

        row = {
            "title": "{id}",
            "id": 1,
            "tags": ["Fic"],
            "authors": ["Leckie| Ann"],
            "rating": 8,
        }
        self.assertEqual(
            evaluate_template("{list_union(tags, authors)}", row), "Fic, Leckie, Ann"
        )
        self.assertEqual(evaluate_template("{title}", row), "{id}")
        self.assertEqual(evaluate_template("{ifempty(title, 'fallback')}", row), "{id}")
        self.assertEqual(evaluate_template("{rating:.1f}", row), "4.0")
        with self.assertRaises(TemplateError):
            evaluate_template("{ifempty(title)}", {"title": ""})

    def test_quoted_comma_arguments_in_functions(self):
        self.assertEqual(
            self.db.composite_value(1, "{list_union(tags, authors, ', ')}"),
            "Fic, Sci, Alice",
        )
        self.assertEqual(
            self.db.composite_value(1, "{strcat(title, ', ', authors)}"),
            "Old Book, Alice",
        )


class TestCompositeSearchWiring(unittest.TestCase):
    """Issue #35 item 1: composite columns wired into #label search,
    bare-term sweep, count operator, custom-column refs, and cycle/GPM guards."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, last_modified TEXT, path TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                uncompressed_size INTEGER, name TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT,
                datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1,
                display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 0);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);

            INSERT INTO books (id, title, sort, series_index, path) VALUES
                (1, 'Dune', 'Dune', 1.0, 'A/Dune (1)'),
                (2, 'Ancillary Justice', 'Ancillary Justice', 1.0, 'B/Ancillary (2)');
            INSERT INTO authors (id, name) VALUES (1, 'Frank Herbert'), (2, 'Ann Leckie');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (2, 2);
            INSERT INTO publishers (id, name, sort) VALUES (1, 'Chilton', 'Chilton');
            INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1);
            INSERT INTO tags (id, name) VALUES (1, 'Space'), (2, 'Classic');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (1, 2), (2, 1);
            INSERT INTO custom_column_1 (id, value) VALUES (1, 'Desert'), (2, 'Empire');
            INSERT INTO books_custom_column_1_link (book, value) VALUES (1, 1), (2, 2);

            INSERT INTO custom_columns (id, label, name, datatype, is_multiple, display, normalized) VALUES
                (1, 'theme', 'Theme', 'text', 0, '{}', 1),
                (2, 'summary', 'Summary', 'composite', 0,
                 '{"composite_template": "{title} - {ifempty(publisher, ''Indie'')} [{#theme}]"}', 0),
                (3, 'labels', 'Labels', 'composite', 1,
                 '{"composite_template": "{list_union(tags, #theme, '', '')}"}', 0),
                (4, 'gpm', 'GPM', 'composite', 0,
                 '{"composite_template": "program: $title"}', 0),
                (5, 'broken', 'Broken', 'composite', 0,
                 '{"composite_template": "{unclosed"}', 0),
                (6, 'loop', 'Loop', 'composite', 0,
                 '{"composite_template": "{#loop}"}', 0);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_composite_field_search_and_custom_column_ref(self):
        self.assertEqual(self.db.field(1, "#summary"), "Dune - Chilton [Desert]")
        self.assertEqual(
            self.db.field(2, "#summary"), "Ancillary Justice - Indie [Empire]"
        )
        self.assertEqual(self.db.search("#summary:Desert"), {1})
        self.assertEqual(self.db.search('#summary:="Dune - Chilton [Desert]"'), {1})
        self.assertEqual(self.db.search("#summary:Indie"), {2})
        self.assertEqual(self.db.search("#summary:true"), {1, 2})
        self.assertEqual(self.db.search("#summary:false"), set())
        # Bare-term sweep reaches composite values (Chilton/Indie literal from ifempty).
        self.assertEqual(self.db.search("Indie"), {2})

    def test_braces_in_book_metadata_remain_searchable_in_composites(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE books SET title = 'Python {Dicts}' WHERE id = 1")
            conn.commit()
        self.db.refresh()
        self.assertEqual(self.db.search("#summary:Dicts"), {1})

    def test_custom_field_and_facets_accept_uppercase_labels(self):
        self.assertEqual(self.db.field(1, "#THEME"), self.db.field(1, "#theme"))
        self.assertEqual(
            self.db.facet_counts_for_ids(None, locations=["#THEME"])["#THEME"],
            self.db.facet_counts_for_ids(None, locations=["#theme"])["#theme"],
        )

    def test_composite_is_multiple_splits_and_counts(self):
        self.assertEqual(self.db.field(1, "#labels"), ["Classic", "Space", "Desert"])
        self.assertEqual(self.db.search("#labels:=Desert"), {1})
        self.assertEqual(self.db.search("#labels:#=3"), {1})
        self.assertEqual(self.db.search("#labels:#=2"), {2})

    def test_gpm_program_malformed_and_cycle_degrade_safely(self):
        # program: template must NOT match the literal word "program".
        self.assertEqual(self.db.field(1, "#gpm"), "")
        self.assertEqual(self.db.search("#gpm:program"), set())
        self.assertEqual(self.db.search("program"), set())
        # Unbalanced braces degrade cleanly in search instead of raising.
        self.assertEqual(self.db.field(1, "#broken"), "")
        self.assertEqual(self.db.search("#broken:unclosed"), set())
        # Self-referencing composite template terminates cleanly.
        self.assertEqual(self.db.field(1, "#loop"), "")
        self.assertEqual(self.db.search("#loop:true"), set())

    def test_composite_value_auto_resolves_custom_refs(self):
        self.assertEqual(
            self.db.composite_value(1, "{title} ({#theme})"), "Dune (Desert)"
        )
        # Explicit custom dict overrides automatic resolution.
        self.assertEqual(
            self.db.composite_value(1, "{#theme}", custom={"#theme": "Custom"}),
            "Custom",
        )


class TestIsNamesAndCategoriesParity(unittest.TestCase):
    """Issue #35 items 5 & 6: display.is_names custom columns (& splitting +
    author_to_author_sort) and get_categories parity (sort modes, custom
    series title_sort, categories_using_hierarchy)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, last_modified TEXT, path TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                uncompressed_size INTEGER, name TEXT);
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT UNIQUE, val TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT,
                datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1,
                display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 1);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_2_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER, extra REAL DEFAULT 1.0);

            INSERT INTO books (id, title, sort, series_index, path) VALUES
                (1, 'Book One', 'Book One', 1.0, 'A/1'),
                (2, 'Book Two', 'Book Two', 2.0, 'A/2'),
                (3, 'Livre Trois', 'Livre Trois', 1.0, 'A/3');
            INSERT INTO ratings (id, rating) VALUES (1, 10), (2, 4);
            INSERT INTO books_ratings_link (book, rating) VALUES (1, 2), (2, 2), (3, 1);
            INSERT INTO languages (id, lang_code) VALUES (1, 'eng'), (2, 'fra');
            INSERT INTO books_languages_link (book, lang_code) VALUES (1, 1), (2, 1), (3, 2);

            -- Hierarchical tags to test '.' vs ' ' ordering under categories_using_hierarchy
            INSERT INTO tags (id, name) VALUES
                (1, 'Foo.Bar'),
                (2, 'Foo A.Bar'),
                (3, 'Zeta');
            INSERT INTO books_tags_link (book, tag) VALUES
                (1, 1), (2, 1), (3, 2), (3, 3);

            INSERT INTO custom_columns (id, label, name, datatype, is_multiple, display, normalized) VALUES
                (1, 'narrators', 'Narrators', 'text', 1, '{"is_names": true}', 1),
                (2, 'subseries', 'Subseries', 'series', 0, '{}', 1);

            -- Row 1 carries an &-joined raw entry; row 2 has comma-bearing author name.
            INSERT INTO custom_column_1 (id, value) VALUES
                (1, 'Zed Alpha & Ann Beta'),
                (2, 'Leckie, Ann');
            INSERT INTO books_custom_column_1_link (book, value) VALUES
                (1, 1), (2, 2);

            INSERT INTO custom_column_2 (id, value) VALUES
                (1, 'The Expanse'),
                (2, 'Alpha Saga'),
                (3, 'Le Cycle');
            INSERT INTO books_custom_column_2_link (book, value, extra) VALUES
                (1, 1, 1.0), (2, 2, 1.0), (3, 3, 1.0);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_is_names_splits_on_ampersand_and_preserves_commas(self):
        self.assertEqual(self.db.field(1, "#narrators"), ["Zed Alpha", "Ann Beta"])
        self.assertEqual(self.db.field(2, "#narrators"), ["Leckie, Ann"])
        self.assertEqual(self.db.search('#narrators:="Ann Beta"'), {1})
        self.assertEqual(self.db.search('#narrators:="Leckie, Ann"'), {2})
        self.assertEqual(self.db.search("#narrators:#=2"), {1})
        self.assertEqual(self.db.search("Beta"), {1})

    def test_is_names_categories_use_author_to_author_sort_and_roundtrip(self):
        cats = self.db.get_categories()
        narrators = cats["#narrators"]
        # Sort keys: "Alpha, Zed", "Beta, Ann", "Leckie, Ann"
        self.assertEqual(
            [(n["name"], n["sort"]) for n in narrators],
            [
                ("Zed Alpha", "Alpha, Zed"),
                ("Ann Beta", "Beta, Ann"),
                ("Leckie, Ann", "Leckie, Ann"),
            ],
        )
        for node in narrators:
            self.assertEqual(
                self.db.search(node["search_expression"]), set(node["id_set"])
            )

    def test_custom_series_uses_language_aware_title_sort(self):
        cats = self.db.get_categories()
        subseries = cats["#subseries"]
        # Alpha Saga -> "Alpha Saga", Le Cycle (French book 3) -> "Cycle, Le",
        # The Expanse (English book 1) -> "Expanse, The".
        self.assertEqual(
            [(n["name"], n["sort"]) for n in subseries],
            [
                ("Alpha Saga", "Alpha Saga"),
                ("Le Cycle", "Cycle, Le"),
                ("The Expanse", "Expanse, The"),
            ],
        )

    def test_get_categories_sort_modes_and_validation(self):
        pop = self.db.get_categories(sort="popularity")
        # Foo.Bar has count 2; Foo A.Bar and Zeta have count 1.
        self.assertEqual(
            [n["name"] for n in pop["tags"]], ["Foo.Bar", "Foo A.Bar", "Zeta"]
        )
        by_rating = self.db.get_categories(sort="rating")
        # Book 3 has rating 10 (5.0 stars, tags Foo A.Bar & Zeta); books 1 & 2 have rating 4 (2.0 stars, tag Foo.Bar).
        self.assertEqual(by_rating["tags"][-1]["name"], "Foo.Bar")
        self.assertEqual(by_rating["tags"][0]["avg_rating"], 5.0)
        with self.assertRaises(ValueError):
            self.db.get_categories(sort="bogus")

    def test_hierarchical_dot_sorting_honors_preference(self):
        # Without categories_using_hierarchy: ' ' (32) < '.' (46), so "Foo A.Bar" < "Foo.Bar".
        plain = self.db.get_categories()["tags"]
        self.assertEqual([n["name"] for n in plain], ["Foo A.Bar", "Foo.Bar", "Zeta"])
        # With tags listed in categories_using_hierarchy: '.' maps to '\t' (9) < ' ',
        # so "Foo.Bar" sorts ahead of "Foo A.Bar".
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO preferences (key, val) VALUES ('categories_using_hierarchy', ?)",
            (json.dumps(["tags"]),),
        )
        con.commit()
        con.close()
        self.db.refresh()
        hier = self.db.get_categories()["tags"]
        self.assertEqual([n["name"] for n in hier], ["Foo.Bar", "Foo A.Bar", "Zeta"])


class TestDecompositionIsolation(unittest.TestCase):
    """Issue #36: read-only imports never pull in cquarry.write or _write_*."""

    def test_importing_db_loads_no_write_modules(self):
        import subprocess
        import sys
        from pathlib import Path

        src_dir = str(Path(__file__).resolve().parent.parent / "src")
        env = dict(os.environ, PYTHONPATH=src_dir)
        code = (
            "import sys, cquarry.db, cquarry.annotations, cquarry.template; "
            "bad = [m for m in sys.modules if m.startswith('cquarry') and 'write' in m]; "
            "assert not bad, bad"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


class TestCompileSearchAndVLCounts(unittest.TestCase):
    """Issues #113 & #119: compile_search() zero-hydration introspection and
    list_virtual_libraries_with_counts() tolerance of broken VL expressions."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL DEFAULT 1.0,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT, last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER, link TEXT DEFAULT '');
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER, text TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT,
                is_multiple INTEGER, editable INTEGER, display TEXT, normalized INTEGER
            );
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT UNIQUE, val TEXT);

            INSERT INTO books VALUES
                (1, 'Dune', 'Dune', 'Herbert, Frank', '2024-01-01', '1965-08-01', 1.0, 1, 'u1', 'a/1', '2024-01-01'),
                (2, 'Ancillary Justice', 'Ancillary Justice', 'Leckie, Ann', '2024-02-01', '2013-10-01', 1.0, 1, 'u2', 'a/2', '2024-02-01'),
                (3, 'The Hobbit', 'Hobbit, The', 'Tolkien, J.R.R.', '2024-03-01', '1937-09-21', 1.0, 0, 'u3', 'a/3', '2024-03-01');
            INSERT INTO tags VALUES (1, 'SciFi', ''), (2, 'Fantasy', '');
            INSERT INTO books_tags_link VALUES (1, 1, 1), (2, 2, 1), (3, 3, 2);
            INSERT INTO comments VALUES (1, 1, '<p>Arrakis desert</p>');
            INSERT INTO custom_columns VALUES
                (1, 'summary', 'Summary', 'composite', 0, 1, '{"composite_template": "{title}"}', 0),
                (2, 'notes', 'Notes', 'comments', 0, 1, '{}', 0);
            """
        )
        con.execute(
            "INSERT INTO preferences (key, val) VALUES (?, ?)",
            (
                "virtual_libraries",
                json.dumps(
                    {
                        "SciFi": "tags:SciFi",
                        "Broken": 'vl:"Missing"',
                        "HiddenWing": "tags:Fantasy",
                        "WithComments": "comments:Arrakis",
                    }
                ),
            ),
        )
        con.execute(
            "INSERT INTO preferences (key, val) VALUES (?, ?)",
            ("virt_libs_order", json.dumps({"WithComments": 0, "SciFi": 1})),
        )
        con.execute(
            "INSERT INTO preferences (key, val) VALUES (?, ?)",
            ("virt_libs_hidden", json.dumps(["HiddenWing"])),
        )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_compile_search_does_not_hydrate_books(self):
        compiled = self.db.compile_search('tags:SciFi and not vl:"HiddenWing"')
        self.assertIsNone(self.db._books_cache)
        self.assertIsNone(self.db._all_ids_cache)
        self.assertEqual(compiled.locations, frozenset({"tags", "vl"}))
        self.assertEqual(compiled.vl_refs, frozenset({"HiddenWing"}))
        self.assertFalse(compiled.uses_all)
        self.assertFalse(compiled.uses_lazy_fields)
        self.assertEqual(compiled.evaluate(), {1, 2})
        self.assertEqual(compiled.evaluate(candidates={2, 3}), {2})
        self.assertEqual(self.db.search("tags:SciFi", candidates={2, 3}), {2})

    def test_compile_search_detects_lazy_custom_and_vl_fields(self):
        self.assertTrue(self.db.compile_search("#summary:Dune").uses_lazy_fields)
        self.assertTrue(self.db.compile_search("#notes:foo").uses_lazy_fields)
        self.assertTrue(self.db.compile_search('vl:"WithComments"').uses_lazy_fields)
        self.assertIsNone(self.db._books_cache)

    def test_list_virtual_libraries_with_counts_sidebar_order_and_broken_vl(self):
        counts = self.db.list_virtual_libraries_with_counts()
        self.assertEqual(
            list(counts.keys()),
            ["WithComments", "SciFi", "Broken", "HiddenWing"],
        )
        self.assertEqual(counts["WithComments"], ("comments:Arrakis", 1))
        self.assertEqual(counts["SciFi"], ("tags:SciFi", 2))
        self.assertEqual(counts["Broken"], ('vl:"Missing"', None))
        self.assertEqual(counts["HiddenWing"], ("tags:Fantasy", 1))
        visible = self.db.list_virtual_libraries_with_counts(include_hidden=False)
        self.assertNotIn("HiddenWing", visible)
        self.assertEqual(list(visible.keys()), ["WithComments", "SciFi", "Broken"])


class TestBatch2ReadParity(unittest.TestCase):
    """Issues #116, #121, #122: expanded list_books/export_rows/get_categories,
    read-only rich list_trash + streaming copy_data_file_to, and notes parity."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.db_path = os.path.join(self.root, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL DEFAULT 1.0,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT, last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER, link TEXT DEFAULT '');
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER, text TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT);
            CREATE TABLE books_pages_link (book INTEGER PRIMARY KEY, pages INTEGER, algorithm INTEGER, format TEXT, format_size INTEGER, timestamp TEXT, needs_scan INTEGER);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT,
                is_multiple INTEGER, editable INTEGER, display TEXT, normalized INTEGER,
                mark_for_delete INTEGER DEFAULT 0
            );
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER, extra REAL);
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_custom_column_2_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT UNIQUE, val TEXT);

            INSERT INTO books VALUES
                (1, 'Book Two', 'Book Two', 'Herbert, Frank', '2024-02-01', '1969-01-01', 2.0, 1, 'u-2', 'Author/Book Two (1)', '2024-02-02'),
                (2, 'Book One', 'Book One', 'Herbert, Frank', '2024-01-01', '1965-01-01', 1.0, 0, 'u-1', 'Author/Book One (2)', '2024-01-02'),
                (3, 'Standalone', 'Standalone', 'Leckie, Ann', '2024-03-01', '2013-01-01', 1.0, 1, 'u-3', 'Author/Standalone (3)', '2024-03-02');
            INSERT INTO authors VALUES (1, 'Herbert, Frank', 'Herbert, Frank', 'https://herbert.example'), (2, 'Leckie| Ann', 'Leckie, Ann', '');
            INSERT INTO books_authors_link VALUES (1, 1, 1), (2, 2, 1), (3, 3, 2);
            INSERT INTO series VALUES (1, 'Dune', 'Dune', '');
            INSERT INTO books_series_link VALUES (1, 1, 1), (2, 2, 1);
            INSERT INTO publishers VALUES (1, 'Chilton', 'Chilton', ''), (2, 'Orbit', 'Orbit', '');
            INSERT INTO books_publishers_link VALUES (1, 1, 1), (2, 2, 1), (3, 3, 2);
            INSERT INTO tags VALUES (1, 'SciFi', ''), (2, 'Classic', '');
            INSERT INTO books_tags_link VALUES (1, 1, 1), (2, 2, 2), (3, 3, 1);
            INSERT INTO languages VALUES (1, 'eng', ''), (2, 'fra', '');
            INSERT INTO books_languages_link VALUES (1, 1, 2, 0), (2, 2, 1, 0), (3, 3, 1, 0);
            INSERT INTO data VALUES
                (1, 1, 'EPUB', 2000, 'Book Two'),
                (2, 2, 'PDF', 500, 'Book One'),
                (3, 3, 'AZW3', 1000, 'Standalone');
            INSERT INTO comments VALUES (1, 1, '<p>Zebra comment</p>'), (2, 2, '<p>Alpha comment</p>');
            INSERT INTO identifiers VALUES (1, 1, 'isbn', '222'), (2, 2, 'isbn', '111');
            INSERT INTO books_pages_link VALUES (1, 300, 0, 'EPUB', 2000, '2024-01-01', 0), (2, 100, 0, 'PDF', 500, '2024-01-01', 0);

            INSERT INTO custom_columns VALUES
                (1, 'saga', 'Saga', 'series', 0, 1, '{}', 1, 0),
                (2, 'genre', 'Genre', 'text', 0, 1, '{}', 1, 1),
                (3, 'shelf', 'Shelf', 'composite', 0, 1, '{"composite_template": "{publisher}", "make_category": true}', 0, 0),
                (4, 'rawprog', 'RawProg', 'composite', 0, 1, '{"composite_template": "program: title()", "make_category": true}', 0, 0);
            INSERT INTO custom_column_1 VALUES (1, 'Cycle', '');
            INSERT INTO books_custom_column_1_link VALUES (1, 1, 1, 3.0), (2, 2, 1, 1.0);
            INSERT INTO custom_column_2 VALUES (1, 'Sci/Space', ''), (2, 'Sci A/Space', '');
            INSERT INTO books_custom_column_2_link VALUES (1, 1, 1), (2, 2, 2);
            """
        )
        con.execute(
            "INSERT INTO preferences (key, val) VALUES ('categories_using_hierarchy', ?)",
            (json.dumps(["#genre"]),),
        )
        con.execute(
            "INSERT INTO preferences (key, val) VALUES ('categories_hierarchy_separators', ?)",
            (json.dumps({"#genre": "/"}),),
        )
        con.execute(
            "INSERT INTO preferences (key, val) VALUES ('user_categories', ?)",
            (json.dumps({"Favs": [["SciFi", "tags", 0]]}),),
        )
        con.commit()
        con.close()

        # On-disk cover, format, and data file for book 1.
        b1_dir = os.path.join(self.root, "Author", "Book Two (1)")
        os.makedirs(os.path.join(b1_dir, "data", "extras"), exist_ok=True)
        with open(os.path.join(b1_dir, "cover.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff\xe0dummy")
        with open(os.path.join(b1_dir, "Book Two.epub"), "wb") as f:
            f.write(b"epub")
        with open(os.path.join(b1_dir, "data", "extras", "map.bin"), "wb") as f:
            f.write(b"0123456789abcdef")

        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_list_books_expanded_keys_custom_columns_and_series_tiebreak(self):
        # Auto tie-break series -> series_index (book 2 is Dune [1], book 1 is Dune [2]).
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="series")], [2, 1, 3]
        )
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="-series")], [1, 2, 3]
        )
        # Explicit series_index direction overrides auto tie-break.
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort=("series", "-series_index"))],
            [1, 2, 3],
        )
        # Custom series column auto tie-breaks by #saga_index.
        self.assertEqual([b["id"] for b in self.db.list_books(sort="#saga")], [2, 1, 3])
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="-#saga_index")], [1, 2, 3]
        )
        # Builtin sort keys.
        self.assertEqual([b["id"] for b in self.db.list_books(sort="size")], [2, 3, 1])
        self.assertEqual([b["id"] for b in self.db.list_books(sort="pages")], [2, 1, 3])
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="publisher")], [2, 1, 3]
        )
        self.assertEqual([b["id"] for b in self.db.list_books(sort="tags")], [2, 1, 3])
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="formats")], [3, 1, 2]
        )
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="languages")], [2, 3, 1]
        )
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="last_modified")], [2, 1, 3]
        )
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="comments")], [2, 1, 3]
        )
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort="identifiers")], [2, 1, 3]
        )
        self.assertEqual([b["id"] for b in self.db.list_books(sort="cover")], [2, 1, 3])
        self.assertEqual(
            [b["id"] for b in self.db.list_books(sort=("authors", "title_sort"))],
            [2, 1, 3],
        )
        self.assertEqual([b["id"] for b in self.db.list_books(sort="uuid")], [2, 1, 3])
        with self.assertRaises(ValueError):
            self.db.list_books(sort="#nonexistent")

    def test_export_rows_rich_flags_and_dossier_and_custom_mark_for_delete(self):
        default_rows = {r["id"]: r for r in self.db.export_rows()}
        self.assertNotIn("comments", default_rows[1])
        self.assertNotIn("#shelf", default_rows[1])
        self.assertNotIn("cover_path", default_rows[1])
        self.assertEqual(default_rows[1]["#saga_index"], 3.0)
        self.assertIsNone(default_rows[3]["#saga_index"])

        rich = {
            r["id"]: r
            for r in self.db.export_rows(
                include_comments=True,
                include_composites=True,
                include_paths=True,
            )
        }
        self.assertEqual(rich[1]["comments"], "<p>Zebra comment</p>")
        self.assertEqual(rich[1]["#shelf"], "Chilton")
        self.assertTrue(rich[1]["cover_path"].endswith("cover.jpg"))
        self.assertIn("EPUB", rich[1]["format_paths"])

        dossier = self.db.get_book_dossier(
            1, include_link_maps=True, include_user_categories=True
        )
        self.assertEqual(
            dossier["link_maps"]["authors"],
            {"Herbert, Frank": "https://herbert.example"},
        )
        self.assertEqual(dossier["user_categories"], {"Favs": [["SciFi", "tags"]]})

        cols = self.db.get_custom_columns()
        self.assertFalse(cols["Saga"]["mark_for_delete"])
        self.assertTrue(cols["Genre"]["mark_for_delete"])

    def test_get_categories_hierarchy_separators_and_composites(self):
        cats = self.db.get_categories()
        self.assertNotIn("#shelf", cats)
        # '/' maps to '\t' (< ' '), so "Sci/Space" sorts ahead of "Sci A/Space".
        self.assertEqual(
            [n["name"] for n in cats["#genre"]], ["Sci/Space", "Sci A/Space"]
        )
        with_comp = self.db.get_categories(include_composites=True)
        self.assertEqual([n["name"] for n in with_comp["#shelf"]], ["Chilton", "Orbit"])
        self.assertNotIn("#rawprog", with_comp)

    def test_read_only_rich_list_trash_and_streaming_copy_data_file_to(self):
        import io

        # Populate .caltrash with one book entry (older) and two format entries (newer).
        b_dir = os.path.join(self.root, ".caltrash", "b", "99")
        os.makedirs(b_dir, exist_ok=True)
        with open(os.path.join(b_dir, "metadata.opf"), "w", encoding="utf-8") as f:
            f.write(
                '<package xmlns:dc="http://purl.org/dc/elements/1.1/" '
                'xmlns:opf="http://www.idpf.org/2007/opf"><metadata>'
                "<dc:title>Lost World</dc:title>"
                '<dc:creator opf:role="aut">Doyle, Arthur Conan</dc:creator>'
                "</metadata></package>"
            )
        with open(os.path.join(b_dir, "Lost World.epub"), "wb") as f:
            f.write(b"epub")
        os.utime(b_dir, (1000, 1000))

        f_live = os.path.join(self.root, ".caltrash", "f", "1")
        os.makedirs(f_live, exist_ok=True)
        with open(os.path.join(f_live, "mobi"), "wb") as f:
            f.write(b"mobi")
        os.utime(f_live, (3000, 3000))

        f_gone = os.path.join(self.root, ".caltrash", "f", "777")
        os.makedirs(f_gone, exist_ok=True)
        with open(os.path.join(f_gone, "epub"), "wb") as f:
            f.write(b"epub")
        with open(os.path.join(f_gone, "metadata.json"), "w", encoding="utf-8") as f:
            json.dump({"title": "Vanished", "authors": ["Ghost"]}, f)
        os.utime(f_gone, (2000, 2000))

        entries = self.db.list_trash()
        self.assertEqual([e["book_id"] for e in entries], [1, 777, 99])
        by_id = {e["book_id"]: e for e in entries}
        self.assertEqual(by_id[99]["title"], "Lost World")
        self.assertEqual(by_id[99]["author"], "Doyle, Arthur Conan")
        self.assertEqual(by_id[99]["formats"], ["EPUB"])
        self.assertTrue(by_id[99]["restorable"])
        self.assertEqual(by_id[1]["title"], "Book Two")
        self.assertEqual(by_id[1]["formats"], ["MOBI"])
        self.assertTrue(by_id[1]["restorable"])
        self.assertEqual(by_id[777]["title"], "Vanished")
        self.assertFalse(by_id[777]["restorable"])

        # Streaming copy_data_file_to: path and binary stream.
        out_path = os.path.join(self.root, "copied.bin")
        written_path = self.db.copy_data_file_to(1, "extras/map.bin", out_path)
        self.assertEqual(written_path, out_path)
        with open(out_path, "rb") as f:
            self.assertEqual(f.read(), b"0123456789abcdef")
        with self.assertRaises(FileExistsError):
            self.db.copy_data_file_to(1, "extras/map.bin", out_path, replace=False)
        self.db.copy_data_file_to(1, "extras/map.bin", out_path, replace=True)

        buf = io.BytesIO()
        nbytes = self.db.copy_data_file_to(1, "extras/map.bin", buf)
        self.assertEqual(nbytes, 16)
        self.assertEqual(buf.getvalue(), b"0123456789abcdef")
        with self.assertRaises(FileNotFoundError):
            self.db.copy_data_file_to(1, "extras/missing.bin", buf)

    def test_notes_read_search_export_parity(self):
        # Build synthetic .calnotes/notes.db + resources.
        notes_dir = os.path.join(self.root, ".calnotes")
        res_dir = os.path.join(notes_dir, "resources", "ab")
        os.makedirs(res_dir, exist_ok=True)
        res_file = os.path.join(res_dir, "xxh64-abcdef1234")
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        with open(res_file, "wb") as f:
            f.write(png_bytes)
        with open(res_file + ".metadata", "w", encoding="utf-8") as f:
            json.dump({"name": "portrait.png"}, f)

        notes_db = os.path.join(notes_dir, "notes.db")
        nc = sqlite3.connect(notes_db)
        nc.executescript(
            """
            CREATE TABLE notes (
                id INTEGER PRIMARY KEY, item INTEGER, colname TEXT,
                doc TEXT, searchable_text TEXT, ctime REAL, mtime REAL
            );
            CREATE TABLE resources (hash TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE notes_resources_link (note INTEGER, resource TEXT);
            INSERT INTO notes VALUES
                (1, 2, 'authors', '<p>Café bio <img src="calres://xxh64/abcdef1234?placement=12345678-1234-1234-1234-123456789abc"></p>', 'Café bio about Ancillary', 100.0, 200.0),
                (2, 1, '#saga', '<p>Saga overview</p>', 'Saga overview', 100.0, 200.0),
                (3, 999, 'tags', '<p>Orphan note</p>', 'Orphan note', 100.0, 200.0),
                (4, 1, 'authors', '<p>Bad <img src="calres://bad/../../etc/passwd"></p>', 'Bad', 100.0, 200.0);
            INSERT INTO resources VALUES ('xxh64:abcdef1234', 'portrait.png');
            INSERT INTO notes_resources_link VALUES (1, 'xxh64:abcdef1234');
            """
        )
        nc.commit()
        nc.close()
        self.db.refresh()

        supported = self.db.field_supports_notes()
        self.assertIn("authors", supported)
        self.assertIn("#saga", supported)
        self.assertIn("#genre", supported)
        self.assertNotIn("#shelf", supported)
        self.assertTrue(self.db.field_supports_notes("#saga"))
        self.assertFalse(self.db.field_supports_notes("#shelf"))

        listed = self.db.list_entity_notes()
        by_key = {(e["colname"], e["item"]): e["name"] for e in listed}
        self.assertEqual(by_key[("authors", 2)], "Leckie, Ann")
        self.assertEqual(by_key[("#saga", 1)], "Cycle")
        self.assertIsNone(by_key[("tags", 999)])

        in_book3 = self.db.items_with_notes_in_book(3)
        self.assertEqual(in_book3, {"authors": [(2, "Leckie, Ann")]})
        in_book1 = self.db.items_with_notes_in_book(1)
        self.assertEqual(
            in_book1, {"authors": [(1, "Herbert, Frank")], "#saga": [(1, "Cycle")]}
        )

        exported = self.db.export_note_html("authors", 2)
        self.assertIn("data:image/png;base64,", exported)
        self.assertIn('data-filename="portrait.png"', exported)
        self.assertEqual(self.db.export_note_text("authors", 2), "Café bio")
        with self.assertRaises(ValueError):
            self.db.export_note_html("authors", 1)

        hits = self.db.search_notes_text(
            "cafe", snippets=True, match_start="[", match_end="]"
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["name"], "Leckie, Ann")
        self.assertIn("[Café]", hits[0]["snippet"])
        with self.assertRaises(ValueError):
            self.db.search_notes_text("   ")


class TestListBooksTextKeyFolding(unittest.TestCase):
    """Issues #182 and #201: one fold for every builtin text sort key,
    and a blank builtin value sorts last like every other blank."""

    _SCHEMA = """
    CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
        author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
        series_index REAL, path TEXT, has_cover INTEGER, uuid TEXT);
    CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
    CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
    CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
    CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
    CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT);
    CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
    CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
    CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
    CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
    CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT,
        uncompressed_size INT, name TEXT);
    CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INT, type TEXT, val TEXT);
    CREATE TABLE comments (id INTEGER PRIMARY KEY, book INT, text TEXT);
    CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        p = os.path.join(self.temp_dir, "metadata.db")
        c = sqlite3.connect(p)
        c.executescript(self._SCHEMA)
        # Same author_sort everywhere so the title drives the order;
        # "Émile" pins the accent folding (Option A, the engine's _fold).
        c.executemany(
            "INSERT INTO books (id, title, sort, author_sort) VALUES (?,?,?,?)",
            [
                (1, "Zebra", "Zebra", "Same, A"),
                (2, "apple", "apple", "Same, A"),
                (3, "Émile", "Émile", "Same, A"),
                (4, "Blank", "Blank", "Same, A"),
            ],
        )
        c.executemany(
            "INSERT INTO publishers (id, name) VALUES (?,?)",
            [(1, ""), (2, "Ace"), (3, "Zed"), (4, "Éd")],
        )
        c.executemany(
            "INSERT INTO books_publishers_link (book, publisher) VALUES (?,?)",
            [(4, 1), (1, 2), (2, 3), (3, 4)],
        )
        c.commit()
        c.close()
        self.db = CalibreDB(p)
        self.addCleanup(self.db.close)

    def test_title_keys_fold_case_and_accents(self):
        titles = [r["title"] for r in self.db.list_books(sort="title")]
        # Folded: apple < blank < emile < zebra; the raw code-point order
        # was [Zebra, apple, Blank, Emile] with É after Z (issue #182).
        self.assertEqual(titles, ["apple", "Blank", "Émile", "Zebra"])
        rows = self.db.list_books(sort="sort")
        self.assertEqual(rows[0]["title"], "apple")

    def test_blank_builtin_key_sorts_last_both_directions(self):
        # Issue #201: the empty-string publisher used to lead the
        # ascending pass and sit just before the no-value group descending.
        # Folded publisher names: ace < ed < zed, and the '' row sinks
        # last in both directions like every other blank key.
        asc = [r["title"] for r in self.db.list_books(sort="publisher")]
        self.assertEqual(asc, ["Zebra", "Émile", "apple", "Blank"])
        desc = [
            r["title"] for r in self.db.list_books(sort="publisher", descending=True)
        ]
        self.assertEqual(desc, ["apple", "Émile", "Zebra", "Blank"])


if __name__ == "__main__":
    unittest.main()
