"""Tests for the opt-in write module (cquarry.write).

The fixture recreates the trigger hazards that make blind writes fail against
a real Calibre library: books_insert_trg calls the title_sort() and uuid4()
SQL functions, which only exist after register_udfs().
"""

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.write import (
    WritableCalibreDB,
    _read_trash_opf,
    create_library,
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


def _make_simple_db(db_path: str, *, with_dirtied: bool = False) -> None:
    """The minimal books/tags/identifiers fixture plus the insert trigger.

    Shared by the simple write fixtures (was pasted per class)."""
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE books (
            id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
            timestamp TEXT, last_modified TEXT, path TEXT
        );
        CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
        CREATE TABLE books_tags_link (
            id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER,
            UNIQUE(book, tag)
        );
        CREATE TABLE identifiers (
            id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT,
            UNIQUE(book, type)
        );
        """
        + (
            """
        CREATE TABLE metadata_dirtied (
            id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
            UNIQUE(book)
        );
        """
            if with_dirtied
            else ""
        )
        + """
        CREATE TRIGGER books_insert_trg AFTER INSERT ON books
        BEGIN
            UPDATE books SET sort = title_sort(NEW.title),
                last_modified = uuid4() WHERE id = NEW.id;
        END;
        """
    )
    conn.commit()
    conn.close()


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


class TestMetadataDirtied(unittest.TestCase):
    """Every mutation must queue OPF regeneration via ``metadata_dirtied``.

    Calibre regenerates a book's sidecar .opf only for ids present in that
    table (backend.py ``dirtied_books()``), so a write path that skips the
    insert leaves external edits invisible to Calibre's sync machinery.
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        _make_simple_db(self.db_path, with_dirtied=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _dirtied(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT book FROM metadata_dirtied ORDER BY book"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _seed_books(self, wdb, *ids):
        for i in ids:
            wdb.conn.execute(
                "INSERT INTO books (id, title) VALUES (?, ?)", (i, f"T{i}")
            )
        wdb.conn.commit()

    def test_update_title_marks_dirty(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1, 2)
            wdb.update_title(1, "Renamed")
        self.assertEqual(self._dirtied(), [1])

    def test_tag_mutations_mark_dirty_only_on_change(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1, 2)
            self.assertTrue(wdb.add_tag(1, "Audited"))
            # No-op re-add must not queue anything new.
            self.assertFalse(wdb.add_tag(1, "Audited"))
            self.assertTrue(wdb.add_tag(2, "Audited"))
            self.assertTrue(wdb.remove_tag(1, "Audited"))
            # No-op remove of an absent link.
            self.assertFalse(wdb.remove_tag(1, "Audited"))
        self.assertEqual(self._dirtied(), [1, 2])

    def test_identifier_upserts_mark_dirty(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 3)
            wdb.set_identifiers(3, {"isbn": "9780000000000", "goodreads": None})
        self.assertEqual(self._dirtied(), [3])

    def test_clear_identifier_marks_dirty(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 3)
            wdb.set_identifier(3, "mobi-asin", "B000123456")
            wdb.clear_identifier(3, "mobi-asin")
            # An honest no-op clear queues nothing new.
            self.assertFalse(wdb.clear_identifier(3, "mobi-asin"))
        self.assertEqual(self._dirtied(), [3])

    def test_repeated_mutations_do_not_duplicate_rows(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 5)
            wdb.update_title(5, "One")
            wdb.update_title(5, "Two")
            wdb.add_tag(5, "X")
        # INSERT OR IGNORE semantics: one queued entry per book.
        self.assertEqual(self._dirtied(), [5])

    def test_schema_without_table_still_writes(self):
        # Databases predating metadata_dirtied keep working: the existence
        # check degrades to a no-op instead of raising OperationalError.
        legacy = os.path.join(self.temp_dir, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT
            );
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_tags_link (
                id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER,
                UNIQUE(book, tag)
            );
            CREATE TABLE identifiers (
                id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT,
                UNIQUE(book, type)
            );
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(legacy) as wdb:
            wdb.conn.execute("INSERT INTO books (id, title) VALUES (1, 'T')")
            wdb.conn.commit()
            self.assertTrue(wdb.add_tag(1, "Audited"))
            wdb.update_title(1, "Renamed")


class TestCustomColumnMetadata(unittest.TestCase):
    """set_custom_column_metadata (1.24, Phase 14): name/editable/display
    edits on an existing column, upstream backend.py:1407's shape. The
    headline use case: populating an enumeration's enum_values without
    Calibre open."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(_ADD_BOOK_SCHEMA)
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'One')")
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _sql_rows(self, sql):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(sql).fetchall()]
        finally:
            conn.close()

    def test_enum_values_populate_unlock_the_write_path(self):
        with WritableCalibreDB(self.db_path) as wdb:
            num = wdb.create_custom_column("shelf", "Shelf", "enumeration")
            # An empty enumeration rejects every value...
            with self.assertRaises(ValueError):
                wdb.set_custom_column(1, "#shelf", "Read")
            # ...until the metadata verb populates it.
            self.assertTrue(
                wdb.set_custom_column_metadata(
                    "#shelf", display={"enum_values": ["Read", "TBR"]}
                )
            )
            self.assertTrue(wdb.set_custom_column(1, "#shelf", "Read"))
        conn = sqlite3.connect(self.db_path)
        try:
            display = conn.execute(
                "SELECT display FROM custom_columns WHERE label = 'shelf'"
            ).fetchone()[0]
            self.assertEqual(json.loads(display), {"enum_values": ["Read", "TBR"]})
            # Pattern A: the value lives in the value table, the book in
            # the link table (the shared fixture seeds columns 1-3, so the
            # created column's number comes from the call).
            value = conn.execute(
                f"SELECT c.value FROM custom_column_{num} c "
                f"JOIN books_custom_column_{num}_link l ON l.value = c.id "
                "WHERE l.book = 1"
            ).fetchone()[0]
            self.assertEqual(value, "Read")
        finally:
            conn.close()

    def test_name_and_editable_changes(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column("shelf", "Shelf", "text", editable=True)
            self.assertTrue(wdb.set_custom_column_metadata("#shelf", name="Shelving"))
            self.assertTrue(wdb.set_custom_column_metadata("#shelf", editable=False))
        self.assertEqual(
            self._sql_rows(
                "SELECT name, editable FROM custom_columns WHERE label = 'shelf'"
            ),
            [("Shelving", 0)],
        )

    def test_honest_no_ops(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column("shelf", "Shelf", "text")
            self.assertFalse(wdb.set_custom_column_metadata("#shelf"))
            self.assertFalse(wdb.set_custom_column_metadata("#shelf", name="Shelf"))
            self.assertFalse(wdb.set_custom_column_metadata("#shelf", display={}))
        # Exactly the one row create_custom_column wrote: a metadata no-op
        # does not touch the refresh pref.
        self.assertEqual(
            self._sql_rows(
                "SELECT val FROM preferences WHERE key = "
                "'update_all_last_mod_dates_on_start'"
            ),
            [("true",)],
        )

    def test_change_sets_the_calibre_refresh_pref(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.set_custom_column_metadata("#shelf", name="Shelving")
        self.assertEqual(
            self._sql_rows(
                "SELECT val FROM preferences WHERE key = "
                "'update_all_last_mod_dates_on_start'"
            ),
            [("true",)],
        )

    def test_rejections(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column("shelf", "Shelf", "text")
            with self.assertRaises(ValueError):
                wdb.set_custom_column_metadata("#nope", name="X")
            with self.assertRaises(ValueError):
                wdb.set_custom_column_metadata("#shelf", name="   ")
            with self.assertRaises(TypeError):
                wdb.set_custom_column_metadata("#shelf", display=["a"])

    def test_a_fresh_reader_sees_the_new_metadata(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column("shelf", "Shelf", "enumeration")
            wdb.set_custom_column_metadata("#shelf", display={"enum_values": ["A"]})
        with CalibreDB(self.db_path) as db:
            meta = db.find_custom_column("#shelf")
            self.assertEqual(meta["display"], {"enum_values": ["A"]})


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


class TestTypedPreferences(unittest.TestCase):
    """set_preference + the saved-search verbs (1.24, Phase 15): the
    calibredb saved_searches parity item, typed by key."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER, uuid TEXT)"
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (1, 'One', 'One')")
        conn.execute(
            "CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT NOT NULL,"
            " val TEXT NOT NULL, UNIQUE(key))"
        )
        # The join family the search view hydrates over (the engine test
        # resolves a written VL through it).
        for table in (
            "authors (id INTEGER PRIMARY KEY, name TEXT)",
            "books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER)",
            "tags (id INTEGER PRIMARY KEY, name TEXT)",
            "books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER)",
            "series (id INTEGER PRIMARY KEY, name TEXT)",
            "books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER)",
            "publishers (id INTEGER PRIMARY KEY, name TEXT)",
            "books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER)",
            "ratings (id INTEGER PRIMARY KEY, rating INTEGER)",
            "books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER)",
            "languages (id INTEGER PRIMARY KEY, lang_code TEXT)",
            "books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER)",
            (
                "data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,"
                " uncompressed_size INTEGER, name TEXT)"
            ),
        ):
            conn.execute("CREATE TABLE " + table)
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _pref(self, key):
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT val FROM preferences WHERE key = ?", (key,)
            ).fetchone()
            return json.loads(row[0]) if row else None
        finally:
            conn.close()

    def test_set_preference_writes_the_five_keys(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(
                wdb.set_preference("saved_searches", {"Recent": "timestamp:>30daysago"})
            )
            self.assertTrue(
                wdb.set_preference("virtual_libraries", {"Wing": "tags:Wing"})
            )
            self.assertTrue(
                wdb.set_preference(
                    "user_categories", {"Favorites": [["Tolkien", "authors"]]}
                )
            )
            self.assertTrue(
                wdb.set_preference("grouped_search_terms", {"Ident": ["isbn", "doi"]})
            )
            self.assertTrue(wdb.set_preference("fts_enabled", True))
        self.assertEqual(
            self._pref("saved_searches"), {"Recent": "timestamp:>30daysago"}
        )
        self.assertIs(self._pref("fts_enabled"), True)

    def test_set_preference_rejects_unknown_keys_and_bad_payloads(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.set_preference("main_window_geometry", {"x": 1})
            with self.assertRaises(ValueError):
                wdb.set_preference("saved_searches", {"X": "   "})
            with self.assertRaises(ValueError):
                wdb.set_preference("fts_enabled", 1)
            with self.assertRaises(TypeError):
                wdb.set_preference("user_categories", {"Bad": "not-a-list"})
            with self.assertRaises(ValueError):
                wdb.set_preference("user_categories", {"Bad": [["lonely-member"]]})
        self.assertIsNone(self._pref("saved_searches"))

    def test_set_preference_honest_noop_on_equal_payload(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_preference("virtual_libraries", {"Wing": "tags:Wing"})
            self.assertFalse(
                wdb.set_preference("virtual_libraries", {"Wing": "tags:Wing"})
            )

    def test_saved_search_add_delete_rename(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.saved_search_add("Recent", " timestamp:>30daysago "))
            self.assertFalse(wdb.saved_search_add("Recent", "timestamp:>30daysago"))
            self.assertTrue(wdb.saved_search_add("Borrowed", "identifiers:loan:true"))
            self.assertTrue(wdb.saved_search_rename("recent", "New Books"))
            self.assertEqual(
                self._pref("saved_searches"),
                {
                    "New Books": "timestamp:>30daysago",
                    "Borrowed": "identifiers:loan:true",
                },
            )
            # Delete is exact-key (upstream's pop): the stored spelling
            # deletes, a case variant honestly does not.
            self.assertTrue(wdb.saved_search_delete("Borrowed"))
            self.assertFalse(wdb.saved_search_delete("Borrowed"))
            with self.assertRaises(ValueError):
                wdb.saved_search_rename("nope", "X")
            self.assertTrue(wdb.saved_search_add("Borrowed", "x"))
            with self.assertRaises(ValueError):
                wdb.saved_search_rename("New Books", "Borrowed")  # exists
            # A rename onto the stored spelling is an honest no-op; a
            # case-variant is a genuine case-change rename.
            self.assertFalse(wdb.saved_search_rename("borrowed", "Borrowed"))
            self.assertTrue(wdb.saved_search_rename("Borrowed", "borrowed"))
            self.assertIn("borrowed", self._pref("saved_searches"))

    def test_the_reader_sees_the_written_state(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.saved_search_add("Recent", "timestamp:>30daysago")
            wdb.set_preference("virtual_libraries", {"Wing": "tags:Wing"})
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.get_saved_searches(), {"Recent": "timestamp:>30daysago"}
            )
            self.assertEqual(db.get_virtual_libraries(), {"Wing": "tags:Wing"})

    def test_written_search_state_resolves_in_the_engine(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_preference("virtual_libraries", {"Wing": "id:1"})
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.resolve_vl("wing"), {1})


_WRITE_SCHEMA = """
CREATE TABLE books (
    id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
    timestamp TEXT, pubdate TEXT, series_index REAL,
    has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT, last_modified TEXT
);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER, UNIQUE(book, tag));
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT, UNIQUE(book));
CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT NOT NULL, val TEXT NOT NULL, UNIQUE(key));
CREATE TABLE custom_columns (
    id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
    editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
    is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
);
CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_custom_column_1_link (book INTEGER, value INTEGER, UNIQUE(book, value));
CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, book INTEGER, value BOOL);
CREATE TABLE custom_column_3 (id INTEGER PRIMARY KEY, value TEXT UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_custom_column_3_link (book INTEGER, value INTEGER, UNIQUE(book, value));
CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
"""

# Phase 10 (add_book): _WRITE_SCHEMA extended with the real INSERT-path
# hazards a user_version-27 library carries — AUTOINCREMENT on books.id
# (sqlite_sequence drives dry-run's id prediction), books_insert_trg
# (title_sort()/uuid4()), the Count Pages create trigger, series_insert_trg,
# and the fkc_insert_* guards the link-table writes must satisfy.
_ADD_BOOK_SCHEMA = (
    _WRITE_SCHEMA.replace(
        "id INTEGER PRIMARY KEY, title TEXT",
        "id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT",
        1,
    )
    + """
CREATE TABLE books_pages_link (
    book INTEGER PRIMARY KEY,
    pages INTEGER DEFAULT 0 NOT NULL,
    algorithm INTEGER DEFAULT 0 NOT NULL,
    format TEXT DEFAULT '' NOT NULL,
    format_size INTEGER DEFAULT 0 NOT NULL,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    needs_scan INTEGER NOT NULL DEFAULT 0 CHECK(needs_scan IN (0, 1))
);
CREATE TRIGGER books_insert_trg AFTER INSERT ON books
BEGIN
    UPDATE books SET sort = title_sort(NEW.title), uuid = uuid4() WHERE id = NEW.id;
END;
CREATE TRIGGER series_insert_trg AFTER INSERT ON series
BEGIN
    UPDATE series SET sort = title_sort(NEW.name) WHERE id = NEW.id;
END;
CREATE TRIGGER books_pages_link_create_trigger AFTER INSERT ON books FOR EACH ROW
BEGIN
    INSERT INTO books_pages_link(book) VALUES (NEW.id);
END;
CREATE TRIGGER fkc_insert_books_authors_link BEFORE INSERT ON books_authors_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM authors WHERE id = NEW.author) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: author not in authors')
    END;
END;
CREATE TRIGGER fkc_insert_books_series_link BEFORE INSERT ON books_series_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM series WHERE id = NEW.series) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: series not in series')
    END;
END;
CREATE TRIGGER fkc_insert_books_publishers_link BEFORE INSERT ON books_publishers_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM publishers WHERE id = NEW.publisher) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: publisher not in publishers')
    END;
END;
CREATE TRIGGER fkc_insert_books_languages_link BEFORE INSERT ON books_languages_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM languages WHERE id = NEW.lang_code) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: language not in languages')
    END;
END;
CREATE TRIGGER fkc_insert_books_tags_link BEFORE INSERT ON books_tags_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM tags WHERE id = NEW.tag) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: tag not in tags')
    END;
END;
"""
)


class TestNowStamp(unittest.TestCase):
    def test_now_stamp_matches_calibres_text_shape(self):
        # Calibre stores 'YYYY-MM-DD HH:MM:SS.SSSSSS+00:00' style UTC stamps.
        self.assertRegex(
            WritableCalibreDB._now(),
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{6}\+00:00$",
        )


class TestRollbackOnBaseException(TestMetadataDirtied):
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
            INSERT INTO custom_columns VALUES (1,'aud','Audience','text',1,'{}',1,1);
            INSERT INTO custom_column_1 (value) VALUES ('Rin');
            INSERT INTO books_custom_column_1_link (book, value) VALUES (1, 1);
            INSERT INTO custom_columns VALUES (2,'flag','Flag','bool',1,'{}',0,0);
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


class _WriteSideFixture:
    """The phase-6 write-side fixture plumbing (schema, seeds, helpers).
    Never collected and carries no tests of its own."""

    SCHEMA = _WRITE_SCHEMA

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(self.SCHEMA)
        conn.execute(
            "INSERT INTO books (id, title, sort, author_sort) "
            "VALUES (1, 'Old Title', 'Old Title', 'Writer, Zed A.')"
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (2, 'Other', 'Other')")
        # Existing author with a hand-tuned sort key; shared with book 2.
        conn.execute(
            "INSERT INTO authors VALUES (1, 'Zed A. Writer', 'Writer, Zed A.', '')"
        )
        conn.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", [(1,), (2,)]
        )
        # Enumeration column (Read/Reading/To Read) + bool column.
        conn.execute(
            "INSERT INTO custom_columns VALUES "
            "(1,'status','Status','enumeration',1,?,0,1)",
            ('{"enum_values": ["Read", "Reading", "To Read"]}',),
        )
        conn.execute(
            "INSERT INTO custom_columns VALUES (2,'liked','Liked','bool',1,'{}',0,0)"
        )
        # Multi-valued text column (the #audience shape CalibreQuarry's
        # set-write verbs consume).
        conn.execute(
            "INSERT INTO custom_columns VALUES (3,'audience','Audience','text',1,'{}',1,1)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def _sql2(self, query, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query, params).fetchall()]
        finally:
            conn.close()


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
            INSERT INTO custom_columns VALUES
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
            INSERT INTO custom_columns VALUES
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
            INSERT INTO custom_columns VALUES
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
            INSERT INTO custom_columns VALUES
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
            INSERT INTO custom_columns VALUES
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
            INSERT INTO custom_columns VALUES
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
            INSERT INTO custom_columns VALUES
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


class TestSetPubdate(_WriteSideFixture, unittest.TestCase):
    """set_pubdate writes Calibre's TEXT convention, never a raw integer.

    The 2026-08-27 batch wrote unix integers into the TEXT column and got
    8 'sentinel pubdate' / 'unparseable pubdate' linter errors from 4 books.
    """

    def _pubdate(self):
        return self._sql2("SELECT pubdate FROM books WHERE id=1")[0][0]

    def test_str_date_normalizes_to_utc_midnight(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_pubdate(1, "2014-03-01"))
        self.assertEqual(self._pubdate(), "2014-03-01 00:00:00+00:00")

    def test_str_datetime_and_tz_converts_to_utc(self):
        with self._wdb() as wdb:
            wdb.set_pubdate(1, "2014-03-01T12:30:00")
            self.assertEqual(self._pubdate(), "2014-03-01 12:30:00+00:00")
            wdb.set_pubdate(
                1,
                datetime(2014, 3, 1, 12, 30, tzinfo=timezone(timedelta(hours=-5))),
            )
        self.assertEqual(self._pubdate(), "2014-03-01 17:30:00+00:00")

    def test_date_object_normalizes(self):
        from datetime import date

        with self._wdb() as wdb:
            wdb.set_pubdate(1, date(1991, 10, 1))
        self.assertEqual(self._pubdate(), "1991-10-01 00:00:00+00:00")

    def test_none_writes_undefined_sentinel(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_pubdate(1, None))
        self.assertEqual(self._pubdate(), "0101-01-01 00:00:00+00:00")

    def test_same_instant_is_noop(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_pubdate(1, "1991-10-01 07:00:00+00:00"))
            # Equivalent spelling of the same instant: no rewrite, no dirty.
            self.assertFalse(wdb.set_pubdate(1, "1991-10-01 07:00:00+00:00"))
            self.assertTrue(wdb.set_pubdate(1, None))  # clears to the sentinel
            self.assertFalse(wdb.set_pubdate(1, None))  # already the sentinel
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_unparseable_string_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_pubdate(1, "sentinel pubdate")

    def test_unknown_book_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_pubdate(42, "2020-01-01")

    def test_change_touches_book_and_queues_opf(self):
        with self._wdb() as wdb:
            before = self._sql2("SELECT last_modified FROM books WHERE id=1")[0][0]
            self.assertTrue(wdb.set_pubdate(1, "2014-03-01"))
            after = self._sql2("SELECT last_modified FROM books WHERE id=1")[0][0]
            self.assertNotEqual(after, before)
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_pubdate_failure_inside_batch_rolls_back(self):
        with self._wdb() as wdb, self.assertRaises(ValueError), wdb.batch():
            wdb.set_pubdate(1, "2014-03-01")
            wdb.set_pubdate(2, "not a date")
        self.assertIsNone(self._pubdate())
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])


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


class TestAddBook(_WriteSideFixture, unittest.TestCase):
    """Phase 10: the creation path, against the schema that genuinely
    differs (AUTOINCREMENT plus the real INSERT-path hazards:
    books_insert_trg calling title_sort()/uuid4(), the Count Pages create
    trigger, the fkc_insert_* guards). Since the deflation this class
    carries ONLY its own tests: the expansion suite runs once, in
    TestWriteSideExpansion. setUp seeds ids 1 and 2, so with
    AUTOINCREMENT the next id (real or predicted) is 3.
    """

    SCHEMA = _ADD_BOOK_SCHEMA

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        # The seeded inserts themselves fire books_insert_trg.
        register_udfs(conn)
        conn.executescript(self.SCHEMA)
        conn.execute(
            "INSERT INTO books (id, title, sort, author_sort) "
            "VALUES (1, 'Old Title', 'Old Title', 'Writer, Zed A.')"
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (2, 'Other', 'Other')")
        # Existing author with a hand-tuned sort key; shared with book 2.
        conn.execute(
            "INSERT INTO authors VALUES (1, 'Zed A. Writer', 'Writer, Zed A.', '')"
        )
        conn.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", [(1,), (2,)]
        )
        # The shared expansion tests exercise the custom-column writers
        # against this trigger schema too, so it seeds the same columns.
        conn.execute(
            "INSERT INTO custom_columns VALUES "
            "(1,'status','Status','enumeration',1,?,0,1)",
            ('{"enum_values": ["Read", "Reading", "To Read"]}',),
        )
        conn.execute(
            "INSERT INTO custom_columns VALUES (2,'liked','Liked','bool',1,'{}',0,0)"
        )
        conn.execute(
            "INSERT INTO custom_columns VALUES (3,'audience','Audience','text',1,'{}',1,1)"
        )
        conn.commit()
        conn.close()

    def _epub(self, payload: bytes = b"EPUBPAYLOAD") -> str:
        path = os.path.join(self.temp_dir, "seed.epub")
        with open(path, "wb") as f:
            f.write(payload)
        return path

    def _count(self, sql: str) -> int:
        return self._sql2(sql)[0][0]

    def test_add_book_minimal_row_links_and_path(self):
        with self._wdb() as wdb:
            book_id = wdb.add_book("The Fifth Head of Data", ["Ann Leckie"])
        self.assertEqual(book_id, 3)
        row = self._sql2(
            "SELECT title, sort, uuid, author_sort, path, has_cover FROM books "
            "WHERE id = 3"
        )[0]
        title, sort, uuid, author_sort, path, has_cover = row
        self.assertEqual(title, "The Fifth Head of Data")
        self.assertEqual(sort, "Fifth Head of Data, The")  # books_insert_trg
        self.assertEqual(len(uuid), 36)  # books_insert_trg uuid4()
        # 1.26: new author, flipped sort (upstream's creation path); the
        # path takes the first stored author name verbatim.
        self.assertEqual(author_sort, "Leckie, Ann")
        self.assertEqual(path, "Ann Leckie/The Fifth Head of Data (3)")
        self.assertEqual(has_cover, 0)
        # Author link + the Count Pages create-trigger row.
        self.assertEqual(
            self._sql2(
                "SELECT a.name FROM books_authors_link l JOIN authors a "
                "ON a.id = l.author WHERE l.book = 3"
            ),
            [("Ann Leckie",)],
        )
        self.assertEqual(
            self._sql2("SELECT book FROM books_pages_link WHERE book = 3"), [(3,)]
        )
        # Queued for OPF regeneration like every other write.
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(3,)])

    def test_add_book_expanded_metadata_and_preview(self):
        from cquarry.helpers import construct_book_path

        kwargs = {
            "tags": ["Reference", "Physics"],
            "series": "Library",
            "series_index": "auto",
            "rating": 4,
            "comments": "<p>Example</p>",
            "languages": ["French", "English"],
            "author_sort": "Custom author key",
            "title_sort": "Custom title key",
            "timestamp": "2026-12-15",
        }
        with self._wdb() as wdb:
            wdb.set_series(1, "Library", 4.0)
            preview = wdb.add_book("Café", ["Writer| Zed"], dry_run=True, **kwargs)
            self.assertEqual(preview["books_row"]["series_index"], 5.0)
            self.assertEqual(preview["books_row"]["sort"], "Custom title key")
            self.assertEqual(preview["books_row"]["author_sort"], "Custom author key")
            self.assertFalse(Path(self.temp_dir, preview["books_row"]["path"]).exists())
            book_id = wdb.add_book("Café", ["Writer| Zed"], **kwargs)
            self.assertEqual(book_id, preview["predicted_id"])
            self.assertFalse(wdb.set_tags(book_id, ["Physics", "Reference"]))
            wdb.set_identifiers(book_id, {"isbn": "123", "doi": "test"})
            self.assertEqual(
                wdb.set_identifiers(book_id, {"isbn": "123"}, replace=True), 1
            )
        self.assertEqual(
            self._sql2(
                "SELECT sort, author_sort, series_index, path FROM books WHERE id = 3"
            ),
            [
                (
                    "Custom title key",
                    "Custom author key",
                    5.0,
                    construct_book_path("Café", ["Writer| Zed"], 3),
                )
            ],
        )
        self.assertEqual(
            self._sql2("SELECT type, val FROM identifiers"), [("isbn", "123")]
        )
        self.assertEqual(
            self._sql2("SELECT text FROM comments WHERE book = 3"),
            [("<p>Example</p>",)],
        )

    def test_add_format_file_pathless_rollback_then_trash_round_trip(self):
        source = self._epub(b"fresh format")
        with self._wdb() as wdb:
            with self.assertRaisesRegex(RuntimeError, "abort"), wdb.batch():
                wdb.add_format_file(1, "epub", source)
                raise RuntimeError("abort")
            self.assertFalse(wdb._book_dir_path(1))
            self.assertEqual(self._sql2("SELECT book FROM data"), [])
            self.assertTrue(wdb.add_format_file(1, "epub", source))
            with self.assertRaisesRegex(ValueError, "already has"):
                wdb.add_format_file(1, "epub", source, replace=False)
            self.assertTrue(wdb.remove_format(1, "epub", delete_files="trash"))
            self.assertEqual(
                Path(self.temp_dir, ".caltrash", "f", "1", "epub").read_bytes(),
                b"fresh format",
            )
            self.assertTrue(wdb.move_format_from_trash(1, "epub"))
            directory = Path(wdb._book_dir_path(1))
            self.assertEqual(
                next(directory.glob("*.epub")).read_bytes(), b"fresh format"
            )
            self.assertTrue(wdb.remove_format(1, "epub", delete_files="permanent"))
            self.assertEqual(list(directory.glob("*.epub")), [])

    def test_add_format_file_rolls_back_earlier_install_on_staging_failure(self):
        epub = self._epub(b"first")
        pdf = Path(self.temp_dir, "source.pdf")
        pdf.write_bytes(b"second")
        with self._wdb() as wdb:
            with self.assertRaisesRegex(ValueError, "changed size"), wdb.batch():
                wdb.add_format_file(1, "EPUB", epub)
                wdb.add_format_file(1, "PDF", pdf)
                directory = Path(wdb._book_dir_path(1))
                pdf.write_bytes(b"modified before commit")
            self.assertIsNone(wdb._book_dir_path(1))
            self.assertEqual(self._sql2("SELECT format FROM data"), [])
            self.assertFalse(directory.exists())

    def _seed_orphan_destination(self):
        """Set book 1's layout and plant an untracked EPUB at the catalogued
        destination (the row-loss shape behind the adopt-untracked mode)."""
        from cquarry._write_paths import _construct_file_name
        from cquarry.helpers import construct_book_path

        relpath = construct_book_path("Old Title", ["Zed A. Writer"], 1)
        directory = Path(self.temp_dir).joinpath(*relpath.split("/"))
        directory.mkdir(parents=True)
        stem = _construct_file_name("Old Title", "Zed A. Writer", len("EPUB") + 1)
        orphan = directory / f"{stem}.epub"
        orphan.write_bytes(b"orphan payload")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE books SET path = ? WHERE id = 1", (relpath,))
            conn.commit()
        finally:
            conn.close()
        return directory, orphan

    def test_add_format_file_adopt_untracked_installs_over_orphan(self):
        directory, orphan = self._seed_orphan_destination()
        source = self._epub(b"tracked payload")
        with self._wdb() as wdb:
            with self.assertRaisesRegex(ValueError, "untracked format already exists"):
                wdb.add_format_file(1, "EPUB", source)
            self.assertEqual(orphan.read_bytes(), b"orphan payload")
            self.assertEqual(self._sql2("SELECT book FROM data"), [])
            self.assertTrue(
                wdb.add_format_file(1, "EPUB", source, adopt_untracked=True)
            )
        self.assertEqual(orphan.read_bytes(), b"tracked payload")
        self.assertEqual(
            self._sql2("SELECT format, uncompressed_size, name FROM data"),
            [("EPUB", len(b"tracked payload"), "Old Title - Zed A. Writer")],
        )
        self.assertEqual(list(directory.glob("*.epub")), [orphan])

    def test_add_format_file_adopt_untracked_rollback_restores_orphan(self):
        _, orphan = self._seed_orphan_destination()
        epub = self._epub(b"tracked payload")
        pdf = Path(self.temp_dir, "source.pdf")
        pdf.write_bytes(b"second")
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "changed size"),
            wdb.batch(),
        ):
            wdb.add_format_file(1, "EPUB", epub, adopt_untracked=True)
            wdb.add_format_file(1, "PDF", pdf)
            pdf.write_bytes(b"modified before commit")
        # The adopt swap installed before the PDF swap failed at commit, so
        # the undo pass must have put the orphan's own bytes back.
        self.assertEqual(orphan.read_bytes(), b"orphan payload")
        self.assertEqual(self._sql2("SELECT book FROM data"), [])
        self.assertFalse(list(orphan.parent.glob("*.pdf")))

    def test_add_format_file_adopt_untracked_registers_in_place_when_samefile(self):
        # The registering branch's shape: the file is already at the
        # catalogued destination and only its data row is missing.
        _, orphan = self._seed_orphan_destination()
        orphan.write_bytes(b"registered payload")
        with self._wdb() as wdb:
            self.assertTrue(
                wdb.add_format_file(1, "EPUB", orphan, adopt_untracked=True)
            )
        self.assertEqual(self._sql2("SELECT book FROM data"), [(1,)])
        self.assertEqual(orphan.read_bytes(), b"registered payload")
        self.assertEqual(
            self._sql2("SELECT uncompressed_size FROM data"),
            [(len(b"registered payload"),)],
        )

    def test_add_format_file_adopt_untracked_refuses_non_regular_and_tracked_rows(self):
        _, orphan = self._seed_orphan_destination()
        source = self._epub(b"tracked payload")
        orphan.unlink()
        orphan.mkdir()  # a directory parked at the destination
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "not a regular file"),
        ):
            wdb.add_format_file(1, "EPUB", source, adopt_untracked=True)
        orphan.rmdir()
        orphan.write_bytes(b"orphan payload")
        with self._wdb() as wdb:
            wdb.add_format_file(1, "EPUB", source, adopt_untracked=True)  # tracked now
            with self.assertRaisesRegex(
                ValueError, "applies only when the format row is absent"
            ):
                wdb.add_format_file(1, "EPUB", source, adopt_untracked=True)

    def test_catalogued_format_path_on_write_handle(self):
        source = self._epub(b"first")
        with self._wdb() as wdb:
            wdb.add_format_file(1, "EPUB", source)
            expected = str(
                Path(wdb._book_dir_path(1), "Old Title - Zed A. Writer.epub")
            )
            self.assertEqual(wdb.catalogued_format_path(1, "EPUB"), expected)
            self.assertEqual(wdb.catalogued_format_path(1, "epub"), expected)
            with self.assertRaisesRegex(ValueError, r"Book 999 not found"):
                wdb.catalogued_format_path(999, "EPUB")
            with self.assertRaisesRegex(
                ValueError, "has no PDF format. Available: EPUB"
            ):
                wdb.catalogued_format_path(1, "PDF")
            with wdb.batch():
                wdb.add_format_file(1, "PDF", source)
                # The uncommitted row resolves inside the batch; its file
                # only lands when the batch commits, so verify is off.
                self.assertTrue(
                    wdb.catalogued_format_path(1, "PDF", verify=False).endswith(".pdf")
                )
        os.unlink(expected)
        with self._wdb() as wdb:
            with self.assertRaisesRegex(FileNotFoundError, "missing on disk"):
                wdb.catalogued_format_path(1, "EPUB")
            self.assertEqual(
                wdb.catalogued_format_path(1, "EPUB", verify=False), expected
            )

    def test_book_dir_path_on_write_handle(self):
        # Issue #156: the public book-directory reader, so write-side
        # consumers prove a book exists and locate its catalogued
        # directory inside the write lock without raw SQL (bindery's
        # install_format legacy `(id)`-fragment guess).
        source = self._epub(b"payload")
        with self._wdb() as wdb:
            wdb.add_format_file(1, "EPUB", source)
            expected = str(Path(wdb.db_path).parent / "Old Title (2) - Zed A. Writer")
            if not Path(expected).exists():
                # The fixture layout is library/<books.path>; derive it
                # from the private reader rather than guessing the stem.
                expected = wdb._book_dir_path(1)
            self.assertEqual(wdb.book_dir_path(1), expected)
            self.assertTrue(Path(wdb.book_dir_path(1)).is_dir())
            # Unknown book and empty-path rows both read as None -- the
            # caller's distinction, not this method's error to raise.
            self.assertIsNone(wdb.book_dir_path(999))
            with wdb.batch():
                wdb.conn.execute("UPDATE books SET path = '' WHERE id = 1")
                self.assertIsNone(wdb.book_dir_path(1))
                # Uncommitted layout changes resolve inside the batch.
                wdb.conn.execute("UPDATE books SET path = 'Gamma (3)' WHERE id = 1")
                self.assertTrue(wdb.book_dir_path(1).endswith("Gamma (3)"))

    def test_add_book_merges_formats_with_explicit_target(self):
        epub = self._epub(b"first")
        pdf = Path(self.temp_dir, "source.pdf")
        pdf.write_bytes(b"second")
        with self._wdb() as wdb:
            target = wdb.add_book("Title", ["An Author"], formats=[epub])
            preview = wdb.add_book(
                "Title",
                ["An Author"],
                formats=[pdf],
                automerge="ignore",
                merge_into=target,
                dry_run=True,
            )
            self.assertEqual(preview["formats"][0]["format"], "PDF")
            self.assertEqual(
                wdb.add_book(
                    "Title",
                    ["An Author"],
                    formats=[pdf],
                    automerge="ignore",
                    merge_into=target,
                ),
                target,
            )
            pdf.write_bytes(b"replacement")
            self.assertEqual(
                wdb.add_book(
                    "Title",
                    ["An Author"],
                    formats=[pdf],
                    automerge="overwrite",
                    merge_into=target,
                ),
                target,
            )
            self.assertEqual(
                next(Path(wdb._book_dir_path(target)).glob("*.pdf")).read_bytes(),
                b"replacement",
            )
            pdf.write_bytes(b"distinct copy")
            edition = wdb.add_book(
                "Title",
                ["An Author"],
                formats=[pdf],
                automerge="new_record",
                merge_into=target,
            )
            self.assertNotEqual(edition, target)

    def test_custom_series_auto_index_and_reserved_label_refusal(self):
        with self._wdb() as wdb:
            # Upstream 9.21 parity (issue #146): the suffix is refused
            # outright, with no opt-in flag left to bypass the guard.
            with self.assertRaisesRegex(ValueError, "reserved"):
                wdb.create_custom_column("shelf_index", "Shelf index", "int")
            wdb.create_custom_column("story_arc", "Arc", "series")
            wdb.set_custom_column(1, "story_arc", "Drama", series_index=7)
            wdb.set_custom_column(2, "story_arc", "Drama", series_index="auto")
            self.assertEqual(
                wdb.add_custom_column_values(
                    1, "audience", "Adult, General", split=True
                ),
                2,
            )
            wdb.set_tags(1, ["One", "Two"])
            wdb.set_tags(2, ["One"])
            self.assertTrue(wdb.set_tags(1, ["Two"]))
        self.assertEqual(
            self._sql2(
                "SELECT l.book, t.name FROM books_tags_link l JOIN tags t ON t.id = l.tag ORDER BY l.book"
            ),
            [(1, "Two"), (2, "One")],
        )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(2, "#story_arc_index"), 8.0)

    def test_scoped_custom_item_rename_split_and_remove(self):
        with self._wdb() as wdb:
            wdb.set_custom_column(1, "audience", ["Old", "Second"])
            wdb.set_custom_column(2, "audience", ["Old"])
            self.assertEqual(
                wdb.rename_entity(
                    "#Audience",
                    "Old",
                    "First, Second",
                    restrict_to_book_ids=[1],
                    split_multi=True,
                ),
                1,
            )
            self.assertEqual(
                wdb.remove_entity_everywhere(
                    "#audience", "Old", restrict_to_book_ids=[1]
                ),
                0,
            )
            self.assertEqual(
                wdb.remove_entity_everywhere(
                    "#audience", "Old", restrict_to_book_ids=[2]
                ),
                1,
            )
            wdb.set_tags(1, ["Literal"])
            wdb.set_tags(2, ["Literal"])
            self.assertEqual(
                wdb.rename_entity(
                    "tags",
                    "Literal",
                    "Alpha, Beta",
                    restrict_to_book_ids=[1],
                    split_multi=True,
                ),
                1,
            )
            self.assertEqual(
                wdb.remove_entity_everywhere(
                    "tags", "Literal", restrict_to_book_ids=[]
                ),
                0,
            )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(set(db.field(1, "#audience")), {"First", "Second"})
            self.assertFalse(db.field(2, "#audience"))
            self.assertEqual(set(db.field(1, "tags")), {"Alpha", "Beta"})
            self.assertEqual(db.field(2, "tags"), ["Literal"])

    def test_scoped_enum_rename_and_builtin_series_use_preference(self):
        with self._wdb() as wdb:
            wdb.set_custom_column(1, "status", "Read")
            wdb.set_custom_column(2, "status", "Read")
            with self.assertRaises(ValueError):
                wdb.rename_entity("#status", "Read", None)
            with self.assertRaisesRegex(ValueError, "enumeration"):
                wdb.rename_entity("#status", "Read", "Unknown")
            self.assertEqual(
                wdb.rename_entity(
                    "#status", "Read", "Reading", restrict_to_book_ids=[1]
                ),
                1,
            )
            with wdb.batch():
                wdb.conn.execute(
                    "CREATE TABLE IF NOT EXISTS preferences (id INTEGER PRIMARY KEY, key TEXT UNIQUE, val TEXT)"
                )
                wdb.conn.execute(
                    "INSERT OR REPLACE INTO preferences (key, val) VALUES (?, ?)",
                    ("series_index_auto_increment", json.dumps("no_change")),
                )
            wdb.set_series(1, "Source", 20)
            wdb.set_series(2, "Target", 7)
            wdb.rename_entity("series", "Source", "Target", use_series_preference=True)
        self.assertEqual(
            self._sql2("SELECT series_index FROM books ORDER BY id"), [(20.0,), (7.0,)]
        )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(1, "#status"), "Reading")
            self.assertEqual(db.field(2, "#status"), "Read")

    def test_custom_series_renames_use_preference_and_are_rollback_safe(self):
        with self._wdb() as wdb:
            wdb.create_custom_column("story_arc", "Arc", "series")
            wdb.set_custom_column(1, "story_arc", "Origin", series_index=20)
            wdb.set_custom_column(2, "story_arc", "Destination", series_index=3)
            with wdb.batch():
                wdb.conn.execute(
                    "CREATE TABLE IF NOT EXISTS preferences (id INTEGER PRIMARY KEY, key TEXT UNIQUE, val TEXT)"
                )
                wdb.conn.execute(
                    "INSERT OR REPLACE INTO preferences (key, val) VALUES (?, ?)",
                    ("series_index_auto_increment", json.dumps("first_free")),
                )
            with self.assertRaisesRegex(RuntimeError, "abort"), wdb.batch():
                wdb.rename_entity(
                    "#story_arc", "Origin", "Destination", use_series_preference=True
                )
                raise RuntimeError("abort")
            with CalibreDB(self.db_path) as db:
                self.assertEqual(db.field(1, "#story_arc_index"), 20.0)
            self.assertEqual(
                wdb.rename_entity(
                    "#story_arc",
                    "Origin",
                    "Destination",
                    use_series_preference=True,
                ),
                1,
            )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(1, "#story_arc"), "Destination")
            self.assertEqual(db.field(1, "#story_arc_index"), 1.0)
            self.assertEqual(db.field(2, "#story_arc_index"), 3.0)

    def test_opf_backup_import_and_collision_free_export(self):
        from cquarry.export import export_books, plan_export
        from cquarry.opf import parse_opf

        with self._wdb() as wdb:
            wdb.create_custom_column("story_arc", "Arc", "series")
            one = wdb.add_book("The Sample", ["Named Author"], tags=["Alpha"])
            two = wdb.add_book("Another Book", ["Second Author"])
            wdb.set_custom_column(one, "story_arc", "Cycle", series_index=4)
            wdb.set_author_sort_name("Named Author", "Verbatim Author")
            failed = Path(wdb._book_dir_path(two), "metadata.opf")
            failed.mkdir()
            report = wdb.backup_metadata([two, one])
            self.assertEqual(report["written"], [one])
            self.assertIn(two, report["failed"])
            self.assertNotIn(
                one,
                {
                    row["book"]
                    for row in wdb.conn.execute("SELECT book FROM metadata_dirtied")
                },
            )
            self.assertIn(
                two,
                {
                    row["book"]
                    for row in wdb.conn.execute("SELECT book FROM metadata_dirtied")
                },
            )
            backup = Path(wdb._book_dir_path(one), "metadata.opf")
            self.assertEqual(
                parse_opf(backup.read_bytes())["author_sorts"],
                {"Named Author": "Verbatim Author"},
            )
            self.assertTrue(wdb.set_metadata_from_opf(two, backup))
        with tempfile.TemporaryDirectory() as output, CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(two, "#story_arc_index"), 4.0)
            self.assertEqual(db.get_book(two)["tags"], ["Alpha"])
            with self.assertRaises(FileExistsError):
                export_books(db, [one, two], output, template="{title}")
            self.assertEqual(list(Path(output).iterdir()), [])
            with self.assertRaisesRegex(ValueError, "outside"):
                plan_export(db, [one], self.temp_dir)
            exported = export_books(db, [one], output)
            self.assertEqual(len(exported), 1)
            self.assertEqual(
                parse_opf(exported[0].destination.read_bytes())["title"], "The Sample"
            )

    def test_trash_round_trip_keeps_changed_custom_metadata_and_annotations(self):
        from cquarry.opf import parse_opf

        with self._wdb() as wdb:
            with wdb.batch():
                wdb.conn.execute(
                    "CREATE TABLE IF NOT EXISTS annotations (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, user_type TEXT, user TEXT, timestamp REAL, annot_id TEXT, annot_type TEXT, annot_data TEXT, searchable_text TEXT)"
                )
                wdb.conn.execute(
                    "CREATE TRIGGER test_delete_annotations AFTER DELETE ON books BEGIN DELETE FROM annotations WHERE book=OLD.id; END"
                )
            book_id = wdb.add_book(
                "A Fresh Backup", ["Named Author"], formats=[self._epub()]
            )
            wdb.set_custom_column(book_id, "#status", "Read")
            wdb.merge_annotations(
                book_id,
                "EPUB",
                [
                    {
                        "type": "bookmark",
                        "title": "Here",
                        "timestamp": "2026-12-16T06:00:00Z",
                    }
                ],
            )
            wdb.backup_metadata([book_id])
            wdb.set_custom_column(book_id, "#status", "Reading")
            wdb.remove_book(book_id, delete_files="trash")
            backup = Path(self.temp_dir, ".caltrash", "b", str(book_id), "metadata.opf")
            self.assertEqual(
                parse_opf(backup.read_bytes())["custom_columns"]["#status"]["#value#"],
                "Reading",
            )
            wdb.move_book_from_trash(book_id)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(book_id, "#status"), "Reading")
            self.assertEqual(db.get_annotations(book_id)[0]["annot_id"], "Here")

    def test_add_book_three_token_author_has_no_mid_comma(self):
        # Issue #11 (the phase-2 import's report): the flip's assembly
        # comma-joined every token ("Kemp, Paul, S.") where upstream
        # spaces the given names behind the surname's comma; the row's
        # sort AND the book's recomputed author_sort together.
        with self._wdb() as wdb:
            book_id = wdb.add_book("Target Book", ["Paul S. Kemp"])
        self.assertEqual(book_id, 3)
        self.assertEqual(
            self._sql2("SELECT sort FROM authors WHERE name = 'Paul S. Kemp'"),
            [("Kemp, Paul S.",)],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 3"),
            [("Kemp, Paul S.",)],
        )
        # The layout builders take the display form either way.
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 3"),
            [("Paul S. Kemp/Target Book (3)",)],
        )

    def test_add_book_formats_placed_atomically_with_truthful_rows(self):
        source = self._epub(b"EXACT-PAYLOAD")
        with self._wdb() as wdb:
            book_id = wdb.add_book(
                "The Fifth Head of Data", ["Ann Leckie"], formats=[source]
            )
        name, size = self._sql2(
            "SELECT name, uncompressed_size FROM data WHERE book = ? AND format = 'EPUB'",
            (book_id,),
        )[0]
        self.assertEqual(name, "The Fifth Head of Data - Ann Leckie")
        self.assertEqual(size, len(b"EXACT-PAYLOAD"))
        placed = os.path.join(
            self.temp_dir, "Ann Leckie", "The Fifth Head of Data (3)", f"{name}.epub"
        )
        with open(placed, "rb") as f:
            self.assertEqual(f.read(), b"EXACT-PAYLOAD")
        # Copy only: the source survives untouched.
        with open(source, "rb") as f:
            self.assertEqual(f.read(), b"EXACT-PAYLOAD")

    def test_add_book_seeds_formats_queue_extraction_and_pages_scan(self):
        # The six-lens-audit gap: add_book inserted data rows directly, so
        # seeded formats never entered dirtied_formats or needs_scan;
        # upstream's own add path queues every data INSERT for extraction.
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            """
        )
        fts.commit()
        fts.close()
        source = self._epub(b"INDEXME")
        with self._wdb() as wdb:
            book_id = wdb.add_book(
                "The Fifth Head of Data", ["Ann Leckie"], formats=[source]
            )
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            self.assertEqual(
                {r[0] for r in fts.execute("SELECT format FROM dirtied_formats")},
                {"EPUB"},
            )
        finally:
            fts.close()
        self.assertEqual(
            self._sql2(
                "SELECT needs_scan FROM books_pages_link WHERE book = ?", (book_id,)
            ),
            [(1,)],
        )

    def test_failed_add_book_leaves_no_queue_entry(self):
        # The queue write joins the add's batch: a rolled-back add leaves
        # nothing behind for Calibre to chew on.
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            """
        )
        fts.commit()
        fts.close()
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(RuntimeError), wdb.batch():
            wdb.add_book(
                "The Fifth Head of Data",
                ["Ann Leckie"],
                formats=[self._epub(b"ROLLBACK")],
            )
            raise RuntimeError("boom")
        wdb.close()
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            self.assertEqual(
                fts.execute("SELECT COUNT(*) FROM dirtied_formats").fetchone()[0], 0
            )
        finally:
            fts.close()

    def test_add_book_cover_places_and_flags(self):
        # Issue #10: the seeded cover file is ALWAYS cover.jpg (upstream
        # reads only COVER_FILE_NAME); PNG source data lands there verbatim.
        for sig in (b"\xff\xd8\xff\xe0jpegbody", b"\x89PNG\r\n\x1a\nrest"):
            with self.subTest(sig=sig[:4]):
                with self._wdb() as wdb:
                    book_id = wdb.add_book(
                        "The Fifth Head of Data", ["Ann Leckie"], cover=sig
                    )
                rel_path = self._sql2(
                    "SELECT path FROM books WHERE id = ?", (book_id,)
                )[0][0]
                self.assertTrue(
                    os.path.isfile(os.path.join(self.temp_dir, rel_path, "cover.jpg"))
                )
                self.assertFalse(
                    os.path.exists(os.path.join(self.temp_dir, rel_path, "cover.png"))
                )
                with open(
                    os.path.join(self.temp_dir, rel_path, "cover.jpg"), "rb"
                ) as f:
                    self.assertEqual(f.read(), sig)
                self.assertEqual(
                    self._sql2("SELECT has_cover FROM books WHERE id = ?", (book_id,)),
                    [(1,)],
                )

    def test_add_book_cover_sniff_or_raise_writes_nothing(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.add_book(
                "The Fifth Head of Data",
                ["Ann Leckie"],
                cover=b"definitely not an image",
            )
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertFalse(os.path.isdir(os.path.join(self.temp_dir, "Ann Leckie")))

    def test_add_book_empty_title_and_no_authors_is_legal(self):
        with self._wdb() as wdb:
            book_id = wdb.add_book("   ", [])
        self.assertEqual(book_id, 3)
        title, author_sort, path = self._sql2(
            "SELECT title, author_sort, path FROM books WHERE id = 3"
        )[0]
        self.assertEqual(title, "Unknown")  # Calibre's own default
        self.assertEqual(author_sort, "")
        self.assertEqual(path, "Unknown/Unknown (3)")
        # No author links: exactly what find_authorless expects.
        self.assertEqual(
            self._count("SELECT COUNT(*) FROM books_authors_link WHERE book = 3"),
            0,
        )

    def test_add_book_full_seed(self):
        with self._wdb() as wdb:
            wdb.add_book(
                "The Fifth Head of Data",
                ["Ann Leckie"],
                formats=[self._epub()],
                identifiers={"ISBN": " 9780000000000 ", "GoodReads": "42"},
                language="English",
                pubdate="2001-02-03",
                publisher="Orbit",
            )
        row = self._sql2("SELECT pubdate, has_cover FROM books WHERE id = 3")[0]
        self.assertEqual(row[0], "2001-02-03 00:00:00+00:00")
        self.assertEqual(row[1], 0)  # no cover seeded, no cover catalogued
        self.assertEqual(
            self._sql2(
                "SELECT type, val FROM identifiers WHERE book = 3 ORDER BY type"
            ),
            [("goodreads", "42"), ("isbn", "9780000000000")],
        )
        self.assertEqual(
            self._sql2(
                "SELECT l.lang_code FROM books_languages_link bl JOIN languages l "
                "ON l.id = bl.lang_code WHERE bl.book = 3"
            ),
            [("eng",)],
        )
        self.assertEqual(
            self._sql2(
                "SELECT p.name FROM books_publishers_link pl JOIN publishers p "
                "ON p.id = pl.publisher WHERE pl.book = 3"
            ),
            [("Orbit",)],
        )
        self.assertEqual(
            self._sql2("SELECT format FROM data WHERE book = 3"), [("EPUB",)]
        )

    def test_add_book_duplicate_format_seed_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.add_book("T", ["A"], formats=[self._epub(), self._epub(b"other")])

    def test_add_book_refuses_byte_identical_reimport(self):
        # The 'never imported twice' invariant (CQ Phase 18 carve-out): a
        # file the library already catalogues cannot be added again, under
        # any title, before anything is written.
        source = self._epub(b"SAME-BYTES")
        with self._wdb() as wdb:
            wdb.add_book("The Fifth Head of Data", ["Ann Leckie"], formats=[source])
            with self.assertRaises(ValueError):
                wdb.add_book("Second Title", ["Other Author"], formats=[source])
            with self.assertRaises(ValueError):
                # Dry runs hit the same guard: refusal is a validation.
                wdb.add_book(
                    "Second Title", ["Other Author"], formats=[source], dry_run=True
                )
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 3)

    def test_add_book_same_size_different_bytes_is_allowed(self):
        # The guard compares content, not just the size pre-filter.
        with self._wdb() as wdb:
            wdb.add_book("A Book", ["Ann Leckie"], formats=[self._epub(b"0" * 32)])
            wdb.add_book("Another", ["Ann Leckie"], formats=[self._epub(b"1" * 32)])
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 4)
        self.assertEqual(self._count("SELECT COUNT(*) FROM data"), 2)

    def test_add_book_ascii_fold_transliterates_diacritics(self):
        # Issue #35: NFKD decomposition strips combining diacritics before
        # ASCII encoding ("Ünicode Tëst" -> "Unicode Test"); non-Latin
        # characters with no ASCII base still fold to '_'.
        with self._wdb() as wdb:
            book_id = wdb.add_book("Ünicode Tëst", ["John Le Carré"])
            cjk_id = wdb.add_book("東京", ["Ann Leckie"])
        path = self._sql2("SELECT path FROM books WHERE id = ?", (book_id,))[0][0]
        self.assertEqual(path, "John Le Carre/Unicode Test (3)")
        cjk_path = self._sql2("SELECT path FROM books WHERE id = ?", (cjk_id,))[0][0]
        self.assertEqual(cjk_path, "Ann Leckie/__ (4)")

    def test_add_book_existing_author_recases_to_incoming_spelling(self):
        # 1.28 (upstream change_case): an author spelling differing only by
        # case re-cases the shared row instead of silently reusing it; the
        # row's own sort is untouched (upstream's change_case writes only
        # the name column), so the book-level sort recomputes from the
        # stored sort key, not from the new spelling.
        with self._wdb() as wdb:
            wdb.add_book("The Fifth Head of Data", ["zed a. writer"])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM authors"), [(1,)])
        self.assertEqual(
            self._sql2("SELECT name, sort FROM authors"),
            [("zed a. writer", "Writer, Zed A.")],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 3"),
            [("Writer, Zed A.",)],
        )

    def test_add_book_dry_run_writes_nothing(self):
        source = self._epub()
        with self._wdb() as wdb:
            plan = wdb.add_book(
                "The Fifth Head of Data",
                ["Ann Leckie"],
                formats=[source],
                cover=b"\xff\xd8\xff\xe0jpegbody",
                dry_run=True,
            )
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["predicted_id"], 3)
        self.assertEqual(
            plan["books_row"]["path"], "Ann Leckie/The Fifth Head of Data (3)"
        )
        self.assertEqual(plan["books_row"]["sort"], "Fifth Head of Data, The")
        self.assertEqual(
            plan["authors"],
            [{"name": "Ann Leckie", "sort": "Leckie, Ann", "new": True}],
        )
        self.assertEqual(
            plan["formats"],
            [
                {
                    "format": "EPUB",
                    "filename": "The Fifth Head of Data - Ann Leckie.epub",
                    "size": len(b"EPUBPAYLOAD"),
                    "source": source,
                }
            ],
        )
        self.assertEqual(plan["cover"], "cover.jpg")
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertEqual(self._count("SELECT COUNT(*) FROM authors"), 1)
        self.assertEqual(self._count("SELECT COUNT(*) FROM metadata_dirtied"), 0)
        self.assertFalse(os.path.isdir(os.path.join(self.temp_dir, "Ann Leckie")))

    def test_add_book_dry_run_matches_new_and_existing_author_sorts(self):
        authors = ["Ann Leckie", "Zed A. Writer"]
        with self._wdb() as wdb:
            plan = wdb.add_book("Mixed authors", authors, dry_run=True)
            book_id = wdb.add_book("Mixed authors", authors)
        expected = "Leckie, Ann & Writer, Zed A."
        self.assertEqual(plan["author_sort_computed"], expected)
        self.assertEqual(plan["books_row"]["author_sort"], expected)
        self.assertEqual(
            plan["authors"],
            [
                {"name": "Ann Leckie", "sort": "Leckie, Ann", "new": True},
                {"name": "Zed A. Writer", "sort": "Writer, Zed A.", "new": False},
            ],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id=?", (book_id,)),
            [(expected,)],
        )

    def test_add_book_dry_run_prediction_tracks_adds(self):
        with self._wdb() as wdb:
            first = wdb.add_book("First", ["A"])
            plan = wdb.add_book("Second", ["A"], dry_run=True)
            second = wdb.add_book("Second", ["A"])
        self.assertEqual(plan["predicted_id"], first + 1)
        self.assertEqual(second, first + 1)

    def test_add_book_comma_author_reuses_piped_row(self):
        # Issue #5 at the add_book surface: an existing piped spelling
        # (the create path's own storage form) is linked, not collided
        # with at INSERT.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (2, 'Leckie| Ann', 'Leckie, Ann', '')")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            book_id = wdb.add_book("The Raven Tower", ["Leckie, Ann"])
        self.assertEqual(book_id, 3)
        self.assertEqual(self._count("SELECT COUNT(*) FROM authors"), 2)
        self.assertEqual(
            self._sql2("SELECT author FROM books_authors_link WHERE book = 3"),
            [(2,)],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 3"),
            [("Leckie, Ann",)],
        )

    def test_add_book_dry_run_reports_piped_row_as_existing(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO authors VALUES (2, 'Leckie| Ann', 'Custom, Sort', '')"
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            plan = wdb.add_book("The Raven Tower", ["Leckie, Ann"], dry_run=True)
        self.assertEqual(
            plan["authors"],
            [{"name": "Leckie, Ann", "sort": "Custom, Sort", "new": False}],
        )

    def test_add_book_comma_author_lays_out_display_form(self):
        # 1.27: the layout shows the display form (upstream's path inputs
        # are unserialized id-map entries); 1.26 laid out `Leckie_ Ann/`.
        source = self._epub()
        with self._wdb() as wdb:
            book_id = wdb.add_book("The Raven Tower", ["Leckie, Ann"], formats=[source])
        self.assertEqual(book_id, 3)
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 3"),
            [("Leckie, Ann/The Raven Tower (3)",)],
        )
        self.assertEqual(
            self._sql2("SELECT name FROM data WHERE book = 3"),
            [("The Raven Tower - Leckie, Ann",)],
        )
        self.assertTrue(os.path.isdir(os.path.join(self.temp_dir, "Leckie, Ann")))
        self.assertFalse(os.path.isdir(os.path.join(self.temp_dir, "Leckie_ Ann")))

    def test_set_authors_reuse_relays_underscore_layout_to_display(self):
        # The issue-#5 shape over a 1.26-era path column: the reuse write
        # re-lays the stored path to the display-form directory.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (2, 'Leckie| Ann', 'Leckie, Ann', '');
            UPDATE books SET path = 'Leckie_ Ann/Old Title (1)' WHERE id = 1;
            """
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1"),
            [("Leckie, Ann/Old Title (1)",)],
        )

    def test_add_book_pipe_author_normalizes_end_to_end(self):
        # 1.27 round trip: piped input -> display-normalized -> the create
        # path pipes commas back for storage -> the layout shows display.
        with self._wdb() as wdb:
            book_id = wdb.add_book("The Raven Tower", ["Leckie| Ann"])
        self.assertEqual(book_id, 3)
        self.assertEqual(
            self._sql2("SELECT name FROM authors WHERE id = 2"),
            [("Leckie| Ann",)],
        )
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 3"),
            [("Leckie, Ann/The Raven Tower (3)",)],
        )

    def test_add_book_failure_removes_rows_and_directory(self):
        # A directory squatting on the format-file path makes the atomic
        # replace fail AFTER the row was inserted: the batch must undo the
        # SQL and the tracked rmtree must take the whole directory (and the
        # squatter) with it.
        book_dir = os.path.join(
            self.temp_dir, "Ann Leckie", "The Fifth Head of Data (3)"
        )
        squatter = os.path.join(book_dir, "The Fifth Head of Data - Ann Leckie.epub")
        os.makedirs(squatter)
        with open(os.path.join(squatter, "sentinel.txt"), "w") as f:
            f.write("planted")
        with self._wdb() as wdb, self.assertRaises(OSError):
            wdb.add_book(
                "The Fifth Head of Data", ["Ann Leckie"], formats=[self._epub()]
            )
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertEqual(self._count("SELECT COUNT(*) FROM authors"), 1)
        self.assertEqual(self._count("SELECT COUNT(*) FROM data"), 0)
        self.assertEqual(self._count("SELECT COUNT(*) FROM metadata_dirtied"), 0)
        self.assertFalse(os.path.exists(book_dir))

    def test_add_book_nested_failure_rolls_back_together(self):
        # add_book joined to a caller's batch: its OWN failure must remove
        # its files (inner compensation) while the outer batch undoes the
        # SQL. An outer failure AFTER a successful add is the documented
        # orphan window instead (the risks note in the roadmap).
        book_dir = os.path.join(self.temp_dir, "Ann Leckie", "Doomed (3)")
        squatter = os.path.join(book_dir, "Doomed - Ann Leckie.epub")
        os.makedirs(squatter)
        with self._wdb() as wdb, self.assertRaises(OSError), wdb.batch():
            wdb.add_book("Doomed", ["Ann Leckie"], formats=[self._epub()])
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertEqual(self._count("SELECT COUNT(*) FROM authors"), 1)
        self.assertEqual(self._count("SELECT COUNT(*) FROM metadata_dirtied"), 0)
        self.assertFalse(os.path.isdir(book_dir))

    def test_batch_failure_after_add_removes_earlier_directories(self):
        # Two books in one shared batch; the second one fails on its format
        # placement. The SQL rollback used to strand the FIRST book's
        # directory on disk as an orphan that looks like a real book while
        # no row points at it; the outermost failed exit now removes every
        # directory created inside the pass.
        kept_dir = os.path.join(self.temp_dir, "Ann Leckie", "Kept (3)")
        doomed_dir = os.path.join(self.temp_dir, "Ann Leckie", "Doomed (4)")
        os.makedirs(os.path.join(doomed_dir, "Doomed - Ann Leckie.epub"))
        with self._wdb() as wdb, self.assertRaises(OSError), wdb.batch():
            wdb.add_book("Kept", ["Ann Leckie"])
            wdb.add_book("Doomed", ["Ann Leckie"], formats=[self._epub()])
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertEqual(self._count("SELECT COUNT(*) FROM metadata_dirtied"), 0)
        self.assertFalse(os.path.isdir(kept_dir))
        self.assertFalse(os.path.isdir(doomed_dir))

    def test_failed_batch_never_touches_committed_books(self):
        # Only directories created INSIDE the failed batch compensate; a
        # book added (and committed) before the batch stays untouched.
        with self._wdb() as wdb:
            kept = wdb.add_book("Kept", ["Ann Leckie"])
            with self.assertRaises(ValueError), wdb.batch():
                wdb.add_tag(999, "Never")  # unknown book fails the pass
        kept_dir = os.path.join(self.temp_dir, "Ann Leckie", f"Kept ({kept})")
        self.assertTrue(os.path.isdir(kept_dir))
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 3)
        # The kept add's OPF queue entry survives the later failed batch.
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(3,)])


class TestPathRelaying(_WriteSideFixture, unittest.TestCase):
    """C.1: update_title/set_authors re-lay the on-disk layout (dir rename,
    format-file renames to the new stem, emptied-parent removal), with the
    fs half deferred to the outermost commit inside a batch."""

    def _seed_layout(self, book_id, path, files):
        """Create the on-disk book directory with files and matching rows."""
        book_dir = os.path.join(self.temp_dir, *path.split("/"))
        os.makedirs(book_dir, exist_ok=True)
        rows = []
        for stem_ext, payload in files:
            with open(os.path.join(book_dir, stem_ext), "wb") as f:
                f.write(payload)
            stem, ext = stem_ext.rsplit(".", 1)
            rows.append((book_id, ext.upper(), len(payload), stem))
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE books SET path = ? WHERE id = ?", (path, book_id))
            conn.executemany(
                "INSERT INTO data (book, format, uncompressed_size, name) "
                "VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    def _dir(self, rel):
        return os.path.join(self.temp_dir, *rel.split("/"))

    def test_update_path_repairs_layout_without_changing_title_and_is_idempotent(self):
        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        with open(self._dir(f"{old}/cover.jpg"), "wb") as stream:
            stream.write(b"COVER")

        with self._wdb() as wdb:
            self.assertTrue(wdb.update_path(1))
            self.assertFalse(wdb.update_path(1))

        self.assertEqual(
            self._sql2("SELECT title, path FROM books WHERE id = 1"),
            [("Old Title", new)],
        )
        self.assertEqual(
            self._sql2("SELECT name FROM data WHERE book = 1"),
            [("Old Title - Zed A. Writer",)],
        )
        self.assertFalse(os.path.exists(self._dir(old)))
        with open(self._dir(f"{new}/Old Title - Zed A. Writer.epub"), "rb") as stream:
            self.assertEqual(stream.read(), b"EPUB")
        with open(self._dir(f"{new}/cover.jpg"), "rb") as stream:
            self.assertEqual(stream.read(), b"COVER")
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_update_path_unknown_book_does_not_change_other_rows(self):
        with self._wdb() as wdb:
            before = wdb.conn.execute(
                "SELECT id, path FROM books ORDER BY id"
            ).fetchall()
            with self.assertRaisesRegex(ValueError, "not found"):
                wdb.update_path(999)
            self.assertEqual(
                wdb.conn.execute("SELECT id, path FROM books ORDER BY id").fetchall(),
                before,
            )

    def test_update_path_removes_emptied_author_directory(self):
        self._seed_layout(
            1, "Legacy Author/Legacy Title (1)", [("Legacy.epub", b"EPUB")]
        )
        with self._wdb() as wdb:
            self.assertTrue(wdb.update_path(1))
        self.assertFalse(os.path.exists(self._dir("Legacy Author")))

    def test_cover_queued_before_path_repair_follows_the_book(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        with self._wdb() as wdb, wdb.batch():
            wdb.set_cover(1, _JPEG_1295)
            self.assertTrue(wdb.update_path(1))
        self.assertEqual(Path(self._dir(f"{new}/cover.jpg")).read_bytes(), _JPEG_1295)
        self.assertFalse(os.path.exists(self._dir(old)))

    def test_retry_keeps_files_after_cover_repair_and_title_move(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        final = "Zed A. Writer/New Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        with self._wdb() as wdb:
            with self.assertRaisesRegex(OSError, "retry"), wdb.batch():
                wdb.set_cover(1, _JPEG_1295)
                wdb.update_path(1)
                wdb.update_title(1, "New Title")

                def fail_flush():
                    raise OSError("retry")

                wdb._pending_post_commit.append(("fs_op", fail_flush))
            with self.assertRaisesRegex(OSError, "retry"):
                wdb._flush_pending_post_commit()
        book_dir = Path(self._dir(final))
        self.assertEqual((book_dir / "cover.jpg").read_bytes(), _JPEG_1295)
        self.assertEqual(
            (book_dir / "New Title - Zed A. Writer.epub").read_bytes(), b"EPUB"
        )
        self.assertFalse(os.path.exists(self._dir(old)))

    def test_cover_removal_queued_before_path_repair_follows_the_book(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        Path(self._dir(f"{old}/cover.jpg")).write_bytes(_JPEG_1295)
        with self._wdb() as wdb:
            wdb.set_has_cover(1, True)
            with wdb.batch():
                self.assertTrue(wdb.remove_cover(1))
                self.assertTrue(wdb.update_path(1))
        self.assertFalse(os.path.exists(self._dir(f"{new}/cover.jpg")))

    def test_replacement_after_a_queued_relayout_requires_separate_batch(self):
        from pathlib import Path

        old = "Zed A. Writer/Old Title (1)"
        new = "Zed A. Writer/New Title (1)"
        self._seed_layout(1, old, [("Old Title - Zed A. Writer.epub", b"EPUB")])
        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"updated")
        with self._wdb() as wdb:
            with wdb.batch():
                wdb.update_title(1, "New Title")
                with self.assertRaisesRegex(ValueError, "separate batch"):
                    wdb.replace_format_file(1, "EPUB", replacement)
            path = Path(self._dir(f"{new}/New Title - Zed A. Writer.epub"))
            self.assertEqual(path.read_bytes(), b"EPUB")
            self.assertTrue(wdb.replace_format_file(1, "EPUB", replacement))
            self.assertEqual(path.read_bytes(), b"updated")

    def test_path_repair_after_same_book_replacement_requires_separate_batch(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"updated")
        with self._wdb() as wdb:
            with wdb.batch():
                wdb.replace_format_file(1, "EPUB", replacement)
                with self.assertRaisesRegex(ValueError, "separate batch"):
                    wdb.update_path(1)
            self.assertTrue(wdb.update_path(1))
        path = Path(
            self._dir("Zed A. Writer/Old Title (1)/Old Title - Zed A. Writer.epub")
        )
        self.assertEqual(path.read_bytes(), b"updated")

    def test_original_restore_before_path_repair_requires_separate_batch(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        self._seed_layout(
            1,
            old,
            [("Legacy.epub", b"modified"), ("Legacy.original_epub", b"original")],
        )
        with self._wdb() as wdb:
            with wdb.batch():
                self.assertTrue(wdb.restore_original_format(1, "ORIGINAL_EPUB"))
                with self.assertRaisesRegex(ValueError, "separate batch"):
                    wdb.update_path(1)
            self.assertTrue(wdb.update_path(1))
        path = Path(
            self._dir("Zed A. Writer/Old Title (1)/Old Title - Zed A. Writer.epub")
        )
        self.assertEqual(path.read_bytes(), b"original")

    def test_update_path_refuses_an_occupied_directory_without_losing_files(self):
        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        os.makedirs(self._dir(new))
        with open(self._dir(f"{new}/keep.txt"), "wb") as stream:
            stream.write(b"KEEP")

        with self._wdb() as wdb, self.assertRaisesRegex(ValueError, "occupied"):
            wdb.update_path(1)

        self.assertEqual(self._sql2("SELECT path FROM books WHERE id = 1"), [(old,)])
        self.assertTrue(os.path.isfile(self._dir(f"{old}/Legacy.epub")))
        with open(self._dir(f"{new}/keep.txt"), "rb") as stream:
            self.assertEqual(stream.read(), b"KEEP")

    def test_update_path_rolls_back_file_moves_when_a_batch_repair_fails(self):
        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        self._seed_layout(
            2, "Legacy Author/Legacy Title (2)", [("Missing.epub", b"EPUB")]
        )
        os.unlink(self._dir("Legacy Author/Legacy Title (2)/Missing.epub"))

        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "Missing.epub"),
            wdb.batch(),
        ):
            wdb.update_path(1)
            wdb.update_path(2)
            self.assertTrue(os.path.isfile(self._dir(f"{old}/Legacy.epub")))

        self.assertEqual(self._sql2("SELECT path FROM books WHERE id = 1"), [(old,)])
        self.assertTrue(os.path.isfile(self._dir(f"{old}/Legacy.epub")))
        self.assertFalse(os.path.exists(self._dir(new)))

    def test_update_title_moves_dir_and_format_files(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        # A non-format satellite file rides the directory rename.
        with open(self._dir("Zed A. Writer/Old Title (1)/cover.jpg"), "wb") as f:
            f.write(b"COVER")
        with self._wdb() as wdb:
            wdb.update_title(1, "New Title")
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
            "Zed A. Writer/New Title (1)",
        )
        self.assertEqual(
            self._sql2("SELECT name FROM data WHERE book = 1")[0][0],
            "New Title - Zed A. Writer",
        )
        self.assertFalse(os.path.exists(self._dir("Zed A. Writer/Old Title (1)")))
        new_dir = self._dir("Zed A. Writer/New Title (1)")
        self.assertTrue(os.path.isdir(new_dir))
        with open(os.path.join(new_dir, "New Title - Zed A. Writer.epub"), "rb") as f:
            self.assertEqual(f.read(), b"EPUB")
        self.assertTrue(os.path.exists(os.path.join(new_dir, "cover.jpg")))

    def test_set_authors_moves_dir_and_renames_stem(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        with self._wdb() as wdb:
            wdb.set_authors(1, ["Ann Leckie"])
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
            "Ann Leckie/Old Title (1)",
        )
        self.assertEqual(
            self._sql2("SELECT name FROM data WHERE book = 1")[0][0],
            "Old Title - Ann Leckie",
        )
        self.assertTrue(
            os.path.isfile(
                self._dir("Ann Leckie/Old Title (1)/Old Title - Ann Leckie.epub")
            )
        )
        # The emptied old author directory is removed.
        self.assertFalse(os.path.exists(self._dir("Zed A. Writer")))

    def test_batch_defers_the_fs_half_until_the_commit(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        with WritableCalibreDB(self.db_path) as wdb:
            with wdb.batch():
                wdb.update_title(1, "New Title")
                # In-transaction rows already point at the new layout...
                row = wdb.conn.execute("SELECT path FROM books WHERE id = 1").fetchone()
                self.assertEqual(row["path"], "Zed A. Writer/New Title (1)")
                # ...but the files have not moved yet.
                self.assertTrue(
                    os.path.exists(self._dir("Zed A. Writer/Old Title (1)"))
                )
            # After the commit, the filesystem caught up.
            self.assertTrue(os.path.exists(self._dir("Zed A. Writer/New Title (1)")))
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
            "Zed A. Writer/New Title (1)",
        )

    def test_failed_batch_drops_the_relay(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(RuntimeError), wdb.batch():
            wdb.update_title(1, "New Title")
            raise RuntimeError("boom")
        wdb.close()
        # Rows rolled back AND the layout untouched: no half-applied state.
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
            "Zed A. Writer/Old Title (1)",
        )
        self.assertTrue(os.path.exists(self._dir("Zed A. Writer/Old Title (1)")))
        self.assertFalse(os.path.exists(self._dir("Zed A. Writer/New Title (1)")))

    def test_failed_commit_leaves_rows_and_files_in_agreement(self):
        # The six-lens-audit catch: bare (non-batched) update_title/
        # set_authors applied the fs half BEFORE the commit, so a failed
        # commit diverged rows from files (remove_book's ordering was the
        # correct one). The re-lay queues now and lands only after COMMIT.
        class CommitFails:
            def __init__(self, conn):
                self._conn = conn

            def commit(self):
                raise sqlite3.OperationalError("database or disk is full")

            def __getattr__(self, name):
                return getattr(self._conn, name)

        for setter, new_rel in (
            ("update_title", "Zed A. Writer/New Title (1)"),
            ("set_authors", "Ann Leckie/Old Title (1)"),
        ):
            with self.subTest(setter=setter):
                self._seed_layout(
                    1,
                    "Zed A. Writer/Old Title (1)",
                    [("Old Title - Zed A. Writer.epub", b"EPUB")],
                )
                wdb = WritableCalibreDB(self.db_path)
                wdb.conn = CommitFails(wdb.conn)
                with self.assertRaises(sqlite3.OperationalError):
                    if setter == "update_title":
                        wdb.update_title(1, "New Title")
                    else:
                        wdb.set_authors(1, ["Ann Leckie"])
                wdb.close()
                # The rollback reverted every row...
                self.assertEqual(
                    self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
                    "Zed A. Writer/Old Title (1)",
                )
                self.assertEqual(
                    self._sql2("SELECT title FROM books WHERE id = 1")[0][0],
                    "Old Title",
                )
                # ...and the fs half never ran, so files agree with rows.
                self.assertTrue(
                    os.path.exists(self._dir("Zed A. Writer/Old Title (1)"))
                )
                self.assertFalse(os.path.exists(self._dir(new_rel)))
                self.assertEqual(wdb._pending_post_commit, [])

    def test_no_path_row_gets_the_db_only_correction(self):
        # Book 2 has no path and no directory (legacy rows): the setter
        # writes the computed path without touching the filesystem.
        with self._wdb() as wdb:
            wdb.update_title(2, "Other Title")
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 2")[0][0],
            "Zed A. Writer/Other Title (2)",
        )
        self.assertFalse(os.path.exists(self._dir("Zed A. Writer/Other Title (2)")))

    def test_stale_target_directory_is_replaced(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        # A leftover from a crashed prior attempt at the target name.
        stale = self._dir("Zed A. Writer/New Title (1)")
        os.makedirs(stale)
        with open(os.path.join(stale, "junk.txt"), "w") as f:
            f.write("stale")
        with self._wdb() as wdb:
            wdb.update_title(1, "New Title")
        self.assertTrue(
            os.path.isfile(
                self._dir("Zed A. Writer/New Title (1)/New Title - Zed A. Writer.epub")
            )
        )
        self.assertFalse(
            os.path.exists(self._dir("Zed A. Writer/New Title (1)/junk.txt"))
        )

    def test_failed_batch_drops_pending_removals_too(self):
        # The 1.18 regression pin: a failed batch must clear the deferred
        # removal queue, or a LATER successful batch would trash the files
        # of rows the rollback resurrected.
        self._seed_layout(
            2,
            "Zed A. Writer/Other (2)",
            [("Other - Zed A. Writer.epub", b"EPUB")],
        )
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(RuntimeError), wdb.batch():
            wdb.remove_book(2, delete_files="trash")
            raise RuntimeError("boom")
        self.assertEqual(wdb._pending_post_commit, [])  # dropped with the rollback
        wdb.close()
        # A later successful batch must NOT flush the stale removal.
        with self._wdb() as wdb2, wdb2.batch():
            wdb2.add_tag(1, "Safe")
        self.assertTrue(os.path.exists(self._dir("Zed A. Writer/Other (2)")))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books WHERE id = 2")[0][0], 1)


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
            len([e for e in wdb._pending_post_commit if e[0] == "removal"]), 1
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
            len([e for e in wdb._pending_post_commit if e[0] == "removal"]), 1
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
            len([e for e in wdb._pending_post_commit if e[0] == "removal"]), 1
        )
        self.assertTrue(os.path.isdir(d2))
        # ... and the batch state reset as always.
        self.assertEqual(wdb._batch_dirs, [])
        self.assertEqual(wdb._savepoint_stack, [])
        wdb.close()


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


class TestEntityRename(_WriteSideFixture, unittest.TestCase):
    """C.2: rename_entity / remove_entity_everywhere (1.19), against the
    trigger-hazard schema (the insert/update triggers call title_sort and
    uuid4, so setUp must register the UDFs before seeding)."""

    SCHEMA = _ADD_BOOK_SCHEMA

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(self.SCHEMA)
        conn.execute(
            "INSERT INTO books (id, title, sort, author_sort) "
            "VALUES (1, 'Old Title', 'Old Title', 'Writer, Zed A.')"
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (2, 'Other', 'Other')")
        conn.execute(
            "INSERT INTO authors VALUES (1, 'Zed A. Writer', 'Writer, Zed A.', '')"
        )
        conn.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", [(1,), (2,)]
        )
        conn.commit()
        conn.close()

    def _exec(self, sql, params=()):
        # Seed helper: commit + trigger UDFs (series_insert_trg calls
        # title_sort), unlike the read-only _sql2.
        conn = sqlite3.connect(self.db_path)
        try:
            register_udfs(conn)
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _link(self, book, table, col, item_id):
        self._exec(
            f"INSERT INTO books_{table}_link (book, {col}) VALUES (?, ?)",
            (book, item_id),
        )

    def _dirtied(self):
        return sorted(r[0] for r in self._sql2("SELECT book FROM metadata_dirtied"))

    def test_rename_author_in_place_recomputes_and_relays(self):
        self._exec(
            "INSERT INTO authors (id, name, sort) VALUES (2, 'Ann Leckie', 'Leckie, Ann')"
        )
        self._exec("INSERT INTO books_authors_link (book, author) VALUES (1, 2)")
        self._exec("UPDATE books SET path = 'Zed A. Writer/Old Title (1)' WHERE id = 1")
        book_dir = os.path.join(self.temp_dir, "Zed A. Writer", "Old Title (1)")
        os.makedirs(book_dir)
        with open(os.path.join(book_dir, "cover.jpg"), "wb") as f:
            f.write(b"C")
        with self._wdb() as wdb:
            n = wdb.rename_entity("authors", "Zed A. Writer", "Zed A. Writer Junior")
        self.assertEqual(n, 2)  # both seeded books carry the author
        self.assertEqual(
            self._sql2("SELECT name, sort FROM authors WHERE id = 1"),
            [("Zed A. Writer Junior", "Writer, Zed A.")],
        )
        # author_sort recomputed from the surviving per-author sort keys.
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 1")[0][0],
            "Writer, Zed A. & Leckie, Ann",
        )
        self.assertEqual(self._dirtied(), [1, 2])
        # The on-disk layout re-laid to the new author name.
        self.assertFalse(os.path.exists(book_dir))
        self.assertTrue(
            os.path.isdir(
                os.path.join(self.temp_dir, "Zed A. Writer Junior", "Old Title (1)")
            )
        )

    def test_rename_author_case_merge_drops_duplicate_links(self):
        self._exec(
            "INSERT INTO authors (id, name, sort) VALUES (2, 'zed a. writer', '')"
        )
        self._link(2, "authors", "author", 2)  # book 2 carries BOTH spellings
        with self._wdb() as wdb:
            n = wdb.rename_entity("authors", "zed a. writer", "Zed A. Writer")
        self.assertEqual(n, 1)  # book 2 changed: its duplicate-spelling
        # link (the one that would collide with the survivor's UNIQUE) was
        # dropped, leaving the book linked to the single surviving row.
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM authors WHERE id = 2")[0][0], 0
        )
        self.assertEqual(
            self._sql2("SELECT author FROM books_authors_link WHERE book = 2"),
            [(1,)],
        )

    def test_rename_series_merge_renumbers_incoming_books(self):
        self._exec(
            "INSERT INTO series (id, name) VALUES (1, 'Dune Saga'), (2, 'dune saga')"
        )
        self._exec("UPDATE books SET series_index = 1 WHERE id = 1")
        self._exec("UPDATE books SET series_index = 5 WHERE id = 2")
        self._link(1, "series", "series", 1)
        self._link(2, "series", "series", 2)
        with self._wdb() as wdb:
            n = wdb.rename_entity("series", "dune saga", "Dune Saga")
        self.assertEqual(n, 1)  # book 2 moved onto the survivor
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM series")[0][0], 1)
        # Incoming book renumbers to max + 1 over the survivor's books.
        self.assertEqual(
            self._sql2("SELECT series_index FROM books WHERE id = 2")[0][0], 2.0
        )
        self.assertEqual(self._dirtied(), [2])

    def test_remove_entity_everywhere_author_relays_and_recomputes(self):
        self._exec("UPDATE books SET path = 'Zed A. Writer/Old Title (1)' WHERE id = 1")
        book_dir = os.path.join(self.temp_dir, "Zed A. Writer", "Old Title (1)")
        os.makedirs(book_dir)
        with self._wdb() as wdb:
            n = wdb.remove_entity_everywhere("authors", "Zed A. Writer")
        self.assertEqual(n, 2)
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM authors")[0][0], 0)
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_authors_link")[0][0], 0)
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 1")[0][0], ""
        )
        self.assertEqual(self._dirtied(), [1, 2])
        # Authorless path component falls back to Unknown.
        self.assertTrue(
            os.path.isdir(os.path.join(self.temp_dir, "Unknown", "Old Title (1)"))
        )

    def test_remove_entity_everywhere_series_resets_indices(self):
        self._exec("INSERT INTO series (id, name) VALUES (1, 'Dune Saga')")
        self._exec("UPDATE books SET series_index = 3 WHERE id = 1")
        self._link(1, "series", "series", 1)
        self._link(2, "series", "series", 1)
        with self._wdb() as wdb:
            n = wdb.remove_entity_everywhere("series", "Dune Saga")
        self.assertEqual(n, 2)
        self.assertEqual(
            self._sql2("SELECT series_index FROM books WHERE id IN (1, 2)"),
            [(1.0,), (1.0,)],
        )
        self.assertEqual(self._dirtied(), [1, 2])

    def test_honest_noops_and_validation(self):
        with self._wdb() as wdb:
            self.assertEqual(
                wdb.rename_entity("authors", "Zed A. Writer", "Zed A. Writer"), 0
            )
            self.assertEqual(wdb.remove_entity_everywhere("tags", "Nobody"), 0)
            with self.assertRaises(ValueError):
                wdb.rename_entity("ratings", "a", "b")  # not a name table
            with self.assertRaises(ValueError):
                wdb.rename_entity("authors", "Missing", "Whatever")
            with self.assertRaises(ValueError):
                wdb.remove_entity_everywhere("authors", "  ")


class TestCoverManagement(_WriteSideFixture, unittest.TestCase):
    """C.3: set_cover / remove_cover (1.19)."""

    def setUp(self):
        super().setUp()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE books SET path = ? WHERE id = 1",
                ("Zed A. Writer/Old Title (1)",),
            )
            conn.commit()
        finally:
            conn.close()
        self.book_dir = os.path.join(self.temp_dir, "Zed A. Writer", "Old Title (1)")
        os.makedirs(self.book_dir)

    def test_set_cover_jpeg_sniffs_and_places(self):
        # A real minimal JPEG header: sniff_image_format must see JPEG.
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_cover(1, jpeg))
        self.assertEqual(
            self._sql2("SELECT has_cover FROM books WHERE id = 1")[0][0], 1
        )
        self.assertTrue(os.path.isfile(os.path.join(self.book_dir, "cover.jpg")))
        with open(os.path.join(self.book_dir, "cover.jpg"), "rb") as f:
            self.assertEqual(f.read(), jpeg)

    def test_set_cover_png_lands_cover_jpg_verbatim(self):
        # Issue #10: PNG source data is stored at cover.jpg (upstream reads
        # only COVER_FILE_NAME; a cover.png was invisible in the GUI), the
        # bytes verbatim -- no stdlib transcode -- and any stale cover under
        # the other name is swept.
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
        with open(os.path.join(self.book_dir, "cover.jpg"), "wb") as f:
            f.write(b"STALE")
        with self._wdb() as wdb:
            wdb.set_cover(1, png)
        self.assertFalse(os.path.exists(os.path.join(self.book_dir, "cover.png")))
        self.assertTrue(os.path.isfile(os.path.join(self.book_dir, "cover.jpg")))
        with open(os.path.join(self.book_dir, "cover.jpg"), "rb") as f:
            self.assertEqual(f.read(), png)
        self.assertEqual(
            self._sql2("SELECT has_cover FROM books WHERE id = 1")[0][0], 1
        )

    def test_set_cover_sweeps_legacy_stale_png(self):
        # A pre-1.28.3 book dir can carry an orphaned cover.png beside a
        # JPEG-source cover.jpg; the next set_cover heals it.
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
        with open(os.path.join(self.book_dir, "cover.png"), "wb") as f:
            f.write(b"LEGACY PNG")
        with self._wdb() as wdb:
            wdb.set_cover(1, jpeg)
        self.assertFalse(os.path.exists(os.path.join(self.book_dir, "cover.png")))
        with open(os.path.join(self.book_dir, "cover.jpg"), "rb") as f:
            self.assertEqual(f.read(), jpeg)

    def test_set_cover_rejects_unparseable_data(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_cover(1, b"not an image")
        self.assertEqual(
            self._sql2("SELECT has_cover FROM books WHERE id = 1")[0][0], 0
        )

    def test_failed_batch_leaves_no_cover_file(self):
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(RuntimeError), wdb.batch():
            wdb.set_cover(1, jpeg)
            raise RuntimeError("boom")
        wdb.close()
        self.assertEqual(
            self._sql2("SELECT has_cover FROM books WHERE id = 1")[0][0], 0
        )
        self.assertFalse(os.path.exists(os.path.join(self.book_dir, "cover.jpg")))

    def test_remove_cover_clears_flag_and_files(self):
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
        with self._wdb() as wdb:
            wdb.set_cover(1, jpeg)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE books SET has_cover = 0 WHERE id = 1")
            conn.commit()
        finally:
            conn.close()
        # A stray file with the flag already off still gets swept.
        with self._wdb() as wdb:
            changed = wdb.remove_cover(1)
        self.assertFalse(changed)
        self.assertFalse(os.path.exists(os.path.join(self.book_dir, "cover.jpg")))

        with self._wdb() as wdb:
            wdb.set_cover(1, jpeg)
            self.assertTrue(wdb.remove_cover(1))
        self.assertEqual(
            self._sql2("SELECT has_cover FROM books WHERE id = 1")[0][0], 0
        )
        self.assertFalse(os.path.exists(os.path.join(self.book_dir, "cover.jpg")))
        # The removal queued OPF resync for the book.
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied WHERE book = 1")[0][0], 1
        )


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


class TestOriginalFormat(unittest.TestCase):
    """C.8: save_original_format / restore_original_format (1.19)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            INSERT INTO authors VALUES (1, 'Zed A. Writer');
            INSERT INTO books_authors_link VALUES (1, 1, 1);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE books_pages_link (book INTEGER PRIMARY KEY,
                pages INTEGER DEFAULT 0 NOT NULL, needs_scan INTEGER NOT NULL DEFAULT 0);
            """
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (1, 'One', 'One')")
        conn.execute("INSERT INTO books_pages_link (book, pages) VALUES (1, 10)")
        conn.commit()
        conn.close()
        self.book_dir = os.path.join(self.temp_dir, "Zed A. Writer", "One (1)")
        os.makedirs(self.book_dir)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE books SET path = ? WHERE id = 1",
                ("Zed A. Writer/One (1)",),
            )
            conn.executemany(
                "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?,?,?,?)",
                [(1, "EPUB", 11, "One - Zed A. Writer")],
            )
            conn.commit()
        finally:
            conn.close()
        self.write_file("One - Zed A. Writer.epub", b"ORIGINAL-BYTES")
        # The sidecar, so the FTS queue assertions are real.
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            CREATE TABLE books_text (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL, err_msg TEXT DEFAULT '');
            """
        )
        fts.commit()
        fts.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def write_file(self, name, payload):
        with open(os.path.join(self.book_dir, name), "wb") as f:
            f.write(payload)

    def read_file(self, name):
        with open(os.path.join(self.book_dir, name), "rb") as f:
            return f.read()

    def fts_fmts(self):
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            return {r[0] for r in fts.execute("SELECT format FROM dirtied_formats")}
        finally:
            fts.close()

    def test_staging_failure_preserves_existing_file_and_cleans_up(self):
        from pathlib import Path
        from unittest.mock import patch

        from cquarry._write_paths import _place_bytes, _place_stream

        folder = Path(self.book_dir)
        destination = folder / "One - Zed A. Writer.epub"
        source = Path(self.temp_dir) / "backup.epub"
        source.write_bytes(b"new bytes")
        before = sorted(folder.iterdir())
        for install in (
            lambda: _place_stream(source, destination),
            lambda: _place_bytes(b"new bytes", destination),
        ):
            with (
                patch(
                    "os.replace",
                    side_effect=OSError("replace failed"),
                ),
                self.assertRaisesRegex(OSError, "replace failed"),
            ):
                install()
            self.assertEqual(destination.read_bytes(), b"ORIGINAL-BYTES")
            self.assertEqual(sorted(folder.iterdir()), before)

    def test_queued_replacement_refuses_format_removal(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaisesRegex(ValueError, "separate batch"),
            wdb.batch(),
        ):
            wdb.replace_format_file(1, "EPUB", replacement)
            wdb.remove_format(1, "epub")
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(self._data(), [("EPUB", 11, "One - Zed A. Writer")])

    def test_original_verbs_refuse_a_queued_replacement(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with WritableCalibreDB(self.db_path) as wdb:
            for verb, fmt in (
                (wdb.save_original_format, "EPUB"),
                (wdb.restore_original_format, "ORIGINAL_EPUB"),
            ):
                with (
                    self.subTest(verb=verb.__name__),
                    self.assertRaisesRegex(ValueError, "separate batch"),
                    wdb.batch(),
                ):
                    wdb.replace_format_file(1, "EPUB", replacement)
                    verb(1, fmt)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")

    def test_replace_format_checks_expected_digest_and_source(self):
        import hashlib
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with WritableCalibreDB(self.db_path) as wdb:
            for fmt in ("", "ORIGINAL_EPUB"):
                with self.subTest(fmt=fmt), self.assertRaises(ValueError):
                    wdb.replace_format_file(1, fmt, replacement)
            with self.assertRaises(FileNotFoundError):
                wdb.replace_format_file(1, "EPUB", replacement.with_name("absent.epub"))
            with self.assertRaisesRegex(ValueError, "changed after planning"):
                wdb.replace_format_file(
                    1, "EPUB", replacement, expected_digest="0" * 64
                )
            self.assertEqual(
                self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES"
            )
            digest = hashlib.sha256(b"ORIGINAL-BYTES").hexdigest()
            self.assertTrue(
                wdb.replace_format_file(1, "EPUB", replacement, expected_digest=digest)
            )
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"replacement")

    def test_replace_format_keeps_the_name_and_saves_an_original(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"new EPUB")
        with WritableCalibreDB(self.db_path) as wdb, wdb.batch():
            wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
            self.assertEqual(
                self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES"
            )
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"new EPUB")
        self.assertEqual(
            self.read_file("One - Zed A. Writer.original_epub"), b"ORIGINAL-BYTES"
        )
        self.assertEqual(
            self._data(),
            [
                ("EPUB", 8, "One - Zed A. Writer"),
                ("ORIGINAL_EPUB", 14, "One - Zed A. Writer"),
            ],
        )

    def test_repairing_another_format_can_share_the_replacement_batch(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        self.write_file("Legacy.pdf", b"pdf")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_format(1, "PDF", "Legacy", 3)
            with wdb.batch():
                self.assertTrue(wdb.update_path(1))
                self.assertTrue(wdb.replace_format_file(1, "EPUB", replacement))
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"replacement")
        self.assertEqual(self.read_file("One - Zed A. Writer.pdf"), b"pdf")

    def test_sqlite_automatic_rollback_restores_files_and_discards_queue(self):
        from pathlib import Path
        from unittest.mock import patch

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with WritableCalibreDB(self.db_path) as wdb:
            connection = wdb.conn

            class AutoRollback:
                def __getattr__(self, name):
                    return getattr(connection, name)

                def commit(self):
                    connection.rollback()
                    raise sqlite3.OperationalError("database or disk is full")

            with (
                patch.object(wdb, "conn", AutoRollback()),
                self.assertRaisesRegex(sqlite3.OperationalError, "disk is full"),
                wdb.batch(),
            ):
                wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
                wdb._pending_post_commit.append(("fs_op", lambda: None))
            self.assertEqual(wdb._pending_post_commit, [])
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertFalse(
            (Path(self.book_dir) / "One - Zed A. Writer.original_epub").exists()
        )

    def test_replace_format_preserves_original_without_hard_links(self):
        import errno
        from pathlib import Path
        from unittest.mock import patch

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch("os.link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")),
        ):
            wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"replacement")
        self.assertEqual(
            self.read_file("One - Zed A. Writer.original_epub"), b"ORIGINAL-BYTES"
        )

    def test_replace_format_rolls_back_the_original_copy_on_later_failure(self):
        import errno
        from pathlib import Path
        from unittest.mock import patch

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        other = Path(self.temp_dir) / "other.pdf"
        other.write_bytes(b"new pdf")
        self.write_file("One - Zed A. Writer.pdf", b"old pdf")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch("os.link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")),
        ):
            wdb.add_format(1, "PDF", "One - Zed A. Writer", 7)
            before = self._data()
            with self.assertRaises(OSError), wdb.batch():
                wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
                wdb.replace_format_file(1, "PDF", other)
                other.unlink()
        self.assertEqual(self._data(), before)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(self.read_file("One - Zed A. Writer.pdf"), b"old pdf")
        self.assertFalse(
            (Path(self.book_dir) / "One - Zed A. Writer.original_epub").exists()
        )

    def test_replace_format_refuses_untracked_original_file(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        self.write_file("One - Zed A. Writer.original_epub", b"uncatalogued")
        before = self._data()
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaisesRegex(ValueError, "already exists"),
        ):
            wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
        self.assertEqual(self._data(), before)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(
            self.read_file("One - Zed A. Writer.original_epub"), b"uncatalogued"
        )

    def test_caught_replacement_failure_rolls_back_its_original_row(self):
        from pathlib import Path
        from unittest.mock import patch

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"new EPUB")
        before = self._data()
        with WritableCalibreDB(self.db_path) as wdb, wdb.batch():
            with (
                patch.object(wdb, "set_format", side_effect=RuntimeError("failed")),
                self.assertRaisesRegex(RuntimeError, "failed"),
            ):
                wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
            self.assertEqual(wdb._savepoint_stack, [])
        self.assertEqual(self._data(), before)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")

    def test_replace_format_rolls_back_files_and_rows_if_a_second_swap_fails(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"new EPUB")
        second = Path(self.temp_dir) / "second.pdf"
        second.write_bytes(b"new PDF")
        self.write_file("One - Zed A. Writer.pdf", b"old PDF")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_format(1, "PDF", "One - Zed A. Writer", 7)
            with self.assertRaises(OSError), wdb.batch():
                wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
                wdb.replace_format_file(1, "PDF", second)
                second.unlink()
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(self.read_file("One - Zed A. Writer.pdf"), b"old PDF")
        self.assertFalse(
            (Path(self.book_dir) / "One - Zed A. Writer.original_epub").exists()
        )
        self.assertEqual(
            self._data(),
            [("EPUB", 11, "One - Zed A. Writer"), ("PDF", 7, "One - Zed A. Writer")],
        )

    def test_save_copies_bytes_to_an_original_row_and_file(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.save_original_format(1, "epub"))
        self.assertEqual(
            self._data(),
            [
                ("EPUB", 11, "One - Zed A. Writer"),
                ("ORIGINAL_EPUB", 14, "One - Zed A. Writer"),
            ],
        )
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(
            self.read_file("One - Zed A. Writer.original_epub"), b"ORIGINAL-BYTES"
        )
        # Mirrors upstream's trigger-on-any-insert: the original is queued
        # for extraction like any added format.
        self.assertIn("ORIGINAL_EPUB", self.fts_fmts())

    def test_save_misses_are_false_and_originals_are_rejected(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertFalse(wdb.save_original_format(1, "MOBI"))
            with self.assertRaises(ValueError):
                wdb.save_original_format(1, "ORIGINAL_EPUB")
            with self.assertRaises(ValueError):
                wdb.save_original_format(1, " ")

    def test_restore_swaps_bytes_back_and_removes_the_original(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.save_original_format(1, "EPUB"))
        # The repair swaps the EPUB file and re-catalogues it.
        self.write_file("One - Zed A. Writer.epub", b"REPAIRED-BYTES")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE data SET uncompressed_size = 14 WHERE book = 1 AND format = 'EPUB'"
            )
            conn.commit()
        finally:
            conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.restore_original_format(1, "ORIGINAL_EPUB"))
        # The original bytes are back under EPUB.
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(self._data(), [("EPUB", 14, "One - Zed A. Writer")])
        self.assertFalse(
            os.path.exists(
                os.path.join(self.book_dir, "One - Zed A. Writer.original_epub")
            )
        )
        # The restored format is queued for FTS re-extraction; the
        # removed original's queue entry is gone.
        self.assertIn("EPUB", self.fts_fmts())
        self.assertNotIn("ORIGINAL_EPUB", self.fts_fmts())

    def test_restore_without_an_original_is_false(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertFalse(wdb.restore_original_format(1, "ORIGINAL_EPUB"))
            with self.assertRaises(ValueError):
                wdb.restore_original_format(1, "EPUB")

    def test_save_first_on_a_fresh_connection_keeps_later_verbs_queueing(self):
        # The six-lens-audit HIGH: save_original_format opened its batch
        # without the sidecar attach, leaving the nested add_format/set_format
        # to attach INSIDE the transaction; on SQLite builds that forbid that
        # (pre-3.21.0) the failure was caught and _fts_state=False was cached
        # for the whole connection, silently killing queueing for every later
        # format verb. The save must attach up front so the connection keeps
        # queueing.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.save_original_format(1, "EPUB"))
            self.assertTrue(wdb.set_format(1, "EPUB", "One - Zed A. Writer", 99))
        self.assertEqual({"ORIGINAL_EPUB", "EPUB"}, self.fts_fmts())

    def test_save_queues_even_when_attach_inside_a_transaction_raises(self):
        # The audit's poison trigger, simulated: an SQLite build with the
        # pre-3.21.0 rule (in-transaction ATTACH raises). The queue must
        # still fill, because the attach already happened before the batch.
        class NoAttachInTransaction:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql.lstrip().upper().startswith("ATTACH") and (
                    self._conn.in_transaction
                ):
                    raise sqlite3.OperationalError(
                        "cannot ATTACH database within transaction"
                    )
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn = NoAttachInTransaction(wdb.conn)
            self.assertTrue(wdb.save_original_format(1, "EPUB"))
        self.assertIn("ORIGINAL_EPUB", self.fts_fmts())

    def _data(self):
        return sorted(
            self._sql_rows("SELECT format, uncompressed_size, name FROM data")
        )

    def _sql_rows(self, sql):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(sql).fetchall()]
        finally:
            conn.close()


