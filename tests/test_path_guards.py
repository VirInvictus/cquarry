"""Tests for the catalogue-path traversal guards (#143, upstream Calibre
9.21 934dbc1af3). Poisoned ``books.path`` / ``data.format`` / ``data.name``
rows from a damaged or malicious metadata.db must never resolve to a file
outside the library folder. Read surfaces mirror upstream's ignore
semantics where values enter caches (blanked book paths, skipped format
rows); the per-book getters keep cquarry's documented strict-raise
contract; the format-row registrars refuse traversal values at write time.
Every escape target exists on disk as a canary whose bytes the tests
re-read, so a regression fails loudly instead of silently."""

import os
import shutil
import sqlite3
import tempfile
import unittest

from cquarry.db import CalibreDB
from cquarry.export import plan_export
from cquarry.helpers import is_safe_book_path, is_safe_file_name
from cquarry.integrity import find_missing_cover_files, find_missing_format_files
from cquarry.write import WritableCalibreDB, create_library, register_udfs

CANARY = b"outside-the-library"

_SCHEMA = """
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
CREATE TABLE library_id (id INTEGER PRIMARY KEY CHECK (id = 1), uuid TEXT NOT NULL);
"""

# (id, title, books.path, [(format, data.name)])
_POISONED_BOOKS = [
    (1, "Good Book", "Author A/Good Book (1)", [("EPUB", "Good Book")]),
    (2, "Esc Book", "../../esc/Esc (2)", [("EPUB", "Esc Book")]),
    (5, "BadName Book", "Author A/BadName (5)", [("EPUB", "../../evil")]),
    (6, "Abs Book", "/etc (6)", [("EPUB", "x")]),
    (7, "DotPath Book", "Author A/../ok (7)", [("EPUB", "x")]),
    (8, "BadFmt Book", "Author A/BadFmt (8)", [("../x", "stem")]),
]


