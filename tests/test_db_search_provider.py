"""CalibreDB db_search_provider tests (split from tests/test_db.py, issue #166; method names kept)."""

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from test_db_hydration import _make_library

from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB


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
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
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
        self.addCleanup(self.db.close)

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


class TestCustomColumnIdCastAndComposite(unittest.TestCase):
    """L2.5/L2.12: a corrupt store's TEXT custom_columns.id must never
    reach f-string SQL raw (the Wave-13 quoted-identifier defense's
    siblings), and composite columns read as a documented empty (computed,
    not stored) instead of a stderr warning from a failed table probe."""

    def _make(self, col_id, datatype="text", storage=True):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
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

    def test_bool_id_across_caches(self):
        for stage in ("cold", "single", "bulk"):
            if stage == "bulk":
                self.db.get_all_books()
            for value in (True, False):
                with (
                    self.subTest(stage=stage, value=value),
                    self.assertRaises(TypeError),
                ):
                    self.db.composite_value(value, "{title}")
            self.assertEqual(self.db.composite_value(1, "{title}"), "Old Book")

    def test_field_and_literal(self):
        self.assertEqual(
            self.db.composite_value(1, "{title} by unknown"), "Old Book by unknown"
        )

    def test_field_functions_are_distinct_from_format_specs(self):
        from cquarry.template import TemplateError, evaluate_template

        row = {
            "title": "Dune",
            "pubdate": "2024-06-15T00:00:00",
            "identifiers": {"lcc": "QA76.73", "storygraph": "other"},
        }
        for template, expected in (
            ("{identifiers:select(lcc)}", "QA76.73"),
            ("{identifiers:select(LCC)}", ""),
            ("{identifiers:select(isbn)}", ""),
            ("{title:select(lcc)}", ""),
            ("{title:uppercase()}", ""),
            ("Prefix {title:>10:uppercase()}", ""),
            ("{title} {uppercase(title)}", ""),
            ("{title:>6}", "  Dune"),
            ("{title:(<6}", "Dune(("),
            ("{pubdate:%Y (%m)}", "2024 (06)"),
            ("{pubdate:year(%Y)}", "year(2024)"),
        ):
            with self.subTest(template=template):
                self.assertEqual(evaluate_template(template, row), expected)
        self.assertEqual(evaluate_template("{identifiers:select(lcc)}", {}), "")
        with self.assertRaises(TemplateError):
            evaluate_template("{title:uppercase()} {", row)

    def test_date_format_with_parentheses_keeps_other_tokens(self):
        from cquarry.template import evaluate_template

        for field in ("pubdate", "timestamp", "last_modified"):
            template = f"{{title}} ({{{field}:year(%Y)}})"
            for value, expected in (
                ("2024-06-15", "Sample (year(2024))"),
                ("0101-01-01 00:00:00+00:00", "Sample ()"),
                (None, "Sample ()"),
                ("", "Sample ()"),
            ):
                with self.subTest(field=field, value=value):
                    self.assertEqual(
                        evaluate_template(template, {"title": "Sample", field: value}),
                        expected,
                    )

    def test_custom_date_format_keeps_existing_value_based_detection(self):
        from cquarry.template import evaluate_template

        for date, expected in (
            ("2024-06-15", "Sample (year(2024))"),
            ("0101-01-01", "Sample ()"),
        ):
            with self.subTest(date=date):
                self.assertEqual(
                    evaluate_template(
                        "{title} ({#some_date:year(%Y)})",
                        {"title": "Sample"},
                        {"#some_date": date},
                    ),
                    expected,
                )

    def test_unsupported_complex_calls_blank_the_whole_template(self):
        from cquarry.template import TemplateError, evaluate_template

        row = {"title": "Sample", "identifiers": {"lcc": "QA76"}, "pubdate": None}
        for token in (
            "{title:a:b:uppercase()}",
            "{title:foo.bar()}",
            "{title:foo-bar()}",
            "{identifiers:%s:uppercase()}",
            "{identifiers:a:b:select(lcc)}",
            "{foo.bar(title)}",
            "{foo-bar(title)}",
            "{title:a:b:uppercase(%s)}",
            "{unknown:uppercase(%s)}",
        ):
            with self.subTest(token=token):
                self.assertEqual(evaluate_template("Prefix " + token, row), "")
        with self.assertRaises(TemplateError):
            evaluate_template("{title:a:b:uppercase()} {", row)
        for date in (None, "", "2024-06-15", "0101-01-01"):
            for token in (
                "{pubdate:a:b:uppercase(%s)}",
                "{pubdate:%s:uppercase()}",
                "{pubdate:foo.bar(%Y)}",
            ):
                with self.subTest(date=date, token=token):
                    self.assertEqual(
                        evaluate_template("Prefix " + token, {**row, "pubdate": date}),
                        "",
                    )

    def test_chained_and_prefixed_date_calls_blank_the_template(self):
        # Issue #581: a "%" let these through as date formats.
        from cquarry.template import evaluate_template

        for spec in (
            "year(%Y):uppercase()",
            "a:uppercase(%Y)",
            "year(%Y) month(%m)",
            "year(%Y):x",
            "upper(year(%Y))",
        ):
            for date in ("2024-06-15", "0101-01-01", "", None):
                with self.subTest(spec=spec, date=date):
                    template = f"Prefix {{pubdate:{spec}}}"
                    self.assertEqual(evaluate_template(template, {"pubdate": date}), "")
        for spec, expected in (
            ("date(%Y-%m-%d)", "date(2024-06-15)"),
            ("at(%H:%M)", "at(00:00)"),
            ("year(%Y) AD", "year(2024) AD"),
            ("prefix:%Y", "prefix:2024"),
        ):
            with self.subTest(spec=spec):
                self.assertEqual(
                    evaluate_template(f"{{pubdate:{spec}}}", {"pubdate": "2024-06-15"}),
                    expected,
                )

    def test_an_unsupported_call_stops_field_lookups_only(self):
        from cquarry.template import TemplateError, evaluate_template

        class Row(dict):
            def get(self, name, default=None):
                read.append(name)
                return super().get(name, default)

        read = []
        row = Row(title="Sample", publisher="Tor")
        template = "{publisher} {uppercase(title)} {title} {publisher:>9}"
        self.assertEqual(evaluate_template(template, row), "")
        self.assertEqual(read, ["publisher"])
        # A malformed rest is still an error, not a blank.
        for rest in ("{", "}", "{title", "{ifempty(title)}"):
            with self.subTest(rest=rest), self.assertRaises(TemplateError):
                evaluate_template("{title:uppercase()} " + rest, row)

    def test_identifier_select_trims_outer_whitespace_only(self):
        from cquarry.template import evaluate_template

        row = {"identifiers": {"lcc": "QA76", " lcc ": "wrong", "": "wrong"}}
        self.assertEqual(evaluate_template("{identifiers:select( lcc )}", row), "QA76")
        self.assertEqual(evaluate_template("{identifiers:select( LCC )}", row), "")
        self.assertEqual(evaluate_template("{identifiers:select(   )}", row), "")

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

    def test_template_quoted_parens_sentinel_and_union_strings(self):
        # Issue #252: three evaluator edges. Quoted literals may carry
        # parentheses; sentinel dates suppress without a % spec (the
        # ifempty probe agrees with the %Y form); list_union splits
        # string arguments on the separator like every list field.
        from cquarry.template import evaluate_template

        sentinel = {"pubdate": "0101-01-01 00:00:00+00:00"}
        self.assertEqual(
            evaluate_template("{ifempty(series, '(standalone)')}", {"series": ""}),
            "(standalone)",
        )
        self.assertEqual(
            evaluate_template("{strcat(title, ' (2nd ed)')}", {"title": "T"}),
            "T (2nd ed)",
        )
        self.assertEqual(evaluate_template("{pubdate}", sentinel), "")
        self.assertEqual(
            evaluate_template("{ifempty(pubdate, 'Undated')}", sentinel), "Undated"
        )
        # A real date still renders unformatted, and a text value that
        # merely starts like the sentinel is not a date.
        self.assertEqual(
            evaluate_template("{pubdate}", {"pubdate": "2024-06-15 00:00:00+00:00"}),
            "2024-06-15 00:00:00+00:00",
        )
        self.assertEqual(
            evaluate_template("{notes}", {"notes": "0101-01-01 was the deadline"}),
            "0101-01-01 was the deadline",
        )
        self.assertEqual(
            evaluate_template(
                "{list_union(tags, 'sci-fi, fantasy', ', ')}", {"tags": ["sci-fi"]}
            ),
            "sci-fi, fantasy",
        )
        self.assertEqual(
            evaluate_template(
                "{list_union(tags, authors, ', ')}",
                {"tags": ["sci-fi"], "authors": ["X"]},
            ),
            "sci-fi, X",
        )

    def test_list_union_empty_separator_sentinel_and_bool(self):
        # Issue #274: an empty separator must surface as TemplateError (not
        # a raw ValueError), sentinel dates and booleans inside list_union
        # follow _render()'s rules.
        from cquarry.template import TemplateError, evaluate_template

        with self.assertRaises(TemplateError):
            evaluate_template(
                "{list_union(tags, series, '')}", {"tags": ["a"], "series": "b"}
            )
        self.assertEqual(
            evaluate_template(
                "{list_union(pubdate, tags)}",
                {"pubdate": "0101-01-01 00:00:00+00:00", "tags": ["SciFi"]},
            ),
            "SciFi",
        )
        self.assertEqual(
            evaluate_template(
                "{list_union(has_cover, tags)}",
                {"has_cover": True, "tags": ["SciFi"]},
            ),
            "1, SciFi",
        )
        self.assertEqual(
            evaluate_template(
                "{list_union(pubdate, tags)}",
                {
                    "pubdate": ["0101-01-01 00:00:00+00:00"],
                    "tags": ["SciFi"],
                },
            ),
            "SciFi",
        )

    def test_template_args_pattern_fails_linearly(self):
        # 2.19.2 review fix: the args branches must stay first-char
        # DISJOINT. A catch-all that also matched quote characters made
        # every '' pair decompose two ways -- exponentially slow on a
        # malformed template (hostile stored composite templates are
        # the same threat model as the safe_regex screen). 60 quotes
        # cost ~hours under the exponential shape and microseconds
        # under the disjoint one; the coarse bound only has to
        # separate those two worlds.
        import time

        from cquarry.template import evaluate_template

        template = "{ifempty(" + "'" * 60 + "}"
        start = time.monotonic()
        # The malformed shape falls to the field branch and renders ""
        # (safe degradation); what must never happen is the exponential
        # re-scan.
        self.assertEqual(evaluate_template(template, {}), "")
        self.assertLess(time.monotonic() - start, 5.0, "args scan went exponential")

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

    def test_numeric_string_composite_id_resolves_custom_fields_cold_and_warm(self):
        for warm in (False, True):
            with self.subTest(warm=warm):
                if warm:
                    self.db.get_all_books()
                self.assertEqual(
                    self.db.composite_value("1", "{title} ({#theme})"), "Dune (Desert)"
                )
                self.assertEqual(self.db.composite_value("unknown", "{title}"), "")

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

    def test_identifier_composite_search_uses_only_the_selected_key(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE identifiers (book INTEGER, type TEXT, val TEXT);
                INSERT INTO identifiers VALUES
                    (1, 'lcc', 'QA76.73'), (2, 'storygraph', 'other');
                INSERT INTO custom_columns
                    (id, label, name, datatype, display) VALUES
                    (7, 'lcc', 'LCC', 'composite',
                     '{"composite_template": "{identifiers:select(lcc)}"}'),
                    (8, 'upper', 'Uppercase', 'composite',
                     '{"composite_template": "Prefix {title:uppercase()}"}');
                """
            )
        self.db.refresh()
        for query, expected in (
            ("#lcc:true", {1}),
            ("#lcc:false", {2}),
            ("#lcc:=QA76.73", {1}),
            ("#lcc:storygraph", set()),
            ("#upper:true", set()),
            ("#upper:Prefix", set()),
        ):
            with self.subTest(query=query):
                self.assertEqual(self.db.search(query), expected)

    def test_complex_calls_do_not_create_composite_search_matches(self):
        columns = (
            ("date_fmt", "{title} ({pubdate:year(%Y)})"),
            ("selected", "{identifiers:select( lcc )}"),
            ("chained", "Prefix {title:a:b:uppercase()}"),
            ("dotted", "Prefix {title:foo.bar()}"),
            ("hyphenated", "Prefix {title:foo-bar()}"),
            ("percent", "Prefix {identifiers:%s:uppercase()}"),
            ("chain_select", "Prefix {identifiers:a:b:select(lcc)}"),
        )
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE identifiers (book INTEGER, type TEXT, val TEXT);
                INSERT INTO identifiers VALUES (1, 'lcc', 'QA76');
                UPDATE books SET pubdate = NULL WHERE id = 1;
                UPDATE books SET pubdate = '' WHERE id = 2;
                """
            )
            conn.executemany(
                "INSERT INTO custom_columns (id, label, name, datatype, display) "
                "VALUES (?, ?, ?, 'composite', ?)",
                [
                    (i, label, label, json.dumps({"composite_template": template}))
                    for i, (label, template) in enumerate(columns, 7)
                ],
            )
            conn.commit()
        self.db.refresh()
        self.assertEqual(self.db.search("#date_fmt:true"), {1, 2})
        self.assertEqual(self.db.search("#selected:=QA76"), {1})
        for label, _template in columns[2:]:
            with self.subTest(label=label):
                self.assertEqual(self.db.search(f"#{label}:true"), set())
                self.assertEqual(self.db.search(f"#{label}:Prefix"), set())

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

    def test_empty_separator_composite_list_union_survives_search(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO custom_columns (id, label, name, datatype, "
                "is_multiple, display, normalized) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    7,
                    "emptysep",
                    "EmptySep",
                    "composite",
                    1,
                    (
                        "{\"composite_template\": \"{list_union(tags, #theme, '', '')}\", "
                        '"make_category": true}'
                    ),
                    0,
                ),
            )
            conn.commit()
        self.db.refresh()
        self.assertEqual(self.db.field(1, "#emptysep"), [])
        self.assertEqual(self.db.search("#emptysep:Classic"), set())
        self.assertEqual(self.db.search("#emptysep:true"), set())
        self.assertEqual(self.db.search("Classic"), {1})
        self.assertEqual(
            self.db.get_categories(include_composites=True)["#emptysep"], []
        )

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


