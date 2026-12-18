"""Native library lifecycle tests on disposable v28 catalogues."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.integrity import check_library_disk
from cquarry.write import (
    WritableCalibreDB,
    clone_library,
    create_library,
    restore_database,
)


class TestNativeLibrary(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = Path(
            create_library(
                self.root / "source",
                prefs={"new_book_tags": ["Default"]},
                custom_columns=[{"label": "arc", "name": "Arc", "datatype": "series"}],
            )
        )

    def test_v28_schema_and_clone(self):
        with CalibreDB(self.source) as source:
            self.assertEqual(source.schema_version(), 28)
            self.assertEqual(
                source.conn.execute("PRAGMA application_id").fetchone()[0], 0x63616C69
            )
            source_id = source.get_library_uuid()
            with self.assertRaisesRegex(ValueError, "outside"):
                clone_library(source, self.source.parent)
            cloned = clone_library(source, self.root / "copy")
        with CalibreDB(cloned) as db:
            self.assertNotEqual(db.get_library_uuid(), source_id)
            self.assertEqual(db.count_books(), 0)
            self.assertEqual(db.find_custom_column("#arc")["datatype"], "series")
            self.assertEqual(db.get_preference("new_book_tags"), ["Default"])
        with (
            WritableCalibreDB(cloned) as wdb,
            self.assertRaises(sqlite3.IntegrityError),
            wdb.batch(),
        ):
            wdb.conn.execute("INSERT INTO books_tags_link(book, tag) VALUES (2, 99)")

    def test_dry_run_and_recover_corrupt_database(self):
        epub = self.root / "seed.epub"
        epub.write_bytes(b"fixture")
        with WritableCalibreDB(self.source) as wdb:
            book = wdb.add_book("Recovery", ["Test Author"], formats=[epub])
            wdb.set_custom_column(book, "arc", "Cycle", series_index=2.5)
            self.assertEqual(wdb.backup_metadata([book])["written"], [book])
        lost = self.source.parent / "Other Author" / "Missing OPF (99)"
        lost.mkdir(parents=True)
        original = b"damaged SQLite catalogue"
        self.source.write_bytes(original)
        before = {
            p.relative_to(self.source.parent): p.read_bytes()
            for p in self.source.parent.rglob("*")
            if p.is_file()
        }
        report = restore_database(self.source.parent, dry_run=True)
        self.assertEqual(
            (report["recoverable"], report["restored"], report["failed"]), (1, 0, 1)
        )
        self.assertEqual(
            {
                p.relative_to(self.source.parent): p.read_bytes()
                for p in self.source.parent.rglob("*")
                if p.is_file()
            },
            before,
        )
        report = restore_database(self.source.parent)
        self.assertEqual((report["restored"], report["failed"]), (1, 1))
        self.assertEqual(Path(report["pre_restore_path"]).read_bytes(), original)
        with CalibreDB(self.source) as db:
            self.assertEqual(db.get_book(book)["title"], "Recovery")
            self.assertEqual(db.field(book, "#arc_index"), 2.5)
            self.assertEqual(
                Path(db.get_format_path(book, "EPUB")).read_bytes(), b"fixture"
            )

    def test_reserved_label_refusal_and_legacy_rebuild_verbs(self):
        # Issue #146: creation is refused outright (upstream 9.21 parity).
        with self.assertRaisesRegex(ValueError, "reserved"):
            create_library(
                self.root / "refused",
                custom_columns=[
                    {"label": "shelf_index", "name": "Shelf", "datatype": "text"}
                ],
            )
        self.assertFalse((self.root / "refused" / "metadata.db").exists())
        # A live legacy `_index` column still reads; only creation is
        # refused. The rename below is how a pre-2.11 cquarry or an old
        # calibredb could have created one.
        with closing(sqlite3.connect(self.source)) as conn, conn:
            conn.execute("UPDATE custom_columns SET label = 'arc_index'")
        with CalibreDB(self.source) as db:
            self.assertIn(
                "arc_index", {c["label"] for c in db.get_custom_columns().values()}
            )
        # The schema-rebuild verbs go through the guarded creator too, so
        # they refuse a legacy reserved column exactly like upstream
        # 9.21's restore path, leaving the source untouched.
        with self.assertRaisesRegex(ValueError, "reserved"):
            clone_library(self.source, self.root / "clone")
        self.assertFalse((self.root / "clone" / "metadata.db").exists())
        epub = self.root / "seed.epub"
        epub.write_bytes(b"fixture")
        with WritableCalibreDB(self.source) as wdb:
            book = wdb.add_book("Recovery", ["Test Author"], formats=[epub])
            self.assertEqual(wdb.backup_metadata([book])["written"], [book])
        report = restore_database(self.source.parent, dry_run=True)
        self.assertIn("arc_index", report["custom_columns"])
        original = self.source.read_bytes()
        with self.assertRaisesRegex(ValueError, "reserved"):
            restore_database(self.source.parent)
        self.assertEqual(self.source.read_bytes(), original)

    def test_full_disk_checks_and_fts_keep_existing_defaults(self):
        epub = self.root / "seed.epub"
        epub.write_bytes(b"fixture")
        with WritableCalibreDB(self.source) as wdb:
            book = wdb.add_book("Indexable", ["Author"], formats=[epub])
            wdb.set_has_cover(book, True)
            book_dir = Path(wdb._book_dir_path(book))
        next(book_dir.glob("*.epub")).unlink()
        (self.source.parent / "junk.log").touch()
        (self.source.parent / "ignored.log").touch()
        (book_dir.parent / "bad-directory").mkdir()
        with CalibreDB(self.source) as db:
            self.assertNotIn("missing_formats", check_library_disk(db))
            report = check_library_disk(db, parity=True, name_ignores=("ignored.*",))
            self.assertEqual(len(report), 12)
            self.assertEqual(
                [row["path"] for row in report["invalid_authors"]], ["junk.log"]
            )
            self.assertEqual(
                [row["title_dir"] for row in report["invalid_titles"]],
                ["bad-directory"],
            )
            self.assertEqual(report["missing_formats"][0]["book_id"], book)
            self.assertEqual(report["missing_covers"][0]["book_id"], book)
            self.assertEqual(db.fts_indexing_progress(), (0, 0))
        sidecar = self.source.with_name("full-text-search.db")
        with closing(sqlite3.connect(sidecar)) as conn, conn:
            conn.executescript(
                "CREATE TABLE books_text(book INTEGER, format TEXT, searchable_text TEXT);"
                "CREATE TABLE dirtied_formats(book INTEGER, format TEXT);"
            )
            conn.execute(
                "INSERT INTO books_text VALUES (?, 'EPUB', 'Fresh café text')", (book,)
            )
            conn.execute("INSERT INTO dirtied_formats VALUES (?, 'EPUB')", (book,))
        with CalibreDB(self.source) as db:
            self.assertEqual(db.fts_indexing_progress(), (1, 1))
            self.assertEqual(db.search_book_text("cafe"), {book: {"EPUB"}})
            self.assertEqual(
                db.search_book_text(
                    "CAFE", snippets=True, match_start="[", match_end="]"
                ),
                {book: {"EPUB": "Fresh [café] text"}},
            )
