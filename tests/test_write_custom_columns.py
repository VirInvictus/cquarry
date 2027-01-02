"""WritableCalibreDB write_custom_columns tests (split from tests/test_write.py, issue #166; method names kept)."""

from _write_fixtures import (
    _ADD_BOOK_SCHEMA,
)

"""Tests for the opt-in write module (cquarry.write).

The fixture recreates the trigger hazards that make blind writes fail against
a real Calibre library: books_insert_trg calls the title_sort() and uuid4()
SQL functions, which only exist after register_udfs().
"""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from cquarry.db import CalibreDB
from cquarry.write import (
    WritableCalibreDB,
    create_library,
    register_udfs,
)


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
        # The shared fixture is v28-shaped since issue #255, so
        # custom_columns already carries mark_for_delete (the delete
        # verb records it); the old ALTER here became a duplicate.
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


class TestWriteCustomSeriesIndex(unittest.TestCase):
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


class TestCustomSeriesReCaseAndNumericGuards(unittest.TestCase):
    """Issue #250: a case-only custom-series re-case keeps the stored
    index, and the numeric writers refuse bool and non-finite floats."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column("myseries", "My Series", "series")
            wdb.create_custom_column("score", "Score", "float")
            wdb.create_custom_column("count", "Count", "int")
            self.book = wdb.add_book("Book 1", ["Alice"])
            wdb.set_custom_column(self.book, "#myseries", "my series", series_index=5.0)

    def test_case_only_re_case_preserves_series_index(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_custom_column(self.book, "#myseries", "My Series")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(self.book, "#myseries"), "My Series")
            self.assertEqual(db.field(self.book, "#myseries_index"), 5.0)

    def test_shared_series_re_case_touches_every_linked_book(self):
        # The value row is shared: every book showing the series shows
        # the new spelling, so all of them queue for OPF resync (the
        # sibling arm's all-linked touch, issue #250 review fix).
        with WritableCalibreDB(self.db_path) as wdb:
            second = wdb.add_book("Book 2", ["Bob"])
            wdb.set_custom_column(second, "#myseries", "my series", series_index=2.0)
            wdb.conn.execute("DELETE FROM metadata_dirtied")
            wdb.conn.commit()
            wdb.set_custom_column(self.book, "#myseries", "My Series")
            dirty = sorted(
                r[0] for r in wdb.conn.execute("SELECT book FROM metadata_dirtied")
            )
        self.assertEqual(dirty, sorted([self.book, second]))

    def test_non_ascii_case_variant_relinks_to_the_existing_row(self):
        # v28's NOCASE UNIQUE folds ASCII only, so a non-ASCII case
        # variant can coexist as its own row: re-casing onto its exact
        # spelling relinks instead of raising a raw IntegrityError
        # (issue #250 review fix).
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_custom_column(self.book, "#myseries", "eclair", series_index=1.0)
            wdb.set_custom_column(self.book, "#myseries", "Éclair")
            wdb.set_custom_column(self.book, "#myseries", "éclair")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(self.book, "#myseries"), "éclair")
            self.assertEqual(db.field(self.book, "#myseries_index"), 1.0)

    def test_cross_series_switch_resets_index_recases_and_prunes(self):
        with WritableCalibreDB(self.db_path) as wdb:
            target = wdb.add_book("Book 2", ["Bob"])
            wdb.set_custom_column(target, "#myseries", "Dune", series_index=7.0)
            for spelling in ("Dune", "dune"):
                with self.subTest(spelling=spelling):
                    wdb.set_custom_column(
                        self.book, "#myseries", "Foundation", series_index=5.0
                    )
                    wdb.conn.execute("DELETE FROM metadata_dirtied")
                    wdb.conn.commit()
                    wdb.set_custom_column(self.book, "#myseries", spelling)
                    cid = wdb._custom_column_meta("#myseries")["id"]
                    self.assertEqual(
                        [
                            row[0]
                            for row in wdb.conn.execute(
                                f"SELECT value FROM custom_column_{cid}"
                            )
                        ],
                        [spelling],
                    )
                    with CalibreDB(self.db_path) as db:
                        self.assertEqual(db.field(self.book, "#myseries_index"), 1.0)
                        self.assertEqual(db.field(target, "#myseries"), spelling)
                        self.assertEqual(db.field(target, "#myseries_index"), 7.0)
                    if spelling == "dune":
                        self.assertEqual(
                            {
                                row[0]
                                for row in wdb.conn.execute(
                                    "SELECT book FROM metadata_dirtied"
                                )
                            },
                            {self.book, target},
                        )

    def test_explicit_series_index_still_wins_after_re_case(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_custom_column(self.book, "#myseries", "My Series", series_index=9.0)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(self.book, "#myseries_index"), 9.0)

    def test_numeric_columns_refuse_bool_and_nonfinite(self):
        bad_values = [
            ("#score", float("inf")),
            ("#score", float("-inf")),
            ("#score", float("nan")),
            ("#score", True),
            ("#count", False),
        ]
        with WritableCalibreDB(self.db_path) as wdb:
            for label, bad in bad_values:
                with (
                    self.subTest(label=label, value=bad),
                    self.assertRaises((ValueError, TypeError)),
                ):
                    wdb.set_custom_column(self.book, label, bad)

    def test_series_merge_renumbers_by_default(self):
        # Renaming onto an EXISTING series item renumbers the incoming
        # books to max+1 over the survivor's others, without needing the
        # series preference (issue #250, matching builtin
        # rename_entity("series", ...)'s no-preference arm).
        with WritableCalibreDB(self.db_path) as wdb:
            survivor = wdb.add_book("Book 0", ["Zed"])
            wdb.set_custom_column(survivor, "#myseries", "Keep", series_index=1.0)
            second = wdb.add_book("Book 2", ["Bob"])
            wdb.set_custom_column(second, "#myseries", "my series", series_index=20.0)
            with wdb.batch():
                wdb.rename_entity("#myseries", "my series", "Keep")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(self.book, "#myseries"), "Keep")
            self.assertEqual(db.field(second, "#myseries"), "Keep")
            # Neither incoming index (5.0 or 20.0) belongs to the target.
            self.assertEqual(db.field(self.book, "#myseries_index"), 2.0)
            self.assertEqual(db.field(second, "#myseries_index"), 3.0)
            self.assertEqual(db.field(survivor, "#myseries_index"), 1.0)


class TestCustomItemEdits(unittest.TestCase):
    """Issue #327: split renames that keep the source, one-item series
    sequences, and column numbers held by an orphaned link table."""

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = create_library(os.path.join(root, "lib"))
        self.wdb = self.enterContext(WritableCalibreDB(self.db_path))
        self.tags_id = self.wdb.create_custom_column(
            "tags2", "Tags2", "text", is_multiple=True
        )
        self.wdb.create_custom_column("arc", "Arc", "series")
        self.one = self.wdb.add_book("One", ["A"])
        self.two = self.wdb.add_book("Two", ["A"])

    def _items(self, book):
        with CalibreDB(self.db_path) as db:
            return sorted(db.field(book, "#tags2") or [])

    def _dirty(self):
        return [
            r[0] for r in self.wdb.conn.execute("SELECT book FROM metadata_dirtied")
        ]

    def test_legacy_whitespace_variants_can_be_renamed_and_removed(self):
        # The normal setter collapses spaces, so seed a legacy Calibre row.
        self.wdb.set_custom_column(self.one, "#tags2", "Sci Fi")
        cid = self.tags_id
        value_id = self.wdb.conn.execute(
            f"INSERT INTO custom_column_{cid}(value) VALUES (?)", ("Sci  Fi",)
        ).lastrowid
        self.wdb.conn.execute(
            f"INSERT INTO books_custom_column_{cid}_link(book, value) VALUES (?, ?)",
            (self.two, value_id),
        )
        self.wdb.conn.commit()

        self.assertEqual(self.wdb.rename_entity("#tags2", " sci  fi ", "SF"), 1)
        self.assertEqual(self._items(self.one), ["Sci Fi"])
        self.assertEqual(self._items(self.two), ["SF"])
        self.assertEqual(self.wdb.rename_entity("#tags2", "SF", " Sci  Fi "), 1)
        self.assertEqual(self._items(self.two), ["Sci  Fi"])
        self.assertEqual(self.wdb.rename_entity("#tags2", "Sci  Fi", "  "), 0)
        self.assertEqual(self.wdb.remove_entity_everywhere("#tags2", " SCI  FI "), 1)
        self.assertEqual(self._items(self.one), ["Sci Fi"])
        self.assertEqual(self._items(self.two), [])
        self.assertEqual(self.wdb.remove_entity_everywhere("#tags2", "Sci  Fi"), 0)

    def test_literal_rename_and_split_keep_their_semantics(self):
        self.wdb.set_custom_column(self.one, "#tags2", "Original")
        self.assertEqual(
            self.wdb.rename_entity(
                "#tags2", "Original", " A  B, C ", split_multi=False
            ),
            1,
        )
        self.assertEqual(self._items(self.one), ["A  B, C"])
        self.assertEqual(
            self.wdb.rename_entity("#tags2", "A  B, C", " A  B, , C, c "),
            1,
        )
        self.assertEqual(self._items(self.one), ["A B", "C"])

    def test_rename_series_and_enum_keep_literal_names(self):
        self.wdb.set_custom_column(self.one, "#arc", "Saga", series_index=4)
        self.wdb.rename_entity("#arc", " Saga ", " New  Saga ")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(self.one, "#arc"), "New  Saga")
            self.assertEqual(db.field(self.one, "#arc_index"), 4)

        self.wdb.create_custom_column(
            "shelf",
            "Shelf",
            "enumeration",
            display={"enum_values": ["Old", "New  Name"]},
        )
        self.wdb.set_custom_column(self.one, "#shelf", "Old")
        self.wdb.rename_entity("#shelf", "Old", " New  Name ")
        with self.assertRaisesRegex(ValueError, "enumeration"):
            self.wdb.rename_entity("#shelf", "New  Name", "Not allowed")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(self.one, "#shelf"), "New  Name")

    def test_split_recases_the_source_and_adds_the_rest(self):
        self.wdb.set_custom_column(self.one, "#tags2", ["sci-fi"])
        changed = self.wdb.rename_entity(
            "#tags2", "sci-fi", "Sci-Fi, Fantasy, fantasy", split_multi=True
        )
        self.assertEqual(changed, 1)
        self.assertEqual(self._items(self.one), ["Fantasy", "Sci-Fi"])

    def test_split_that_only_recases_still_counts(self):
        self.wdb.set_custom_column(self.one, "#tags2", ["sci-fi", "Fantasy"])
        changed = self.wdb.rename_entity(
            "#tags2", "sci-fi", "Sci-Fi, Fantasy", split_multi=True
        )
        self.assertEqual(changed, 1)
        self.assertEqual(self._items(self.one), ["Fantasy", "Sci-Fi"])

    def test_scoped_split_leaves_other_books_alone(self):
        for book in (self.one, self.two):
            self.wdb.set_custom_column(book, "#tags2", ["sci-fi"])
        self.wdb.conn.execute("DELETE FROM metadata_dirtied")
        self.wdb.conn.commit()
        changed = self.wdb.rename_entity(
            "#tags2",
            "sci-fi",
            "Sci-Fi, Fantasy",
            split_multi=True,
            restrict_to_book_ids=[self.one],
        )
        self.assertEqual(changed, 1)
        self.assertEqual(self._items(self.one), ["Fantasy", "sci-fi"])
        self.assertEqual(self._items(self.two), ["sci-fi"])
        self.assertEqual(self._dirty(), [self.one])

    def test_one_item_series_sequence_matches_the_scalar(self):
        self.wdb.set_custom_column(self.one, "#arc", "Saga", series_index=4.0)
        for value in (["Saga"], ("Saga",)):
            self.wdb.set_custom_column(self.two, "#arc", None)
            self.wdb.set_custom_column(self.two, "#arc", value, series_index="auto")
            with CalibreDB(self.db_path) as db:
                self.assertEqual(db.field(self.two, "#arc"), "Saga")
                self.assertEqual(db.field(self.two, "#arc_index"), 5.0)
        for value in ([""], [None], ["  "]):
            with self.assertRaisesRegex(ValueError, "nonempty custom series"):
                self.wdb.set_custom_column(self.two, "#arc", value, series_index=2.0)

    def test_new_column_skips_an_orphaned_link_table_number(self):
        self.wdb.conn.execute(
            "CREATE TABLE books_custom_column_9_link (book INTEGER, value INTEGER)"
        )
        self.wdb.conn.commit()
        self.assertEqual(self.wdb.create_custom_column("late", "Late", "text"), 10)


class TestSeriesMergeScope(unittest.TestCase):
    """Issue #338: merge numbering touches only the merged series' rows."""

    def test_builtin_and_custom_merges_number_alike(self):
        from cquarry.write import create_library

        root = self.enterContext(tempfile.TemporaryDirectory())
        with WritableCalibreDB(create_library(os.path.join(root, "lib"))) as wdb:
            wdb.create_custom_column("saga", "Saga", "series")
            books = [wdb.add_book(f"Book {n}", ["A"]) for n in range(4)]
            for book, name, index in zip(
                books, ("New", "New", "Old", "Old"), (1, 4, 2, 9), strict=True
            ):
                wdb.set_series(book, name, index)
                wdb.set_custom_column(book, "#saga", name, series_index=index)
            wdb.rename_entity("series", "Old", "New")
            wdb.rename_entity("#saga", "Old", "New")
            builtin = [
                row[0]
                for row in wdb.conn.execute(
                    "SELECT series_index FROM books ORDER BY id"
                )
            ]
            custom = [
                row[0]
                for row in wdb.conn.execute(
                    "SELECT extra FROM books_custom_column_1_link ORDER BY book"
                )
            ]
            self.assertEqual(builtin, custom)
            self.assertEqual(builtin[:2], [1.0, 4.0])
            self.assertEqual(len(set(builtin)), 4)
