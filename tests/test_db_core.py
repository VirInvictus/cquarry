"""CalibreDB db_core tests (split from tests/test_db.py, issue #166; method names kept)."""

import os
import shutil
import sqlite3
import tempfile
import unittest

from cquarry.db import CalibreDB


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


class TestAudit386CoreGuards(unittest.TestCase):
    """Issue #386: a NaN backup leash must refuse instead of silently
    disabling its own deadline, and a connection view closes cleanly."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        from cquarry.write import create_library

        self.db_path = create_library(os.path.join(self.temp_dir, "lib"))

    def test_backup_to_rejects_nan_and_bool_leash(self):
        dest = os.path.join(self.temp_dir, "copy.db")
        db = CalibreDB(self.db_path)
        try:
            for bad in (float("nan"), True, -1.0, "10"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    db.backup_to(dest, leash=bad)
            # The valid shapes still answer.
            out = db.backup_to(dest, leash=5.0)
            self.assertEqual(out, dest)
            self.assertTrue(os.path.exists(dest))
        finally:
            db.close()

    def test_connection_view_close_does_not_raise(self):
        db = CalibreDB(self.db_path)
        try:
            db.get_all_books()
            view = db._connection_view(db.db_path, db.conn)
            view.close()
            self.assertIs(view.conn, db.conn)
            self.assertIsNone(view._snapshot_finalizer)
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                view.conn.execute("SELECT 1")
        finally:
            db.close()
