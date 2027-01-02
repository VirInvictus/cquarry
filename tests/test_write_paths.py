"""WritableCalibreDB write_paths tests (split from tests/test_write.py, issue #166; method names kept)."""

from _write_fixtures import (
    _WriteSideFixture,
)

"""Tests for the opt-in write module (cquarry.write).

The fixture recreates the trigger hazards that make blind writes fail against
a real Calibre library: books_insert_trg calls the title_sort() and uuid4()
SQL functions, which only exist after register_udfs().
"""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from cquarry.write import (
    WritableCalibreDB,
    create_library,
)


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


class TestSharedBookFolder(unittest.TestCase):
    """File verbs refuse a folder another catalogue row uses (issue #549)."""

    COVER = b"\xff\xd8\xff\xe0" + b"\x00" * 32

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db_path = create_library(self.root / "library")
        self.new = self.root / "new.epub"
        self.new.write_bytes(b"new bytes")
        old = self.root / "old.epub"
        old.write_bytes(b"old bytes")
        with WritableCalibreDB(self.db_path) as wdb:
            self.one = wdb.add_book("Shared", ["Ann"], formats=[old], cover=self.COVER)
            self.two = wdb.add_book("Other", ["Ann"])
            wdb.save_original_format(self.one, "EPUB")
            self.path = wdb.conn.execute(
                "SELECT path FROM books WHERE id = ?", (self.one,)
            ).fetchone()[0]

    def _share(self, path):
        with WritableCalibreDB(self.db_path) as wdb, wdb.batch():
            wdb.conn.execute(
                "UPDATE books SET path = ?, has_cover = 1 WHERE id = ?",
                (path, self.two),
            )
            wdb.conn.execute("DELETE FROM data WHERE book = ?", (self.two,))
            wdb.conn.execute(
                "INSERT INTO data (book, format, uncompressed_size, name) "
                "SELECT ?, format, uncompressed_size, name FROM data WHERE book = ?",
                (self.two, self.one),
            )

    def _state(self):
        files = {
            str(p.relative_to(self.root)): p.read_bytes()
            for p in (self.root / "library").rglob("*")
            if p.is_file() and not p.name.startswith("metadata.db")
        }
        with WritableCalibreDB(self.db_path) as wdb:
            rows = [
                [tuple(row) for row in wdb.conn.execute(f"SELECT * FROM {table}")]
                for table in ("books", "data")
            ]
        return files, rows

    def _verbs(self):
        one = self.one
        return {
            "update_title": lambda w: w.update_title(one, "Renamed"),
            "set_authors": lambda w: w.set_authors(one, ["Someone Else"]),
            "replace_format_file": lambda w: w.replace_format_file(
                one, "EPUB", self.new
            ),
            "add_format_file": lambda w: w.add_format_file(one, "EPUB", self.new),
            "trash": lambda w: w.remove_format(one, "EPUB", delete_files="trash"),
            "permanent": lambda w: w.remove_format(
                one, "EPUB", delete_files="permanent"
            ),
            "save_original": lambda w: w.save_original_format(one, "EPUB"),
            "restore_original": lambda w: w.restore_original_format(
                one, "ORIGINAL_EPUB"
            ),
            "set_cover": lambda w: w.set_cover(one, self.COVER + b"new"),
            "remove_cover": lambda w: w.remove_cover(one),
        }

    def _data_verbs(self):
        one = self.one
        return {
            "add": lambda w: w.add_data_file(one, "new.txt", b"new"),
            "replace": lambda w: w.add_data_file(one, "a.txt", b"new", replace=True),
            "rename": lambda w: w.rename_data_file(one, "a.txt", "b.txt"),
            "remove": lambda w: w.remove_data_files(one, ["a.txt"]),
        }

    def test_data_file_verbs_refuse_every_spelling(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_data_file(self.one, "a.txt", b"shared")
        for path in (self.path, self.path.replace("/", "\\"), self.path.upper()):
            self._share(path)
            before = self._state()
            for name, verb in self._data_verbs().items():
                with (
                    self.subTest(path=path, verb=name),
                    WritableCalibreDB(self.db_path) as wdb,
                    self.assertRaisesRegex(ValueError, r"shared with book\(s\)"),
                ):
                    verb(wdb)
                self.assertEqual(self._state(), before)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(self.two)
            for verb in self._data_verbs().values():
                self.assertTrue(verb(wdb))

    def test_file_verbs_refuse_every_spelling(self):
        for path in (self.path, self.path.replace("/", "\\"), self.path.upper()):
            self._share(path)
            before = self._state()
            for name, verb in self._verbs().items():
                with self.subTest(path=path, verb=name):
                    with (
                        WritableCalibreDB(self.db_path) as wdb,
                        self.assertRaisesRegex(ValueError, r"shared with book\(s\)"),
                    ):
                        verb(wdb)
                    with (
                        WritableCalibreDB(self.db_path) as wdb,
                        self.assertRaisesRegex(ValueError, r"shared with book\(s\)"),
                        wdb.dry_run() as (preview, _plan),
                    ):
                        verb(preview)
                    self.assertEqual(self._state(), before)

    def test_adopting_the_other_books_file_refuses(self):
        self._share(self.path)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_format(self.one, "ORIGINAL_EPUB")
            wdb.conn.execute("DELETE FROM data WHERE book = ?", (self.one,))
            wdb.conn.commit()
        before = self._state()
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaisesRegex(ValueError, r"shared with book\(s\)"),
        ):
            wdb.add_format_file(self.one, "EPUB", self.new, adopt_untracked=True)
        self.assertEqual(self._state(), before)

    def test_restoring_from_the_trash_refuses(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_format(self.one, "EPUB", delete_files="trash")
        Path(
            self.root, "library", *self.path.split("/"), "Shared - Ann.epub"
        ).write_bytes(b"the other book's")
        self._share(self.path)
        before = self._state()
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaisesRegex(ValueError, r"shared with book\(s\)"),
        ):
            wdb.move_format_from_trash(self.one, "EPUB")
        self.assertEqual(self._state(), before)

        with WritableCalibreDB(self.db_path) as wdb:
            wdb.remove_book(self.two)
            wdb.remove_book(self.one, delete_files="trash")
            other = wdb.add_book("Third", ["Ann"])
            wdb.conn.execute(
                "UPDATE books SET path = ? WHERE id = ?",
                (self.path.replace("/", "\\"), other),
            )
            wdb.conn.commit()
            with self.assertRaisesRegex(ValueError, "already occupied"):
                wdb.move_book_from_trash(self.one)

    def test_a_move_into_another_rows_folder_refuses(self):
        # Only the row claims the target; no folder exists there yet.
        for target in (f"Ann/Renamed ({self.one})", f"ann\\RENAMED ({self.one})"):
            self._share(target)
            before = self._state()
            with (
                self.subTest(target=target),
                WritableCalibreDB(self.db_path) as wdb,
                self.assertRaisesRegex(ValueError, "already occupied"),
            ):
                wdb.update_title(self.one, "Renamed")
            self.assertEqual(self._state(), before)

    def test_row_only_repairs_still_work(self):
        self._share(self.path)
        # A format neither book has installs without touching a shared file.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.add_format_file(self.one, "PDF", self.new))
        files = self._state()[0]
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.remove_format(self.two, "EPUB"))
            self.assertTrue(wdb.set_has_cover(self.two, False))
            wdb.remove_book(self.two)
        self.assertEqual(self._state()[0], files)
        # With one owner left, the file verbs work again.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.replace_format_file(self.one, "EPUB", self.new))
            self.assertTrue(wdb.remove_cover(self.one))
            wdb.update_title(self.one, "Renamed")
            self.assertTrue(
                os.path.isfile(wdb.catalogued_format_path(self.one, "EPUB"))
            )