class TestTrashLifecycle(unittest.TestCase):
    """C.5: list_trash / empty_trash / expire_trash (1.20)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        self.trash = os.path.join(self.temp_dir, ".caltrash")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _entry(self, category, book_id, files=("x.epub",), age_seconds=0.0):
        path = os.path.join(self.trash, category, str(book_id))
        os.makedirs(path, exist_ok=True)
        for name in files:
            with open(os.path.join(path, name), "wb") as f:
                f.write(b"D")
        old = time.time() - age_seconds
        os.utime(path, (old, old))

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def test_empty_trash_removes_everything_and_recreates(self):
        self._entry("b", 3)
        self._entry("b", 4, files=("a.epub", "cover.jpg"))
        self._entry("f", 2, files=("EPUB",))
        with self._wdb() as wdb:
            n = wdb.empty_trash()
        self.assertEqual(n, 3)
        self.assertEqual(wdb.list_trash(), [])
        self.assertTrue(os.path.isdir(os.path.join(self.trash, "b")))
        self.assertTrue(os.path.isdir(os.path.join(self.trash, "f")))

    def test_list_trash_inventories_both_categories(self):
        self._entry("b", 7, files=("One - X.epub", "cover.jpg"))
        self._entry("f", 3, files=("EPUB", "MOBI"))
        with self._wdb() as wdb:
            entries = wdb.list_trash()
        by = {(e["category"], e["book_id"]): e for e in entries}
        self.assertEqual(by[("book", 7)]["files"], ["One - X.epub", "cover.jpg"])
        self.assertEqual(by[("format", 3)]["files"], ["EPUB", "MOBI"])

    def test_expire_trash_honors_age(self):
        self._entry("b", 1, age_seconds=40 * 86400)  # older than 14 days
        self._entry("b", 2, age_seconds=1 * 86400)  # fresh enough
        with self._wdb() as wdb:
            n = wdb.expire_trash()  # upstream's 14-day default
        self.assertEqual(n, 1)
        self.assertEqual([e["book_id"] for e in wdb.list_trash()], [2])

    def test_expire_trash_timedelta_and_zero_meaning(self):
        self._entry("b", 1, age_seconds=3600)
        with self._wdb() as wdb:
            n = wdb.expire_trash(timedelta(days=30))
        self.assertEqual(n, 0)  # an hour old is far under 30 days
        n = wdb.expire_trash(0)  # <= 0 expires everything, like upstream
        self.assertEqual(n, 1)

    def test_expire_trash_counts_only_actual_removals(self):
        # The six-lens-audit LOW: an entry whose removal fails (here: a
        # read-only entry directory, unwritable for the runner user) used
        # to be counted as removed.
        self._entry("b", 1, age_seconds=40 * 86400)
        self._entry("b", 2, age_seconds=40 * 86400)
        stuck = os.path.join(self.trash, "b", "2")
        os.chmod(stuck, 0o500)  # no write bit: rmtree cannot unlink inside
        try:
            with self._wdb() as wdb:
                self.assertEqual(wdb.expire_trash(), 1)
                self.assertEqual([e["book_id"] for e in wdb.list_trash()], [2])
        finally:
            os.chmod(stuck, 0o700)  # let tearDown's rmtree work

    def test_missing_trash_is_an_honest_zero(self):
        with self._wdb() as wdb:
            self.assertEqual(wdb.empty_trash(), 0)
            self.assertEqual(wdb.expire_trash(), 0)
            self.assertEqual(wdb.list_trash(), [])


class TestCustomColumnSchema(unittest.TestCase):
    """C.7: create_custom_column / delete_custom_column (1.20).

    The acceptance is the full round trip: create, write through
    set_custom_column, read through a fresh CalibreDB (load/field/search),
    then flag-delete and confirm the faithful not-yet-purged state."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(_ADD_BOOK_SCHEMA)
        # The real schema's custom_columns carries mark_for_delete (the
        # delete verb records it); the shared fixture omits it.
        conn.execute(
            "ALTER TABLE custom_columns ADD COLUMN mark_for_delete INTEGER DEFAULT 0"
        )
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'One')")
        conn.execute("INSERT INTO books (id, title) VALUES (2, 'Two')")
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _sql_rows(self, sql):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(sql).fetchall()]
        finally:
            conn.close()

    def test_create_text_multiple_round_trip(self):
        with WritableCalibreDB(self.db_path) as wdb:
            num = wdb.create_custom_column(
                "audience", "Audience", "text", is_multiple=True
            )
            self.assertGreaterEqual(num, 1)
            wdb.set_custom_column(1, "#audience", ["Fantasy", "Young Adult"])
        # Pattern A storage exists: value table + link table + triggers.
        self.assertEqual(
            self._sql_rows(f"SELECT value FROM custom_column_{num}"),
            [("Fantasy",), ("Young Adult",)],
        )
        self.assertGreaterEqual(
            self._sql_rows(
                "SELECT count(*) FROM sqlite_master WHERE type='trigger'"
                f" AND name LIKE 'fkc_%books_custom_column_{num}_link'"
            )[0][0],
            2,
        )
        # A fresh reader sees the column and its values end to end.
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.load_custom_column("#audience"), {1: ["Fantasy", "Young Adult"]}
            )
            self.assertEqual(db.search("#audience:Fantasy"), {1})

    def test_create_series_column_carries_the_extra_index(self):
        with WritableCalibreDB(self.db_path) as wdb:
            num = wdb.create_custom_column("saga", "Saga", "series")
            wdb.set_custom_column(1, "#saga", "The Saga")
            wdb.conn.execute(
                f"UPDATE books_custom_column_{num}_link SET extra = 2.5 WHERE book = 1"
            )
        with CalibreDB(self.db_path) as db:
            # A.3's derived index location works on created columns too.
            self.assertEqual(db.field(1, "#saga_index"), 2.5)

    def test_create_custom_column_rejects_invalid_name_and_display(self):
        with WritableCalibreDB(self.db_path) as wdb:
            for name, display in (("", {}), ("  ", {}), (None, {}), ("Name", [])):
                with (
                    self.subTest(name=name, display=display),
                    self.assertRaises((TypeError, ValueError)),
                ):
                    wdb.create_custom_column("invalid", name, "text", display=display)
            self.assertIsNone(
                wdb.conn.execute(
                    "SELECT id FROM custom_columns WHERE label = 'invalid'"
                ).fetchone()
            )

    def test_single_valued_columns_reject_multiple_values_and_nan(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column("single_value", "Single value", "text")
            wdb.create_custom_column("float_value", "Float value", "float")
            wdb.create_custom_column("series_value", "Series value", "series")
            with self.assertRaises(ValueError):
                wdb.set_custom_column(1, "single_value", ["One", "Two"])
            with self.assertRaises(ValueError):
                wdb.set_custom_column(1, "float_value", float("nan"))
            wdb.set_custom_column(1, "series_value", "Saga")
            with self.assertRaises(ValueError):
                wdb.set_custom_series_index(1, "series_value", float("nan"))

    def test_create_bool_direct_storage(self):
        with WritableCalibreDB(self.db_path) as wdb:
            num = wdb.create_custom_column("flagged", "Flagged", "bool")
            self.assertTrue(wdb.set_custom_column(1, "#flagged", True))
            # Direct storage upserts: the second write flips in place.
            self.assertTrue(wdb.set_custom_column(1, "#flagged", False))
        self.assertEqual(
            self._sql_rows(f"SELECT book, value FROM custom_column_{num}"),
            [(1, 0)],
        )

    def test_create_validation(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.create_custom_column("2bad", "X", "text")
            with self.assertRaises(ValueError):
                wdb.create_custom_column("Bad Upper", "X", "text")
            with self.assertRaises(ValueError):
                wdb.create_custom_column("ok", "X", "notatype")
            wdb.create_custom_column("ok", "X", "text")
            with self.assertRaises(ValueError):
                wdb.create_custom_column("ok", "Y", "text")  # duplicate label

    def test_composite_creates_storage_like_upstream_but_writes_raise(self):
        with WritableCalibreDB(self.db_path) as wdb:
            num = wdb.create_custom_column(
                "calc",
                "Calc",
                "composite",
                display={"composite_template": "{title}"},
            )
            self.assertGreaterEqual(num, 1)
            self.assertEqual(
                self._sql_rows(
                    "SELECT count(*) FROM sqlite_master WHERE type='table'"
                    f" AND name='custom_column_{num}'"
                )[0][0],
                1,
            )
            with self.assertRaises(ValueError):
                wdb.set_custom_column(1, "#calc", "x")  # no storage writes

    def test_delete_flags_but_never_drops(self):
        with WritableCalibreDB(self.db_path) as wdb:
            num = wdb.create_custom_column("gone", "Gone", "text")
            self.assertTrue(wdb.delete_custom_column("#gone"))
            with self.assertRaises(ValueError):
                wdb.delete_custom_column("#nope")
        self.assertEqual(
            self._sql_rows("SELECT mark_for_delete FROM custom_columns")[0][0], 1
        )
        # Faithful to the reader: the column still works until Calibre
        # performs the physical purge at its next startup.
        tables = self._sql_rows(
            "SELECT count(*) FROM sqlite_master WHERE type='table'"
            f" AND name IN ('custom_column_{num}',"
            f" 'books_custom_column_{num}_link')"
        )[0][0]
        self.assertEqual(tables, 2)

    def test_delete_on_schema_without_the_flag_raises(self):
        # A schema predating mark_for_delete cannot record the deletion.
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column("gone", "Gone", "text")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TABLE cc_old AS SELECT id, label, name, datatype,"
                " is_multiple FROM custom_columns"
            )
            conn.execute("DROP TABLE custom_columns")
            conn.execute("ALTER TABLE cc_old RENAME TO custom_columns")
            conn.commit()
        finally:
            conn.close()
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(ValueError):
            wdb.delete_custom_column("#gone")
        wdb.close()


class TestSetFormatSizeCast(unittest.TestCase):
    """set_format stores sizes as integers, mirroring add_format (L2.2):
    a float size used to land a REAL in uncompressed_size."""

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
            """
        )
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'One')")
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_float_size_stores_an_integer_row(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.add_format(1, "EPUB", "stem", 1234))
            self.assertTrue(wdb.set_format(1, "EPUB", "stem2", 2048.0))
            row = wdb.conn.execute(
                "SELECT uncompressed_size, typeof(uncompressed_size) FROM data"
            ).fetchone()
        self.assertEqual(row[0], 2048)
        self.assertEqual(row[1], "integer")


class TestCustomColumnBoolVocabulary(unittest.TestCase):
    """The writer accepts the engine's exact tristate vocabulary (L2.3):
    `_blank` reads as false in search but used to raise on write."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT,
                name TEXT, datatype TEXT, is_multiple INTEGER,
                editable INTEGER, display TEXT);
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY,
                book INTEGER, value INTEGER, UNIQUE(book));
            """
        )
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'One')")
        conn.execute(
            "INSERT INTO custom_columns VALUES (2, 'flag', 'Flag', 'bool', 0, 1, '{}')"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_every_engine_word_round_trips(self):
        from cquarry.search import BOOL_FALSE_WORDS, BOOL_TRUE_WORDS

        with WritableCalibreDB(self.db_path) as wdb:

            def stored():
                return wdb.conn.execute(
                    "SELECT value FROM custom_column_2 WHERE book = 1"
                ).fetchone()[0]

            for word in sorted(BOOL_TRUE_WORDS):
                # Flip first: every word must land as a real write, not an
                # equal-value honest no-op (the writer returns False then).
                wdb.set_custom_column(1, "flag", "false")
                self.assertTrue(wdb.set_custom_column(1, "flag", word), word)
                self.assertEqual(stored(), 1, word)
            for word in sorted(BOOL_FALSE_WORDS):
                wdb.set_custom_column(1, "flag", "true")
                self.assertTrue(wdb.set_custom_column(1, "flag", word), word)
                self.assertEqual(stored(), 0, word)

    def test_unknown_word_still_raises(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertRaises(ValueError, wdb.set_custom_column, 1, "flag", "maybe")


class TestCustomColumnMetaOldSchema(unittest.TestCase):
    """_custom_column_meta raises the house ValueError on schemas predating
    the editable/display columns (L2.6), not a raw OperationalError."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT,
                name TEXT, datatype TEXT, is_multiple INTEGER);
            INSERT INTO custom_columns VALUES (2, 'flag', 'Flag', 'bool', 0);
            """
        )
        conn.execute("INSERT INTO books (id, title) VALUES (1, 'One')")
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_write_raises_house_valueerror(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError) as cm:
                wdb.set_custom_column(1, "flag", "true")
            self.assertIn("predates", str(cm.exception))


class TestTrashNeverMaterializes(unittest.TestCase):
    """L2 polish: empty/expire on a library with no trash must not
    materialize a .caltrash tree."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        self.trash = os.path.join(self.temp_dir, ".caltrash")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_empty_operations_never_materialize_trash(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.empty_trash(), 0)
            self.assertEqual(wdb.expire_trash(), 0)
        self.assertFalse(os.path.isdir(self.trash))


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


