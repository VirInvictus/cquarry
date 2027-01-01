"""Native library lifecycle tests on disposable v28 catalogues."""

import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from cquarry._write_recovery import RecoveryJournal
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

    def test_opf_category_member_identity_includes_location(self):
        xml = (
            "<package xmlns='http://www.idpf.org/2007/opf' version='2.0'>"
            "<metadata><meta name='calibre:user_categories' "
            """content='{"Favs":[["Dune","tags"],["Dune","series"],["Dune","series",0]]}'/>"""
            "</metadata></package>"
        )
        with WritableCalibreDB(self.source) as db:
            book = db.add_book("Dune", ["Frank Herbert"])
            db.set_preference("user_categories", {"Favs": [["Dune", "tags", 7]]})
            db.set_metadata_from_opf(book, xml)
            db.set_metadata_from_opf(book, xml)
        with CalibreDB(self.source) as db:
            self.assertEqual(
                db.get_user_categories(),
                {"Favs": [["Dune", "tags", 7], ["Dune", "series"]]},
            )

    def test_opf_restore_preserves_category_members(self):
        categories = {"Favs": [["Sci-Fi", "tags", 0]]}
        with WritableCalibreDB(self.source) as db:
            book = db.add_book("Dune", ["Frank Herbert"])
            db.add_tag(book, "Sci-Fi")
            db.set_preference("user_categories", categories)
            db.backup_metadata(all_books=True)
            db.write_metadata_db_prefs_backup()

        restored = shutil.copytree(self.source.parent, self.root / "restored")
        (restored / "metadata.db").unlink()
        with patch.object(
            RecoveryJournal, "create", wraps=RecoveryJournal.create
        ) as intents:
            restore_database(restored)
        self.assertFalse(
            any(
                op.kind == "relayout"
                for call in intents.call_args_list
                for op in call.args[2]
            )
        )
        with CalibreDB(restored / "metadata.db") as db:
            self.assertEqual(db.get_book(book)["title"], "Dune")
            self.assertEqual(db.get_user_categories(), categories)

    def test_opf_inline_bom(self):
        xml = (
            "\ufeff<?xml version='1.0'?>"
            "<package xmlns='http://www.idpf.org/2007/opf' version='2.0'>"
            "<metadata xmlns:dc='http://purl.org/dc/elements/1.1/'>"
            "<dc:title>Dune</dc:title></metadata></package>"
        )
        with WritableCalibreDB(self.source) as db:
            book = db.add_book("Original", ["Frank Herbert"])
            db.set_metadata_from_opf(book, xml)
        with CalibreDB(self.source) as db:
            self.assertEqual(db.get_book(book)["title"], "Dune")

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

    def test_recovery_scans_nested_book_directories(self):
        # Issue #207: the scan used to look at exactly two levels, so a
        # valid book directory nested deeper was silently omitted from
        # both the preview and the rebuilt catalogue (apply reported 0
        # failures for a library missing whole books).
        epub = self.root / "seed.epub"
        epub.write_bytes(b"fixture")
        second_epub = self.root / "second.epub"
        second_epub.write_bytes(b"second fixture")
        with WritableCalibreDB(self.source) as wdb:
            first = wdb.add_book("Nested One", ["Shared Author"], formats=[epub])
            second = wdb.add_book(
                "Nested Two", ["Shared Author"], formats=[second_epub]
            )
            self.assertEqual(wdb.backup_metadata([first, second])["written"], [1, 2])
        author_dir = self.source.parent / "Shared Author"
        second_dir = author_dir / "Nested Two (2)"
        nested = author_dir / "archive" / second_dir.name
        nested.parent.mkdir()
        second_dir.rename(nested)
        # A pattern-shaped decoy without its OPF and a duplicated id keep
        # surfacing while the walk continues past them.
        decoy = author_dir / "No OPF (3)"
        decoy.mkdir()
        (decoy / "Nested Three.epub").write_bytes(b"fixture")
        shutil.copytree(author_dir / "Nested One (1)", author_dir / "Duplicated (1)")
        before = {
            p.relative_to(self.source.parent): p.read_bytes()
            for p in self.source.parent.rglob("*")
            if p.is_file()
        }
        report = restore_database(self.source.parent, dry_run=True)
        self.assertEqual(report["recoverable"], 1)
        self.assertEqual(sorted(e["book_id"] for e in report["errors"]), [1, 1, 3])
        self.assertEqual(
            {
                p.relative_to(self.source.parent): p.read_bytes()
                for p in self.source.parent.rglob("*")
                if p.is_file()
            },
            before,
        )
        self.source.write_bytes(b"damaged catalogue")
        report = restore_database(self.source.parent)
        self.assertEqual((report["restored"], report["failed"]), (1, 3))
        with CalibreDB(self.source) as db:
            self.assertIsNone(db.get_book(first))
            row = db.get_book(second)
            self.assertEqual(row["path"], "Shared Author/archive/Nested Two (2)")
            self.assertEqual(
                Path(db.get_format_path(second, "EPUB")).read_bytes(), b"second fixture"
            )
        # The retained backup is the damaged catalogue that prompted the
        # recovery, byte for byte.
        self.assertEqual(
            Path(report["pre_restore_path"]).read_bytes(), b"damaged catalogue"
        )

    def test_recovery_decoy_id_does_not_block_valid_book(self):
        # Issue #219: an empty folder sharing a book's ID used to claim the
        # recovery slot before any OPF validation, so the real book with
        # that suffix was reported as a duplicate and dropped from the
        # rebuilt catalogue. ID ownership now belongs to a validated
        # candidate regardless of scan order; the decoy keeps its own
        # scan error.
        epub = self.root / "seed.epub"
        epub.write_bytes(b"fixture")
        second_epub = self.root / "second.epub"
        second_epub.write_bytes(b"second fixture")
        with WritableCalibreDB(self.source) as wdb:
            first = wdb.add_book("Book A", ["Author"], formats=[epub])
            second = wdb.add_book("Book B", ["Author"], formats=[second_epub])
            self.assertEqual(wdb.backup_metadata([first, second])["written"], [1, 2])
        decoy = self.source.parent / "Author" / f"Z Empty ({first})"
        decoy.mkdir()
        report = restore_database(self.source.parent, dry_run=True)
        self.assertEqual(report["recoverable"], 2)
        self.assertEqual(
            sorted((e["book_id"], e["error"]) for e in report["errors"]),
            [(first, "Book directory has no metadata.opf")],
        )
        self.source.write_bytes(b"damaged catalogue")
        report = restore_database(self.source.parent)
        self.assertEqual((report["restored"], report["failed"]), (2, 1))
        with CalibreDB(self.source) as db:
            self.assertEqual(db.get_book(first)["title"], "Book A")
            self.assertEqual(db.get_book(second)["title"], "Book B")

    def test_recovery_reports_conflicting_entity_links(self):
        # Issue #224: backups carrying different nonempty links for one
        # shared entity used to resolve silently by folder scan order.
        # Preview and apply now report the conflict and agree with the
        # installed winner; the first-wins selection policy is unchanged.
        epub = self.root / "seed.epub"
        epub.write_bytes(b"fixture")
        with WritableCalibreDB(self.source) as wdb:
            earlier = wdb.add_book(
                "A Earlier", ["Author"], tags=["Shared"], formats=[epub]
            )
            later = wdb.add_book("Z Later", ["Author"], tags=["Shared"])
            wdb.set_link_map("tags", {"Shared": "https://example.org/old"})
            wdb.backup_metadata([earlier])
            wdb.set_link_map("tags", {"Shared": "https://example.org/new"})
            wdb.backup_metadata([later])
        self.source.write_bytes(b"damaged catalogue")
        preview = restore_database(self.source.parent, dry_run=True)
        self.assertEqual(len(preview["conflicts"]), 1)
        row = preview["conflicts"][0]
        self.assertEqual((row["kind"], row["name"]), ("tags", "Shared"))
        self.assertEqual(
            set(row["values"]),
            {"https://example.org/old", "https://example.org/new"},
        )
        self.assertEqual(row["selected"], row["values"][0])
        self.assertEqual(len(row["book_ids"]), 2)
        report = restore_database(self.source.parent)
        self.assertEqual((report["restored"], report["failed"]), (2, 0))
        self.assertEqual(preview["conflicts"], report["conflicts"])
        with CalibreDB(self.source) as db:
            installed = db.conn.execute(
                "SELECT link FROM tags WHERE name = 'Shared'"
            ).fetchone()[0]
        self.assertEqual(installed, row["selected"])

    def test_lifecycle_publishes_without_hard_links(self):
        # Issue #220: create/clone/restore publication went through
        # os.link and refused whole operations on volumes without hard
        # links despite usable space and write access (#173 fixed the
        # format-write cousins). The no-clobber copy fallback publishes
        # instead, with the staged-backup rule intact for recovery.
        import errno
        from unittest import mock

        with mock.patch(
            "os.link",
            side_effect=OSError(errno.EOPNOTSUPP, "hard links unavailable"),
        ):
            created = Path(
                create_library(
                    self.root / "nolink", prefs={"new_book_tags": ["Default"]}
                )
            )
            self.assertTrue(created.is_file())
            with CalibreDB(created) as source:
                cloned = Path(clone_library(source, self.root / "nolink-copy"))
            self.assertTrue(cloned.is_file())
            epub = self.root / "seed.epub"
            epub.write_bytes(b"fixture")
            with WritableCalibreDB(created) as wdb:
                book = wdb.add_book("Recovered", ["Author"], formats=[epub])
                wdb.backup_metadata([book])
            created.write_bytes(b"damaged catalogue")
            report = restore_database(created.parent)
        self.assertEqual((report["restored"], report["failed"]), (1, 0))
        self.assertTrue(Path(report["pre_restore_path"]).is_file())
        with CalibreDB(created) as db:
            self.assertEqual(db.count_books(), 1)

    def test_recovery_keeps_non_editable_column_values(self):
        # Issue #208: recovery recreated a non-editable column with its
        # flag and then replayed the OPF through the edit path, which
        # skips non-editable destinations -- the value was dropped while
        # apply reported zero failed books.
        lib = Path(
            create_library(
                self.root / "noneditable",
                custom_columns=[
                    {"label": "catalog", "name": "Catalog", "datatype": "text"}
                ],
            )
        )
        with WritableCalibreDB(lib) as wdb:
            book = wdb.add_book("Kept Value", ["Test Author"])
            wdb.set_custom_column(book, "catalog", "curated value")
            wdb.set_custom_column_metadata("catalog", editable=False)
            self.assertEqual(wdb.backup_metadata([book])["written"], [book])
            wdb.write_metadata_db_prefs_backup()
        with CalibreDB(lib) as db:
            self.assertEqual(db.field(book, "#catalog"), "curated value")
        lib.write_bytes(b"damaged catalogue")
        report = restore_database(lib.parent)
        self.assertEqual((report["restored"], report["failed"]), (1, 0))
        self.assertEqual(report["custom_columns"], ["catalog"])
        with CalibreDB(lib) as db:
            self.assertEqual(db.field(book, "#catalog"), "curated value")
            # get_custom_columns() is keyed by display name.
            self.assertFalse(db.get_custom_columns()["Catalog"]["editable"])
        # The published catalogue keeps the live writer's editability
        # refusal for the same column.
        with self.assertRaises(ValueError), WritableCalibreDB(lib) as wdb:
            wdb.set_custom_column(book, "catalog", "live edit refused")

    def test_recovery_descends_past_a_corrupt_opf_folder(self):
        # Issue #207: the walk stops only inside a RECOGNIZED book folder.
        # A pattern-shaped folder whose OPF exists but cannot be parsed is
        # an error row that still gets walked, so a valid nested book
        # beneath it stays recoverable.
        epub = self.root / "seed.epub"
        epub.write_bytes(b"fixture")
        with WritableCalibreDB(self.source) as wdb:
            inner = wdb.add_book("Inner Book", ["Nested Author"], formats=[epub])
            self.assertEqual(wdb.backup_metadata([inner])["written"], [inner])
        author_dir = self.source.parent / "Nested Author"
        parent = author_dir / "Corrupt (5)"
        parent.mkdir()
        (parent / "metadata.opf").write_bytes(b"<not an opf>")
        (author_dir / "Inner Book (1)").rename(parent / "Inner Book (1)")
        self.source.write_bytes(b"damaged catalogue")
        report = restore_database(self.source.parent)
        self.assertEqual((report["restored"], report["failed"]), (1, 1))
        self.assertEqual(sorted(e["book_id"] for e in report["errors"]), [5])
        with CalibreDB(self.source) as db:
            row = db.get_book(inner)
            self.assertIsNotNone(row)
            self.assertEqual(row["path"], "Nested Author/Corrupt (5)/Inner Book (1)")

    def test_recovery_ignores_books_inside_a_data_folder(self):
        # Issue #512: a book folder that cannot be recovered is still
        # walked, but its data/ files are never books of their own.
        with WritableCalibreDB(self.source) as wdb:
            ids = [
                wdb.add_book(title, ["Author"])
                for title in ("No Backup", "Corrupt", "Hidden A", "Hidden B", "Kept")
            ]
            self.assertEqual(wdb.backup_metadata(ids)["written"], ids)
        author = self.source.parent / "Author"
        no_backup, corrupt, hidden_a, hidden_b, kept = (
            author / f"{title} ({book})"
            for title, book in zip(
                ("No Backup", "Corrupt", "Hidden A", "Hidden B", "Kept"),
                ids,
                strict=True,
            )
        )
        (no_backup / "metadata.opf").unlink()
        (corrupt / "metadata.opf").write_bytes(b"<not an opf>")
        for parent, hidden in ((no_backup, hidden_a), (corrupt, hidden_b)):
            (parent / "data" / "deep").mkdir(parents=True)
            hidden.rename(parent / "data" / "deep" / hidden.name)
            (parent / "data" / "Notes (99)").mkdir()
        # Only data/ is skipped; any other nested folder is still searched.
        kept.rename(no_backup / kept.name)
        report = restore_database(self.source.parent, dry_run=True)
        self.assertEqual(report["recoverable"], 1)
        self.assertEqual(sorted(e["book_id"] for e in report["errors"]), ids[:2])
        self.source.write_bytes(b"damaged catalogue")
        report = restore_database(self.source.parent)
        self.assertEqual((report["restored"], report["failed"]), (1, 2))
        with CalibreDB(self.source) as db:
            self.assertEqual(
                [book["id"] for book in db.get_all_books()],
                [ids[4]],
            )

    def test_recovery_keeps_an_author_folder_named_data(self):
        # A data folder outside a book folder is an ordinary author, even
        # when the library folder itself is named like a book (#512).
        library = self.root / "My Library (7)"
        path = create_library(library)
        with WritableCalibreDB(path) as wdb:
            book = wdb.add_book("Real", ["data"])
            self.assertEqual(wdb.backup_metadata([book])["written"], [book])
        self.assertTrue((library / "data").is_dir())
        report = restore_database(library, dry_run=True)
        self.assertEqual((report["recoverable"], report["errors"]), (1, []))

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

    def test_recovery_reports_a_copied_sidecar_identity_mismatch(self):
        # Issue #211 (Brandon's call: report and skip): a sidecar whose
        # OPF carries a Calibre book ID that disagrees with the folder
        # suffix is a COPIED sidecar -- applying it would restore a
        # different entry under this id, so recovery reports the
        # mismatch and skips the directory. OPFs without the ID stay
        # accepted (legacy and portable sidecars).
        epub = self.root / "seed.epub"
        epub.write_bytes(b"fixture")
        with WritableCalibreDB(self.source) as wdb:
            book = wdb.add_book("Matched", ["Identity Author"], formats=[epub])
            self.assertEqual(wdb.backup_metadata([book])["written"], [book])
        author_dir = self.source.parent / "Identity Author"
        donor_dir = author_dir / "Matched (1)"
        stolen = author_dir / "Stolen (7)"
        shutil.copytree(donor_dir, stolen)
        # The copied OPF carries Calibre id 1; the folder suffix says 7.
        self.source.write_bytes(b"damaged catalogue")
        report = restore_database(self.source.parent, dry_run=True)
        mismatch = [e for e in report["errors"] if "ID mismatch" in e.get("error", "")]
        self.assertEqual(len(mismatch), 1)
        self.assertEqual(mismatch[0]["book_id"], 7)
        # The original directory (sidecar matches its suffix) stays
        # recoverable; only the copied sidecar is reported and skipped.
        self.assertEqual(report["recoverable"], 1)


