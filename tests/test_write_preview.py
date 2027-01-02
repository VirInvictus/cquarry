"""Batch previews use real setters without touching source bytes."""

import hashlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from cquarry.write import FieldDiff, SetDiff, WritableCalibreDB, create_library


class TestWritePreview(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = create_library(
            self.root / "library",
            custom_columns=[
                {
                    "label": "audience",
                    "name": "Audience",
                    "datatype": "text",
                    "is_multiple": True,
                }
            ],
        )
        self.seed = self.root / "seed.epub"
        self.seed.write_bytes(b"First version")
        with WritableCalibreDB(self.db_path) as writer:
            self.one = writer.add_book(
                "First", ["Author"], tags=["Old"], formats=[self.seed]
            )
            self.two = writer.add_book("Second", ["Author"], tags=["Old"])
            writer.set_custom_column(self.one, "audience", ["A"])

    def _snapshot(self):
        return {
            path.relative_to(self.root): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }

    def test_metadata_and_file_operations_are_observed_then_rolled_back(self):
        before = self._snapshot()
        with WritableCalibreDB(self.db_path) as writer:
            with writer.dry_run() as (preview, plan):
                preview.update_title(self.one, "Changed")
                preview.set_custom_column(self.one, "audience", ["A", "B"])
                preview.set_preference("virtual_libraries", {"All": "all:true"})
                preview.add_tag(self.one, "OLD")
                self.assertEqual(self._snapshot(), before)
            self.assertEqual(
                plan.books[self.one]["title"], FieldDiff("First", "Changed")
            )
            self.assertEqual(
                plan.books[self.one]["#audience"],
                SetDiff(("B",), (), ("A",), ("A", "B")),
            )
            self.assertEqual(plan.books[self.two]["tags"].added, ("OLD",))
            self.assertEqual(plan.cascade_book_ids, (self.two,))
            self.assertEqual(
                plan.preferences["virtual_libraries"].new, {"All": "all:true"}
            )
            self.assertEqual(
                [op.action for op in plan.file_ops], ["move_book", "rename_format"]
            )
            self.assertTrue(plan.file_ops[0].destination.endswith("Author/Changed (1)"))
            self.assertEqual(self._snapshot(), before)
            writer.update_title(self.one, "Applied")
        self.assertTrue(
            Path(self.db_path).parent.joinpath("Author", "Applied (1)").is_dir()
        )

    def test_rejects_eager_writes_and_recovers_after_user_exception(self):
        before = self._snapshot()
        with WritableCalibreDB(self.db_path) as writer:
            with (
                self.assertRaisesRegex(KeyboardInterrupt, "preview stopped"),
                writer.dry_run() as (preview, plan),
            ):
                with self.assertRaisesRegex(RuntimeError, "unavailable"):
                    preview.add_book("Denied", ["Author"])
                with self.assertRaisesRegex(RuntimeError, "yielded"):
                    writer.write_metadata_db_prefs_backup()
                preview.remove_format(self.one, "EPUB", delete_files="trash")
                raise KeyboardInterrupt("preview stopped")
            self.assertFalse(plan.books)
            self.assertEqual(self._snapshot(), before)
            with writer.dry_run() as (preview, plan):
                preview.remove_format(self.one, "EPUB", delete_files="trash")
            (op,) = plan.file_ops
            self.assertEqual(op.action, "trash_format")
            self.assertTrue(op.destination.endswith(".caltrash/f/1/epub"))
            self.assertEqual(plan.books[self.one]["formats"].removed, ("EPUB",))
            self.assertEqual(self._snapshot(), before)
            with self.assertRaisesRegex(RuntimeError, "ended"):
                preview.set_rating(self.one, 2)

    def test_adopt_untracked_previews_as_adopt_format(self):
        # Issue #154: a row-absent format whose destination file exists
        # previews as adopt_format, not replace_format.
        replacement = self.root / "adopted.epub"
        replacement.write_bytes(b"adopted payload")
        with WritableCalibreDB(self.db_path) as writer:
            book_dir = Path(writer._book_dir_path(self.one))
            orphan = book_dir / (next(book_dir.glob("*.epub")).stem + ".pdf")
            orphan.write_bytes(b"orphan payload")
            before = self._snapshot()
            with writer.dry_run() as (preview, plan):
                preview.add_format_file(
                    self.one, "PDF", replacement, adopt_untracked=True
                )
            (op,) = plan.file_ops
            self.assertEqual(op.action, "adopt_format")
            self.assertEqual(op.format, "PDF")
            self.assertEqual(op.destination, str(orphan))
            self.assertEqual(plan.books[self.one]["formats"].added, ("PDF",))
            self.assertEqual(self._snapshot(), before)

    def _replacement_paths(self, writer):
        candidate = self.root / "candidate.epub"
        candidate.write_bytes(b"replacement")
        book_dir = Path(writer.book_dir_path(self.one))
        current = next(book_dir.glob("*.epub"))
        return candidate, current, current.with_suffix(".original_epub")

    def _refuses_original(self, writer, candidate, message):
        before = self._snapshot()
        with (
            self.assertRaisesRegex(ValueError, message),
            writer.dry_run() as (preview, plan),
        ):
            preview.replace_format_file(
                self.one, "EPUB", candidate, preserve_original=True
            )
        self.assertEqual(plan.file_ops, ())
        self.assertEqual(self._snapshot(), before)
        with self.assertRaisesRegex(ValueError, message):
            writer.replace_format_file(
                self.one, "EPUB", candidate, preserve_original=True
            )
        self.assertEqual(self._snapshot(), before)

    def test_replace_format_preview_refuses_untracked_original(self):
        with WritableCalibreDB(self.db_path) as writer:
            candidate, _, original = self._replacement_paths(writer)
            original.write_bytes(b"untracked")
            self._refuses_original(
                writer, candidate, "An untracked original already exists"
            )

    def test_replace_format_preview_refuses_linked_original(self):
        with WritableCalibreDB(self.db_path) as writer:
            candidate, _, original = self._replacement_paths(writer)
            for target in (self.seed, self.root / "absent.epub"):
                with self.subTest(target=target):
                    try:
                        original.symlink_to(target)
                    except OSError, NotImplementedError:
                        self.skipTest("symlinks unavailable")
                    try:
                        self._refuses_original(
                            writer, candidate, "Linked path is not allowed"
                        )
                        self.assertTrue(original.is_symlink())
                        self.assertEqual(original.readlink(), target)
                        if target != self.seed:
                            self.assertFalse(target.exists())
                    finally:
                        original.unlink()

    def test_replace_format_original_appears_after_preflight(self):
        with WritableCalibreDB(self.db_path) as writer:
            candidate, current, original = self._replacement_paths(writer)
            before = list(writer.conn.iterdump())
            with (
                self.assertRaisesRegex(
                    ValueError, "An untracked original already exists"
                ),
                writer.batch(),
            ):
                writer.replace_format_file(
                    self.one, "EPUB", candidate, preserve_original=True
                )
                original.write_bytes(b"late original")
            self.assertEqual(list(writer.conn.iterdump()), before)
            self.assertEqual(current.read_bytes(), self.seed.read_bytes())
            self.assertEqual(original.read_bytes(), b"late original")

    def test_replace_format_preview_keeps_catalogued_original(self):
        with WritableCalibreDB(self.db_path) as writer:
            candidate, current, original = self._replacement_paths(writer)
            writer.replace_format_file(
                self.one, "EPUB", candidate, preserve_original=True
            )
            self.assertEqual(original.read_bytes(), self.seed.read_bytes())
            candidate.write_bytes(b"third version")
            before = self._snapshot()
            with writer.dry_run() as (preview, plan):
                preview.replace_format_file(
                    self.one, "EPUB", candidate, preserve_original=True
                )
            self.assertEqual([op.action for op in plan.file_ops], ["replace_format"])
            self.assertEqual(self._snapshot(), before)
            writer.replace_format_file(
                self.one, "EPUB", candidate, preserve_original=True
            )
            self.assertEqual(current.read_bytes(), b"third version")
            self.assertEqual(original.read_bytes(), self.seed.read_bytes())

    def test_native_pages_preview_reports_existing_and_new_rows(self):
        with WritableCalibreDB(self.db_path) as writer:
            writer.set_pages(self.one, 41, algorithm=1, format="EPUB", format_size=13)
            writer.mark_for_pages_recount(self.one)
            writer.conn.execute(
                "DELETE FROM books_pages_link WHERE book = ?", (self.two,)
            )
            writer.conn.commit()
            before = self._snapshot()
            with writer.dry_run() as (preview, plan):
                self.assertTrue(
                    preview.set_pages(
                        self.one, 41, algorithm=1, format="EPUB", format_size=13
                    )
                )
                self.assertTrue(
                    preview.set_pages(
                        self.two, 22, algorithm=2, format="PDF", format_size=120
                    )
                )
            old = {
                "pages": 41,
                "algorithm": 1,
                "format": "EPUB",
                "format_size": 13,
                "needs_scan": 1,
            }
            new = dict(old, needs_scan=0)
            self.assertEqual(plan.books[self.one]["native_pages"], FieldDiff(old, new))
            added = {
                "pages": 22,
                "algorithm": 2,
                "format": "PDF",
                "format_size": 120,
                "needs_scan": 0,
            }
            self.assertEqual(
                plan.books[self.two]["native_pages"], FieldDiff(None, added)
            )
            self.assertEqual(plan.file_ops, ())
            self.assertEqual(self._snapshot(), before)
            with writer.batch():
                writer.set_pages(
                    self.one, 41, algorithm=1, format="EPUB", format_size=13
                )
                writer.set_pages(
                    self.two, 22, algorithm=2, format="PDF", format_size=120
                )
            for book_id, expected in ((self.one, new), (self.two, added)):
                row = writer.conn.execute(
                    "SELECT pages, algorithm, format, format_size, needs_scan "
                    "FROM books_pages_link WHERE book = ?",
                    (book_id,),
                ).fetchone()
                self.assertEqual(dict(row), expected)
            with writer.dry_run() as (preview, no_op):
                self.assertFalse(
                    preview.set_pages(
                        self.one, 41, algorithm=1, format="EPUB", format_size=13
                    )
                )
            self.assertEqual(no_op.books, {})

    def test_native_pages_preview_refuses_missing_schema(self):
        with WritableCalibreDB(self.db_path) as writer:
            writer.conn.execute("DROP TABLE books_pages_link")
            with (
                self.assertRaisesRegex(ValueError, "predates books_pages_link"),
                writer.dry_run() as (preview, _plan),
            ):
                preview.set_pages(self.one, 42)

    def test_format_plan_carries_source_and_existing_target_expectations(self):
        candidate = self.root / "candidate.epub"
        candidate.write_bytes(b"reviewed copy")
        expected_target = hashlib.sha256(self.seed.read_bytes()).hexdigest()
        expected_source = hashlib.sha256(candidate.read_bytes()).hexdigest()
        with WritableCalibreDB(self.db_path) as writer:
            with writer.dry_run() as (preview, plan):
                preview.replace_format_file(
                    self.one,
                    "EPUB",
                    candidate,
                    expected_digest=expected_target,
                    expected_source_digest=expected_source,
                )
            self.assertEqual(len(plan.file_ops), 1)
            self.assertEqual(plan.file_ops[0].source_sha256, expected_source)
            self.assertEqual(plan.file_ops[0].expected_target_sha256, expected_target)
            self.assertEqual(writer.last_format_install_receipts(), ())

    def test_refuses_uncheckpointed_wal_without_touching_it(self):
        with WritableCalibreDB(self.db_path) as writer:
            mode = writer.conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if mode.lower() != "wal":
                self.skipTest("SQLite does not support WAL in this fixture")
            writer.conn.execute("PRAGMA wal_autocheckpoint = 0")
            writer.set_comments(self.one, "Uncheckpointed")
            before = self._snapshot()
            with self.assertRaisesRegex(RuntimeError, "Checkpoint"), writer.dry_run():
                self.fail("The preview accepted uncheckpointed WAL frames")
            self.assertEqual(self._snapshot(), before)
            writer.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            before = self._snapshot()
            with writer.dry_run() as (preview, plan):
                preview.set_comments(self.one, "Planned")
            self.assertEqual(plan.books[self.one]["comments"].old, "Uncheckpointed")
            self.assertEqual(self._snapshot(), before)


class TestDryRunGuards(unittest.TestCase):
    """Issue #255 negative tests: the preview refuses the states that
    would make its plan a lie."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")

    def test_dry_run_inside_an_active_batch_raises(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
            self.assertRaises(RuntimeError),
            wdb.dry_run(),
        ):
            pass

    def test_reentrant_dry_run_raises(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            wdb.dry_run(),
            self.assertRaises(RuntimeError),
            wdb.dry_run(),
        ):
            pass


class TestPreviewLivePreflightParity(unittest.TestCase):
    """Issue #253: the preview refuses the disk preconditions the live
    verbs refuse, before reporting a plan."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.lib = lib
        self.db_path = os.path.join(lib, "metadata.db")

    def test_dry_run_update_path_refuses_occupied_destination(self):
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Old Title", ["Alice"])
            wrong = os.path.join(self.lib, "Alice", "Wrong Dir (1)")
            os.rename(os.path.join(self.lib, "Alice", "Old Title (1)"), wrong)
            os.makedirs(os.path.join(self.lib, "Alice", "Old Title (1)"))
            wdb.conn.execute(
                "UPDATE books SET path = 'Alice/Wrong Dir (1)' WHERE id = ?",
                (bid,),
            )
            wdb.conn.commit()
            with self.assertRaises(ValueError), wdb.dry_run() as (preview, _plan):
                preview.update_path(bid)

    def test_dry_run_trash_refuses_symlinked_calthrash(self):
        outside = os.path.join(self.temp_dir, "outside")
        os.makedirs(outside)
        os.symlink(outside, os.path.join(self.lib, ".caltrash"))
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Book", ["Alice"])
            with self.assertRaises(ValueError), wdb.dry_run() as (preview, _plan):
                preview.remove_book(bid, delete_files="trash")

    def test_automerge_dry_run_refuses_invalid_format_code(self):
        # The live loop's format-code validation runs at plan time too
        # (issue #253 review fix): a plan must not carry ORIGINAL_-prefixed
        # work the apply refuses.
        bad = os.path.join(self.temp_dir, "x.ORIGINAL_EPUB")
        with open(bad, "wb") as handle:
            handle.write(b"PK")
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Book", ["Alice"])
            with self.assertRaises(ValueError):
                wdb.add_book(
                    "Book",
                    ["Alice"],
                    formats=[bad],
                    automerge="overwrite",
                    merge_into=bid,
                    dry_run=True,
                )

    def test_dry_run_update_path_refuses_pathless_book_with_formats(self):
        # A blanked path holding catalogued formats raises the same
        # missing-source refusal install raises, at plan time (issue
        # #253 review fix; the read side's escape guard produces the
        # shape).
        source = os.path.join(self.temp_dir, "b.epub")
        with open(source, "wb") as handle:
            handle.write(b"PK")
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Book", ["Alice"], formats=[source])
            wdb.conn.execute("UPDATE books SET path = '' WHERE id = ?", (bid,))
            wdb.conn.commit()
            with self.assertRaises(ValueError), wdb.dry_run() as (preview, _plan):
                preview.update_path(bid)

    def test_automerge_dry_run_refuses_empty_source(self):
        empty = os.path.join(self.temp_dir, "empty.epub")
        with open(empty, "wb"):
            pass
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Book", ["Alice"])
            with self.assertRaises(ValueError):
                wdb.add_book(
                    "Book",
                    ["Alice"],
                    formats=[empty],
                    automerge="overwrite",
                    merge_into=bid,
                    dry_run=True,
                )

    def test_dry_run_and_apply_refuse_missing_or_occupied_repair_files(self):
        source = Path(self.temp_dir, "fixture.epub")
        source.write_bytes(b"fixture")
        with WritableCalibreDB(self.db_path) as wdb:
            book = wdb.add_book("Old", ["Alice"], formats=[source])
            old = Path(wdb.catalogued_format_path(book, "EPUB"))
            wdb.conn.execute("UPDATE books SET title = 'New' WHERE id = ?", (book,))
            wdb.conn.commit()
            old.unlink()
            for message in ("missing or invalid", "already occupied"):
                with (
                    self.assertRaisesRegex(ValueError, message),
                    wdb.dry_run() as (preview, _plan),
                ):
                    preview.update_path(book)
                with self.assertRaisesRegex(ValueError, message):
                    wdb.update_path(book)
                if message == "missing or invalid":
                    old.write_bytes(b"fixture")
                    old.with_name("New - Alice.epub").write_bytes(b"foreign")
            self.assertEqual(old.read_bytes(), b"fixture")
            self.assertEqual(old.with_name("New - Alice.epub").read_bytes(), b"foreign")

    def test_automerge_overwrite_requires_a_catalogued_format_file(self):
        source = Path(self.temp_dir, "fixture.epub")
        source.write_bytes(b"fixture")
        candidate = Path(self.temp_dir, "new.epub")
        candidate.write_bytes(b"replacement")
        with WritableCalibreDB(self.db_path) as wdb:
            book = wdb.add_book("Book", ["Alice"], formats=[source])
            old = Path(wdb.catalogued_format_path(book, "EPUB"))
            options = {
                "formats": [candidate],
                "automerge": "overwrite",
                "merge_into": book,
            }
            old.unlink()
            for dry_run in (True, False):
                with (
                    self.subTest(dry_run=dry_run),
                    self.assertRaisesRegex(
                        ValueError, "invalid catalogued format path"
                    ),
                ):
                    wdb.add_book("Book", ["Alice"], dry_run=dry_run, **options)
            self.assertEqual(wdb.pending_file_operations(), ())
            old.write_bytes(b"fixture")
            self.assertTrue(
                wdb.add_book("Book", ["Alice"], dry_run=True, **options)["formats"][0][
                    "replaces"
                ]
            )
            self.assertEqual(wdb.add_book("Book", ["Alice"], **options), book)
            self.assertEqual(old.read_bytes(), b"replacement")

    def test_add_book_validates_sort_types_and_normalizes_comments_in_preview(self):
        with WritableCalibreDB(self.db_path) as wdb:
            for field in ("author_sort", "title_sort"):
                for dry_run in (True, False):
                    with (
                        self.subTest(field=field, dry_run=dry_run),
                        self.assertRaises(ValueError),
                    ):
                        wdb.add_book("Book", ["Alice"], dry_run=dry_run, **{field: 1})
            plan = wdb.add_book(
                "Book", ["Alice"], comments="  ", title_sort="  Key  ", dry_run=True
            )
            self.assertNotIn("comments", plan)
            self.assertEqual(plan["books_row"]["sort"], "Key")
            book = wdb.add_book("Book", ["Alice"], comments="  ", title_sort="  Key  ")
            self.assertEqual(
                wdb.conn.execute(
                    "SELECT sort FROM books WHERE id = ?", (book,)
                ).fetchone()[0],
                plan["books_row"]["sort"],
            )
            self.assertIsNone(
                wdb.conn.execute(
                    "SELECT text FROM comments WHERE book = ?", (book,)
                ).fetchone()
            )