class TestSetSeriesIndex(unittest.TestCase):
    """set_series_index: the bare index correction (1.23, the approved
    write API). Updates books.series_index in place; the link row stays."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT, series_index REAL, path TEXT, has_cover INTEGER);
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
            INSERT INTO books (id, title, series_index) VALUES (1, 'One', 3.0);
            INSERT INTO books (id, title) VALUES (2, 'No Series');
            INSERT INTO series (id, name) VALUES (1, 'Wing');
            INSERT INTO books_series_link (book, series) VALUES (1, 1);
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_updates_the_index_in_place(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_series_index(1, 7.5))
            self.assertEqual(
                wdb.conn.execute(
                    "SELECT series_index FROM books WHERE id = 1"
                ).fetchone()[0],
                7.5,
            )
            # The link row survives: no delete-and-reinsert.
            self.assertIsNotNone(
                wdb.conn.execute(
                    "SELECT 1 FROM books_series_link WHERE book = 1"
                ).fetchone()
            )
            self.assertEqual(
                [r[0] for r in wdb.conn.execute("SELECT book FROM metadata_dirtied")],
                [1],
            )

    def test_equal_value_is_an_honest_noop(self):
        with WritableCalibreDB(self.db_path) as wdb:
            stamp = wdb.conn.execute(
                "SELECT last_modified FROM books WHERE id = 1"
            ).fetchone()[0]
            self.assertFalse(wdb.set_series_index(1, 3.0))
            self.assertEqual(
                wdb.conn.execute(
                    "SELECT last_modified FROM books WHERE id = 1"
                ).fetchone()[0],
                stamp,
            )
            self.assertEqual(
                wdb.conn.execute("SELECT COUNT(*) FROM metadata_dirtied").fetchone()[0],
                0,
            )

    def test_requires_a_series(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError) as cm:
                wdb.set_series_index(2, 1.0)
            self.assertIn("no series", str(cm.exception))

    def test_none_raises(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertRaises(ValueError, wdb.set_series_index, 1, None)

    def test_composes_inside_a_batch(self):
        with (
            self.assertRaises(RuntimeError),
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
        ):
            wdb.set_series_index(1, 9.0)
            raise RuntimeError("roll it back")
        with closing(sqlite3.connect(self.db_path)) as check:
            self.assertEqual(
                check.execute("SELECT series_index FROM books WHERE id = 1").fetchone()[
                    0
                ],
                3.0,
            )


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


class TestExtraFiles(unittest.TestCase):
    def setUp(self):
        from contextlib import closing
        from pathlib import Path

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = str(self.root / "metadata.db")
        self.data = self.root / "Author/Book (1)/data"
        self.data.mkdir(parents=True)
        (self.data / "note.txt").write_bytes(b"note")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, path TEXT)")
            conn.execute("INSERT INTO books VALUES (1, 'Author/Book (1)')")

    def test_explicit_reads_refuse_links_and_listing_skips_them(self):
        from cquarry.db import CalibreDB

        (self.data / "alias.txt").symlink_to("note.txt")
        with CalibreDB(self.db_path) as db:
            with self.assertRaises(ValueError):
                db.get_data_file(1, "alias.txt")
            self.assertEqual(
                [e["relpath"] for e in db.list_data_files(1)], ["note.txt"]
            )
            self.assertEqual(db.get_data_file(1, "note.txt"), b"note")

    def test_writes_refuse_linked_directories_inside_data(self):
        (self.data / "files").mkdir()
        (self.data / "files" / "keep.txt").write_bytes(b"keep")
        (self.data / "alias").symlink_to("files", target_is_directory=True)
        with WritableCalibreDB(self.db_path) as wdb:
            for operation, args in (
                (wdb.add_data_file, ("alias/new.txt", b"new")),
                (wdb.rename_data_file, ("note.txt", "alias/new.txt")),
                (wdb.remove_data_files, (["note.txt", "alias/keep.txt"],)),
            ):
                with self.subTest(operation=operation.__name__):
                    with self.assertRaises(ValueError):
                        operation(1, *args)
                    self.assertTrue((self.data / "note.txt").is_file())
                    self.assertFalse((self.data / "files/new.txt").exists())
                    self.assertEqual(
                        (self.data / "files/keep.txt").read_bytes(), b"keep"
                    )

    def test_rename_refuses_directory_destination_with_replace(self):
        (self.data / "directory").mkdir()
        with WritableCalibreDB(self.db_path) as wdb, self.assertRaises(ValueError):
            wdb.rename_data_file(1, "note.txt", "directory", replace=True)
        self.assertTrue((self.data / "note.txt").is_file())
        self.assertEqual(list((self.data / "directory").iterdir()), [])

    def test_byte_backed_extra_file_uses_normal_creation_mode(self):
        from stat import S_IMODE

        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.add_data_file(1, "second.txt", b"new"), "second.txt")
        self.assertEqual(
            S_IMODE((self.data / "second.txt").stat().st_mode),
            S_IMODE((self.data / "note.txt").stat().st_mode),
        )

    def test_add_does_not_reuse_an_existing_user_file_as_staging(self):
        existing = self.data / "second.txt.cquarry-tmp"
        existing.write_bytes(b"keep")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.add_data_file(1, "second.txt", b"new"), "second.txt")
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertEqual((self.data / "second.txt").read_bytes(), b"new")


class TestRestoreFromTrash(unittest.TestCase):
    """The Phase 14 restore-from-trash verbs (1.24): a trashed book or
    format is not a dead end. The book half rebuilds the row from the
    sidecar metadata.opf Calibre keeps in every book directory."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)  # the seed INSERT fires books_insert_trg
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
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER UNIQUE);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT UNIQUE);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
                editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
                is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
            );
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT, UNIQUE(book));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
            CREATE TRIGGER books_insert_trg AFTER INSERT ON books
            BEGIN
                UPDATE books SET sort = title_sort(NEW.title),
                    uuid = uuid4() WHERE id = NEW.id;
            END;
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
            INSERT INTO books (id, title, path) VALUES (1, 'Keeper', 'Keeper, A (1)');
            INSERT INTO authors VALUES (1, 'Alive Author', 'Author, Alive');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1);
            """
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
        fts.commit()
        fts.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _sql(self, query):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query).fetchall()]
        finally:
            conn.close()

    def _write_opf(self, book_dir, title="The Doomed Title"):
        # A Calibre-shaped sidecar OPF (namespaced, like the real backups).
        opf = f"""<?xml version='1.0' encoding='utf-8'?>