class TestNestedBookFolder(unittest.TestCase):
    """Work on a whole folder refuses when another book's is inside (#587)."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = create_library(self.root / "library")
        source = self.root / "book.epub"
        with WritableCalibreDB(self.db_path) as wdb:
            source.write_bytes(b"outer")
            self.outer = wdb.add_book("Outer", ["Ann"], formats=[source])
            source.write_bytes(b"inner")
            self.inner = wdb.add_book("Inner", ["Ann"], formats=[source])
            self.keep = wdb.add_book("Keep", ["Zed"])
        self._nest("Ann")

    def _nest(self, path):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "UPDATE books SET path = ? WHERE id = ?", (path, self.outer)
            )
            wdb.conn.commit()

    def _state(self):
        files = {
            str(p.relative_to(self.root)): p.read_bytes()
            for p in (self.root / "library").rglob("*")
            if p.is_file() and not p.name.startswith("metadata.db")
        }
        with WritableCalibreDB(self.db_path) as wdb:
            return files, [tuple(r) for r in wdb.conn.execute("SELECT * FROM books")]

    def test_folder_verbs_refuse_and_change_nothing(self):
        outer = self.outer
        verbs = {
            "permanent": lambda w: w.remove_book(outer, delete_files="permanent"),
            "trash": lambda w: w.remove_book(outer, delete_files="trash"),
            "title": lambda w: w.update_title(outer, "Renamed"),
            "authors": lambda w: w.set_authors(outer, ["Bob"]),
            "path": lambda w: w.update_path(outer),
            "merge": lambda w: w.merge_books(self.keep, [outer]),
            "merge_keep": lambda w: w.merge_books(self.keep, [outer], sources="keep"),
            "merge_into_nested": lambda w: w.merge_books(self.inner, [outer]),
        }
        for path in ("Ann", "ANN"):
            self._nest(path)
            before = self._state()
            for name, verb in verbs.items():
                with self.subTest(path=path, verb=name):
                    with (
                        WritableCalibreDB(self.db_path) as wdb,
                        self.assertRaisesRegex(
                            ValueError, r"contains the folder of book\(s\)"
                        ),
                    ):
                        verb(wdb)
                    self.assertEqual(self._state(), before)

    def test_backslash_spelling_is_nested_too(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "UPDATE books SET path = replace(path, '/', char(92)) WHERE id = ?",
                (self.inner,),
            )
            wdb.conn.commit()
            with self.assertRaisesRegex(ValueError, "contains the folder"):
                wdb.remove_book(self.outer, delete_files="permanent")

    def test_dry_run_reports_the_nested_folder(self):
        with WritableCalibreDB(self.db_path) as wdb:
            report = wdb.merge_books(self.keep, [self.outer], dry_run=True)
        self.assertEqual(
            [(p["book"], p["kind"], p["name"]) for p in report["problems"]],
            [(self.outer, "book", "folder")],
        )

    def test_unrelated_and_row_only_work_is_allowed(self):
        files = self._state()[0]
        with WritableCalibreDB(self.db_path) as wdb:
            # "Ann" is not inside "Anne", and the nested book owns its folder.
            other = wdb.add_book("Other", ["Anne"])
            wdb.remove_book(other, delete_files="permanent")
            wdb.remove_book(self.outer)
            self.assertEqual(self._state()[0], files)
            wdb.remove_book(self.inner, delete_files="permanent")
        self.assertFalse((self.root / "library/Ann" / f"Inner ({self.inner})").exists())
