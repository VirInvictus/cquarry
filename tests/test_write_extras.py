"""WritableCalibreDB write_extras tests (split from tests/test_write.py, issue #166; method names kept)."""

from _write_fixtures import (
    _WRITE_SCHEMA,
    _WriteSideFixture,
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
import time
import unittest
from contextlib import closing
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.write import (
    WritableCalibreDB,
)


class TestExtraFiles(unittest.TestCase):
    def setUp(self):
        from contextlib import closing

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

    def test_auto_rename_skips_a_file_shaped_conflict_name(self):
        # A regular file occupying upstream's conflict-directory name
        # must not raise FileExistsError from makedirs (#358); the next
        # number's directory is the writable shape.
        self._book_dir()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_data_file(1, "file.txt", b"v1")
            wdb.add_data_file(1, "merge conflict", b"a file, not a directory")
            renamed = wdb.add_data_file(1, "file.txt", b"v2", auto_rename=True)
            self.assertEqual(renamed, "merge conflict 1/file.txt")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_data_file(1, "merge conflict 1/file.txt"), b"v2")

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


class TestLegacyExtraFileRemoval(unittest.TestCase):
    """Issue #336: a listed legacy name is removable; escapes are not."""

    @unittest.skipUnless(os.name == "posix", "names only POSIX can store")
    def test_windows_unsafe_names_are_removable(self):
        from cquarry.write import create_library

        root = self.enterContext(tempfile.TemporaryDirectory())
        with WritableCalibreDB(create_library(root)) as wdb:
            book = wdb.add_book("Book", ["Author"])
            wdb.add_data_file(book, "keep.txt", b"keep")
            data = os.path.join(wdb._book_data_dir(book))
            for name in ("a:b.txt", "CON.txt"):
                with open(os.path.join(data, name), "wb") as handle:
                    handle.write(b"x")
            os.symlink(os.path.join(root, "metadata.db"), os.path.join(data, "link"))
            result = wdb.remove_data_files(book, ["a:b.txt", "CON.txt"])
            self.assertEqual(result, {"a:b.txt": None, "CON.txt": None})
            for bad in ("../metadata.opf", "/etc/hostname", "link"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    wdb.remove_data_files(book, [bad])
            self.assertEqual(sorted(os.listdir(data)), ["keep.txt", "link"])


class TestAddDataFileReplaceDirectory384(unittest.TestCase):
    """Issue #384: add_data_file(replace=True) over a directory target
    raises the contract ValueError, not a raw IsADirectoryError."""

    def setUp(self):
        from cquarry.write import create_library

        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        self.db_path = create_library(os.path.join(self.temp_dir, "lib"))

    def test_replace_directory_raises_valueerror(self):
        with WritableCalibreDB(self.db_path) as wdb:
            book = wdb.add_book("Alpha", ["A"])
            wdb.add_data_file(book, "sub/a.txt", b"x")
            book_dir = wdb.book_dir_path(book)
            with self.assertRaises(ValueError):
                wdb.add_data_file(book, "sub", b"y", replace=True)
            # The directory is untouched by the refusal.
            self.assertTrue(
                os.path.isfile(os.path.join(book_dir, "data", "sub", "a.txt"))
            )