class TestCustomLocationMapParity(unittest.TestCase):
    """Issue #210 review pass: the shared translation must not re-add the
    synthetic series-index location for NON-series columns (the leftover
    loop made `#genre_index:false` match every book and clobber a real
    `x_index` column's datatype), and the series promotion stays."""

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
    CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT, extra REAL);
    CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
    CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
    CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
    CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT,
        uncompressed_size INT, name TEXT);
    CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INT, type TEXT, val TEXT);
    CREATE TABLE comments (id INTEGER PRIMARY KEY, book INT, text TEXT);
    CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
    CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT UNIQUE,
        name TEXT, datatype TEXT, mark_for_delete BOOL DEFAULT 0,
        editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
        is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0);
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        p = os.path.join(self.temp_dir, "metadata.db")
        c = sqlite3.connect(p)
        c.executescript(self._SCHEMA)
        c.execute(
            "INSERT INTO books (id, title, sort, path) VALUES (1, 'T', 'T', 'A/T (1)')"
        )
        c.commit()
        c.close()
        self.db_path = p

    def test_non_series_column_gains_no_index_location(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO custom_columns (label, name, datatype, is_multiple)"
            " VALUES ('genre', 'Genre', 'text', 1)"
        )
        conn.commit()
        conn.close()
        with CalibreDB(self.db_path) as db:
            locs = db.custom_locations()
        self.assertNotIn("#genre_index", locs)
        self.assertEqual(locs.get("#genre"), "text_multi")

    def test_real_x_index_column_is_not_clobbered(self):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO custom_columns (label, name, datatype) VALUES (?,?,?)",
            [("x", "X", "text"), ("x_index", "X index", "text")],
        )
        conn.commit()
        conn.close()
        with CalibreDB(self.db_path) as db:
            locs = db.custom_locations()
        # The real #x_index column keeps its TEXT datatype; no synthetic
        # float location is written over it.
        self.assertEqual(locs.get("#x_index"), "text")

    def test_series_column_still_promotes_the_index(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO custom_columns (label, name, datatype) VALUES ('myser', 'MySer', 'series')"
        )
        conn.commit()
        conn.close()
        with CalibreDB(self.db_path) as db:
            locs = db.custom_locations()
        self.assertEqual(locs.get("#myser"), "text")
        self.assertEqual(locs.get("#myser_index"), "float")


