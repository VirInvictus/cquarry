"""CalibreDB db_annotations tests (split from tests/test_db.py, issue #166; method names kept)."""

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB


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

    def test_limits_and_order_are_validated(self):
        # Issue #593: these used to answer with the wrong rows or order.
        with CalibreDB(self.db_path) as db:
            calls = {
                "positions": lambda n: db.get_last_read_positions(limit=n),
                "search": lambda n: db.search_annotations("heaven", limit=n),
                "empty search": lambda n: db.search_annotations(" ", limit=n),
            }
            for name, call in calls.items():
                for limit, error in (
                    (True, TypeError),
                    (1.5, TypeError),
                    ("1", TypeError),
                    (-1, ValueError),
                ):
                    with self.subTest(call=name, limit=limit):
                        self.assertRaisesRegex(error, "limit", call, limit)
                for limit in (None, 0, 5):
                    call(limit)
            self.assertEqual(db.search_annotations("heaven", limit=0), [])
            for order in ("timestamp", "EPOCH", ""):
                with (
                    self.subTest(order_by=order),
                    self.assertRaisesRegex(ValueError, "'pos_frac', 'epoch'"),
                ):
                    db.get_last_read_positions(order_by=order)

    def test_missing_fts_table_degrades_and_locks_propagate(self):
        # #381: the inverted guard made "no such table" raise and made
        # BUSY/IOERR degrade. Both arms are pinned here: drop the FTS
        # tables -> the documented [] / 0 degrade; raise BUSY -> it
        # propagates. An FTS5 SYNTAX error keeps raising in both arms.
        con = sqlite3.connect(self.db_path)
        con.executescript(
            "DROP TABLE annotations_fts_stemmed; DROP TABLE annotations_fts;"
        )
        con.commit()
        con.close()
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search_annotations("heaven"), [])
            self.assertEqual(db.annotation_search_count("heaven"), 0)

        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE VIRTUAL TABLE annotations_fts USING fts5(searchable_text,
                content='annotations', content_rowid='id',
                tokenize='unicode61 remove_diacritics 2');
            CREATE VIRTUAL TABLE annotations_fts_stemmed USING fts5(searchable_text,
                content='annotations', content_rowid='id',
                tokenize='porter unicode61 remove_diacritics 2');
            """
        )
        con.commit()
        con.close()

        class _LockedConnection:
            def __getattr__(self, name):
                return getattr(self._inner, name)

            def execute(self, sql, params=()):
                if "annotations_fts" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, params)

        with (
            CalibreDB(self.db_path) as db,
            self.assertRaises(sqlite3.OperationalError),
        ):
            locked = _LockedConnection()
            locked._inner = db.conn
            db.conn = locked
            try:
                db.search_annotations("heaven")
            finally:
                db.conn = locked._inner

        with (
            CalibreDB(self.db_path) as db,
            self.assertRaises(sqlite3.OperationalError),
        ):
            locked = _LockedConnection()
            locked._inner = db.conn
            db.conn = locked
            try:
                db.annotation_search_count("heaven")
            finally:
                db.conn = locked._inner

        with (
            CalibreDB(self.db_path) as db,
            self.assertRaises(sqlite3.OperationalError),
        ):
            db.search_annotations("AND")  # fts5 syntax error keeps raising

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

    def test_missing_fts_tables_give_empty_results(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript("""
                DROP TABLE annotations_fts;
                DROP TABLE annotations_fts_stemmed;
            """)
        with CalibreDB(self.db_path) as db:
            for stemmed in (True, False):
                with self.subTest(stemmed=stemmed):
                    self.assertEqual(
                        db.search_annotations("heaven", stemmed=stemmed), []
                    )
                    self.assertEqual(
                        db.annotation_search_count("heaven", stemmed=stemmed), 0
                    )

    def test_missing_annotation_column_gives_empty_results(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("ALTER TABLE annotations RENAME COLUMN annot_data TO old_data")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search_annotations("heaven"), [])
            self.assertEqual(db.annotation_search_count("heaven"), 0)

    def test_search_propagates_lock_and_io_errors(self):
        from unittest.mock import patch

        with CalibreDB(self.db_path) as db, patch.object(db, "conn") as conn:
            for code, message in (
                (sqlite3.SQLITE_BUSY, "database is locked"),
                (sqlite3.SQLITE_IOERR, "disk I/O error"),
            ):
                error = sqlite3.OperationalError(message)
                error.sqlite_errorcode = code
                conn.execute.side_effect = error
                for method in (db.search_annotations, db.annotation_search_count):
                    with self.subTest(code=code, method=method.__name__):
                        with self.assertRaises(sqlite3.OperationalError) as raised:
                            method("heaven")
                        self.assertIs(raised.exception, error)

    def test_search_propagates_invalid_fts_queries(self):
        with CalibreDB(self.db_path) as db:
            for query in (
                "AND",
                '"unclosed',
                "unknown:heaven",
                '"a.annot_data":heaven',
                '"no such table":heaven',
            ):
                for method in (db.search_annotations, db.annotation_search_count):
                    with (
                        self.subTest(query=query, method=method.__name__),
                        self.assertRaises(sqlite3.OperationalError),
                    ):
                        method(query)

    def test_count_and_empty_query(self):
        db = CalibreDB(self.db_path)
        try:
            self.assertEqual(db.annotation_search_count("heaven"), 1)
            self.assertEqual(db.annotation_search_count("heaven", book_id=2), 0)
            self.assertEqual(db.search_annotations("   "), [])
            self.assertEqual(db.annotation_search_count(""), 0)
        finally:
            db.close()

    def test_scoped_count_matches_unbounded_scoped_rows(self):
        # Issue #226: the count shares the row search's WHERE construction,
        # so a scoped count equals the unbounded scoped row search for the
        # same request -- across books, users, types, and removed flags --
        # and an explicit empty scope is empty on both sides.
        from contextlib import closing

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executescript("""
                INSERT INTO annotations (id, book, format, annot_id, annot_type,
                    user_type, user, annot_data, searchable_text) VALUES
                (10, 1, 'EPUB', 'a10', 'highlight', 'local', 'amy',
                 '{"type": "highlight"}', 'shared word one'),
                (11, 2, 'EPUB', 'a11', 'bookmark', 'local', 'bob',
                 '{"type": "highlight"}', 'shared word two'),
                (12, 2, 'EPUB', 'a12', 'highlight', 'device', 'amy',
                 '{"type": "highlight", "removed": true}', 'shared word three'),
                (13, 3, 'EPUB', 'a13', 'highlight', 'local', 'amy',
                 '{"type": "highlight"}', 'shared word four');
            """)
        db = CalibreDB(self.db_path)
        try:
            self.assertEqual(
                [r["id"] for r in db.search_annotations("word")], [10, 11, 13]
            )
            self.assertEqual(db.annotation_search_count("word"), 3)
            self.assertEqual(
                [r["id"] for r in db.search_annotations("word", book_ids=[2])], [11]
            )
            self.assertEqual(db.annotation_search_count("word", book_ids=[2]), 1)
            self.assertEqual(
                [r["id"] for r in db.search_annotations("word", user="amy")], [10, 13]
            )
            self.assertEqual(db.annotation_search_count("word", user="amy"), 2)
            self.assertEqual(
                [
                    r["id"]
                    for r in db.search_annotations("word", annotation_type="bookmark")
                ],
                [11],
            )
            self.assertEqual(
                db.annotation_search_count("word", annotation_type="bookmark"), 1
            )
            # Combined scopes intersect; the removed row stays hidden.
            self.assertEqual(
                db.annotation_search_count("word", book_id=2, user="amy"), 0
            )
            self.assertEqual(db.annotation_search_count("word", book_id=2), 1)
            # An explicit empty scope is empty on both sides.
            self.assertEqual(db.search_annotations("word", book_ids=[]), [])
            self.assertEqual(db.annotation_search_count("word", book_ids=[]), 0)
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


class TestNoteResourceMetadata413(unittest.TestCase):
    """#413: a symlinked .metadata sidecar is refused like the resource
    files themselves, and the remaining readers refuse bool ids."""

    def setUp(self):
        self.temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        res_dir = os.path.join(self.temp_dir, ".calnotes", "resources", "ab")
        os.makedirs(res_dir)
        self.res_file = os.path.join(res_dir, "ab1234")
        with open(self.res_file, "wb") as f:
            f.write(b"img")
        self.secret = os.path.join(self.temp_dir, "secret.json")
        with open(self.secret, "w", encoding="utf-8") as f:
            json.dump({"name": "leaked.png"}, f)

    def test_symlinked_metadata_sidecar_is_refused(self):
        os.symlink(self.secret, self.res_file + ".metadata")
        with CalibreDB(self.db_path) as db:
            filename, _mime = db._note_resource_metadata(
                self.res_file, "sha256", "ab1234"
            )
        self.assertIsNone(filename)
        with open(self.secret, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"name": "leaked.png"})

    def test_plain_metadata_sidecar_still_answers(self):
        with open(self.res_file + ".metadata", "w", encoding="utf-8") as f:
            json.dump({"name": "cover.png"}, f)
        with CalibreDB(self.db_path) as db:
            filename, _mime = db._note_resource_metadata(
                self.res_file, "sha256", "ab1234"
            )
        self.assertEqual(filename, "cover.png")

    def test_bool_ids_are_refused_by_the_annotation_readers(self):
        with CalibreDB(self.db_path) as db:
            with self.assertRaises(TypeError):
                db.get_annotations(book_id=True)
            with self.assertRaises(TypeError):
                db.export_annotations_markdown(book_id=True)
            with self.assertRaises(TypeError):
                db.get_last_read_positions(book_id=True)
            with self.assertRaises(TypeError):
                db.get_entity_notes(item=True)
            with self.assertRaises(TypeError):
                db.get_entity_note_resources(True, "authors")
            with self.assertRaises(TypeError):
                db.export_note_html("authors", item_id=True)
            with self.assertRaises(TypeError):
                db.export_note_text("authors", item_id=True)
