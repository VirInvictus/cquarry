"""WritableCalibreDB write_prefs tests (split from tests/test_write.py, issue #166; method names kept)."""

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
from datetime import UTC, datetime

from cquarry.db import CalibreDB
from cquarry.write import (
    WritableCalibreDB,
)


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

    def test_preference_readers_decode_calibre_values(self):
        from cquarry._write_prefs import _WriteValidationProvider

        encoded = {
            "names": {"__class__": "set", "__value__": ["tags", "tags"]},
            "date": {
                "__class__": "datetime.datetime",
                "__value__": "2026-01-02T00:00:00Z",
            },
            "data": {"__class__": "bytearray", "__value__": "YWJj"},
        }
        expected = {
            "names": {"tags"},
            "date": datetime(2026, 1, 2, tzinfo=UTC),
            "data": bytearray(b"abc"),
        }
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO preferences(key, val) VALUES ('sample', ?)",
                (json.dumps(encoded),),
            )
            provider = _WriteValidationProvider(wdb.conn)
            self.assertEqual(provider._pref("sample"), expected)
            self.assertEqual(wdb._read_pref_map("sample"), expected)
            self.assertEqual(wdb._read_pref_raw("sample"), (True, expected))

    def test_preference_readers_keep_missing_and_malformed_values_distinct(self):
        from cquarry._write_prefs import _WriteValidationProvider

        with WritableCalibreDB(self.db_path) as wdb:
            provider = _WriteValidationProvider(wdb.conn)
            self.assertEqual(wdb._read_pref_raw("missing"), (False, None))
            for raw in ("not JSON", "  "):
                wdb.conn.execute(
                    "INSERT OR REPLACE INTO preferences(key, val) VALUES ('bad', ?)",
                    (raw,),
                )
                self.assertIsNone(provider._pref("bad"))
                self.assertEqual(wdb._read_pref_map("bad"), {})
                self.assertEqual(wdb._read_pref_raw("bad"), (True, raw))

    def test_renames_preserve_unrelated_tagged_values(self):
        tag = {"__class__": "set", "__value__": ["B", "A", "B"]}
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_preference("virtual_libraries", {"Old": "tags:Wing"})
            wdb._write_pref_json("saved_searches", {"Old": "tags:Wing", "Other": tag})
            wdb._write_pref_json("virt_libs_order", {"Old": 1, "Other": tag})
            wdb._write_pref_json("virt_libs_hidden", ["Old", tag])
            wdb.conn.commit()
            wdb.virtual_library_rename("Old", "New")
            wdb.saved_search_rename("Old", "New")
        self.assertEqual(
            self._pref("saved_searches"), {"New": "tags:Wing", "Other": tag}
        )
        self.assertEqual(self._pref("virt_libs_order"), {"New": 1, "Other": tag})
        self.assertEqual(self._pref("virt_libs_hidden"), ["New", tag])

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


class TestSavedSearchCaseCollisions(unittest.TestCase):
    """Issue #251: the engine resolves saved-search names
    case-insensitively, so an add re-cases the existing entry instead of
    shadowing it, and a rename onto a case-variant of a DIFFERENT entry
    is the same overwrite refusal."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        from cquarry.write import create_library

        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")

    def test_add_re_cases_instead_of_shadowing(self):
        from cquarry.db import CalibreDB
        from cquarry.write import WritableCalibreDB

        with WritableCalibreDB(self.db_path) as wdb:
            wdb.saved_search_add("MySearch", "tags:SF")
            wdb.saved_search_add("mysearch", "tags:Fantasy")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_saved_searches(), {"mysearch": "tags:Fantasy"})

    def test_rename_onto_case_variant_of_another_entry_refuses(self):
        from cquarry.write import WritableCalibreDB

        with WritableCalibreDB(self.db_path) as wdb:
            wdb.saved_search_add("Alpha", "tags:A")
            wdb.saved_search_add("Beta", "tags:B")
            with self.assertRaises(ValueError):
                wdb.saved_search_rename("Alpha", "beta")
            # A case-only re-case of the SAME entry stays allowed.
            self.assertTrue(wdb.saved_search_rename("Alpha", "ALPHA"))


class TestAnnotationIdAndUserCategoryGuards(unittest.TestCase):
    """Issue #329: booleans are not IDs, and user-category members need
    text values and locations."""

    def setUp(self):
        from cquarry.write import create_library

        root = self.enterContext(tempfile.TemporaryDirectory())
        self.wdb = self.enterContext(
            WritableCalibreDB(create_library(os.path.join(root, "lib")))
        )
        book = self.wdb.add_book("Book", ["Alice"])
        self.wdb.conn.execute(
            "INSERT INTO annotations (id, book, format, user_type, user, timestamp, "
            "annot_id, annot_type, annot_data, searchable_text) VALUES "
            "(1, ?, 'EPUB', 'local', 'viewer', 100.0, 'u1', 'highlight', '{}', 'hi')",
            (book,),
        )
        self.wdb.conn.commit()

    def test_boolean_annotation_ids_are_refused(self):
        with self.assertRaises(TypeError):
            self.wdb.delete_annotations([True])
        with self.assertRaises(TypeError):
            self.wdb.reindex_annotations(book_ids=[True])
        self.assertEqual(
            self.wdb.conn.execute("SELECT annot_data FROM annotations").fetchone()[0],
            "{}",
        )
        self.assertEqual(self.wdb.delete_annotations(iter([1])), 1)

    def test_user_category_members_need_text(self):
        for member in ([123, "tags"], ["x", None], ["x", " "], [None, "tags"], ["x"]):
            with self.subTest(member=member), self.assertRaises(ValueError):
                self.wdb.set_preference("user_categories", {"Bad": [member]})
        self.assertTrue(
            self.wdb.set_preference(
                "user_categories", {"Good": [["x", "tags"], ["y", "authors", 0]]}
            )
        )


class TestValidationHierarchySeparators(unittest.TestCase):
    """Issue #336: write-time validation sees the library's separators."""

    def test_provider_matches_the_reader(self):
        from cquarry._write_prefs import _WriteValidationProvider
        from cquarry.db import CalibreDB
        from cquarry.write import WritableCalibreDB, create_library

        root = self.enterContext(tempfile.TemporaryDirectory())
        path = create_library(root)
        with WritableCalibreDB(path) as wdb:
            provider = _WriteValidationProvider(wdb.conn)
            self.assertEqual(provider.hierarchy_separators(), {})
            wdb.set_preference("categories_using_hierarchy", ["tags", "series"])
            wdb.set_preference("categories_hierarchy_separators", {"tags": "/"})
            self.assertEqual(
                provider.hierarchy_separators(), {"tags": "/", "series": "."}
            )
        with CalibreDB(path) as db:
            self.assertEqual(
                db.get_hierarchy_separators(), {"tags": "/", "series": "."}
            )