class TestCompositeQueryBudget(unittest.TestCase):
    """Issue #333: a composite sweep hydrates once, and a dossier reuses
    the row it already fetched."""

    def setUp(self):
        from cquarry.write import WritableCalibreDB, create_library

        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.create, self.writer = create_library, WritableCalibreDB

    def _library(self, name, books):
        path = self.create(os.path.join(self.root, name))
        with self.writer(path) as wdb:
            wdb.create_custom_column(
                "summary",
                "Summary",
                "composite",
                display={"composite_template": "{title} by {authors}"},
            )
            ids = [wdb.add_book(f"Book {n}", ["Author"]) for n in range(books)]
        return path, ids

    def _count(self, path, call):
        with CalibreDB(path) as db:
            statements = []
            db.conn.set_trace_callback(statements.append)
            result = call(db)
            db.conn.set_trace_callback(None)
            return result, len(statements)

    def test_search_cost_does_not_grow_with_the_library(self):
        costs = []
        for name, size in (("small", 10), ("large", 40)):
            path, ids = self._library(name, size)
            found, cost = self._count(path, lambda db: db.search("#summary:Book"))
            self.assertEqual(found, set(ids))
            costs.append(cost)
        self.assertEqual(costs[0], costs[1])

    def test_dossiers_reuse_their_row_and_never_hydrate(self):
        from unittest.mock import patch

        path, ids = self._library("lib", 5)
        with CalibreDB(path) as db:
            with (
                patch.object(db, "get_book", wraps=db.get_book) as single,
                patch.object(db, "get_all_books", wraps=db.get_all_books) as bulk,
            ):
                for book_id in ids:
                    dossier = db.get_book_dossier(book_id)
                    self.assertTrue(
                        dossier["custom_columns"]["#summary"]["value"].startswith(
                            dossier["book"]["title"]
                        )
                    )
            self.assertEqual(single.call_count, len(ids))
            bulk.assert_not_called()