<package version="2.0" xmlns="http://www.idpf.org/2007/opf" unique-identifier="uuid_id">
    <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
        <dc:title>{title}</dc:title>
        <dc:creator opf:role="aut" opf:file-as="Author, Doomed">Doomed Author</dc:creator>
        <dc:subject>Doomed Tag</dc:subject>
        <dc:identifier opf:scheme="uuid">doomed-uuid-123</dc:identifier>
        <dc:identifier opf:scheme="ISBN">9780123456789</dc:identifier>
        <dc:description>&lt;p&gt;Doomed comments.&lt;/p&gt;</dc:description>
        <dc:publisher>Doomed Pub</dc:publisher>
        <dc:language>eng</dc:language>
        <dc:date>2020-05-01T00:00:00+00:00</dc:date>
        <meta name="calibre:title_sort" content="Doomed Title, The"/>
        <meta name="calibre:author_sort" content="Author, Doomed"/>
        <meta name="calibre:timestamp" content="2021-06-01T12:00:00+00:00"/>
        <meta name="calibre:series" content="Doomed Series"/>
        <meta name="calibre:series_index" content="2.0"/>
        <meta name="calibre:rating" content="8"/>
    </metadata>
    <guide/>
</package>
"""
        with open(os.path.join(book_dir, "metadata.opf"), "w") as f:
            f.write(opf)

    def _seed_book_dir(self, book_id, title="The Doomed Title", *, opf=True):
        rel = f"Doomed Author/{title} ({book_id})"
        book_dir = os.path.join(self.temp_dir, *rel.split("/"))
        os.makedirs(book_dir, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE books SET path = ?, uuid = ? WHERE id = ?",
            (rel, "doomed-uuid-123", book_id),
        )
        conn.commit()
        conn.close()
        with open(os.path.join(book_dir, f"{title} - Doomed Author.epub"), "w") as f:
            f.write("xxxxx")
        with open(os.path.join(book_dir, "cover.jpg"), "w") as f:
            f.write("cover")
        if opf:
            self._write_opf(book_dir, title)
        return rel, book_dir

    def test_trash_verbs_validate_ids_and_format_codes(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaisesRegex(ValueError, "book ID"):
                wdb.delete_trash_entry(-1, "b")
            with self.assertRaisesRegex(ValueError, "book ID"):
                wdb.copy_book_from_trash(True, self.temp_dir)
            with self.assertRaisesRegex(ValueError, "format code"):
                wdb.copy_format_from_trash(1, "bad format", self.temp_dir)
            with self.assertRaisesRegex(ValueError, "format code"):
                wdb.move_format_from_trash(1, "bad format")

    def test_copy_trashed_book_skips_directory_junctions(self):
        from pathlib import Path
        from unittest.mock import patch

        root = Path(self.temp_dir)
        trash = root / ".caltrash/b/3"
        (trash / "directory").mkdir(parents=True)
        (trash / "metadata.opf").write_bytes(b"metadata")
        dest = root / "rescued"
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch(
                "os.path.isjunction",
                side_effect=lambda path: Path(path).name == "directory",
            ),
        ):
            wdb.copy_book_from_trash(3, dest)
        self.assertFalse((dest / "directory").exists())
        self.assertEqual((dest / "metadata.opf").read_bytes(), b"metadata")

    def test_restore_keeps_bookkeeping_and_collision_files_out_of_catalog(self):
        from pathlib import Path

        trashed = Path(self.temp_dir) / ".caltrash/b/3"
        trashed.mkdir(parents=True)
        self._write_opf(trashed)
        stem = "The Doomed Title - Doomed Author"
        (trashed / f"{stem}.epub").write_bytes(b"primary")
        (trashed / f"{stem}.collision-1.epub").write_bytes(b"secondary")
        (trashed / "metadata.json").write_text("{}")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(3)
        self.assertEqual(self._sql("SELECT format, name FROM data"), [("EPUB", stem)])
        book_path = self._sql("SELECT path FROM books WHERE id = 3")[0][0]
        restored = Path(self.temp_dir) / book_path
        self.assertEqual((restored / f"{stem}.epub").read_bytes(), b"primary")
        self.assertEqual(
            (restored / f"{stem}.collision-1.epub").read_bytes(), b"secondary"
        )
        self.assertTrue((restored / "metadata.json").is_file())

    def test_restore_defaults_timestamp_and_leaves_png_only_cover_uncatalogued(self):
        from pathlib import Path
        from unittest.mock import patch

        trashed = Path(self.temp_dir) / ".caltrash/b/3"
        trashed.mkdir(parents=True)
        (trashed / "metadata.opf").write_text(
            "<package><metadata><title>Restored</title></metadata></package>"
        )
        (trashed / "cover.png").write_bytes(b"legacy cover")
        now = "2026-12-10 17:00:00+00:00"
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch.object(wdb, "_now", return_value=now),
        ):
            wdb.move_book_from_trash(3)
        self.assertEqual(
            self._sql("SELECT timestamp, has_cover FROM books WHERE id = 3"), [(now, 0)]
        )

    def test_move_book_round_trip(self):
        rel, book_dir = self._seed_book_dir(3)
        with WritableCalibreDB(self.db_path) as wdb:
            # A live row with the satellites, like a real doomed book.
            wdb.conn.execute(
                "INSERT INTO books (id, title, series_index, author_sort, path, "
                "pubdate, timestamp) VALUES (3, 'The Doomed Title', 2.0, "
                "'Author, Doomed', ?, '2020-05-01 00:00:00+00:00', "
                "'2021-06-01 12:00:00+00:00')",
                (rel,),
            )
            wdb.conn.commit()  # the raw INSERT opened an implicit transaction
            wdb.set_authors(3, ["Doomed Author"])
            wdb.set_author_sort(3, "Author, Doomed")
            with wdb.batch():
                wdb.conn.execute(
                    "UPDATE books SET uuid = ? WHERE id = 3", ("doomed-uuid-123",)
                )
            wdb.add_tag(3, "Doomed Tag")
            wdb.set_publisher(3, "Doomed Pub")
            wdb.set_series(3, "Doomed Series", 2.0)
            wdb.set_rating(3, 4.0)
            wdb.set_languages(3, ["eng"])
            wdb.set_identifier(3, "isbn", "9780123456789")
            wdb.set_comments(3, "<p>Doomed comments.</p>")
            wdb.add_format(3, "EPUB", "The Doomed Title - Doomed Author", 5)
            wdb.remove_book(3, delete_files="trash")
        # The trash half: rows gone, directory parked in .caltrash/b/3.
        self.assertEqual(self._sql("SELECT id FROM books"), [(1,)])
        self.assertFalse(os.path.isdir(book_dir))
        trashed = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        self.assertTrue(os.path.isfile(os.path.join(trashed, "metadata.opf")))
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(3)
        # The row is back with the OPF's values, original id and uuid.
        row = self._sql(
            "SELECT title, sort, author_sort, uuid, path, series_index, "
            "has_cover, pubdate, timestamp FROM books WHERE id = 3"
        )[0]
        self.assertEqual(row[0], "The Doomed Title")
        self.assertEqual(row[1], "Doomed Title, The")
        self.assertEqual(row[2], "Author, Doomed")
        self.assertEqual(row[3], "doomed-uuid-123")
        self.assertEqual(row[4], rel)
        self.assertEqual(row[5], 2.0)
        self.assertEqual(row[6], 1)
        self.assertEqual(row[7], "2020-05-01 00:00:00+00:00")
        self.assertEqual(row[8], "2021-06-01 12:00:00+00:00")
        # Links rebuilt; the fresh author row defaults sort to the display
        # name while the book's author_sort keeps the OPF's file-as.
        self.assertEqual(
            self._sql("SELECT name FROM authors WHERE id > 1"), [("Doomed Author",)]
        )
        self.assertEqual(self._sql("SELECT name FROM tags"), [("Doomed Tag",)])
        self.assertEqual(self._sql("SELECT name FROM publishers"), [("Doomed Pub",)])
        self.assertEqual(self._sql("SELECT name FROM series"), [("Doomed Series",)])
        self.assertEqual(self._sql("SELECT rating FROM ratings"), [(8,)])
        self.assertEqual(self._sql("SELECT lang_code FROM languages"), [("eng",)])
        self.assertEqual(
            self._sql("SELECT type, val FROM identifiers WHERE book = 3"),
            [("isbn", "9780123456789")],
        )
        self.assertEqual(
            self._sql("SELECT text FROM comments WHERE book = 3"),
            [("<p>Doomed comments.</p>",)],
        )
        # The format row and the files came home; the trash entry is gone.
        self.assertEqual(
            self._sql(
                "SELECT format, uncompressed_size, name FROM data WHERE book = 3"
            ),
            [("EPUB", 5, "The Doomed Title - Doomed Author")],
        )
        self.assertTrue(
            os.path.isfile(
                os.path.join(book_dir, "The Doomed Title - Doomed Author.epub")
            )
        )
        self.assertTrue(os.path.isfile(os.path.join(book_dir, "cover.jpg")))
        self.assertFalse(os.path.exists(trashed))
        # OPF resync queued (Calibre regenerates the sidecar) and the
        # restored format queued for FTS re-extraction.
        self.assertEqual(self._sql("SELECT book FROM metadata_dirtied"), [(3,)])
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            queued = sorted(fts.execute("SELECT book, format FROM dirtied_formats"))
        finally:
            fts.close()
        self.assertIn((3, "EPUB"), queued)

    def test_move_book_refuses_a_live_id_and_keeps_the_entry(self):
        _rel, book_dir = self._seed_book_dir(3)
        trashed = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        os.makedirs(os.path.dirname(trashed), exist_ok=True)
        shutil.move(book_dir, trashed)
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.move_book_from_trash(1)
        self.assertTrue(os.path.isdir(trashed))

    def test_move_book_missing_entry_and_missing_opf_raise(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.move_book_from_trash(9)  # no entry at all
        # An entry without the sidecar OPF cannot rebuild a row.
        entry = os.path.join(self.temp_dir, ".caltrash", "b", "9")
        os.makedirs(entry)
        with open(os.path.join(entry, "x.epub"), "w") as f:
            f.write("x")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.move_book_from_trash(9)
        self.assertEqual(self._sql("SELECT COUNT(*) FROM books WHERE id = 9"), [(0,)])

    # ------------------------------------------------------------------
    # Issue #17: real Calibre sidecars qualify the creator role in the
    # OPF namespace (opf:role="edt"); reading only the bare attribute
    # defaulted every creator to "aut" and promoted editors and
    # translators to authors on restore.
    # ------------------------------------------------------------------

    _NAMESPACED_OPF = (
        "<?xml version='1.0' encoding='utf-8'?>\n"
        '<package xmlns="http://www.idpf.org/2007/opf"'
        ' unique-identifier="uuid_id" version="2.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:opf="http://www.idpf.org/2007/opf">\n'
        "    <dc:title>Role Test</dc:title>\n"
        '    <dc:creator opf:role="aut">Real Author</dc:creator>\n'
        '    <dc:creator opf:role="edt">Some Editor</dc:creator>\n'
        '    <dc:creator opf:role="trl">Some Translator</dc:creator>\n'
        '    <dc:identifier opf:scheme="UUID">role-test-uuid</dc:identifier>\n'
        "  </metadata>\n"
        "</package>"
    )

    def test_read_trash_opf_namespaced_creator_roles(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "metadata.opf")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._NAMESPACED_OPF)
            parsed = _read_trash_opf(path)
        self.assertEqual(parsed["authors"], ["Real Author"])
        self.assertEqual(parsed["uuid"], "role-test-uuid")

    def test_read_trash_opf_bare_roles_still_parse(self):
        # The unprefixed spellings keep working for bare fixtures.
        bare = self._NAMESPACED_OPF.replace('opf:role="', 'role="').replace(
            'opf:scheme="', 'scheme="'
        )
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "metadata.opf")
            with open(path, "w", encoding="utf-8") as f:
                f.write(bare)
            parsed = _read_trash_opf(path)
        self.assertEqual(parsed["authors"], ["Real Author"])

    def test_restore_reads_namespaced_creator_roles(self):
        rel, _book_dir = self._seed_book_dir(3)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO books (id, title, series_index, author_sort, path) "
                "VALUES (3, 'Role Test', 1.0, 'Author, Real', ?)",
                (rel,),
            )
            wdb.conn.commit()  # the raw INSERT opened an implicit transaction
            wdb.set_authors(3, ["Real Author"])
            wdb.remove_book(3, delete_files="trash")
        # Overwrite the sidecar with the real Calibre shape (namespaced
        # roles, one editor and one translator along for the ride).
        opf_path = os.path.join(self.temp_dir, ".caltrash", "b", "3", "metadata.opf")
        with open(opf_path, "w", encoding="utf-8") as f:
            f.write(self._NAMESPACED_OPF)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(3)
        # Only the aut creator becomes an author row.
        self.assertEqual(
            self._sql("SELECT name FROM authors WHERE id > 1"),
            [("Real Author",)],
        )

    def test_restore_with_piped_creator_lands_at_committed_path(self):
        # Issue #16, path C: a piped OPF creator makes set_authors'
        # display normalization re-lay books.path; the restore's
        # directory move must land at the committed path, not the
        # pre-setter raw-creator guess.
        rel, _book_dir = self._seed_book_dir(3)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO books (id, title, series_index, author_sort, path) "
                "VALUES (3, 'Pipe Test', 1.0, 'Leckie, Ann', ?)",
                (rel,),
            )
            wdb.conn.commit()  # the raw INSERT opened an implicit transaction
            wdb.set_authors(3, ["Leckie, Ann"])
            wdb.remove_book(3, delete_files="trash")
        opf_path = os.path.join(self.temp_dir, ".caltrash", "b", "3", "metadata.opf")
        with open(opf_path, "w", encoding="utf-8") as f:
            f.write(
                "<?xml version='1.0' encoding='utf-8'?>\n"
                '<package xmlns="http://www.idpf.org/2007/opf"'
                ' unique-identifier="uuid_id" version="2.0">\n'
                '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"'
                ' xmlns:opf="http://www.idpf.org/2007/opf">\n'
                "    <dc:title>Pipe Test</dc:title>\n"
                '    <dc:creator opf:role="aut">Leckie| Ann</dc:creator>\n'
                '    <dc:identifier opf:scheme="UUID">pipe-test-uuid</dc:identifier>\n'
                "  </metadata>\n"
                "</package>"
            )
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(3)
        final_path = self._sql("SELECT path FROM books WHERE id = 3")[0][0]
        # The committed path is the display form (set_authors normalized
        # the pipe); the directory sits exactly there.
        self.assertEqual(final_path, "Leckie, Ann/Pipe Test (3)")
        self.assertTrue(os.path.isdir(os.path.join(self.temp_dir, final_path)))
        self.assertFalse(
            os.path.exists(os.path.join(self.temp_dir, "Leckie| Ann", "Pipe Test (3)"))
        )

    def test_move_back_retry_skips_consumed_source(self):
        # Issue #16 review: the restore's move re-runs on a retried flush
        # (a stale queue survives a failed flush by design), and without a
        # source guard the retry rmtree'd the restored, committed book's
        # directory -- data loss one flush failure away.
        rel, book_dir = self._seed_book_dir(3)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO books (id, title, series_index, author_sort, path) "
                "VALUES (3, 'Retry Test', 1.0, 'Author, Real', ?)",
                (rel,),
            )
            wdb.conn.commit()  # the raw INSERT opened an implicit transaction
            wdb.set_authors(3, ["Real Author"])
            book_dir = wdb._book_dir_path(3)
            wdb.remove_book(3, delete_files="trash")
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(OSError), wdb.batch():
            wdb.move_book_from_trash(3)

            def boom():
                raise OSError("transient")

            wdb._pending_post_commit.append(("fs_op", boom))
        # The exit flush ran the restore's move and retained the failing entry.
        trash_dir = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        self.assertFalse(os.path.isdir(trash_dir))  # moved out
        self.assertTrue(os.path.isdir(book_dir))  # and landed
        # The retry leaves the restored directory intact.
        with self.assertRaises(OSError):
            wdb._flush_pending_post_commit()
        self.assertTrue(os.path.isdir(book_dir))
        wdb._pending_post_commit.clear()
        wdb.close()

    def test_move_book_inside_failed_batch_rolls_back(self):
        _rel, book_dir = self._seed_book_dir(3)
        trashed = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        os.makedirs(os.path.dirname(trashed), exist_ok=True)
        shutil.move(book_dir, trashed)
        with (
            self.assertRaises(ValueError),
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
        ):
            wdb.move_book_from_trash(3)
            wdb.remove_book(999)  # fails the pass
        self.assertEqual(self._sql("SELECT id FROM books"), [(1,)])
        self.assertTrue(os.path.isdir(trashed))

    def test_move_format_from_trash_round_trip(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) "
            "VALUES (1, 'MOBI', 3, 'Keeper - Alive Author')"
        )
        conn.commit()
        conn.close()
        entry = os.path.join(self.temp_dir, ".caltrash", "f", "1")
        os.makedirs(entry)
        with open(os.path.join(entry, "epub"), "w") as f:
            f.write("xxxxxxxxx")  # 9 bytes
        with open(os.path.join(entry, "metadata.json"), "w") as f:
            f.write("{}")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.move_format_from_trash(1, "epub"))
        # The row uses the book's surviving stem; the file sits beside the
        # MOBI; the entry (only metadata.json left) is cleaned up.
        self.assertEqual(
            self._sql(
                "SELECT format, uncompressed_size, name FROM data "
                "WHERE book = 1 AND format = 'EPUB'"
            ),
            [("EPUB", 9, "Keeper - Alive Author")],
        )
        self.assertTrue(
            os.path.isfile(
                os.path.join(
                    self.temp_dir, "Keeper, A (1)", "Keeper - Alive Author.epub"
                )
            )
        )
        self.assertFalse(os.path.exists(entry))

    def test_restoring_one_legacy_format_keeps_the_other_format_in_trash(self):
        from pathlib import Path

        trash = Path(self.temp_dir) / ".caltrash/f/1"
        trash.mkdir(parents=True)
        (trash / "epub").write_bytes(b"restored")
        (trash / "pdf").write_bytes(b"keep")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.move_format_from_trash(1, "epub"))
        self.assertFalse((trash / "epub").exists())
        self.assertEqual((trash / "pdf").read_bytes(), b"keep")

    def test_move_format_from_trash_missing_targets_raise(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.move_format_from_trash(99, "epub")  # unknown book
            with self.assertRaises(ValueError):
                wdb.move_format_from_trash(1, "epub")  # no trash entry

    def test_copy_verbs_leave_the_database_alone(self):
        _rel, book_dir = self._seed_book_dir(3)
        book_entry = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        os.makedirs(os.path.dirname(book_entry), exist_ok=True)
        shutil.move(book_dir, book_entry)
        entry = os.path.join(self.temp_dir, ".caltrash", "f", "3")
        os.makedirs(entry)
        with open(os.path.join(entry, "epub"), "w") as f:
            f.write("epubbytes")
        with WritableCalibreDB(self.db_path) as wdb:
            dest_fmt = wdb.copy_format_from_trash(
                3, "EPUB", os.path.join(self.temp_dir, "rescued.epub")
            )
            dest_book = wdb.copy_book_from_trash(
                3, os.path.join(self.temp_dir, "rescued-book")
            )
        self.assertTrue(os.path.isfile(dest_fmt))
        self.assertTrue(os.path.isfile(os.path.join(dest_book, "metadata.opf")))
        self.assertEqual(self._sql("SELECT COUNT(*) FROM data"), [(0,)])
        # Both entries are still in the trash.
        self.assertTrue(os.path.isdir(book_entry))
        self.assertTrue(os.path.isfile(os.path.join(entry, "epub")))

    def test_delete_trash_entry(self):
        entry = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        os.makedirs(entry)
        with open(os.path.join(entry, "x.epub"), "w") as f:
            f.write("x")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.delete_trash_entry(3, "b"))
            self.assertFalse(wdb.delete_trash_entry(3, "b"))  # already gone
            with self.assertRaises(ValueError):
                wdb.delete_trash_entry(3, "z")  # invalid category
        self.assertFalse(os.path.exists(entry))

    def test_trash_verbs_do_not_materialize_a_trash_tree(self):
        # The 1.20.1 LOW rule holds for the restore family too: a library
        # that never trashed gains no .caltrash directories.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertFalse(wdb.delete_trash_entry(1, "b"))
            with self.assertRaises(ValueError):
                wdb.copy_book_from_trash(1, os.path.join(self.temp_dir, "x"))
        self.assertFalse(os.path.exists(os.path.join(self.temp_dir, ".caltrash")))


class TestAuthorSortNameAndLinkMap(_WriteSideFixture, unittest.TestCase):
    """set_author_sort_name and set_link_map: the link/sort column writers
    (1.25, Phase 17 item 14)."""

    def test_author_sort_name_recomputes_affected_books(self):
        with self._wdb() as wdb:
            affected = wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed")
        self.assertEqual(affected, 2)  # books 1 and 2 share the author
        self.assertEqual(
            self._sql2("SELECT sort FROM authors WHERE id=1"), [("Writer, Zed",)]
        )
        for book_id in (1, 2):
            self.assertEqual(
                self._sql2("SELECT author_sort FROM books WHERE id=?", (book_id,)),
                [("Writer, Zed",)],
            )

    def test_author_sort_name_resolves_nocase(self):
        with self._wdb() as wdb:
            self.assertEqual(wdb.set_author_sort_name("zed a. writer", "W, Z.A."), 2)

    def test_author_sort_name_honest_noop(self):
        # The docstring promised this from day one; the 1.25 body never
        # compared (it touched and queued every book of the author). The
        # 1.26 body honors it -- and the fixture's stored sort IS
        # 'Writer, Zed A.', so the very first call is the no-op.
        with self._wdb() as wdb:
            self.assertEqual(
                wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed A."), 0
            )
            self.assertEqual(
                self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)]
            )
            self.assertEqual(
                wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed"), 2
            )
            self.assertEqual(
                wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed"), 0
            )

    def test_author_sort_name_rejects_empty_and_unknown(self):
        with self._wdb() as wdb:
            with self.assertRaises(ValueError):
                wdb.set_author_sort_name("Zed A. Writer", "")
            with self.assertRaises(ValueError):
                wdb.set_author_sort_name("Ghost Author", "G, A")

    def test_author_sort_name_queues_opf_resync(self):
        with self._wdb() as wdb:
            wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed")
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_set_link_map_author(self):
        with self._wdb() as wdb:
            affected = wdb.set_link_map(
                "authors", {"Zed A. Writer": "https://example.com/zed"}
            )
        self.assertEqual(affected, 2)
        self.assertEqual(
            self._sql2("SELECT link FROM authors WHERE id=1"),
            [("https://example.com/zed",)],
        )

    def test_set_link_map_clears_with_none_and_skips_existing(self):
        with self._wdb() as wdb:
            wdb.set_link_map("authors", {"Zed A. Writer": "https://a"})
            wdb.conn.execute("DELETE FROM metadata_dirtied")
            wdb.conn.commit()
            self.assertEqual(wdb.set_link_map("authors", {"Zed A. Writer": None}), 2)
            self.assertEqual(self._sql2("SELECT link FROM authors WHERE id=1"), [("",)])
            self.assertEqual(
                self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
                [(1,), (2,)],
            )
            self.assertEqual(wdb.set_link_map("authors", {"Zed A. Writer": None}), 0)
            wdb.set_link_map(
                "authors",
                {"Zed A. Writer": "https://b"},
                only_set_if_no_existing_link=True,
            )
            self.assertEqual(
                self._sql2("SELECT link FROM authors WHERE id=1"), [("https://b",)]
            )
            wdb.set_link_map(
                "authors",
                {"Zed A. Writer": "https://c"},
                only_set_if_no_existing_link=True,
            )
            self.assertEqual(
                self._sql2("SELECT link FROM authors WHERE id=1"), [("https://b",)]
            )

    def test_clear_link_in_created_custom_column(self):
        with self._wdb() as wdb:
            cid = wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.set_custom_column(1, "shelf", "Top")
            wdb.set_link_map("#shelf", {"Top": "https://example.com/top"})
            wdb.conn.execute("DELETE FROM metadata_dirtied")
            wdb.conn.commit()
            self.assertEqual(wdb.set_link_map("#shelf", {"Top": None}), 1)
            self.assertEqual(wdb.set_link_map("#shelf", {"Top": None}), 0)
        self.assertEqual(self._sql2(f"SELECT link FROM custom_column_{cid}"), [("",)])
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_set_link_map_all_entity_kinds_and_honest_noop(self):
        with self._wdb() as wdb:
            wdb.add_tag(1, "Space")
            self.assertEqual(wdb.set_link_map("tags", {"Space": "https://t"}), 1)
            # Same link again: 0 books affected.
            self.assertEqual(wdb.set_link_map("tags", {"Space": "https://t"}), 0)

    def test_tag_link_and_removal_resolve_exact_case_before_fallback(self):
        with self._wdb() as wdb:
            wdb.add_tag(1, "Fiction")
            wdb.conn.execute("INSERT INTO tags (name) VALUES ('FICTION')")
            wdb.conn.execute(
                "INSERT INTO books_tags_link (book, tag) "
                "SELECT 2, id FROM tags WHERE name = 'FICTION'"
            )
            wdb.conn.commit()
            self.assertEqual(
                wdb.set_link_map("tags", {"FICTION": "https://example.com"}), 1
            )
            self.assertEqual(
                self._sql2("SELECT name, link FROM tags ORDER BY name"),
                [("FICTION", "https://example.com"), ("Fiction", "")],
            )
            self.assertTrue(wdb.remove_tag(2, "FICTION"))
            self.assertEqual(self._sql2("SELECT name FROM tags"), [("Fiction",)])
            self.assertEqual(wdb.remove_entity_everywhere("tags", "fiction"), 1)

    def test_set_link_map_unknown_value_and_kind_raise(self):
        with self._wdb() as wdb:
            with self.assertRaises(ValueError):
                wdb.set_link_map("authors", {"Ghost Author": "https://x"})
            with self.assertRaises(ValueError):
                wdb.set_link_map("languages", {"eng": "https://x"})

    def test_set_link_map_custom_column_values(self):
        # custom_column_3 (#audience) exists in the fixture schema with its
        # link column; seed one value linked to book 1.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO custom_column_3 (id, value) VALUES (1, 'YA')")
        conn.execute(
            "INSERT INTO books_custom_column_3_link (book, value) VALUES (1, 1)"
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            affected = wdb.set_link_map("#audience", {"YA": "https://gr/ya"})
        self.assertEqual(affected, 1)
        self.assertEqual(
            self._sql2("SELECT link FROM custom_column_3 WHERE id=1"),
            [("https://gr/ya",)],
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


class TestDataFiles(_WriteSideFixture, unittest.TestCase):
    """The data/ directory verbs: reads and the pure-filesystem writes
    (1.25, Phase 17 item 16)."""

    def _book_dir(self, book_id=1):
        path = os.path.join(self.temp_dir, f"Book ({book_id})")
        os.makedirs(path, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE books SET path = ? WHERE id = ?", (f"Book ({book_id})", book_id)
        )
        conn.commit()
        conn.close()
        return path

    def test_list_and_get_roundtrip(self):
        book_dir = self._book_dir()
        data = os.path.join(book_dir, "data", "sub")
        os.makedirs(data)
        with open(os.path.join(data, "notes.txt"), "wb") as f:
            f.write(b"hello data")
        with CalibreDB(self.db_path) as db:
            files = db.list_data_files(1)
            self.assertEqual([e["relpath"] for e in files], ["sub/notes.txt"])
            self.assertEqual(files[0]["size"], 10)
            self.assertEqual(db.get_data_file(1, "sub/notes.txt"), b"hello data")
            self.assertIsNone(db.get_data_file(1, "missing.txt"))
            self.assertEqual(db.list_data_files(2), [])  # no dir yet

    def test_unknown_book_and_empty_path(self):
        with CalibreDB(self.db_path) as db:
            with self.assertRaises(ValueError):
                db.list_data_files(999)
            self.assertEqual(db.list_data_files(1), [])

    def test_traversal_is_refused_on_both_sides(self):
        book_dir = self._book_dir()
        with open(os.path.join(book_dir, "secret.txt"), "w") as f:
            f.write("top secret")
        with CalibreDB(self.db_path) as db:
            with self.assertRaises(ValueError):
                db.get_data_file(1, "../secret.txt")
            with self.assertRaises(ValueError):
                db.get_data_file(1, "/etc/passwd")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.add_data_file(1, "../escape.txt", b"x")

    def test_add_bytes_and_source_path(self):
        self._book_dir()
        src = os.path.join(self.temp_dir, "src.bin")
        with open(src, "wb") as f:
            f.write(b"from disk")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.add_data_file(1, "docs/readme.txt", b"inline"), "docs/readme.txt"
            )
            self.assertEqual(wdb.add_data_file(1, "copy.bin", src), "copy.bin")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_data_file(1, "docs/readme.txt"), b"inline")
            self.assertEqual(db.get_data_file(1, "copy.bin"), b"from disk")

    def test_failed_source_copy_leaves_destination_intact(self):
        # Upstream 9.17's add_extra_file fix: writes go through a temp file
        # + atomic replace, so a failure part way cannot truncate an
        # existing file and no temp orphan survives.
        from pathlib import Path
        from unittest import mock

        self._book_dir()
        src = os.path.join(self.temp_dir, "src.bin")
        with open(src, "wb") as f:
            f.write(b"replacement")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.add_data_file(1, "a.txt", b"original"), "a.txt")
            data_file = next(Path(self.temp_dir).rglob("data/a.txt"))
            with (
                mock.patch(
                    "shutil.copyfileobj", side_effect=RuntimeError("mid-copy failure")
                ),
                self.assertRaises(RuntimeError),
            ):
                wdb.add_data_file(1, "a.txt", src, replace=True)
            self.assertEqual(data_file.read_bytes(), b"original")
            self.assertEqual(list(data_file.parent.glob("*.cquarry-tmp")), [])
            # The happy path still replaces, atomically.
            self.assertEqual(wdb.add_data_file(1, "a.txt", src, replace=True), "a.txt")
            self.assertEqual(data_file.read_bytes(), b"replacement")

    def test_add_conflict_semantics(self):
        self._book_dir()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_data_file(1, "file.txt", b"v1")
            self.assertIsNone(wdb.add_data_file(1, "file.txt", b"v2"))
            self.assertEqual(
                wdb.add_data_file(1, "file.txt", b"v2", replace=True), "file.txt"
            )
            conflict = wdb.add_data_file(1, "file.txt", b"v3", auto_rename=True)
            self.assertEqual(conflict, "merge conflict/file.txt")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_data_file(1, "file.txt"), b"v2")
            self.assertEqual(db.get_data_file(1, "merge conflict/file.txt"), b"v3")

    def test_rename_and_remove(self):
        self._book_dir()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_data_file(1, "old.txt", b"data")
            self.assertTrue(wdb.rename_data_file(1, "old.txt", "new/deep.txt"))
            self.assertFalse(wdb.rename_data_file(1, "old.txt", "again.txt"))
            out = wdb.remove_data_files(1, ["new/deep.txt", "ghost.txt"])
            self.assertIsNone(out["new/deep.txt"])
            self.assertIsInstance(out["ghost.txt"], FileNotFoundError)

    def test_writes_touch_no_rows(self):
        self._book_dir()
        before = self._sql2("SELECT id, title FROM books")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_data_file(1, "x.txt", b"x")
            wdb.remove_data_files(1, ["x.txt"])
        self.assertEqual(self._sql2("SELECT id, title FROM books"), before)
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])


class TestCopyBookFromLibrary(unittest.TestCase):
    """copy_book_from_library: the blessed cross-library copy (1.25,
    Phase 17 item 17), modeled on upstream copy_one_book."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.src_path = os.path.join(self.temp_dir, "src", "metadata.db")
        self.dest_path = os.path.join(self.temp_dir, "dest", "metadata.db")
        os.makedirs(os.path.dirname(self.src_path))
        os.makedirs(os.path.dirname(self.dest_path))
        # The destination starts as an empty library (same DDL, no rows,
        # plus the insert trigger add_book's creation path relies on).
        dest_conn = sqlite3.connect(self.dest_path)
        dest_conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
            CREATE TRIGGER books_insert_trg AFTER INSERT ON books
            BEGIN
                UPDATE books SET sort = title_sort(NEW.title),
                    last_modified = uuid4() WHERE id = NEW.id;
            END;
            """
        )
        dest_conn.commit()
        dest_conn.close()
        # Source: a fully-dressed book with real format and cover files.
        conn = sqlite3.connect(self.src_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
            INSERT INTO books (id, title, sort, author_sort, timestamp, pubdate,
                series_index, path, has_cover) VALUES
                (1, 'Ancillary Justice', 'Ancillary Justice', 'Leckie, Ann & Writer, Zed',
                 '2020-05-01 00:00:00+00:00', '2013-10-01 00:00:00+00:00', 2.0,
                 'Leckie, Ann/Ancillary Justice (1)', 1);
            INSERT INTO authors VALUES (1, 'Ann Leckie', 'Leckie, Ann', ''), (2, 'Zed A. Writer', 'Writer, Zed', '');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (1, 2);
            INSERT INTO tags VALUES (1, 'SciFi'), (2, 'Award');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (1, 2);
            INSERT INTO series (id, name, sort) VALUES (1, 'Imperial Radch', 'Imperial Radch');
            INSERT INTO books_series_link (book, series) VALUES (1, 1);
            INSERT INTO publishers (id, name, sort) VALUES (1, 'Orbit', 'Orbit');
            INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1);
            INSERT INTO ratings VALUES (1, 8);
            INSERT INTO books_ratings_link (book, rating) VALUES (1, 1);
            INSERT INTO languages VALUES (1, 'eng');
            INSERT INTO books_languages_link (book, lang_code, item_order) VALUES (1, 1, 0);
            INSERT INTO comments (book, text) VALUES (1, '<p>A mind-ship novel</p>');
            INSERT INTO data (book, format, uncompressed_size, name) VALUES (1, 'EPUB', 11, 'Ancillary Justice - Leckie, Ann');
            INSERT INTO identifiers (book, type, val) VALUES (1, 'isbn', '9781590178884');
            """
        )
        conn.commit()
        conn.close()
        book_dir = os.path.join(
            self.temp_dir, "src", "Leckie, Ann", "Ancillary Justice (1)"
        )
        os.makedirs(book_dir)
        with open(
            os.path.join(book_dir, "Ancillary Justice - Leckie, Ann.epub"), "wb"
        ) as f:
            f.write(b"EPUB-BYTES!")
        with open(os.path.join(book_dir, "cover.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff\xe0jpegdata")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _dest_counts(self):
        conn = sqlite3.connect(self.dest_path)
        try:
            return (
                conn.execute("SELECT COUNT(*) FROM books").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM authors").fetchone()[0],
            )
        finally:
            conn.close()

    def test_copy_preserves_literal_title_and_author_sort_equal_to_display(self):
        with contextlib.closing(sqlite3.connect(self.src_path)) as conn, conn:
            conn.execute("UPDATE books SET title = 'The Book', sort = 'The Book'")
            conn.execute("UPDATE authors SET sort = name WHERE id = 1")
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            new_id = dest.copy_book_from_library(src, 1)
        with CalibreDB(self.dest_path) as db:
            row = db.get_book(new_id)
            self.assertEqual(row["title_sort"], "The Book")
            self.assertEqual(row["author_sorts"][0], "Ann Leckie")

    def test_add_book_preview_uses_the_stored_identifier_values(self):
        with WritableCalibreDB(self.dest_path) as wdb:
            preview = wdb.add_book(
                "Book", ["Author"], identifiers={"is:bn": "1,2"}, dry_run=True
            )
            self.assertEqual(preview["identifiers"], {"isbn": "1|2"})
            for identifiers in ({"k": None}, {":,": "123"}):
                with (
                    self.subTest(identifiers=identifiers),
                    self.assertRaises(ValueError),
                ):
                    wdb.add_book(
                        "Book", ["Author"], identifiers=identifiers, dry_run=True
                    )

    def test_builtin_link_map_without_custom_columns(self):
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            dest.copy_book_from_library(src, 1)
            self.assertEqual(
                dest.set_link_map("authors", {"Ann Leckie": "https://example.org"}), 1
            )

    def test_copy_carries_every_core_field(self):
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            new_id = dest.copy_book_from_library(src, 1)
        with CalibreDB(self.dest_path) as check:
            row = check.get_book(new_id, include_comments=True)
            self.assertEqual(row["title"], "Ancillary Justice")
            self.assertEqual(row["title_sort"], "Ancillary Justice")
            self.assertEqual(row["authors"], ["Ann Leckie", "Zed A. Writer"])
            self.assertEqual(row["author_sorts"], ["Leckie, Ann", "Writer, Zed"])
            self.assertEqual(row["author_sort"], "Leckie, Ann & Writer, Zed")
            # Tag ORDER is link-id order per library, not part of the copy
            # contract; the set is what carries over.
            self.assertEqual(sorted(row["tags"]), ["Award", "SciFi"])
            self.assertEqual(row["series"], "Imperial Radch")
            self.assertEqual(row["series_index"], 2.0)
            self.assertEqual(row["publisher"], "Orbit")
            self.assertEqual(row["rating"], 8)
            self.assertEqual(row["languages"], ["eng"])
            self.assertEqual(row["identifiers"], {"isbn": "9781590178884"})
            self.assertEqual(row["comments"], "<p>A mind-ship novel</p>")
            self.assertTrue(row["pubdate"].startswith("2013-10-01"))
            self.assertTrue(row["timestamp"].startswith("2020-05-01"))
            self.assertTrue(row["has_cover"])
            fmts = check.get_formats(new_id)
            self.assertIn("EPUB", fmts)
            self.assertEqual(fmts["EPUB"]["size_bytes"], 11)
        dest_dir = os.path.dirname(self.dest_path)
        copied = os.path.join(dest_dir, row["path"], "cover.jpg")
        with open(copied, "rb") as f:
            self.assertEqual(f.read(), b"\xff\xd8\xff\xe0jpegdata")

    def test_copy_of_legacy_png_only_source_carries_no_cover(self):
        # Issue #10: the source cover reads cover.jpg-only (upstream's
        # COVER_FILE_NAME read), so a legacy png-only source book -- written
        # by pre-1.28.3 set_cover -- copies WITHOUT a cover instead of
        # carrying bytes Calibre could never display. Heal the source first
        # when the art should ride along.
        book_dir = os.path.join(
            self.temp_dir, "src", "Leckie, Ann", "Ancillary Justice (1)"
        )
        os.unlink(os.path.join(book_dir, "cover.jpg"))
        with open(os.path.join(book_dir, "cover.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nlegacy")
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            new_id = dest.copy_book_from_library(src, 1)
        with CalibreDB(self.dest_path) as check:
            row = check.get_book(new_id)
            self.assertFalse(row["has_cover"])
            self.assertIsNone(check.get_cover_path(new_id))
        self.assertFalse(
            os.path.exists(
                os.path.join(os.path.dirname(self.dest_path), row["path"], "cover.png")
            )
        )

    def test_missing_format_file_rolls_everything_back(self):
        conn = sqlite3.connect(self.src_path)
        conn.execute("UPDATE data SET name = 'vanished'")
        conn.commit()
        conn.close()
        with (
            CalibreDB(self.src_path) as src,
            WritableCalibreDB(self.dest_path) as dest,
            self.assertRaises(FileNotFoundError),
        ):
            dest.copy_book_from_library(src, 1)
        self.assertEqual(self._dest_counts(), (0, 0))

    def test_unknown_source_book_raises(self):
        with (
            CalibreDB(self.src_path) as src,
            WritableCalibreDB(self.dest_path) as dest,
            self.assertRaises(ValueError),
        ):
            dest.copy_book_from_library(src, 999)

    def test_preserve_timestamp_false_leaves_now(self):
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            new_id = dest.copy_book_from_library(src, 1, preserve_timestamp=False)
        with CalibreDB(self.dest_path) as check:
            row = check.get_book(new_id)
            self.assertFalse(row["timestamp"].startswith("2020-05-01"))


class TestBlobWriters(unittest.TestCase):
    """set_plugin_data / set_conversion_options / set_book_storage: the
    opaque-blob passthrough writers (1.25, Phase 17 item 18), plus the copy
    primitive's new conversion-option carriage."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            INSERT INTO books (id, title) VALUES (1, 'One'), (2, 'Two');
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE books_plugin_data (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, name TEXT NOT NULL, val TEXT NOT NULL,
                UNIQUE(book, name));
            CREATE TABLE conversion_options (id INTEGER PRIMARY KEY,
                format TEXT NOT NULL COLLATE NOCASE, book INTEGER,
                data BLOB NOT NULL, UNIQUE(format, book));
            CREATE TABLE book_storage (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                user_type TEXT NOT NULL, user TEXT NOT NULL,
                timestamp REAL NOT NULL, data TEXT NOT NULL DEFAULT '{}',
                UNIQUE(book, format, user_type, user));
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _sql(self, query, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query, params).fetchall()]
        finally:
            conn.close()

    def test_plugin_data_str_verbatim_json_serialized_and_delete(self):
        # 1.26: every payload json.dumps's like upstream's writer -- a
        # verbatim plain string was unreadable to upstream's json.loads
        # reader (it needs quoted JSON strings).
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_plugin_data(1, "wordcount", "5123"))
            self.assertTrue(wdb.set_plugin_data(1, "metrics", {"a": 1}))
            self.assertEqual(
                self._sql("SELECT val FROM books_plugin_data WHERE name='wordcount'"),
                [('"5123"',)],
            )
            self.assertEqual(
                json.loads(
                    self._sql("SELECT val FROM books_plugin_data WHERE name='metrics'")[
                        0
                    ][0]
                ),
                {"a": 1},
            )
            self.assertTrue(wdb.set_plugin_data(1, "wordcount", None))
            self.assertFalse(wdb.set_plugin_data(1, "wordcount", None))
            self.assertEqual(
                self._sql("SELECT COUNT(*) FROM books_plugin_data"), [(1,)]
            )

    def test_plugin_data_name_and_schema_guards(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.set_plugin_data(1, "  ", "x")
            with self.assertRaises(ValueError):
                wdb.set_plugin_data(999, "name", "x")

    def test_conversion_options_passthrough_and_delete(self):
        # 1.26: fresh payloads store inside upstream's protocol-2 BINSTRING
        # frame, so Calibre's unpickling reader can decode them.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_conversion_options(1, b"recipe-bytes"))
            self.assertTrue(wdb.set_conversion_options(1, "text payload", fmt="mobi"))
            rows = self._sql(
                "SELECT format, data FROM conversion_options ORDER BY format"
            )
            self.assertEqual(rows[0][0], "MOBI")  # NOCASE lookup, stored spelling ours
            frame = rows[1][1]
            self.assertTrue(frame.startswith(b"\x80\x02T"))
            self.assertEqual(int.from_bytes(frame[3:7], "little"), 12)
            self.assertEqual(frame[7:-1], b"recipe-bytes")  # 3 magic + 4 length
            self.assertEqual(frame[-1:], b".")
            self.assertTrue(wdb.set_conversion_options(1, None, fmt="mobi"))
            self.assertFalse(wdb.set_conversion_options(1, None, fmt="mobi"))
            self.assertEqual(
                self._sql("SELECT COUNT(*) FROM conversion_options"), [(1,)]
            )

    def test_book_storage_stores_the_bare_map_and_clears(self):
        # Upstream's column contract (the 1.25 shape bug, fixed): the data
        # column is ONLY the str->str payload map, JSON-encoded; the
        # timestamp lives in its own REAL column. The 1.25 wrapped
        # {"timestamp", "data"} into the column and Calibre's reader
        # silently dropped every such row.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_book_storage(1, "epub", {"position": "0.42"}))
            row = self._sql(
                "SELECT format, user_type, user, timestamp, data FROM book_storage"
            )[0]
            self.assertEqual(row[0], "EPUB")
            self.assertEqual((row[1], row[2]), ("local", "viewer"))
            self.assertIsInstance(row[3], float)
            self.assertEqual(json.loads(row[4]), {"position": "0.42"})
            self.assertTrue(wdb.set_book_storage(1, "EPUB", None))
            self.assertFalse(wdb.set_book_storage(1, "EPUB", None))

    def test_book_storage_limit_counts_code_units_like_upstream(self):
        # Issue #34.2: upstream book_storage_size sums the UTF-16 code
        # units of keys and values -- the old check encoded the whole JSON
        # as utf-16-le, counting syntax punctuation and 2 bytes per BMP
        # character, and rejected valid payloads past ~512 KiB of
        # content. ~600 KiB of plain-ASCII content is accepted now (it
        # encoded to >1 MiB before) and an over-cap payload still raises.
        big_value = "x" * (600 * 1024)
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_book_storage(1, "EPUB", {"position": big_value}))
            oversized = {"position": "y" * (1024 * 1024 + 1)}
            with self.assertRaises(ValueError):
                wdb.set_book_storage(1, "MOBI", oversized)

    def test_book_storage_non_string_values_raise(self):
        # Upstream validate_book_storage: keys AND values must be str. The
        # 1.25 test used a float value, which upstream's reader rejects.
        # Both cases raise ValueError: upstream's InvalidBookStorage (a
        # ValueError subclass) does not distinguish them.
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.set_book_storage(1, "EPUB", {"position": 0.42})
            with self.assertRaises(ValueError):
                wdb.set_book_storage(1, "EPUB", {1: "x"})

    def test_book_storage_repairs_a_nonnumeric_timestamp(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_book_storage(1, "EPUB", {"v": "old"})
            with wdb.conn:
                wdb.conn.execute("UPDATE book_storage SET timestamp = 'unknown'")
            self.assertTrue(wdb.set_book_storage(1, "EPUB", {"v": "new"}))
            self.assertEqual(
                json.loads(self._sql("SELECT data FROM book_storage")[0][0]),
                {"v": "new"},
            )

    def test_missing_conversion_options_table_is_an_absent_payload(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute("DROP TABLE conversion_options")
            self.assertIsNone(wdb.conversion_options_payload(1))

    def test_prefs_backup_replace_failure_preserves_previous_file(self):
        from pathlib import Path
        from unittest.mock import patch

        backup = Path(self.db_path).with_name("metadata_db_prefs_backup.json")
        backup.write_bytes(b"previous backup")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("CREATE TABLE preferences (key TEXT, val TEXT)")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch(
                "os.replace",
                side_effect=OSError("replace failed"),
            ),
            self.assertRaisesRegex(OSError, "replace failed"),
        ):
            wdb.write_metadata_db_prefs_backup()
        self.assertEqual(backup.read_bytes(), b"previous backup")
        self.assertEqual(list(backup.parent.glob(".cquarry-*")), [])

    def test_book_storage_newer_entry_wins(self):
        # Upstream's guard: an older entry never overwrites a newer one.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_book_storage(1, "EPUB", {"v": "new"}))
            # Force an older timestamp into the row, then replay an old write.
            conn = sqlite3.connect(self.db_path)
            conn.execute("UPDATE book_storage SET timestamp = ?", (time.time() + 3600,))
            conn.commit()
            conn.close()
            self.assertFalse(wdb.set_book_storage(1, "EPUB", {"v": "old"}))
            row = self._sql("SELECT data FROM book_storage")[0]
            self.assertEqual(json.loads(row[0]), {"v": "new"})

    def test_book_storage_non_dict_raises(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.set_book_storage(1, "EPUB", ["not", "a", "dict"])

    def test_missing_tables_raise(self):
        path2 = os.path.join(self.temp_dir, "old.db")
        conn = sqlite3.connect(path2)
        conn.executescript(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " timestamp TEXT, last_modified TEXT, path TEXT);"
            "INSERT INTO books (id, title) VALUES (1, 'Old');"
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(path2) as wdb:
            with self.assertRaises(ValueError):
                wdb.set_plugin_data(1, "n", "v")
            with self.assertRaises(ValueError):
                wdb.set_conversion_options(1, b"x")
            with self.assertRaises(ValueError):
                wdb.set_book_storage(1, "EPUB", {})

    def test_copy_carries_conversion_options(self):
        src_path = os.path.join(self.temp_dir, "src.db")
        conn = sqlite3.connect(src_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
            CREATE TABLE conversion_options (id INTEGER PRIMARY KEY,
                format TEXT NOT NULL COLLATE NOCASE, book INTEGER,
                data BLOB NOT NULL, UNIQUE(format, book));
            INSERT INTO books (id, title, sort, path, has_cover) VALUES (1, 'One', 'One', '', 0);
            """
        )
        conn.execute(
            "INSERT INTO conversion_options (book, format, data) VALUES (?, ?, ?)",
            (1, "PIPE", b"recipe"),
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_plugin_data(1, "wordcount", "10")
        with CalibreDB(src_path) as src, WritableCalibreDB(self.db_path) as dest:
            new_id = dest.copy_book_from_library(src, 1)
        # The destination stores the framed shape (upstream's column
        # contract): the source's framed blob is unwrapped and re-framed.
        dest_blob = self._sql(
            "SELECT data FROM conversion_options WHERE book=?", (new_id,)
        )[0][0]
        self.assertTrue(dest_blob.startswith(b"\x80\x02T"))
        self.assertEqual(dest_blob[7:-1], b"recipe")
        # The source book's plugin data does NOT follow (upstream's copy doesn't).
        self.assertEqual(self._sql("SELECT book FROM books_plugin_data"), [(1,)])


class TestCustomSeriesIndex(unittest.TestCase):
    """The custom-series index writer + the fresh-assignment seed
    (1.26, Phase 17's D2)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            INSERT INTO books (id, title) VALUES (1, 'One'), (2, 'Two');
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT UNIQUE,
                name TEXT, datatype TEXT, editable BOOL DEFAULT 1,
                display TEXT DEFAULT '{}', is_multiple BOOL DEFAULT 0,
                normalized BOOL DEFAULT 0);
            INSERT INTO custom_columns VALUES (1,'sag','Saga','series',1,'{}',0,1);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT UNIQUE, link TEXT DEFAULT '');
            CREATE TABLE books_custom_column_1_link (book INTEGER, value INTEGER, extra REAL, UNIQUE(book, value));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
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

    def test_fresh_assignment_seeds_extra_10(self):
        # Upstream seeds a fresh series assignment's extra at 1.0; the 1.25
        # writer left it NULL, making #sag_index permanently unreadable.
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_custom_column(1, "#sag", "Saga")
        extra = self._sql("SELECT extra FROM books_custom_column_1_link")[0][0]
        self.assertEqual(extra, 1.0)

    def test_set_custom_series_index_updates_and_noops(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_custom_column(1, "#sag", "Saga")
            self.assertTrue(wdb.set_custom_series_index(1, "#sag", 3.5))
            self.assertFalse(wdb.set_custom_series_index(1, "#sag", 3.5))
            self.assertEqual(
                self._sql("SELECT extra FROM books_custom_column_1_link"),
                [(3.5,)],
            )
            # None writes the schema's no-index value 1.0.
            self.assertTrue(wdb.set_custom_series_index(1, "#sag", None))
            self.assertEqual(
                self._sql("SELECT extra FROM books_custom_column_1_link"),
                [(1.0,)],
            )

    def test_unassigned_book_and_non_series_raise(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.set_custom_series_index(2, "#sag", 2.0)
            with self.assertRaises(ValueError):
                wdb.set_custom_series_index(1, "title", 2.0)


class TestAuthorCreationParity(unittest.TestCase):
    """New author rows follow upstream's creation path (1.26, D5): the
    name stores comma-as-pipe and the sort is author_to_author_sort's
    flip -- the pre-1.26 verbatim defaults rested on the wrong claim
    that upstream's flip runs only on GUI edits."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        _make_simple_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)  # the insert trigger calls title_sort/uuid4
        conn.executescript(
            """
            ALTER TABLE books ADD COLUMN author_sort TEXT;
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            INSERT INTO books (id, title, sort) VALUES (1, 'Target', 'Target');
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

    def test_new_comma_author_stores_piped_name_and_flipped_sort(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Leckie| Ann", "Leckie, Ann")],
        )
        # The book-level author_sort joins the stored sort keys.
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Leckie, Ann",)],
        )

    def test_existing_rows_keep_their_sorts(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'Hand Tuned', 'Custom, Sort')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Hand Tuned"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Hand Tuned", "Custom, Sort")],
        )

    def test_plain_names_are_unchanged(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Ann Leckie"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Ann Leckie", "Leckie, Ann")],
        )

    def test_three_token_new_author_spaces_the_given_names(self):
        # Issue #11: the flip's assembly comma-joined every token
        # ("Egremont, Carlton, III"); upstream writes the comma after the
        # surname only and spaces the given names behind it.
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Carlton Egremont III"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Carlton Egremont III", "Egremont, Carlton III")],
        )
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Egremont, Carlton III",)],
        )

    def test_comma_name_reuses_existing_piped_row(self):
        # Issue #5: the pipe-import artifact exists as the create path
        # stores names; the comma display form must resolve to it instead
        # of colliding with it at INSERT.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Leckie, Ann')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT id, name, sort FROM authors"),
            [(1, "Leckie| Ann", "Leckie, Ann")],
        )
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [(1,)],
        )
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Leckie, Ann",)],
        )

    def test_piped_reuse_keeps_hand_tuned_sort(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Hand Tuned, Sort')"
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Leckie| Ann", "Hand Tuned, Sort")],
        )
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Hand Tuned, Sort",)],
        )

    def test_same_display_name_does_not_rewrite_piped_author(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with wdb.conn:
                wdb.conn.execute(
                    "INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Leckie, Ann')"
                )
            wdb.set_authors(1, ["Leckie, Ann"])
            self.assertEqual(
                wdb.rename_entity("authors", "Leckie, Ann", "Leckie, Ann"), 0
            )
        self.assertEqual(self._sql("SELECT name FROM authors"), [("Leckie| Ann",)])

    def test_piped_row_recases_to_display_form(self):
        # 1.28 (upstream change_case): a case-different display input
        # re-cases the shared row. Since 1.29.4 (issue #19) the stored
        # spelling follows Calibre's serialization invariant -- the
        # re-case UPDATE pipes the comma exactly like the INSERT path
        # and upstream's AuthorsTable write does -- so the all-caps
        # piped row converges to the display-cased PIPED spelling; the
        # row's sort is untouched either way.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'LECKIE| ANN', 'Leckie, Ann')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT id, name, sort FROM authors"),
            [(1, "Leckie| Ann", "Leckie, Ann")],
        )

    def test_comma_row_wins_over_piped_variant(self):
        # Both spellings exist (rename_entity leaves comma rows verbatim):
        # the raw-form match takes precedence and the piped row is left
        # untouched.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (1, 'Leckie, Ann', 'Leckie, Ann');
            INSERT INTO authors VALUES (2, 'Leckie| Ann', 'Leckie, Ann');
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [(1,)],
        )
        # The relink orphaned the piped variant; the standard prune takes it.
        self.assertEqual(
            self._sql("SELECT id, name FROM authors"), [(1, "Leckie, Ann")]
        )

    def test_set_author_sort_name_resolves_display_form(self):
        # 1.27: the comma spelling reaches a piped row (the 1.26.3-era trap).
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Wrong, Sort');
            INSERT INTO books_authors_link VALUES (1, 1, 1);
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.set_author_sort_name("Leckie, Ann", "Leckie, Ann")
        self.assertEqual(n, 1)
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Leckie| Ann", "Leckie, Ann")],
        )
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Leckie, Ann",)],
        )

    def test_remove_entity_resolves_display_form(self):
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)  # the books INSERT trigger calls title_sort/uuid4
        conn.executescript(
            """
            INSERT INTO authors VALUES
                (1, 'Leckie| Ann', 'Leckie, Ann'), (2, 'Solo', 'Solo');
            INSERT INTO books (id, title, sort, author_sort) VALUES
                (2, 'Second', 'Second', 'x');
            INSERT INTO books_authors_link VALUES (1, 1, 1), (2, 2, 2);
            INSERT INTO authors VALUES (3, 'Zed', 'Zed');
            INSERT INTO books_authors_link VALUES (3, 2, 3);
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.remove_entity_everywhere("authors", "Leckie, Ann")
        self.assertEqual(n, 1)
        self.assertEqual(self._sql("SELECT COUNT(*) FROM authors"), [(2,)])
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [],
        )
        # Book 1 has no remaining authors: author_sort joins to ''.
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"), [("",)]
        )

    def test_rename_entity_resolves_display_form_and_merges_piped_target(self):
        # Renaming a misspelled author to the comma display form of an
        # existing piped row MERGES into it (the survivor keeps its stored
        # piped name, exactly upstream's replace path).
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(
            """
            INSERT INTO authors VALUES
                (1, 'Leckie| Ann', 'Leckie, Ann'),
                (2, 'Leckie, Anne', 'Anne, Leckie');
            INSERT INTO books_authors_link VALUES (1, 1, 2);
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.rename_entity("authors", "Leckie, Anne", "Leckie, Ann")
        self.assertEqual(n, 1)
        self.assertEqual(
            self._sql("SELECT id, name FROM authors"), [(1, "Leckie| Ann")]
        )
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [(1,)],
        )
        # The merge recomputed the book's author_sort from the survivor.
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Leckie, Ann",)],
        )

    def test_rename_entity_resolves_piped_old_name(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Leckie, Ann')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.rename_entity("authors", "Leckie, Ann", "Ann Leckie")
        self.assertEqual(n, 0)  # book 1 has no links: renamed, nothing re-laid
        self.assertEqual(self._sql("SELECT name FROM authors"), [("Ann Leckie",)])

    def test_pipe_input_normalizes_and_reuses_comma_row(self):
        # 1.27: a pipe-bearing input is display-normalized first (upstream's
        # authors write adapter flips pipes to commas), so it reuses the
        # comma row instead of INSERTing a duplicate.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'Leckie, Ann', 'Leckie, Ann')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie| Ann"])
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [(1,)],
        )
        self.assertEqual(self._sql("SELECT COUNT(*) FROM authors"), [(1,)])

    def test_set_link_map_resolves_display_form(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT,
                is_multiple TEXT NOT NULL DEFAULT '', editable BOOL,
                display TEXT DEFAULT '{}', normalized BOOL NOT NULL DEFAULT 0,
                mark_for_delete BOOL NOT NULL DEFAULT 0
            );
            ALTER TABLE authors ADD COLUMN link TEXT DEFAULT '';
            INSERT INTO authors (id, name, sort, link) VALUES
                (1, 'Leckie| Ann', 'Leckie, Ann', '');
            INSERT INTO books_authors_link VALUES (1, 1, 1);
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.set_link_map("authors", {"Leckie, Ann": "https://example.com/ann"})
        self.assertEqual(n, 1)
        self.assertEqual(
            self._sql("SELECT link FROM authors WHERE id = 1"),
            [("https://example.com/ann",)],
        )


class TestCaseChangeParity(_WriteSideFixture, unittest.TestCase):
    """1.28 (issue #6): the name-taking setters re-case a shared entity row
    when the requested spelling differs only by case -- upstream's
    ``allow_case_change=True`` write default (``set_field`` ->
    ``get_db_id``/``change_case``, db/write.py), replacing the
    reuse-as-is shape spec §5 deviation 12 used to document. Every book
    linked to the renamed row is touched and queued for OPF resync; authors
    additionally recompute sorts and re-lay their books' on-disk layout."""

    def _seed_publisher(self, name: str = "Daw Books") -> None:
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO publishers VALUES (1, ?, 'Daw Books', '')", (name,))
        conn.execute("INSERT INTO books_publishers_link VALUES (1, 1, 1)")
        conn.execute("INSERT INTO books_publishers_link VALUES (2, 2, 1)")
        conn.commit()
        conn.close()

    def test_set_publisher_case_variant_recases_shared_row(self):
        # The issue's live scenario: DAW Books vs Daw Books.
        self._seed_publisher()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_publisher(1, "DAW Books"))
        self.assertEqual(
            self._sql2("SELECT id, name FROM publishers"), [(1, "DAW Books")]
        )
        self.assertEqual(
            self._sql2("SELECT book FROM books_publishers_link ORDER BY book"),
            [(1,), (2,)],
        )
        # Both books show the new spelling; both queue for OPF resync.
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_set_series_case_variant_recases_and_keeps_indexes(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO series VALUES (1, 'imperial radch', 'radch, imperial', '')"
        )
        conn.execute("INSERT INTO books_series_link VALUES (1, 1, 1)")
        conn.execute("INSERT INTO books_series_link VALUES (2, 2, 1)")
        conn.execute("UPDATE books SET series_index = 3.0 WHERE id = 1")
        conn.execute("UPDATE books SET series_index = 5.0 WHERE id = 2")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_series(1, "Imperial Radch"))
        self.assertEqual(
            self._sql2("SELECT id, name FROM series"), [(1, "Imperial Radch")]
        )
        # A re-case is an in-place rename: every index stays.
        self.assertEqual(
            self._sql2("SELECT id, series_index FROM books ORDER BY id"),
            [(1, 3.0), (2, 5.0)],
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_set_authors_case_variant_updates_stale_sorts_only(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE authors SET name = 'zed a. writer' WHERE id = 1")
        # Book 1 is the calling book (recomputes unconditionally); book 2's
        # stored sort is a stale all-caps variant of the recomputed one;
        # book 3's is hand-tuned beyond case and must survive the re-case.
        # The recompute flows from the row's stored sort ("Writer, Zed
        # A."), which the re-case deliberately does not rewrite.
        conn.execute("UPDATE books SET author_sort = 'WRITER, ZED A.' WHERE id = 2")
        conn.execute("UPDATE books SET path = 'zed a. writer/Other (2)' WHERE id = 2")
        conn.execute(
            "INSERT INTO books (id, title, sort, author_sort) "
            "VALUES (3, 'Third', 'Third', 'W., Zed')"
        )
        conn.execute("INSERT INTO books_authors_link VALUES (3, 3, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_authors(1, ["Zed A. Writer"]))
        self.assertEqual(
            self._sql2("SELECT id, name, sort FROM authors"),
            [(1, "Zed A. Writer", "Writer, Zed A.")],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 1"),
            [("Writer, Zed A.",)],
        )
        # The stale variant on the other book follows the re-case...
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 2"),
            [("Writer, Zed A.",)],
        )
        # ...its directory re-lays to the new spelling...
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 2"),
            [("Zed A. Writer/Other (2)",)],
        )
        # ...and the hand-tuned sort on book 3 survives untouched (upstream's
        # strcmp rule), though the book is still touched and queued.
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 3"),
            [("W., Zed",)],
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,), (3,)],
        )

    def test_add_tag_case_variant_recases_shared_row(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO tags VALUES (1, 'sci-fi', '')")
        conn.execute("INSERT INTO books_tags_link VALUES (1, 1, 1)")
        conn.execute("INSERT INTO books_tags_link VALUES (2, 2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.add_tag(1, "Sci-Fi"))
        self.assertEqual(self._sql2("SELECT id, name FROM tags"), [(1, "Sci-Fi")])
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM books_tags_link WHERE tag = 1"), [(2,)]
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_add_tag_case_variant_already_linked_returns_true(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO tags VALUES (1, 'sci-fi', '')")
        conn.execute("INSERT INTO books_tags_link VALUES (1, 1, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            # The link exists; the re-case is the change.
            self.assertTrue(wdb.add_tag(1, "Sci-Fi"))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(1,)])

    def test_remove_tag_case_variant_removes(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO tags VALUES (1, 'ROC', '')")
        conn.execute("INSERT INTO books_tags_link VALUES (1, 1, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.remove_tag(1, "roc"))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM tags"), [(0,)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(0,)])

    def test_set_custom_column_case_variant_recases_shared_value(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO custom_column_3 VALUES (1, 'ya', '')")
        conn.execute("INSERT INTO books_custom_column_3_link VALUES (1, 1)")
        conn.execute("INSERT INTO books_custom_column_3_link VALUES (2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "audience", ["YA"]))
        self.assertEqual(
            self._sql2("SELECT id, value FROM custom_column_3"), [(1, "YA")]
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_add_custom_column_values_case_variant_no_duplicate_link(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO custom_column_3 VALUES (1, 'ya', '')")
        conn.execute("INSERT INTO books_custom_column_3_link VALUES (1, 1)")
        conn.execute("INSERT INTO books_custom_column_3_link VALUES (2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            # The book already links the row under the old spelling: zero
            # links added, but the re-case still lands and touches everyone.
            self.assertEqual(wdb.add_custom_column_values(1, "audience", ["YA"]), 0)
        self.assertEqual(
            self._sql2("SELECT id, value FROM custom_column_3"), [(1, "YA")]
        )
        self.assertEqual(
            self._sql2("SELECT book FROM books_custom_column_3_link ORDER BY book"),
            [(1,), (2,)],
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_set_custom_column_case_variant_items_dedupe(self):
        # Within one call, case-variant items collapse to the first
        # spelling (upstream many_many's uniq(vals, kmap)); no UNIQUE fight.
        with self._wdb() as wdb:
            wdb.set_custom_column(1, "audience", ["ya", "YA", "YA"])
        self.assertEqual(self._sql2("SELECT value FROM custom_column_3"), [("ya",)])

    def test_language_codes_reuse_without_recasing(self):
        # Language codes are canonical spellings, not display names: an
        # odd-case stored row is reused as-is (upstream keys them exactly).
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO languages VALUES (1, 'ENG', '')")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_languages(1, ["eng"]))
        self.assertEqual(
            self._sql2("SELECT id, lang_code FROM languages"), [(1, "ENG")]
        )

    def test_batch_rollback_undoes_case_rename(self):
        self._seed_publisher()
        with self._wdb() as wdb, self.assertRaises(RuntimeError), wdb.batch():
            wdb.set_publisher(1, "DAW Books")
            raise RuntimeError("boom")
        self.assertEqual(
            self._sql2("SELECT id, name FROM publishers"), [(1, "Daw Books")]
        )
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])

    # ------------------------------------------------------------------
    # Issue #19: the resolver's NOCASE-first probe on tables holding
    # PRE-EXISTING case-variant rows (legacy fragmentation, binary
    # UNIQUE) picked the lower-id variant and the re-case UPDATE then
    # collided with the exact spelling's own row. The exact spelling
    # resolves first now, matching add_tag/_write_pattern_a.
    # ------------------------------------------------------------------

    def test_exact_spelling_resolves_among_case_duplicates_publisher(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO publishers (id, name, sort) VALUES (1, 'daw', 'daw')")
        conn.execute("INSERT INTO publishers (id, name, sort) VALUES (2, 'DAW', 'DAW')")
        # The old variant stays linked, so the orphan prune can't eat it:
        # both rows must survive the exact-spelling resolve untouched.
        conn.execute("INSERT INTO books_publishers_link VALUES (2, 2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_publisher(1, "DAW"))
        self.assertEqual(
            self._sql2("SELECT id, name FROM publishers ORDER BY id"),
            [(1, "daw"), (2, "DAW")],
        )
        self.assertEqual(
            self._sql2("SELECT publisher FROM books_publishers_link ORDER BY book"),
            [(2,), (1,)],
        )

    def test_exact_spelling_resolves_among_case_duplicates_series(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO series (id, name, sort) VALUES (1, 'daw', 'daw')")
        conn.execute("INSERT INTO series (id, name, sort) VALUES (2, 'DAW', 'DAW')")
        conn.execute("INSERT INTO books_series_link VALUES (2, 2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_series(1, "DAW"))
        self.assertEqual(
            self._sql2("SELECT id, name FROM series ORDER BY id"),
            [(1, "daw"), (2, "DAW")],
        )
        self.assertEqual(
            self._sql2("SELECT series FROM books_series_link ORDER BY book"),
            [(2,), (1,)],
        )

    def test_exact_spelling_resolves_among_case_duplicates_author(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (3, 'daw', 'daw', '');
            INSERT INTO authors VALUES (4, 'DAW', 'DAW', '');
            INSERT INTO books_authors_link VALUES (3, 2, 3)
            """
        )
        # Book 2 keeps the old variant linked, so the orphan prune cannot
        # eat it: both rows survive the exact-spelling resolve untouched.
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_authors(1, ["DAW"]))
        self.assertEqual(
            self._sql2("SELECT id, name FROM authors ORDER BY id"),
            [(1, "Zed A. Writer"), (3, "daw"), (4, "DAW")],
        )
        self.assertEqual(
            self._sql2("SELECT author FROM books_authors_link WHERE book = 1"),
            [(4,)],
        )

    def test_exact_across_spellings_wins_on_doubly_fragmented_table(self):
        # The review pass over issue #19: rows 'LECKIE, ANN' (the
        # rename_entity verbatim comma shape, case-variant) and
        # 'Leckie| Ann' (the requested spelling's piped create shape)
        # coexisting -- legacy/external SQL only, no cquarry verb
        # produces this. A per-candidate probe resolved the comma
        # variant's NOCASE hit and the piped re-case UPDATE then
        # collided with row 4's UNIQUE spelling; the exact piped row
        # must win resolution instead, with no re-case at all.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (3, 'LECKIE, ANN', 'Leckie, Ann', '');
            INSERT INTO authors VALUES (4, 'Leckie| Ann', 'Leckie, Ann', '');
            INSERT INTO books_authors_link VALUES (3, 2, 3)
            """
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_authors(1, ["Leckie, Ann"]))
        # The exact piped row (id 4) is the one linked; the case-variant
        # comma row (still linked through book 2) stays untouched.
        self.assertEqual(
            self._sql2("SELECT author FROM books_authors_link WHERE book = 1"),
            [(4,)],
        )
        self.assertEqual(
            self._sql2("SELECT id, name FROM authors ORDER BY id"),
            [(1, "Zed A. Writer"), (3, "LECKIE, ANN"), (4, "Leckie| Ann")],
        )


class TestPipedAuthorRoundTrip(unittest.TestCase):
    """add_book stores the piped create shape; every read API must answer
    the display (comma) spelling (issue #23). The write side is only the
    fixture generator here; the fixes live in the read paths."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(_ADD_BOOK_SCHEMA)
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_add_book_comma_author_round_trips(self):
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Round Trip", ["Leckie, Ann"])
            wdb.add_tag(bid, "SciFi")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search('authors:="Leckie, Ann"'), {bid})
            self.assertEqual(
                db.find_candidate_duplicates("Round Trip", ["Leckie, Ann"]),
                [{"id": bid, "matched_by": "title_author"}],
            )
            self.assertEqual(db.get_entity_book_ids("authors", "Leckie, Ann"), {bid})
            self.assertEqual(db.precedent_tags(["Leckie, Ann"]), ["SciFi"])
            # The hydrated rows keep the raw piped storage (compat contract).
            row = next(b for b in db.get_all_books() if b["id"] == bid)
            self.assertEqual(row["authors"], ["Leckie| Ann"])


_JPEG_1295 = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")

_BATCH3_SCHEMA = """
CREATE TABLE books (
    id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
    timestamp TEXT, pubdate TEXT, series_index REAL,
    has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT, last_modified TEXT
);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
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
"""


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
        conn.execute("INSERT INTO authors VALUES (1, 'Alice', 'alice')")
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
        from pathlib import Path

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
        conn.execute("INSERT INTO publishers VALUES (1, 'Same', 'Same')")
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

                wdb._pending_post_commit.append(("fs_op", boom))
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


class TestRelayoutCollision(unittest.TestCase):
    """Issue #27: renaming a book must never silently overwrite a distinct
    file that already occupies the new format stem. The relayout preserves
    the occupant beside the book under a marked collision name instead;
    case-only renames (samefile) still rename in place."""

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

    def _seed_epub(self, payload):
        src = os.path.join(self.temp_dir, "seed.epub")
        with open(src, "wb") as f:
            f.write(payload)
        return src

    def _book_dir(self, book_id):
        (rel,) = self._sql(f"SELECT path FROM books WHERE id = {book_id}")[0]
        return os.path.join(self.temp_dir, *rel.split("/"))

    def _collide(self, wdb):
        """One book 'Old Title' by Audit with a real EPUB, plus a distinct
        file planted at the post-rename stem inside its directory."""
        official = b"official original bytes"
        bid = wdb.add_book("Old Title", ["Audit"], formats=[self._seed_epub(official)])
        book_dir = self._book_dir(bid)
        planted = os.path.join(book_dir, "New Title - Audit.epub")
        with open(planted, "wb") as f:
            f.write(b"distinct occupant payload")
        return bid, book_dir, official

    def test_rename_preserves_a_distinct_occupant(self):
        wdb = WritableCalibreDB(self.db_path)
        bid, book_dir, official = self._collide(wdb)
        wdb.update_title(bid, "New Title")
        # The whole directory moved with the rename; the planted occupant
        # moved with it.
        new_dir = self._book_dir(bid)
        catalogued = os.path.join(new_dir, "New Title - Audit.epub")
        spared = os.path.join(new_dir, "New Title - Audit.collision-1.epub")
        # The catalogued row points at the new stem, whose file holds the
        # OFFICIAL bytes ...
        self.assertEqual(
            self._sql(
                f"SELECT b.path, d.name FROM data d JOIN books b ON b.id = d.book "
                f"WHERE d.book = {bid}"
            ),
            [(f"Audit/New Title ({bid})", "New Title - Audit")],
        )
        self.assertFalse(
            os.path.exists(os.path.join(book_dir, "Old Title - Audit.epub"))
        )
        with open(catalogued, "rb") as f:
            self.assertEqual(f.read(), official)
        # ... and the displaced occupant survives beside it, identified by
        # the marked collision name.
        self.assertTrue(os.path.isfile(spared))
        with open(spared, "rb") as f:
            self.assertEqual(f.read(), b"distinct occupant payload")
        wdb.close()

    def test_batched_rename_preserves_too(self):
        # The rename lands through the deferred flush at the batch commit;
        # the preserve runs there exactly the same.
        wdb = WritableCalibreDB(self.db_path)
        bid, _book_dir, official = self._collide(wdb)
        with wdb.batch():
            wdb.update_title(bid, "New Title")
        new_dir = self._book_dir(bid)
        spared = os.path.join(new_dir, "New Title - Audit.collision-1.epub")
        with open(os.path.join(new_dir, "New Title - Audit.epub"), "rb") as f:
            self.assertEqual(f.read(), official)
        self.assertTrue(os.path.isfile(spared))
        wdb.close()

    def test_chained_same_batch_rename_preserves_at_the_final_stem(self):
        # Two renames in one pass, with the distinct occupant planted at
        # the FINAL stem: only the last relayout collides, and the
        # preserve still runs at the flush.
        wdb = WritableCalibreDB(self.db_path)
        official = b"official original bytes"
        bid = wdb.add_book("Old Title", ["Audit"], formats=[self._seed_epub(official)])
        book_dir = self._book_dir(bid)
        planted = os.path.join(book_dir, "Second New - Audit.epub")
        with open(planted, "wb") as f:
            f.write(b"distinct occupant payload")
        with wdb.batch():
            wdb.update_title(bid, "First New")
            wdb.update_title(bid, "Second New")
        new_dir = self._book_dir(bid)
        spared = os.path.join(new_dir, "Second New - Audit.collision-1.epub")
        self.assertEqual(
            self._sql(f"SELECT name FROM data WHERE book = {bid}"),
            [("Second New - Audit",)],
        )
        with open(os.path.join(new_dir, "Second New - Audit.epub"), "rb") as f:
            self.assertEqual(f.read(), official)
        self.assertTrue(os.path.isfile(spared))
        with open(spared, "rb") as f:
            self.assertEqual(f.read(), b"distinct occupant payload")
        wdb.close()

    def test_case_only_rename_still_renames_in_place(self):
        wdb = WritableCalibreDB(self.db_path)
        official = b"official original bytes"
        bid = wdb.add_book("Old Title", ["Audit"], formats=[self._seed_epub(official)])
        wdb.update_title(bid, "old title")
        book_dir = self._book_dir(bid)
        # No occupant exists at the case-differing stem (case-sensitive
        # fs): a plain rename, no collision file.
        with open(os.path.join(book_dir, "old title - Audit.epub"), "rb") as f:
            self.assertEqual(f.read(), official)
        self.assertEqual(
            self._sql(f"SELECT name FROM data WHERE book = {bid}"),
            [("old title - Audit",)],
        )
        self.assertFalse(
            os.path.exists(os.path.join(book_dir, "old title - Audit.collision-1.epub"))
        )
        wdb.close()


class TestDuplicateCandidateMap(unittest.TestCase):
    """Issue #26: the byte-identical duplicate check consults a snapshot
    map built once per writer (Calibre's real schema has no index on
    data), maintained incrementally by add_book's own inserts, and
    rebuilt whenever the drift net (total_changes / PRAGMA data_version)
    smells an unhooked mutation -- so a B-book import stops paying one
    full data scan per input while the never-imported-twice invariant
    stays absolute."""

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

    def _seed_epub(self, payload):
        src = os.path.join(self.temp_dir, "seed.epub")
        with open(src, "wb") as f:
            f.write(payload)
        return src

    def test_bulk_adds_build_the_map_once(self):
        # The scaling fix: N add_book calls in one batch run ONE snapshot
        # build total, not one data query per input.
        wdb = WritableCalibreDB(self.db_path)
        builds = []
        wdb.conn.set_trace_callback(
            lambda s: (
                builds.append(s) if "FROM data WHERE name IS NOT NULL" in s else None
            )
        )
        with wdb.batch():
            for n in range(4):
                wdb.add_book(
                    f"Book {n}", ["Audit"], formats=[self._seed_epub(bytes([n]) * 64)]
                )
        wdb.conn.set_trace_callback(None)
        self.assertEqual(len(builds), 1)
        wdb.close()

    def test_same_batch_duplicate_refused(self):
        # The map's incremental append: the second add of the same bytes
        # in one batch must refuse even though the probe never re-queried.
        payload = b"same bytes twice"
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(ValueError), wdb.batch():
            wdb.add_book("First", ["Audit"], formats=[self._seed_epub(payload)])
            wdb.add_book("Second", ["Audit"], formats=[self._seed_epub(payload)])
        wdb.close()

    def test_drift_rebuild_sees_unhooked_writes(self):
        # add_format does not maintain the map; the total_changes drift
        # net must force a rebuild so its row participates in the next
        # probe. (The drift net is what keeps a missed hook safe.) The
        # duplicate bytes arrive as a .pdf so the (format, size) key
        # matches the side-loaded row's.
        payload = b"inserted behind the map"
        wdb = WritableCalibreDB(self.db_path)
        bid = wdb.add_book(
            "Warmup", ["Audit"], formats=[self._seed_epub(b"warmup bytes" * 8)]
        )
        # The warmup probe built the map BEFORE this row existed.
        wdb.add_format(bid, "PDF", "side loaded", len(payload))
        book_dir = os.path.join(self.temp_dir, "Audit", f"Warmup ({bid})")
        os.makedirs(book_dir, exist_ok=True)
        with open(os.path.join(book_dir, "side loaded.pdf"), "wb") as f:
            f.write(payload)
        pdf = os.path.join(self.temp_dir, "dup.pdf")
        with open(pdf, "wb") as f:
            f.write(payload)
        with self.assertRaises(ValueError):
            wdb.add_book("Dup", ["Audit"], formats=[pdf])
        wdb.close()

    def test_external_committed_row_is_seen(self):
        # PRAGMA data_version covers another connection's committed
        # writes, which total_changes cannot see.
        payload = b"external writer bytes"
        wdb = WritableCalibreDB(self.db_path)
        wdb.add_book(
            "Warmup", ["Audit"], formats=[self._seed_epub(b"warmup bytes" * 8)]
        )
        ext = sqlite3.connect(self.db_path)
        ext.execute("UPDATE books SET path = 'Audit/Warmup (1)' WHERE id = 1")
        ext.commit()
        ext.close()
        os.makedirs(os.path.join(self.temp_dir, "Audit", "Warmup (1)"), exist_ok=True)
        with open(
            os.path.join(self.temp_dir, "Audit", "Warmup (1)", "side.pdf"), "wb"
        ) as f:
            f.write(payload)
        ext = sqlite3.connect(self.db_path)
        ext.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) "
            "VALUES (1, 'PDF', ?, 'side')",
            (len(payload),),
        )
        ext.commit()
        ext.close()
        pdf = os.path.join(self.temp_dir, "dup.pdf")
        with open(pdf, "wb") as f:
            f.write(payload)
        with self.assertRaises(ValueError):
            wdb.add_book("Dup", ["Audit"], formats=[pdf])
        wdb.close()


class TestDuplicateMapDriftEdges(unittest.TestCase):
    """Review-pass regressions for the issue-#26 snapshot map: a nested
    author re-case relayout must not be swallowed by add_book's closing
    sync, and NULL-format rows must not crash the build."""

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

    def _seed_epub(self, payload):
        src = os.path.join(self.temp_dir, "seed.epub")
        with open(src, "wb") as f:
            f.write(payload)
        return src

    def test_author_recase_relayout_stays_a_duplicate_source(self):
        # The reviewer's exact sequence: a lowercase author row from an
        # earlier add, then an add_book resolving the same author in the
        # display case re-cases the ROW and re-lays every OTHER book by
        # that author (UPDATE data SET name). The closing sync used to
        # swallow that drift, leaving stale pre-rename stems in the map,
        # so a byte-identical re-import of a re-laid format slipped
        # through the never-imported-twice invariant.
        payload = b"recase then duplicate"
        wdb = WritableCalibreDB(self.db_path)
        bid = wdb.add_book(
            "First Title", ["ann leckie"], formats=[self._seed_epub(payload)]
        )
        self.assertEqual(
            self._sql(self._db_path(), "SELECT name FROM authors WHERE id = 1"),
            [("ann leckie",)],
        )
        # The display-case spelling hits the NOCASE fallback, re-cases the
        # row, and re-lays book `bid` inside this add's batch.
        wdb.add_book(
            "Second Title",
            ["Ann Leckie"],
            formats=[self._seed_epub(b"other bytes" * 8)],
        )
        self.assertEqual(
            self._sql(self._db_path(), "SELECT name FROM authors WHERE id = 1"),
            [("Ann Leckie",)],
        )
        self.assertEqual(
            self._sql(
                self._db_path(),
                f"SELECT name FROM data WHERE book = {bid}",
            ),
            [("First Title - Ann Leckie",)],
        )
        # The re-laid format's bytes must still refuse a re-import: the
        # map was invalidated by the relayout and rebuilt with fresh stems.
        dup = self._seed_epub(payload)
        with self.assertRaises(ValueError):
            wdb.add_book("Dup", ["Ann Leckie"], formats=[dup])
        wdb.close()

    def test_null_format_row_is_skipped_not_fatal(self):
        # A hand-built or corrupt row with a NULL format never matched the
        # old per-probe query; the snapshot build must skip it too instead
        # of raising AttributeError out of add_book.
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO books (id, title, path) VALUES (3, 'Broken', 'X/Broken (3)')"
        )
        conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) "
            "VALUES (3, NULL, 12, 'weird')"
        )
        conn.commit()
        conn.close()
        wdb = WritableCalibreDB(self.db_path)
        new_id = wdb.add_book(
            "Fine", ["Audit"], formats=[self._seed_epub(b"fine bytes" * 8)]
        )
        self.assertTrue(new_id > 0)
        wdb.close()

    def _db_path(self):
        return self.db_path

    def _sql(self, db_path, query):
        conn = sqlite3.connect(db_path)
        try:
            return [tuple(r) for r in conn.execute(query).fetchall()]
        finally:
            conn.close()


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


class TestConversionOptionsPayload(unittest.TestCase):
    """Issue #35: conversion_options payloads decode through a restricted
    unpickler -- option dicts come back, arbitrary globals are rejected."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT);
            CREATE TABLE conversion_options (id INTEGER PRIMARY KEY,
                book INTEGER, format TEXT, data BLOB);
            INSERT INTO books (id, title, sort) VALUES (1, 'One', 'One');
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_round_trips_safe_bytes(self):
        # The writer wraps the caller's raw bytes in upstream's BINSTRING
        # frame; the restricted unpickler loads the frame and yields the
        # inner string. A dict payload is the CALLER's pickle job (the
        # writer's recorded boundary: bytes store verbatim).
        payload = b"upstream-recipe-bytes"
        wdb = WritableCalibreDB(self.db_path)
        self.assertTrue(wdb.set_conversion_options(1, payload))
        self.assertEqual(wdb.conversion_options_payload(1), "upstream-recipe-bytes")
        self.assertIsNone(wdb.conversion_options_payload(1, "MOBI"))
        wdb.close()

    def test_round_trips_utf8_text(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_conversion_options(1, "café"))
            self.assertEqual(wdb.conversion_options_payload(1), "café")

    def test_decodes_protocol_two_sets(self):
        import pickle

        value = {"tags": {"fiction"}, "profiles": frozenset({"reader"})}
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO conversion_options (book, format, data) VALUES (1, 'PIPE', ?)",
                (pickle.dumps(value, protocol=2),),
            )
            wdb.conn.commit()
            self.assertEqual(wdb.conversion_options_payload(1), value)

    def test_rejects_arbitrary_globals(self):
        import pickle

        # A payload whose REDUCE instruction targets os.system: the
        # restricted find_class must refuse it, never execute it.
        class Evil:
            __reduce__ = lambda self: (os.system, ("echo pwned",))

        blob = pickle.dumps(Evil())
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO conversion_options (book, format, data) VALUES (1, 'EVIL', ?)",
            (blob,),
        )
        conn.commit()
        conn.close()
        wdb = WritableCalibreDB(self.db_path)
        self.assertIsNone(wdb.conversion_options_payload(1, "EVIL"))
        wdb.close()


class TestVLScopedRename(unittest.TestCase):
    """A partial rename changes links only for the chosen books."""

    def setUp(self):
        from pathlib import Path

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = str(self.root / "metadata.db")
        self._script(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, last_modified TEXT, path TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER,
                UNIQUE(book, author));
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER UNIQUE, series INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER,
                UNIQUE(book, tag));
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER UNIQUE, publisher INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                uncompressed_size INTEGER, name TEXT);
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            INSERT INTO books (id, title, sort, author_sort, path, last_modified) VALUES
                (1, 'Scoped', 'Scoped', 'Author, A.', 'A. Author/Scoped (1)', '2024-01-01'),
                (2, 'Unscoped', 'Unscoped', 'Author, A.', 'A. Author/Unscoped (2)', '2024-01-01');
            INSERT INTO authors (id, name, sort) VALUES (1, 'A. Author', 'Author, A.');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (2, 1);
            """
        )
        for name in ("Scoped (1)", "Unscoped (2)"):
            directory = self.root / "A. Author" / name
            directory.mkdir(parents=True)
            (directory / "keep.txt").write_text(name)

    def _script(self, sql):
        from contextlib import closing

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executescript(sql)

    def _rows(self, sql):
        from contextlib import closing

        with closing(sqlite3.connect(self.db_path)) as conn:
            return conn.execute(sql).fetchall()

    def test_partial_author_rename_creates_target_and_preserves_unscoped_book(self):
        with WritableCalibreDB(self.db_path) as wdb:
            count = wdb.rename_entity(
                "authors", "A. Author", "B. Author", restrict_to_book_ids=[1]
            )
        self.assertEqual(count, 1)
        self.assertEqual(
            self._rows("SELECT name FROM authors ORDER BY id"),
            [("A. Author",), ("B. Author",)],
        )
        self.assertEqual(
            self._rows("SELECT author_sort, path FROM books ORDER BY id"),
            [
                ("Author, B.", "B. Author/Scoped (1)"),
                ("Author, A.", "A. Author/Unscoped (2)"),
            ],
        )
        self.assertEqual(
            self._rows("SELECT book, author FROM books_authors_link ORDER BY book"),
            [(1, 2), (2, 1)],
        )
        self.assertEqual(self._rows("SELECT book FROM metadata_dirtied"), [(1,)])
        self.assertEqual(
            self._rows("SELECT last_modified FROM books WHERE id = 2"),
            [("2024-01-01",)],
        )
        self.assertEqual(
            (self.root / "B. Author/Scoped (1)/keep.txt").read_text(), "Scoped (1)"
        )
        self.assertEqual(
            (self.root / "A. Author/Unscoped (2)/keep.txt").read_text(), "Unscoped (2)"
        )

    def test_partial_author_merge_reuses_target_and_keeps_first_link_order(self):
        self._script(
            """
            INSERT INTO authors VALUES (2, 'B. Author', 'Target Sort'), (3, 'C. Writer', 'Later');
            INSERT INTO books_authors_link (book, author) VALUES (1, 3), (1, 2);
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "authors", "A. Author", "B. Author", restrict_to_book_ids=[1]
                ),
                1,
            )
        self.assertEqual(
            self._rows("SELECT book, author FROM books_authors_link ORDER BY id"),
            [(1, 2), (2, 1), (1, 3)],
        )
        self.assertEqual(
            self._rows("SELECT author_sort FROM books ORDER BY id"),
            [("Target Sort & Later",), ("Author, A.",)],
        )
        self.assertTrue((self.root / "B. Author/Scoped (1)/keep.txt").is_file())

    def test_partial_series_merge_appends_to_target_without_changing_unscoped_indices(
        self,
    ):
        self._script(
            """
            INSERT INTO books (id, series_index) VALUES (3, 99), (4, 7);
            UPDATE books SET series_index = 50 WHERE id IN (1, 2);
            INSERT INTO series VALUES (1, 'Before', 'Before'), (2, 'After', 'After');
            INSERT INTO books_series_link (book, series) VALUES (1, 1), (2, 1), (3, 1), (4, 2);
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "series", "Before", "After", restrict_to_book_ids=[3, 1]
                ),
                2,
            )
        self.assertEqual(
            self._rows(
                "SELECT b.id, l.series, b.series_index FROM books b JOIN books_series_link l ON l.book = b.id ORDER BY b.id"
            ),
            [(1, 2, 8.0), (2, 1, 50.0), (3, 2, 9.0), (4, 2, 7.0)],
        )
        self.assertEqual(
            self._rows("SELECT book FROM metadata_dirtied ORDER BY book"), [(1,), (3,)]
        )

    def test_partial_tag_and_publisher_renames_preserve_other_links(self):
        self._script(
            """
            INSERT INTO tags VALUES (1, 'Old Tag');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 1);
            INSERT INTO publishers VALUES (1, 'Old Publisher', 'Old Publisher');
            INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1), (2, 1);
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "tags", "Old Tag", "New Tag", restrict_to_book_ids=[1]
                ),
                1,
            )
            self.assertEqual(
                wdb.rename_entity(
                    "publishers",
                    "Old Publisher",
                    "New Publisher",
                    restrict_to_book_ids=[2],
                ),
                1,
            )
        self.assertEqual(
            self._rows(
                "SELECT name FROM tags JOIN books_tags_link ON tags.id = tag ORDER BY book"
            ),
            [("New Tag",), ("Old Tag",)],
        )
        self.assertEqual(
            self._rows(
                "SELECT name FROM publishers JOIN books_publishers_link ON publishers.id = publisher ORDER BY book"
            ),
            [("Old Publisher",), ("New Publisher",)],
        )

    def test_partial_merge_prefers_exact_spelling_in_legacy_tag_table(self):
        self._script(
            """
            DROP TABLE tags;
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            INSERT INTO tags VALUES (1, 'Source'), (2, 'Beta'), (3, 'beta');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 1);
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity("tags", "Source", "beta", restrict_to_book_ids=[1]), 1
            )
        self.assertEqual(
            self._rows("SELECT book, tag FROM books_tags_link ORDER BY book"),
            [(1, 3), (2, 1)],
        )

    def test_partial_author_merge_prefers_exact_piped_spelling(self):
        self._script(
            """
            DROP TABLE authors;
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            INSERT INTO authors VALUES
                (1, 'A. Author', 'Author, A.'),
                (2, 'ALPHA, J.', 'Legacy Sort'),
                (3, 'Alpha| J.', 'Piped Sort');
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "authors", "A. Author", "Alpha, J.", restrict_to_book_ids=[1]
                ),
                1,
            )
        self.assertEqual(
            self._rows("SELECT book, author FROM books_authors_link ORDER BY book"),
            [(1, 3), (2, 1)],
        )

    def test_empty_subset_does_not_change_shared_row(self):
        with WritableCalibreDB(self.db_path) as wdb:
            for scope in ([], [99]):
                self.assertEqual(
                    wdb.rename_entity(
                        "authors", "A. Author", "B. Author", restrict_to_book_ids=scope
                    ),
                    0,
                )
        self.assertEqual(self._rows("SELECT name FROM authors"), [("A. Author",)])
        self.assertEqual(self._rows("SELECT book FROM metadata_dirtied"), [])

    def test_subset_covering_all_links_renames_in_place(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "authors", "A. Author", "B. Author", restrict_to_book_ids=[2, 1]
                ),
                2,
            )
        self.assertEqual(self._rows("SELECT id, name FROM authors"), [(1, "B. Author")])
        self.assertEqual(
            self._rows("SELECT book FROM metadata_dirtied ORDER BY book"), [(1,), (2,)]
        )

    def test_case_only_partial_rename_refuses_to_change_shared_spelling(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaisesRegex(ValueError, "case-only"),
        ):
            wdb.rename_entity(
                "authors", "A. Author", "a. author", restrict_to_book_ids=[1]
            )
        self.assertEqual(self._rows("SELECT name FROM authors"), [("A. Author",)])
        self.assertEqual(self._rows("SELECT book FROM metadata_dirtied"), [])