class TestLibraryLifecycleGuards(unittest.TestCase):
    """Issue #248: restore scans apply the same safe-format-parts guard
    as the trash restore (dry_run agrees with apply), and the
    preferences backup records is_editable the way _init_database
    reads it."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.lib = lib
        self.db_path = os.path.join(lib, "metadata.db")

    def test_restore_skips_unsafe_format_stems_and_still_recovers(self):
        from cquarry.write import WritableCalibreDB, restore_database

        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Book", ["Alice"])
            wdb.backup_metadata(book_ids=[bid])
        book_dir = os.path.join(self.lib, "Alice", "Book (1)")
        # Colon stems cannot form a resolvable catalogued format; the
        # file stays on disk untouched, the book still recovers.
        with open(os.path.join(book_dir, "a:b.epub"), "wb") as handle:
            handle.write(b"data")
        with open(os.path.join(book_dir, "..epub"), "wb") as handle:
            handle.write(b"data")
        os.unlink(self.db_path)
        dry = restore_database(self.lib, dry_run=True)
        self.assertEqual((dry["recoverable"], dry["failed"]), (1, 0))
        applied = restore_database(self.lib)
        self.assertEqual((applied["restored"], applied["failed"]), (1, 0))

    def test_linked_opf_is_reported_and_the_rest_recovers(self):
        # Issue #328: one linked sidecar used to abort the whole scan.
        from cquarry.write import WritableCalibreDB, restore_database

        with WritableCalibreDB(self.db_path) as wdb:
            good = wdb.add_book("Good", ["A"])
            bad = wdb.add_book("Linked", ["B"])
            wdb.backup_metadata(all_books=True)
            opf = Path(wdb.book_dir_path(bad)) / "metadata.opf"
        outside = Path(self.temp_dir) / "outside.opf"
        opf.replace(outside)
        opf.symlink_to(outside)
        os.unlink(self.db_path)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                report = restore_database(self.lib, dry_run=dry_run)
                self.assertEqual(
                    [(e["book_id"], e["path"]) for e in report["errors"]],
                    [(bad, f"B/Linked ({bad})")],
                )
                self.assertIn("Linked path", report["errors"][0]["error"])
        with CalibreDB(self.db_path) as db:
            self.assertEqual([b["id"] for b in db.get_all_books()], [good])

    def test_create_library_backup_records_is_editable(self):
        import json

        from cquarry.write import create_library as create

        second = os.path.join(self.temp_dir, "second")
        create(
            second,
            custom_columns=[
                {
                    "label": "ro",
                    "name": "RO",
                    "datatype": "text",
                    "is_editable": False,
                }
            ],
        )
        backup = json.loads(
            Path(second, "metadata_db_prefs_backup.json").read_text(encoding="utf-8")
        )
        self.assertFalse(backup["field_metadata"]["#ro"]["is_editable"])

    def test_create_library_refuses_dangling_symlink_as_valueerror(self):
        # A dangling symlink made exists() False and mkdir() raise a raw
        # FileExistsError before the symlink guard could run; the live
        # directory symlink already raised ValueError (#384).
        import os as _os

        from cquarry.write import create_library as create

        dangling = _os.path.join(self.temp_dir, "dangling")
        _os.symlink(_os.path.join(self.temp_dir, "missing"), dangling)
        with self.assertRaises(ValueError):
            create(dangling)
        live = _os.path.join(self.temp_dir, "live")
        _os.symlink(self.lib, live)
        with self.assertRaises(ValueError):
            create(live)