class TestSharedPreferenceReads(unittest.TestCase):
    """Issue #338: the named readers share one cached preferences read."""

    def test_one_query_serves_every_reader(self):
        from cquarry.write import create_library

        root = self.enterContext(tempfile.TemporaryDirectory())
        path = create_library(os.path.join(root, "lib"))
        with WritableCalibreDB(path) as wdb:
            wdb.set_preference("virtual_libraries", {"One": "title:a"})
            wdb.set_preference("saved_searches", {"Two": "title:b"})
            wdb.conn.execute(
                "INSERT INTO preferences (key, val) VALUES ('virt_libs_order', ?)",
                ('{"One": 0}',),
            )
            wdb.conn.commit()
        with CalibreDB(path) as db:
            statements = []
            db.conn.set_trace_callback(statements.append)
            for _ in range(2):
                self.assertEqual(db.get_virtual_libraries(), {"One": "title:a"})
                self.assertEqual(db.get_saved_searches(), {"Two": "title:b"})
                self.assertEqual(
                    db.get_vl_ui_state(), {"hidden": [], "order": {"One": 0}}
                )
            db.conn.set_trace_callback(None)
            self.assertEqual(len(statements), 1, statements)
            db.get_saved_searches().clear()
            self.assertEqual(db.get_saved_searches(), {"Two": "title:b"})
            self.assertEqual(db.get_virtual_libraries(), {"One": "title:a"})
            with WritableCalibreDB(path) as wdb:
                wdb.set_preference("saved_searches", {"Three": "title:c"})
            db.refresh()
            self.assertEqual(db.get_saved_searches(), {"Three": "title:c"})