class TestAddBookDefaultsAndLanguageSort(unittest.TestCase):
    """Issue #35 items 2, 4, and 5 (write side): new_book_tags & custom-column
    display.default_value in add_book, language-aware title_sort with triggers,
    and display.is_names ampersand splitting on write."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL DEFAULT 'Unknown',
                sort TEXT, timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                pubdate TIMESTAMP DEFAULT CURRENT_TIMESTAMP, series_index REAL NOT NULL DEFAULT 1.0,
                author_sort TEXT, isbn TEXT DEFAULT '', lccn TEXT DEFAULT '',
                path TEXT NOT NULL DEFAULT '', flags INTEGER NOT NULL DEFAULT 1,
                uuid TEXT, has_cover BOOL DEFAULT 0, last_modified TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TRIGGER books_insert_trg AFTER INSERT ON books BEGIN
                UPDATE books SET sort = title_sort(NEW.title), uuid = uuid4() WHERE id = NEW.id;
            END;
            CREATE TRIGGER books_update_trg AFTER UPDATE ON books BEGIN
                UPDATE books SET sort = title_sort(NEW.title) WHERE id = NEW.id AND OLD.title <> NEW.title;
            END;
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, sort TEXT, link TEXT NOT NULL DEFAULT '', UNIQUE(name));
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, author INTEGER NOT NULL, UNIQUE(book, author));
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, UNIQUE(name));
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, tag INTEGER NOT NULL, UNIQUE(book, tag));
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, sort TEXT, UNIQUE(name));
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, publisher INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, sort TEXT, UNIQUE(name));
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, series INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER CHECK(rating > -1 AND rating < 11), UNIQUE(rating));
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, rating INTEGER NOT NULL, UNIQUE(book, rating));
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT NOT NULL COLLATE NOCASE, UNIQUE(lang_code));
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, lang_code INTEGER NOT NULL, item_order INTEGER NOT NULL DEFAULT 0, UNIQUE(book, lang_code));
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, type TEXT NOT NULL DEFAULT 'isbn' COLLATE NOCASE, val TEXT NOT NULL COLLATE NOCASE, UNIQUE(book, type));
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT NOT NULL COLLATE NOCASE, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE, uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL, UNIQUE(book, format));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, val TEXT NOT NULL);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL, datatype TEXT NOT NULL, mark_for_delete BOOL DEFAULT 0 NOT NULL,
                editable BOOL DEFAULT 1 NOT NULL, display TEXT DEFAULT '{}' NOT NULL,
                is_multiple BOOL DEFAULT 0 NOT NULL, normalized BOOL NOT NULL);
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_add_book_applies_new_book_tags_and_custom_defaults(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO preferences (key, val) VALUES ('new_book_tags', ?)",
                (json.dumps(["Inbox", "Fresh"]),),
            )
            wdb.conn.commit()
            wdb.create_custom_column(
                "status",
                "Status",
                "enumeration",
                display={"enum_values": ["Unread", "Read"], "default_value": "Unread"},
            )
            wdb.create_custom_column(
                "score", "Score", "int", display={"default_value": 0}
            )
            wdb.create_custom_column(
                "reviewed", "Reviewed", "bool", display={"default_value": False}
            )
            wdb.create_custom_column(
                "added_at", "Added At", "datetime", display={"default_value": "now"}
            )
            wdb.create_custom_column(
                "bad_enum",
                "Bad Enum",
                "enumeration",
                display={"enum_values": ["A"], "default_value": "NOT_LISTED"},
            )
            wdb.create_custom_column(
                "narrators",
                "Narrators",
                "text",
                is_multiple=True,
                display={"is_names": True, "default_value": "Alice & Bob"},
            )
            wdb.create_custom_column(
                "readonly",
                "ReadOnly",
                "text",
                editable=False,
                display={"default_value": "skip-me"},
            )

            bid = wdb.add_book("New Arrival", ["Ann Leckie"])
            skipped_id = wdb.add_book(
                "No Defaults", ["Ann Leckie"], apply_defaults=False
            )

        with CalibreDB(self.db_path) as db:
            book = db.get_book(bid)
            self.assertEqual(set(book["tags"]), {"Inbox", "Fresh"})
            self.assertEqual(db.field(bid, "#status"), "Unread")
            self.assertEqual(db.field(bid, "#score"), 0)
            self.assertEqual(db.field(bid, "#reviewed"), 0)
            self.assertIsNotNone(db.field(bid, "#added_at"))
            self.assertIsNone(db.field(bid, "#bad_enum"))
            self.assertEqual(db.field(bid, "#narrators"), ["Alice", "Bob"])
            self.assertIsNone(db.field(bid, "#readonly"))

            # apply_defaults=False skips both preferences and custom defaults.
            book2 = db.get_book(skipped_id)
            self.assertEqual(book2["tags"], [])
            self.assertIsNone(db.field(skipped_id, "#status"))
            self.assertIsNone(db.field(skipped_id, "#score"))

    def test_language_aware_title_sort_survives_triggers_on_add_and_update(self):
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Le Petit Prince", ["Antoine"], language="French")
            plan = wdb.add_book(
                "Der Prozess", ["Franz Kafka"], language="deu", dry_run=True
            )
            self.assertEqual(plan["books_row"]["sort"], "Prozess, Der")
            wdb.update_title(bid, "L'Étranger")

        with CalibreDB(self.db_path) as db:
            row = db.get_book(bid)
            self.assertEqual(row["title_sort"], "Étranger, L'")

    def test_per_language_articles_preference_honored_in_write(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO preferences (key, val) VALUES ('per_language_title_sort_articles', ?)",
                (json.dumps({"eng": [r"Ye\s+"]}),),
            )
            wdb.conn.commit()
            bid = wdb.add_book("Ye Olde Chronicle", ["Author"], language="eng")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_book(bid)["title_sort"], "Olde Chronicle, Ye")

    def test_is_names_bare_string_write_splits_on_ampersand_not_comma(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column(
                "editors",
                "Editors",
                "text",
                is_multiple=True,
                display={"is_names": True},
            )
            bid = wdb.add_book("Anthology", ["Various"], apply_defaults=False)
            wdb.set_custom_column(bid, "editors", "Leckie, Ann & Palmer, Ada")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(bid, "#editors"), ["Leckie, Ann", "Palmer, Ada"])


class TestVirtualLibraryCrudAndValidation(unittest.TestCase):
    """Issues #113 & #119: single-entry VL CRUD, startup/UI pref sync,
    *-prefix guard, and opt-in preference validation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(_WRITE_SCHEMA)
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _pref(self, key: str):
        con = sqlite3.connect(self.db_path)
        row = con.execute(
            "SELECT val FROM preferences WHERE key = ?", (key,)
        ).fetchone()
        con.close()
        return json.loads(row[0]) if row else None

    def test_virtual_library_add_guards_validation_and_replace(self):
        from cquarry.search import ParseException

        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.virtual_library_add("", "tags:SciFi")
            with self.assertRaises(ValueError):
                wdb.virtual_library_add("*Temp", "tags:SciFi")
            with self.assertRaises(ValueError):
                wdb.virtual_library_add("SciFi", "   ")
            with self.assertRaises(ParseException):
                wdb.virtual_library_add("Broken", "rating:notanumber")
            with self.assertRaises(ParseException):
                wdb.virtual_library_add("Loop", 'vl:"Loop"')

            self.assertTrue(wdb.virtual_library_add("SciFi", " tags:SciFi "))
            self.assertEqual(self._pref("virtual_libraries"), {"SciFi": "tags:SciFi"})

            with self.assertRaises(ValueError):
                wdb.virtual_library_add("SciFi", "tags:Other")
            with self.assertRaises(ValueError):
                wdb.virtual_library_add("scifi", "tags:Other")

            self.assertFalse(
                wdb.virtual_library_add("SciFi", "tags:SciFi", replace=True)
            )
            self.assertTrue(
                wdb.virtual_library_add(
                    "SciFi", "tags:SciFi and rating:>=4", replace=True
                )
            )
            # Mutual cycle caught before commit.
            self.assertTrue(wdb.virtual_library_add("Sub", 'vl:"SciFi"'))
            with self.assertRaises(ParseException):
                wdb.virtual_library_add("SciFi", 'vl:"Sub"', replace=True)
            # validate=False permits legacy/unsupported expressions.
            self.assertTrue(
                wdb.virtual_library_add("Legacy", "template:{title}", validate=False)
            )

    def test_virtual_library_rename_and_delete_sync_ui_prefs(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.virtual_library_add("Alpha", "tags:A")
            wdb.virtual_library_add("Beta", "tags:B")
            wdb.virtual_library_add("Gamma", "tags:C")
            wdb.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("virtual_lib_on_startup", json.dumps("Beta")),
            )
            wdb.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("virt_libs_order", json.dumps({"Alpha": 0, "Beta": 1, "Gamma": 2})),
            )
            wdb.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("virt_libs_hidden", json.dumps(["Beta", "Gamma"])),
            )
            wdb.conn.commit()

            with self.assertRaises(ValueError):
                wdb.virtual_library_rename("Beta", "*Bad")
            with self.assertRaises(ValueError):
                wdb.virtual_library_rename("Beta", "alpha")
            with self.assertRaises(ValueError):
                wdb.virtual_library_rename("Missing", "Delta")
            self.assertFalse(wdb.virtual_library_rename("beta", "Beta"))

            self.assertTrue(wdb.virtual_library_rename("beta", "Beta Renamed"))
            vls = self._pref("virtual_libraries")
            self.assertEqual(list(vls.keys()), ["Alpha", "Beta Renamed", "Gamma"])
            self.assertEqual(self._pref("virtual_lib_on_startup"), "Beta Renamed")
            self.assertEqual(
                list(self._pref("virt_libs_order").keys()),
                ["Alpha", "Beta Renamed", "Gamma"],
            )
            self.assertEqual(self._pref("virt_libs_hidden"), ["Beta Renamed", "Gamma"])

            # Single delete: honest False when missing, cleans prefs when found.
            self.assertFalse(wdb.virtual_library_delete("NoSuch"))
            self.assertTrue(wdb.virtual_library_delete("beta renamed"))
            self.assertEqual(self._pref("virtual_lib_on_startup"), "")
            self.assertNotIn("Beta Renamed", self._pref("virt_libs_order"))
            self.assertEqual(self._pref("virt_libs_hidden"), ["Gamma"])

            # Multi-delete: fails loudly if any name is absent, leaving DB intact.
            with self.assertRaises(ValueError):
                wdb.virtual_libraries_delete(["Alpha", "Missing"])
            self.assertEqual(
                list(self._pref("virtual_libraries").keys()), ["Alpha", "Gamma"]
            )
            self.assertEqual(wdb.virtual_libraries_delete(["alpha", "Gamma"]), 2)
            self.assertEqual(self._pref("virtual_libraries"), {})
            self.assertEqual(self._pref("virt_libs_order"), {})
            self.assertEqual(self._pref("virt_libs_hidden"), [])

    def test_virtual_library_list_order_sync_and_batch_rollback(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.virtual_library_add("One", "tags:One")
            wdb.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("virt_libs_order", json.dumps(["One"])),
            )
            wdb.conn.commit()
            wdb.virtual_library_rename("One", "First")
            self.assertEqual(self._pref("virt_libs_order"), ["First"])

            with self.assertRaises(RuntimeError), wdb.batch():
                wdb.virtual_library_add("Temp", "tags:Temp")
                wdb.virtual_library_delete("First")
                raise RuntimeError("abort")
            self.assertEqual(self._pref("virtual_libraries"), {"First": "tags:One"})
            self.assertEqual(self._pref("virt_libs_order"), ["First"])

    def test_preference_validation_opt_in_on_set_preference_and_saved_search_add(self):
        from cquarry.search import ParseException

        with WritableCalibreDB(self.db_path) as wdb:
            # Default validate=False preserves legacy tolerance.
            self.assertTrue(
                wdb.set_preference("virtual_libraries", {"Legacy": "template:{title}"})
            )
            self.assertTrue(wdb.saved_search_add("LegacySS", "template:{title}"))

            # validate=True rejects broken syntax and cycles without mutating.
            with self.assertRaises(ParseException):
                wdb.set_preference(
                    "virtual_libraries",
                    {"A": 'vl:"B"', "B": 'vl:"A"'},
                    validate=True,
                )
            with self.assertRaises(ParseException):
                wdb.set_preference(
                    "saved_searches",
                    {"Bad": "rating:nope"},
                    validate=True,
                )
            with self.assertRaises(ParseException):
                wdb.saved_search_add("SelfLoop", 'search:"SelfLoop"', validate=True)

            self.assertTrue(
                wdb.saved_search_add(
                    "GoodSS", "tags:SciFi and rating:>=4", validate=True
                )
            )
            self.assertTrue(
                wdb.set_preference(
                    "virtual_libraries",
                    {"Base": "tags:SciFi", "Top": 'vl:"Base" and rating:>=4'},
                    validate=True,
                )
            )