class TestCataloguePathGuards(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(_SCHEMA)
        for bid, title, bpath, fmts in _POISONED_BOOKS:
            con.execute(
                "INSERT INTO books (id,title,sort,path,has_cover) VALUES (?,?,?,?,1)",
                (bid, title, title, bpath),
            )
            con.execute("INSERT OR IGNORE INTO authors VALUES (1, 'A', 'A')")
            con.execute(
                "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", (bid,)
            )
            for fmt, name in fmts:
                con.execute(
                    "INSERT INTO data (book, format, name, uncompressed_size) "
                    "VALUES (?,?,?,1)",
                    (bid, fmt, name),
                )
        con.commit()
        con.close()
        # The control book's files inside the library; every escape target
        # outside it, each holding canary bytes.
        inside = os.path.join(lib, "Author A", "Good Book (1)")
        os.makedirs(inside)
        with open(os.path.join(inside, "Good Book.epub"), "wb") as f:
            f.write(b"inside")
        with open(os.path.join(inside, "cover.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9")
        esc_dir = os.path.join(self.temp_dir, "esc", "Esc (2)")
        os.makedirs(esc_dir)
        self.canary_paths = [
            os.path.join(esc_dir, "Esc Book.epub"),
            os.path.join(esc_dir, "cover.jpg"),
            os.path.join(self.temp_dir, "evil.epub"),
        ]
        for path in self.canary_paths:
            with open(path, "wb") as f:
                f.write(CANARY)
        self.db = CalibreDB(self.db_path)
        self.addCleanup(self.db.close)

    def _canaries_intact(self):
        for path in self.canary_paths:
            with open(path, "rb") as f:
                self.assertEqual(f.read(), CANARY, f"canary modified: {path}")

    # --- cache hygiene: values entering get_all_books must be clean ------

    def test_get_all_books_blanks_unsafe_book_paths(self):
        by_id = {b["id"]: b for b in self.db.get_all_books()}
        for bid in (2, 6, 7):
            self.assertEqual(by_id[bid]["path"], "", f"book {bid} leaked its path")
        self.assertEqual(by_id[1]["path"], "Author A/Good Book (1)")

    def test_get_book_rides_the_blanked_cache(self):
        self.assertEqual(self.db.get_book(2)["path"], "")

    def test_get_all_books_skips_unsafe_format_values(self):
        by_id = {b["id"]: b for b in self.db.get_all_books()}
        self.assertEqual(by_id[1]["formats"], ["EPUB"])
        self.assertEqual(by_id[8]["formats"], [], "poisoned format value leaked")

    def test_get_book_matches_the_guarded_cache_shape(self):
        # Rows are shape-identical by contract: the per-book reader must
        # agree with get_all_books() on a poisoned library.
        row = self.db.get_book(8)
        self.assertEqual(row["formats"], [], "poisoned format value leaked")
        self.assertIsNone(row["size"], "poisoned row's size was counted")
        good = self.db.get_book(1)
        self.assertEqual(good["formats"], ["EPUB"])
        self.assertEqual(good["size"], 1)

    # --- per-book getters: documented strict-raise, never a leak ---------

    def test_get_format_path_refuses_escape_and_canary_stays_unread(self):
        for bid in (2, 5, 6, 7):
            with self.assertRaises(ValueError):
                self.db.get_format_path(bid, "EPUB")
        path = self.db.get_format_path(1, "EPUB")
        self.assertTrue(path.startswith(self.temp_dir + os.sep))
        self.assertTrue(os.path.basename(path).startswith("Good Book"))
        self._canaries_intact()

    def test_get_formats_raises_on_the_books_own_poisoned_row(self):
        for bid in (2, 5):
            with self.assertRaises(ValueError):
                self.db.get_formats(bid)
        self._canaries_intact()

    def test_get_cover_bytes_refuses_escape(self):
        with self.assertRaises(ValueError):
            self.db.get_cover_bytes(2)
        self._canaries_intact()

    # --- bulk readers: upstream's skip semantics -------------------------

    def test_get_formats_bulk_skips_poisoned_rows(self):
        bulk = self.db.get_formats_bulk()
        self.assertEqual(set(bulk), {1})
        self.assertEqual(bulk[1]["EPUB"]["path"], self.db.get_format_path(1, "EPUB"))

    def test_format_path_index_skips_poisoned_rows(self):
        idx = self.db.format_path_index()
        self.assertEqual(len(idx), 1)
        self.assertIn("Good Book.epub", next(iter(idx)))

    def test_find_book_by_path_never_resolves_a_canary(self):
        for canary in self.canary_paths:
            self.assertIsNone(self.db.find_book_by_path(canary))

    def test_integrity_reads_survive_the_poisoned_rows(self):
        missing_formats = find_missing_format_files(self.db)
        self.assertEqual(missing_formats, [])
        # The control book resolves; the poisoned directories (2, 6, 7)
        # read as pathless and drop out of the check entirely, while books
        # 5 and 8 have resolvable directories whose covers simply are not
        # there. No crash, no canary path.
        missing_covers = find_missing_cover_files(self.db)
        self.assertEqual(missing_covers, [5, 8])
        self._canaries_intact()

    # --- write side: registrars refuse traversal values ------------------

    def _dest(self):
        dest = os.path.join(self.temp_dir, "dest")
        create_library(dest)
        self.dest_path = os.path.join(dest, "metadata.db")
        return WritableCalibreDB(self.dest_path)

    def _dest_formats(self, book_id):
        """Read the destination back through the sanctioned reader."""
        with CalibreDB(self.dest_path) as reader:
            return reader.get_formats(book_id)

    def test_add_format_refuses_traversal_values(self):
        with self._dest() as wdb:
            new_id = wdb.add_book("T", ["A"])
            for bad_fmt in ("../evil", "a/b", "a\\b", "x:y"):
                with self.assertRaises(ValueError):
                    wdb.add_format(new_id, bad_fmt, "stem", 5)
            for bad_name in ("../../n", "a/b", "a\\b"):
                with self.assertRaises(ValueError):
                    wdb.add_format(new_id, "EPUB", bad_name, 5)
            # The refusals left no rows behind.
            self.assertEqual(self._dest_formats(new_id), {})

    def test_set_format_refuses_traversal_values(self):
        with self._dest() as wdb:
            new_id = wdb.add_book("T", ["A"])
            wdb.add_format(new_id, "EPUB", "stem", 5)
            with self.assertRaises(ValueError):
                wdb.set_format(new_id, "../evil", "stem", 5)
            with self.assertRaises(ValueError):
                wdb.set_format(new_id, "EPUB", "../../stem", 5)
            # The original row survived the refused writes.
            self.assertIn("EPUB", self._dest_formats(new_id))

    def test_safe_format_values_still_register(self):
        with self._dest() as wdb:
            new_id = wdb.add_book("T", ["A"])
            wdb.add_format(new_id, "EPUB", "Anon.2023", 5)
            formats = self._dest_formats(new_id)
        self.assertIn("EPUB", formats)
        self.assertEqual(formats["EPUB"]["name"], "Anon.2023")

    # --- cross-library copy and export: poison aborts, canaries intact ---

    def test_copy_from_poisoned_source_rolls_back(self):
        with self._dest() as wdb:
            with self.assertRaises(ValueError):
                wdb.copy_book_from_library(self.db, 2)
            with self.assertRaises(ValueError):
                wdb.copy_book_from_library(self.db, 5)
            copied = wdb.copy_book_from_library(self.db, 1)
        with CalibreDB(self.dest_path) as reader:
            books = reader.get_all_books()
        self.assertEqual([b["id"] for b in books], [copied])
        self._canaries_intact()

    def test_plan_export_refuses_escape(self):
        out = os.path.join(self.temp_dir, "out")
        os.makedirs(out)
        for bid in (2, 5):
            with self.assertRaises(ValueError):
                plan_export(self.db, [bid], out)
        planned = plan_export(self.db, [1], out)
        for entry in planned:
            self.assertTrue(str(entry.destination).startswith(out))
        self._canaries_intact()

    # --- the mirrored predicates themselves -------------------------------

    def test_is_safe_book_path_matrix(self):
        for safe in ("Author A/Good Book (1)", "a/b/c"):
            self.assertTrue(is_safe_book_path(safe))
        for unsafe in (
            "",
            None,
            5,
            "/etc",
            "\\etc",
            "C:/evil (3)",
            "a\x00b",
            "a/../b",
            "a/./b",
            "a//b",
        ):
            self.assertFalse(is_safe_book_path(unsafe), repr(unsafe))

    def test_is_safe_file_name_matrix(self):
        for safe in ("Good Book", "Anon.2023", "x.EPUB"):
            self.assertTrue(is_safe_file_name(safe))
        for unsafe in (None, 5, "", "..", ".", "a/b", "a\\b", "a:b"):
            self.assertFalse(is_safe_file_name(unsafe), repr(unsafe))


class TestWritePathContainment(unittest.TestCase):
    """Issue #179: negative containment tests for the write-core verbs
    hardened in #93/#97/#143. A symlinked parent directory, a symlinked
    cover/format/original file, and a traversal ``books.path`` or
    ``data.name`` row must each be refused with ValueError, and every
    outside canary stays byte-identical after every refused call."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        self.lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(self.lib)
        create_library(self.lib)
        self.db_path = os.path.join(self.lib, "metadata.db")
        epub = os.path.join(self.temp_dir, "seed.epub")
        with open(epub, "wb") as f:
            f.write(b"EPUB-BYTES")
        with WritableCalibreDB(self.db_path) as wdb:
            self.book_id = wdb.add_book("Guard Book", ["Guard Author"], formats=[epub])
            wdb.set_cover(
                self.book_id, b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
            )
        self.canary_dir = os.path.join(self.temp_dir, "outside")
        os.makedirs(self.canary_dir)
        # The write-side stem is Title - Author (add_book's rule); the
        # canary names mirror the real files the guards resolve.
        self.stem = "Guard Book - Guard Author"
        self.canaries = {}
        for name in (
            "cover.jpg",
            "cover.png",
            f"{self.stem}.epub",
            f"{self.stem}.original_epub",
            f"{self.stem}.pdf",
            "replacement.epub",
        ):
            path = os.path.join(self.canary_dir, name)
            with open(path, "wb") as f:
                f.write(b"CANARY:" + name.encode())
            self.canaries[name] = path
        # The traversal flavor's escape target, like the read-side class.
        esc_dir = os.path.join(self.temp_dir, "esc", "Esc (2)")
        os.makedirs(esc_dir)
        self.traversal_canary = os.path.join(esc_dir, "Esc Book.epub")
        with open(self.traversal_canary, "wb") as f:
            f.write(b"CANARY:esc")

    def _assert_canaries(self, *names):
        for name in names:
            with open(self.canaries[name], "rb") as f:
                self.assertEqual(f.read(), b"CANARY:" + name.encode(), name)

    def _link_author_dir(self):
        """Replace the real author directory with a symlink to an outside
        target that still holds the book's real files: the dangerous
        shape, where a followed symlink deletes real books."""
        author = os.path.join(self.lib, "Guard Author")
        target = os.path.join(self.canary_dir, "author-target")
        os.rename(author, target)
        os.symlink(target, author)
        return os.path.join(target, "Guard Book (1)", f"{self.stem}.epub")

    def _link_book_file(self, name):
        link = os.path.join(self.lib, "Guard Author", "Guard Book (1)", name)
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(self.canaries[name], link)
        return link

    def _assert_target_epub_intact(self, target_epub):
        with open(target_epub, "rb") as f:
            self.assertEqual(f.read(), b"EPUB-BYTES")

    # --- symlinked parent directory --------------------------------------

    def test_parent_symlink_refused_by_remove_book(self):
        target_epub = self._link_author_dir()
        with WritableCalibreDB(self.db_path) as wdb:
            for mode in ("trash", "permanent"):
                with self.subTest(mode=mode), self.assertRaises(ValueError):
                    wdb.remove_book(self.book_id, delete_files=mode)
        self._assert_target_epub_intact(target_epub)

    def test_parent_symlink_refused_by_cover_verbs(self):
        target_epub = self._link_author_dir()
        replacement = self.canaries["cover.jpg"]
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.set_cover(self.book_id, replacement)
            with self.assertRaises(ValueError):
                wdb.remove_cover(self.book_id)
        self._assert_target_epub_intact(target_epub)
        self._assert_canaries("cover.jpg")

    def test_parent_symlink_refused_by_update_path(self):
        target_epub = self._link_author_dir()
        # update_path returns False without resolving anything while the
        # layout rows agree; a retitled row forces the acting path, where
        # the symlinked parent must be refused.
        con = sqlite3.connect(self.db_path)
        register_udfs(con)  # the books UPDATE trigger calls title_sort()
        con.execute("UPDATE books SET title = 'Renamed Guard' WHERE id = 1")
        con.commit()
        con.close()
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.update_path(self.book_id)
        self._assert_target_epub_intact(target_epub)

    def test_parent_symlink_refused_by_format_verbs(self):
        # An ORIGINAL_ row must exist or restore_original_format honestly
        # returns False before resolving any path.
        con = sqlite3.connect(self.db_path)
        register_udfs(con)
        con.execute(
            "INSERT INTO data (book, format, name, uncompressed_size) "
            "VALUES (1, 'ORIGINAL_EPUB', ?, 12)",
            (self.stem,),
        )
        con.commit()
        con.close()
        target_epub = self._link_author_dir()
        replacement = self.canaries["replacement.epub"]
        refusals = (
            lambda wdb: wdb.replace_format_file(self.book_id, "EPUB", replacement),
            lambda wdb: wdb.add_format_file(
                self.book_id, "PDF", self.canaries[f"{self.stem}.pdf"]
            ),
            lambda wdb: wdb.add_format_file(
                self.book_id,
                "PDF",
                self.canaries[f"{self.stem}.pdf"],
                adopt_untracked=True,
            ),
            lambda wdb: wdb.save_original_format(self.book_id, "EPUB"),
            lambda wdb: wdb.restore_original_format(self.book_id, "ORIGINAL_EPUB"),
            lambda wdb: wdb.remove_format(self.book_id, "EPUB", delete_files="trash"),
        )
        for refused in refusals:
            with (
                WritableCalibreDB(self.db_path) as wdb,
                self.assertRaises(ValueError),
            ):
                refused(wdb)
        self._assert_target_epub_intact(target_epub)
        self._assert_canaries("replacement.epub", f"{self.stem}.pdf")

    # --- symlinked files inside a real book directory ---------------------

    def test_symlinked_cover_refused(self):
        for name in ("cover.jpg", "cover.png"):
            with self.subTest(name=name):
                link = self._link_book_file(name)
                with WritableCalibreDB(self.db_path) as wdb:
                    with self.assertRaises(ValueError):
                        wdb.set_cover(self.book_id, b"not-a-path")
                    with self.assertRaises(ValueError):
                        wdb.remove_cover(self.book_id)
                self._assert_canaries(name)
                self.assertTrue(os.path.islink(link))

    def test_symlinked_format_refused(self):
        link = self._link_book_file(f"{self.stem}.epub")
        pdf_link = self._link_book_file(f"{self.stem}.pdf")
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.replace_format_file(
                    self.book_id, "EPUB", self.canaries["replacement.epub"]
                )
            # The PDF has no data row, so the adopt path reaches the
            # linked destination instead of refusing up front.
            with self.assertRaises(ValueError):
                wdb.add_format_file(
                    self.book_id,
                    "PDF",
                    self.canaries["replacement.epub"],
                    adopt_untracked=True,
                )
            with self.assertRaises(ValueError):
                wdb.remove_format(self.book_id, "EPUB", delete_files="trash")
        self._assert_canaries(
            f"{self.stem}.epub", f"{self.stem}.pdf", "replacement.epub"
        )
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.islink(pdf_link))

    def test_symlinked_original_refused(self):
        link = self._link_book_file(f"{self.stem}.original_epub")
        # An ORIGINAL_ row must exist or restore_original_format honestly
        # returns False before resolving any path.
        con = sqlite3.connect(self.db_path)
        register_udfs(con)
        con.execute(
            "INSERT INTO data (book, format, name, uncompressed_size) "
            "VALUES (1, 'ORIGINAL_EPUB', ?, 12)",
            (self.stem,),
        )
        con.commit()
        con.close()
        with WritableCalibreDB(self.db_path) as wdb, self.assertRaises(ValueError):
            wdb.save_original_format(self.book_id, "EPUB")
        with WritableCalibreDB(self.db_path) as wdb, self.assertRaises(ValueError):
            wdb.restore_original_format(self.book_id, "ORIGINAL_EPUB")
        self._assert_canaries(f"{self.stem}.original_epub")
        self.assertTrue(os.path.islink(link))

    # --- traversal catalogue rows -----------------------------------------

    def test_traversal_book_path_refused(self):
        con = sqlite3.connect(self.db_path)
        con.execute("UPDATE books SET path = '../../esc/Esc (2)' WHERE id = 1")
        con.commit()
        con.close()
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.book_dir_path(self.book_id)
            with self.assertRaises(ValueError):
                wdb.catalogued_format_path(self.book_id, "EPUB")
            with self.assertRaises(ValueError):
                wdb.update_path(self.book_id)
            with self.assertRaises(ValueError):
                wdb.set_cover(self.book_id, b"not-a-path")
            with self.assertRaises(ValueError):
                wdb.remove_book(self.book_id, delete_files="permanent")
        with open(self.traversal_canary, "rb") as f:
            self.assertEqual(f.read(), b"CANARY:esc")

    def test_traversal_format_name_refused(self):
        con = sqlite3.connect(self.db_path)
        con.execute("UPDATE data SET name = '../../evil' WHERE book = 1")
        con.commit()
        con.close()
        with WritableCalibreDB(self.db_path) as wdb, self.assertRaises(ValueError):
            wdb.catalogued_format_path(self.book_id, "EPUB")
        self._assert_canaries(f"{self.stem}.epub")

    def test_list_trash_refuses_symlinked_trash(self):
        # Read-side sibling of #170 (issue #185): the inventory must
        # refuse a symlinked .caltrash root or category instead of
        # walking it, exactly like the destructive verbs.
        outside = os.path.join(self.canary_dir, "outside-trash", "7")
        os.makedirs(outside)
        with open(os.path.join(outside, "metadata.opf"), "wb") as f:
            f.write(b"<package><metadata/></package>")
        os.makedirs(os.path.join(self.lib, ".caltrash"))
        os.symlink(os.path.dirname(outside), os.path.join(self.lib, ".caltrash", "b"))
        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            db.list_trash()
        # A real category below a real root still inventories normally.
        os.unlink(os.path.join(self.lib, ".caltrash", "b"))
        os.makedirs(os.path.join(self.lib, ".caltrash", "b", "5"))
        with CalibreDB(self.db_path) as db:
            entries = db.list_trash()
        self.assertEqual([e["book_id"] for e in entries], [5])