class TestDataFilesValidationAndPruning(unittest.TestCase):
    """Issue #121: strict filename validation on data/ writes and empty-parent pruning."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.db_path = os.path.join(self.root, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(_WRITE_SCHEMA)
        con.execute(
            "INSERT INTO books (id, title, sort, author_sort, timestamp, pubdate, "
            "series_index, has_cover, uuid, path, last_modified) "
            "VALUES (1, 'Book', 'Book', 'Author', '2024-01-01', '2024-01-01', 1.0, 0, 'u1', 'Author/Book (1)', '2024-01-01')"
        )
        con.commit()
        con.close()
        os.makedirs(os.path.join(self.root, "Author", "Book (1)"), exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_and_rename_reject_cross_platform_unsafe_filenames(self):
        bad_names = [
            "bad<name>.txt",
            "a:b.txt",
            "traildot.",
            "trailspace ",
            "CON",
            "sub/nul.txt",
            "com1.bin",
            "ctrl\x07.txt",
        ]
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_data_file(1, "ok.txt", b"ok")
            for bad in bad_names:
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        wdb.add_data_file(1, bad, b"x")
                    with self.assertRaises(ValueError):
                        wdb.rename_data_file(1, "ok.txt", bad)

    def test_rename_and_remove_prune_empty_parents_below_data_dir(self):
        data_dir = os.path.join(self.root, "Author", "Book (1)", "data")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_data_file(1, "a/b/c/file.txt", b"hello")
            self.assertTrue(wdb.rename_data_file(1, "a/b/c/file.txt", "top/file.txt"))
            self.assertFalse(os.path.exists(os.path.join(data_dir, "a")))
            self.assertTrue(os.path.isdir(data_dir))

            res = wdb.remove_data_files(1, ["top/file.txt"])
            self.assertIsNone(res["top/file.txt"])
            self.assertFalse(os.path.exists(os.path.join(data_dir, "top")))
            self.assertTrue(os.path.isdir(data_dir))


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
        row = (
            sqlite3.connect(db_path)
            .execute("SELECT title, path FROM books WHERE id=?", (book_id,))
            .fetchone()
        )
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
        row = (
            sqlite3.connect(self.db_path)
            .execute("SELECT title FROM books WHERE id=?", (self.book_id,))
            .fetchone()
        )
        self.assertEqual(row[0], "Original Title")


class TestWriteValidationGaps(unittest.TestCase):
    """Issues #173/#174/#175/#177/#178/#180: format-code and filename
    validation on the remaining registration entry points, pubdate error
    types, dry-run/live parity in add_book, hard-link-free filesystems,
    multi-segment path repair, and atomic trash-rescue copies."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        self.lib = lib

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def _epub(self, name="a.epub", payload=b"BYTES"):
        path = os.path.join(self.temp_dir, name)
        with open(path, "wb") as f:
            f.write(payload)
        return path

    # --- #178: pubdate error types ----------------------------------------

    def test_normalize_pubdate_type_errors(self):
        from cquarry._write_tx import _normalize_pubdate

        for bad in (12345, True, 3.14, []):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                _normalize_pubdate(bad)
        with self._wdb() as wdb:
            book = wdb.add_book("Dated", ["Author"])
            with self.assertRaises(TypeError):
                wdb.set_pubdate(book, 12345)
            with self.assertRaises(TypeError):
                wdb.set_timestamp(book, 12345)
            with self.assertRaises(TypeError):
                wdb.add_book("Bad Date", ["Author"], pubdate=12345)

    # --- #174: format-code validation gaps ---------------------------------

    def test_add_book_rejects_invalid_format_codes(self):
        colon = self._epub("bad.ep:ub", b"COLON")
        space = self._epub("sp.a b", b"SPACE")
        with self._wdb() as wdb:
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], formats=[colon], dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], formats=[colon])
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], formats=[space])
            # Nothing was written by the refused calls.
            self.assertEqual(
                wdb.conn.execute("SELECT COUNT(*) FROM books").fetchone()[0], 0
            )

    def test_trash_removal_refuses_untrashable_format_codes(self):
        epub = self._epub()
        with self._wdb() as wdb:
            book = wdb.add_book("Trash Code", ["Author"], formats=[epub])
            # The registrars refuse creating such a row now (#174); a row
            # that predates the guard (raw SQL, an old cquarry) must still
            # be refused at the trash plan instead of stranding the file
            # post-commit.
            conn = sqlite3.connect(self.db_path)
            register_udfs(conn)
            conn.execute(
                "INSERT INTO data (book, format, name, uncompressed_size) "
                "VALUES (?, 'A B', 'Legacy', 5)",
                (book,),
            )
            conn.commit()
            conn.close()
            with self.assertRaises(ValueError):
                wdb.remove_format(book, "A B", delete_files="trash")
            # The EPUB row survived the refused plan.
            self.assertIn(
                "EPUB",
                [
                    r[0]
                    for r in wdb.conn.execute(
                        "SELECT format FROM data WHERE book=?", (book,)
                    ).fetchall()
                ],
            )

    def test_move_book_from_trash_skips_unresolvable_files(self):
        with self._wdb() as wdb:
            epub = self._epub()
            book = wdb.add_book("Restore Skip", ["Author"], formats=[epub])
            wdb.remove_book(book, delete_files="trash")
            trash_entry = os.path.join(self.lib, ".caltrash", "b", str(book))
            # A stray file whose extension cannot form a resolvable format
            # must not abort the recovery (issue #174).
            with open(os.path.join(trash_entry, "bad.ep:ub"), "wb") as f:
                f.write(b"STRAY")
            wdb.move_book_from_trash(book)
            rows = [
                dict(r)
                for r in wdb.conn.execute(
                    "SELECT format, name FROM data WHERE book=?", (book,)
                )
            ]
            self.assertEqual([r["format"] for r in rows], ["EPUB"])
            # The stray file was skipped, not registered, and the book's
            # real format is catalogued and resolvable.
            self.assertTrue(os.path.isfile(wdb.catalogued_format_path(book, "EPUB")))

    # --- #173: hard-link-free filesystem fallbacks --------------------------

    def test_add_format_file_create_without_hard_links(self):
        import errno
        from unittest.mock import patch

        source = self._epub("linkless.epub", b"LINKLESS")
        with self._wdb() as wdb:
            wdb.add_book("Linkless Add", ["Author"])
        with (
            self._wdb() as wdb,
            patch("os.link", side_effect=OSError(errno.EPERM, "no hard links")),
        ):
            self.assertTrue(wdb.add_format_file(1, "EPUB", source, replace=True))
        with self._wdb() as wdb:
            self.assertTrue(wdb.catalogued_format_path(1, "EPUB").endswith(".epub"))
            with open(wdb.catalogued_format_path(1, "EPUB"), "rb") as f:
                self.assertEqual(f.read(), b"LINKLESS")

    def test_remove_format_trash_without_hard_links(self):
        import errno
        from unittest.mock import patch

        epub = self._epub("trash-linkless.epub", b"TRASH ME")
        with self._wdb() as wdb:
            book = wdb.add_book("Linkless Trash", ["Author"], formats=[epub])
            book_dir = wdb.book_dir_path(book)
        with (
            self._wdb() as wdb,
            patch("os.link", side_effect=OSError(errno.EPERM, "no hard links")),
        ):
            self.assertTrue(wdb.remove_format(book, "EPUB", delete_files="trash"))
        # The row is gone, the file landed in the trash, and nothing is
        # stranded in the book directory.
        self.assertEqual(self._fmt_rows(book), [])
        trashed = os.path.join(self.lib, ".caltrash", "f", str(book), "epub")
        with open(trashed, "rb") as f:
            self.assertEqual(f.read(), b"TRASH ME")
        self.assertEqual(os.listdir(book_dir), [])

    def _fmt_rows(self, book_id):
        conn = sqlite3.connect(self.db_path)
        try:
            return [
                tuple(r)
                for r in conn.execute(
                    "SELECT format FROM data WHERE book=?", (book_id,)
                ).fetchall()
            ]
        finally:
            conn.close()

    # --- #175: multi-segment path repair ------------------------------------

    def test_update_path_repairs_deep_legacy_layout(self):
        epub = self._epub("deep.epub", b"DEEP")
        with self._wdb() as wdb:
            book = wdb.add_book("Deep Book", ["Author"], formats=[epub])
            old_rel = f"Author/SubFolder/Deep Book ({book})"
            old_dir = os.path.join(self.lib, *old_rel.split("/"))
            os.makedirs(os.path.dirname(old_dir), exist_ok=True)
            shutil.move(wdb.book_dir_path(book), old_dir)
            conn = sqlite3.connect(self.db_path)
            conn.execute("UPDATE books SET path = ? WHERE id = ?", (old_rel, book))
            conn.commit()
            conn.close()
            self.assertTrue(wdb.update_path(book))
            self.assertEqual(
                sqlite3.connect(self.db_path)
                .execute("SELECT path FROM books WHERE id=?", (book,))
                .fetchone()[0],
                f"Author/Deep Book ({book})",
            )
            self.assertTrue(os.path.isfile(wdb.catalogued_format_path(book, "EPUB")))
            self.assertFalse(os.path.exists(old_dir))
            # Traversal rows stay refused.
            conn = sqlite3.connect(self.db_path)
            conn.execute(
                "UPDATE books SET path = '../../esc/X (1)' WHERE id = ?", (book,)
            )
            conn.commit()
            conn.close()
            with self.assertRaises(ValueError):
                wdb.update_path(book)

    # --- #177: dry-run/live parity -------------------------------------------

    def test_tags_plan_matches_apply(self):
        # Review pass on #177: the plan and the apply must carry the SAME
        # list -- a raw list with a blank tag planned cleaned but raised
        # at apply (set_tags refuses blanks), so the cleaned list rides
        # both sides of the split.
        with self._wdb() as wdb:
            plan = wdb.add_book(
                "T", ["A"], tags=["  SciFi  ", "", "A  B"], dry_run=True
            )
            self.assertEqual(plan["tags"], ["SciFi", "A B"])
            book = wdb.add_book("T2", ["A"], tags=["  SciFi  ", "", "A  B"])
            self.assertIsNotNone(book)
        stored = (
            sqlite3.connect(self.db_path)
            .execute("SELECT name FROM tags ORDER BY name")
            .fetchall()
        )
        self.assertEqual([r[0] for r in stored], ["A B", "SciFi"])

    def test_dossier_guards_poisoned_rows(self):
        # Issue #188: one poisoned row renders the metadata with no file
        # section instead of aborting the whole detail batch.
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.execute(
            "INSERT INTO books (id, title, sort, path, has_cover)"
            " VALUES (9, 'Poisoned', 'Poisoned', '../../esc/X (9)', 1)"
        )
        conn.commit()
        conn.close()
        with CalibreDB(self.db_path) as db:
            d = db.get_book_dossier(9)
            self.assertIsNotNone(d)
            self.assertEqual(d["book"]["path"], "")
            self.assertIsNone(d["cover_path"])
            self.assertEqual(d["formats"], {})

    def test_dry_run_parity_with_live_validation(self):
        colon = self._epub("colon2.ep:ub", b"X")
        with self._wdb() as wdb:
            plan = wdb.add_book("T", ["A"], series="   ", dry_run=True)
            self.assertNotIn("series", plan)
            plan = wdb.add_book("T", ["A"], language="   ", dry_run=True)
            self.assertIsNone(plan["language"])
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], rating=99.0, dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], rating=float("nan"), dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], author_sort="", dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], title_sort="", dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book(
                    "T", ["A"], series="S", series_index=float("nan"), dry_run=True
                )
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], formats=[colon], dry_run=True)
            plan = wdb.add_book("T", ["A"], tags=["  SciFi  ", ""], dry_run=True)
            self.assertEqual(plan["tags"], ["SciFi"])

    def test_automerge_dry_run_does_not_attach_fts(self):
        epub = self._epub("merge.epub", b"MERGE")
        with self._wdb() as wdb:
            book = wdb.add_book("Merge Target", ["Author"], formats=[epub])
            other = self._epub("merge2.epub", b"MERGE2")
            self._fts_state_before = wdb._fts_state
            plan = wdb.add_book(
                "Merge Target",
                ["Author"],
                formats=[other],
                automerge="overwrite",
                merge_into=book,
                dry_run=True,
            )
            self.assertTrue(plan["dry_run"])
            self.assertEqual(wdb._fts_state, self._fts_state_before)

    # --- #180: atomic trash-rescue copies ------------------------------------

    def test_copy_format_from_trash_never_truncates_the_destination(self):
        import resource

        big = self._epub("big.epub", b"PK\x03\x04" + b"x" * (256 * 1024))
        with self._wdb() as wdb:
            book = wdb.add_book("Rescue", ["Author"], formats=[big])
            wdb.remove_format(book, "EPUB", delete_files="trash")
            dest = os.path.join(self.temp_dir, "recovered.epub")
            with open(dest, "wb") as f:
                f.write(b"PRE-EXISTING 21 BYTES")
            old = resource.getrlimit(resource.RLIMIT_FSIZE)
            try:
                resource.setrlimit(resource.RLIMIT_FSIZE, (8192, old[1]))
                with self.assertRaises(OSError):
                    wdb.copy_format_from_trash(book, "EPUB", dest)
            finally:
                resource.setrlimit(resource.RLIMIT_FSIZE, old)
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"PRE-EXISTING 21 BYTES")
            # The success path still places identical bytes.
            self.assertTrue(wdb.copy_format_from_trash(book, "EPUB", dest))
            with open(dest, "rb") as f:
                self.assertEqual(f.read()[:4], b"PK\x03\x04")


if __name__ == "__main__":
    unittest.main()
