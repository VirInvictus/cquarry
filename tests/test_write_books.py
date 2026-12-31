"""WritableCalibreDB write_books tests (split from tests/test_write.py, issue #166; method names kept)."""

from _write_fixtures import (
    _ADD_BOOK_SCHEMA,
    _JPEG_1295,
    _make_simple_db,
    _WriteSideFixture,
)

"""Tests for the opt-in write module (cquarry.write).

The fixture recreates the trigger hazards that make blind writes fail against
a real Calibre library: books_insert_trg calls the title_sort() and uuid4()
SQL functions, which only exist after register_udfs().
"""

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cquarry._write_paths import _QueuedCallback
from cquarry.db import CalibreDB
from cquarry.write import (
    WritableCalibreDB,
    create_library,
    register_udfs,
)


class TestSetPubdate(_WriteSideFixture, unittest.TestCase):
    """set_pubdate writes Calibre's TEXT convention, never a raw integer.

    The 2026-08-27 batch wrote unix integers into the TEXT column and got
    8 'sentinel pubdate' / 'unparseable pubdate' linter errors from 4 books.
    """

    def _pubdate(self):
        return self._sql2("SELECT pubdate FROM books WHERE id=1")[0][0]

    def test_str_date_normalizes_to_utc_midnight(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_pubdate(1, "2014-03-01"))
        self.assertEqual(self._pubdate(), "2014-03-01 00:00:00+00:00")

    def test_str_datetime_and_tz_converts_to_utc(self):
        with self._wdb() as wdb:
            wdb.set_pubdate(1, "2014-03-01T12:30:00")
            self.assertEqual(self._pubdate(), "2014-03-01 12:30:00+00:00")
            wdb.set_pubdate(
                1,
                datetime(2014, 3, 1, 12, 30, tzinfo=timezone(timedelta(hours=-5))),
            )
        self.assertEqual(self._pubdate(), "2014-03-01 17:30:00+00:00")

    def test_date_object_normalizes(self):
        from datetime import date

        with self._wdb() as wdb:
            wdb.set_pubdate(1, date(1991, 10, 1))
        self.assertEqual(self._pubdate(), "1991-10-01 00:00:00+00:00")

    def test_none_writes_undefined_sentinel(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_pubdate(1, None))
        self.assertEqual(self._pubdate(), "0101-01-01 00:00:00+00:00")

    def test_same_instant_is_noop(self):
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_pubdate(1, "1991-10-01 07:00:00+00:00"))
            # Equivalent spelling of the same instant: no rewrite, no dirty.
            self.assertFalse(wdb.set_pubdate(1, "1991-10-01 07:00:00+00:00"))
            self.assertTrue(wdb.set_pubdate(1, None))  # clears to the sentinel
            self.assertFalse(wdb.set_pubdate(1, None))  # already the sentinel
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_unparseable_string_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_pubdate(1, "sentinel pubdate")

    def test_unknown_book_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.set_pubdate(42, "2020-01-01")

    def test_change_touches_book_and_queues_opf(self):
        with self._wdb() as wdb:
            before = self._sql2("SELECT last_modified FROM books WHERE id=1")[0][0]
            self.assertTrue(wdb.set_pubdate(1, "2014-03-01"))
            after = self._sql2("SELECT last_modified FROM books WHERE id=1")[0][0]
            self.assertNotEqual(after, before)
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_pubdate_failure_inside_batch_rolls_back(self):
        with self._wdb() as wdb, self.assertRaises(ValueError), wdb.batch():
            wdb.set_pubdate(1, "2014-03-01")
            wdb.set_pubdate(2, "not a date")
        self.assertIsNone(self._pubdate())
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])


class TestAddBook(_WriteSideFixture, unittest.TestCase):
    """Phase 10: the creation path, against the schema that genuinely
    differs (AUTOINCREMENT plus the real INSERT-path hazards:
    books_insert_trg calling title_sort()/uuid4(), the Count Pages create
    trigger, the fkc_insert_* guards). Since the deflation this class
    carries ONLY its own tests: the expansion suite runs once, in
    TestWriteSideExpansion. setUp seeds ids 1 and 2, so with
    AUTOINCREMENT the next id (real or predicted) is 3.
    """

    SCHEMA = _ADD_BOOK_SCHEMA

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        # The seeded inserts themselves fire books_insert_trg.
        register_udfs(conn)
        conn.executescript(self.SCHEMA)
        conn.execute(
            "INSERT INTO books (id, title, sort, author_sort) "
            "VALUES (1, 'Old Title', 'Old Title', 'Writer, Zed A.')"
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (2, 'Other', 'Other')")
        # Existing author with a hand-tuned sort key; shared with book 2.
        conn.execute(
            "INSERT INTO authors VALUES (1, 'Zed A. Writer', 'Writer, Zed A.', '')"
        )
        conn.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", [(1,), (2,)]
        )
        # The shared expansion tests exercise the custom-column writers
        # against this trigger schema too, so it seeds the same columns
        # (named columns: the fixture is v28-shaped with mark_for_delete,
        # issue #255).
        conn.execute(
            "INSERT INTO custom_columns "
            "(id, label, name, datatype, editable, display, is_multiple, normalized) "
            "VALUES (1,'status','Status','enumeration',1,?,0,1)",
            ('{"enum_values": ["Read", "Reading", "To Read"]}',),
        )
        conn.execute(
            "INSERT INTO custom_columns "
            "(id, label, name, datatype, editable, display, is_multiple, normalized) "
            "VALUES (2,'liked','Liked','bool',1,'{}',0,0)"
        )
        conn.execute(
            "INSERT INTO custom_columns "
            "(id, label, name, datatype, editable, display, is_multiple, normalized) "
            "VALUES (3,'audience','Audience','text',1,'{}',1,1)"
        )
        conn.commit()
        conn.close()

    def _epub(self, payload: bytes = b"EPUBPAYLOAD") -> str:
        path = os.path.join(self.temp_dir, "seed.epub")
        with open(path, "wb") as f:
            f.write(payload)
        return path

    def _count(self, sql: str) -> int:
        return self._sql2(sql)[0][0]

    def test_add_book_rejects_boolean_identifiers_in_preview_and_write(self):
        with self._wdb() as wdb:
            for dry_run in (True, False):
                with (
                    self.subTest(dry_run=dry_run),
                    self.assertRaisesRegex(TypeError, "bool"),
                ):
                    wdb.add_book(
                        "Probe", ["A"], identifiers={"isbn": True}, dry_run=dry_run
                    )
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)

    def test_add_book_does_not_probe_generated_format_name_in_cwd(self):
        from unittest.mock import patch

        fake_link = Path.cwd() / "Probe - Author.epub"
        with (
            self._wdb() as wdb,
            patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda path: path == fake_link,
            ),
        ):
            book = wdb.add_book("Probe", ["Author"], formats=[self._epub()])
        with CalibreDB(self.db_path) as db:
            self.assertTrue(Path(db.get_format_path(book, "EPUB")).is_file())

    def test_add_book_minimal_row_links_and_path(self):
        with self._wdb() as wdb:
            book_id = wdb.add_book("The Fifth Head of Data", ["Ann Leckie"])
        self.assertEqual(book_id, 3)
        row = self._sql2(
            "SELECT title, sort, uuid, author_sort, path, has_cover FROM books "
            "WHERE id = 3"
        )[0]
        title, sort, uuid, author_sort, path, has_cover = row
        self.assertEqual(title, "The Fifth Head of Data")
        self.assertEqual(sort, "Fifth Head of Data, The")  # books_insert_trg
        self.assertEqual(len(uuid), 36)  # books_insert_trg uuid4()
        # 1.26: new author, flipped sort (upstream's creation path); the
        # path takes the first stored author name verbatim.
        self.assertEqual(author_sort, "Leckie, Ann")
        self.assertEqual(path, "Ann Leckie/The Fifth Head of Data (3)")
        self.assertEqual(has_cover, 0)
        # Author link + the Count Pages create-trigger row.
        self.assertEqual(
            self._sql2(
                "SELECT a.name FROM books_authors_link l JOIN authors a "
                "ON a.id = l.author WHERE l.book = 3"
            ),
            [("Ann Leckie",)],
        )
        self.assertEqual(
            self._sql2("SELECT book FROM books_pages_link WHERE book = 3"), [(3,)]
        )
        # Queued for OPF regeneration like every other write.
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(3,)])

    def test_add_book_expanded_metadata_and_preview(self):
        from cquarry.helpers import construct_book_path

        kwargs = {
            "tags": ["Reference", "Physics"],
            "series": "Library",
            "series_index": "auto",
            "rating": 4,
            "comments": "<p>Example</p>",
            "languages": ["French", "English"],
            "author_sort": "Custom author key",
            "title_sort": "Custom title key",
            "timestamp": "2026-12-15",
        }
        with self._wdb() as wdb:
            wdb.set_series(1, "Library", 4.0)
            preview = wdb.add_book("Café", ["Writer| Zed"], dry_run=True, **kwargs)
            self.assertEqual(preview["books_row"]["series_index"], 5.0)
            self.assertEqual(preview["books_row"]["sort"], "Custom title key")
            self.assertEqual(preview["books_row"]["author_sort"], "Custom author key")
            self.assertFalse(Path(self.temp_dir, preview["books_row"]["path"]).exists())
            book_id = wdb.add_book("Café", ["Writer| Zed"], **kwargs)
            self.assertEqual(book_id, preview["predicted_id"])
            self.assertFalse(wdb.set_tags(book_id, ["Physics", "Reference"]))
            wdb.set_identifiers(book_id, {"isbn": "123", "doi": "test"})
            self.assertEqual(
                wdb.set_identifiers(book_id, {"isbn": "123"}, replace=True), 1
            )
        self.assertEqual(
            self._sql2(
                "SELECT sort, author_sort, series_index, path FROM books WHERE id = 3"
            ),
            [
                (
                    "Custom title key",
                    "Custom author key",
                    5.0,
                    construct_book_path("Café", ["Writer| Zed"], 3),
                )
            ],
        )
        self.assertEqual(
            self._sql2("SELECT type, val FROM identifiers"), [("isbn", "123")]
        )
        self.assertEqual(
            self._sql2("SELECT text FROM comments WHERE book = 3"),
            [("<p>Example</p>",)],
        )

    def test_add_format_file_pathless_rollback_then_trash_round_trip(self):
        source = self._epub(b"fresh format")
        with self._wdb() as wdb:
            with self.assertRaisesRegex(RuntimeError, "abort"), wdb.batch():
                wdb.add_format_file(1, "epub", source)
                raise RuntimeError("abort")
            self.assertFalse(wdb._book_dir_path(1))
            self.assertEqual(self._sql2("SELECT book FROM data"), [])
            self.assertTrue(wdb.add_format_file(1, "epub", source))
            with self.assertRaisesRegex(ValueError, "already has"):
                wdb.add_format_file(1, "epub", source, replace=False)
            self.assertTrue(wdb.remove_format(1, "epub", delete_files="trash"))
            self.assertEqual(
                Path(self.temp_dir, ".caltrash", "f", "1", "epub").read_bytes(),
                b"fresh format",
            )
            self.assertTrue(wdb.move_format_from_trash(1, "epub"))
            directory = Path(wdb._book_dir_path(1))
            self.assertEqual(
                next(directory.glob("*.epub")).read_bytes(), b"fresh format"
            )
            self.assertTrue(wdb.remove_format(1, "epub", delete_files="permanent"))
            self.assertEqual(list(directory.glob("*.epub")), [])

    def test_add_format_file_rolls_back_earlier_install_on_staging_failure(self):
        epub = self._epub(b"first")
        pdf = Path(self.temp_dir, "source.pdf")
        pdf.write_bytes(b"second")
        with self._wdb() as wdb:
            with self.assertRaisesRegex(ValueError, "changed size"), wdb.batch():
                wdb.add_format_file(1, "EPUB", epub)
                wdb.add_format_file(1, "PDF", pdf)
                directory = Path(wdb._book_dir_path(1))
                pdf.write_bytes(b"modified before commit")
            self.assertIsNone(wdb._book_dir_path(1))
            self.assertEqual(self._sql2("SELECT format FROM data"), [])
            self.assertFalse(directory.exists())

    def _seed_orphan_destination(self):
        """Set book 1's layout and plant an untracked EPUB at the catalogued
        destination (the row-loss shape behind the adopt-untracked mode)."""
        from cquarry._write_paths import _construct_file_name
        from cquarry.helpers import construct_book_path

        relpath = construct_book_path("Old Title", ["Zed A. Writer"], 1)
        directory = Path(self.temp_dir).joinpath(*relpath.split("/"))
        directory.mkdir(parents=True)
        stem = _construct_file_name("Old Title", "Zed A. Writer", len("EPUB") + 1)
        orphan = directory / f"{stem}.epub"
        orphan.write_bytes(b"orphan payload")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE books SET path = ? WHERE id = 1", (relpath,))
            conn.commit()
        finally:
            conn.close()
        return directory, orphan

    def test_add_format_file_adopt_untracked_installs_over_orphan(self):
        directory, orphan = self._seed_orphan_destination()
        source = self._epub(b"tracked payload")
        with self._wdb() as wdb:
            with self.assertRaisesRegex(ValueError, "untracked format already exists"):
                wdb.add_format_file(1, "EPUB", source)
            self.assertEqual(orphan.read_bytes(), b"orphan payload")
            self.assertEqual(self._sql2("SELECT book FROM data"), [])
            self.assertTrue(
                wdb.add_format_file(1, "EPUB", source, adopt_untracked=True)
            )
        self.assertEqual(orphan.read_bytes(), b"tracked payload")
        self.assertEqual(
            self._sql2("SELECT format, uncompressed_size, name FROM data"),
            [("EPUB", len(b"tracked payload"), "Old Title - Zed A. Writer")],
        )
        self.assertEqual(list(directory.glob("*.epub")), [orphan])

    def test_add_format_file_adopt_untracked_rollback_restores_orphan(self):
        _, orphan = self._seed_orphan_destination()
        epub = self._epub(b"tracked payload")
        pdf = Path(self.temp_dir, "source.pdf")
        pdf.write_bytes(b"second")
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "changed size"),
            wdb.batch(),
        ):
            wdb.add_format_file(1, "EPUB", epub, adopt_untracked=True)
            wdb.add_format_file(1, "PDF", pdf)
            pdf.write_bytes(b"modified before commit")
        # The adopt swap installed before the PDF swap failed at commit, so
        # the undo pass must have put the orphan's own bytes back.
        self.assertEqual(orphan.read_bytes(), b"orphan payload")
        self.assertEqual(self._sql2("SELECT book FROM data"), [])
        self.assertFalse(list(orphan.parent.glob("*.pdf")))

    def test_add_format_file_adopt_untracked_registers_in_place_when_samefile(self):
        # The registering branch's shape: the file is already at the
        # catalogued destination and only its data row is missing.
        _, orphan = self._seed_orphan_destination()
        orphan.write_bytes(b"registered payload")
        with self._wdb() as wdb:
            self.assertTrue(
                wdb.add_format_file(1, "EPUB", orphan, adopt_untracked=True)
            )
        self.assertEqual(self._sql2("SELECT book FROM data"), [(1,)])
        self.assertEqual(orphan.read_bytes(), b"registered payload")
        self.assertEqual(
            self._sql2("SELECT uncompressed_size FROM data"),
            [(len(b"registered payload"),)],
        )

    def test_add_format_file_adopt_untracked_refuses_non_regular_and_tracked_rows(self):
        _, orphan = self._seed_orphan_destination()
        source = self._epub(b"tracked payload")
        orphan.unlink()
        orphan.mkdir()  # a directory parked at the destination
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "not a regular file"),
        ):
            wdb.add_format_file(1, "EPUB", source, adopt_untracked=True)
        orphan.rmdir()
        orphan.write_bytes(b"orphan payload")
        with self._wdb() as wdb:
            wdb.add_format_file(1, "EPUB", source, adopt_untracked=True)  # tracked now
            with self.assertRaisesRegex(
                ValueError, "applies only when the format row is absent"
            ):
                wdb.add_format_file(1, "EPUB", source, adopt_untracked=True)

    def test_add_book_refuses_bare_string_sequence_seeds(self):
        # A bare string iterated character by character used to split
        # "sci-fi" into letters and "b.epub" into format paths (#358);
        # the authors guard's shape extends to the other sequence seeds.
        with self._wdb() as wdb:
            with self.assertRaisesRegex(TypeError, "tags must be an iterable"):
                wdb.add_book("T", ["A"], tags="sci-fi")
            with self.assertRaisesRegex(TypeError, "languages must be an iterable"):
                wdb.add_book("T", ["A"], languages="eng")
            with self.assertRaisesRegex(TypeError, "formats must be an iterable"):
                wdb.add_book("T", ["A"], formats="b.epub")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(len(db.get_all_books()), 2)  # nothing was written

    def test_add_book_refuses_non_string_list_elements(self):
        # The #358 guards caught bare strings; the element guards (#413)
        # catch [None]-shaped lists that died with raw AttributeError at
        # .strip(). The refusals match set_tags/set_languages' messages.
        with self._wdb() as wdb:
            with self.assertRaisesRegex(TypeError, "Author must be a string"):
                wdb.add_book("T", [None])
            with self.assertRaisesRegex(TypeError, "Tag must be a string"):
                wdb.add_book("T", ["A"], tags=[None])
            with self.assertRaisesRegex(TypeError, "Language must be a string"):
                wdb.add_book("T", ["A"], languages=[None])
        with CalibreDB(self.db_path) as db:
            self.assertEqual(len(db.get_all_books()), 2)  # nothing was written

    def test_catalogued_format_path_on_write_handle(self):
        source = self._epub(b"first")
        with self._wdb() as wdb:
            wdb.add_format_file(1, "EPUB", source)
            expected = str(
                Path(wdb._book_dir_path(1), "Old Title - Zed A. Writer.epub")
            )
            self.assertEqual(wdb.catalogued_format_path(1, "EPUB"), expected)
            self.assertEqual(wdb.catalogued_format_path(1, "epub"), expected)
            with self.assertRaisesRegex(ValueError, r"Book 999 not found"):
                wdb.catalogued_format_path(999, "EPUB")
            with self.assertRaisesRegex(
                ValueError, "has no PDF format. Available: EPUB"
            ):
                wdb.catalogued_format_path(1, "PDF")
            with wdb.batch():
                wdb.add_format_file(1, "PDF", source)
                # The uncommitted row resolves inside the batch; its file
                # only lands when the batch commits, so verify is off.
                self.assertTrue(
                    wdb.catalogued_format_path(1, "PDF", verify=False).endswith(".pdf")
                )
        os.unlink(expected)
        with self._wdb() as wdb:
            with self.assertRaisesRegex(FileNotFoundError, "missing on disk"):
                wdb.catalogued_format_path(1, "EPUB")
            self.assertEqual(
                wdb.catalogued_format_path(1, "EPUB", verify=False), expected
            )

    def test_book_dir_path_on_write_handle(self):
        # Issue #156: the public book-directory reader, so write-side
        # consumers prove a book exists and locate its catalogued
        # directory inside the write lock without raw SQL (bindery's
        # install_format legacy `(id)`-fragment guess).
        source = self._epub(b"payload")
        with self._wdb() as wdb:
            wdb.add_format_file(1, "EPUB", source)
            expected = str(Path(wdb.db_path).parent / "Old Title (2) - Zed A. Writer")
            if not Path(expected).exists():
                # The fixture layout is library/<books.path>; derive it
                # from the private reader rather than guessing the stem.
                expected = wdb._book_dir_path(1)
            self.assertEqual(wdb.book_dir_path(1), expected)
            self.assertTrue(Path(wdb.book_dir_path(1)).is_dir())
            # Unknown book and empty-path rows both read as None -- the
            # caller's distinction, not this method's error to raise.
            self.assertIsNone(wdb.book_dir_path(999))
            with wdb.batch():
                wdb.conn.execute("UPDATE books SET path = '' WHERE id = 1")
                self.assertIsNone(wdb.book_dir_path(1))
                # Uncommitted layout changes resolve inside the batch.
                wdb.conn.execute("UPDATE books SET path = 'Gamma (3)' WHERE id = 1")
                self.assertTrue(wdb.book_dir_path(1).endswith("Gamma (3)"))

    def test_add_book_refuses_occupied_directory(self):
        # Issue #229: a directory already sitting at the computed book path
        # is refused, never adopted -- the old absorb-and-register shape let
        # a later rollback delete files the batch never created.
        notes = Path(self.temp_dir, "Ann Leckie", "The Fifth Head of Data (3)")
        notes.mkdir(parents=True)
        kept = notes / "existing-notes.txt"
        kept.write_bytes(b"pre-batch bytes")
        with (
            self._wdb() as wdb,
            wdb.batch(),
            self.assertRaisesRegex(ValueError, r"Book directory is already occupied"),
        ):
            wdb.add_book("The Fifth Head of Data", ["Ann Leckie"])
        # The refusal fired inside the batch, so the pass rolled back: no
        # row, and the pre-existing directory keeps its own bytes.
        self.assertEqual(self._count("SELECT COUNT(*) FROM books WHERE id = 3"), 0)
        self.assertTrue(notes.is_dir())
        self.assertEqual(kept.read_bytes(), b"pre-batch bytes")
        # Parity (the review pass): the dry run refuses the same predicted
        # path -- a plan never contradicts its own apply.
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, r"Book directory is already occupied"),
        ):
            wdb.add_book("The Fifth Head of Data", ["Ann Leckie"], dry_run=True)
        self.assertTrue(kept.read_bytes(), b"pre-batch bytes")

    def test_add_book_occupied_refusal_rolls_back_earlier_siblings(self):
        # The refusal composes with the batch like any pre-validation
        # error: letting it escape the batch rolls the pass back and
        # compensates the earlier sibling's batch-created directory away.
        occupied = Path(self.temp_dir, "Zed A. Writer", "Occupied (4)")
        occupied.mkdir(parents=True)
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "already occupied"),
            wdb.batch(),
        ):
            wdb.add_book("Survivor", ["Zed A. Writer"])
            wdb.add_book("Occupied", ["Zed A. Writer"])
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertFalse(Path(self.temp_dir, "Zed A. Writer", "Survivor (3)").exists())
        self.assertTrue(occupied.is_dir())

    def test_add_book_merges_formats_with_explicit_target(self):
        epub = self._epub(b"first")
        pdf = Path(self.temp_dir, "source.pdf")
        pdf.write_bytes(b"second")
        with self._wdb() as wdb:
            target = wdb.add_book("Title", ["An Author"], formats=[epub])
            preview = wdb.add_book(
                "Title",
                ["An Author"],
                formats=[pdf],
                automerge="ignore",
                merge_into=target,
                dry_run=True,
            )
            self.assertEqual(preview["formats"][0]["format"], "PDF")
            self.assertEqual(
                wdb.add_book(
                    "Title",
                    ["An Author"],
                    formats=[pdf],
                    automerge="ignore",
                    merge_into=target,
                ),
                target,
            )
            pdf.write_bytes(b"replacement")
            self.assertEqual(
                wdb.add_book(
                    "Title",
                    ["An Author"],
                    formats=[pdf],
                    automerge="overwrite",
                    merge_into=target,
                ),
                target,
            )
            self.assertEqual(
                next(Path(wdb._book_dir_path(target)).glob("*.pdf")).read_bytes(),
                b"replacement",
            )
            pdf.write_bytes(b"distinct copy")
            edition = wdb.add_book(
                "Title",
                ["An Author"],
                formats=[pdf],
                automerge="new_record",
                merge_into=target,
            )
            self.assertNotEqual(edition, target)

    def test_custom_series_auto_index_and_reserved_label_refusal(self):
        with self._wdb() as wdb:
            # Upstream 9.21 parity (issue #146): the suffix is refused
            # outright, with no opt-in flag left to bypass the guard.
            with self.assertRaisesRegex(ValueError, "reserved"):
                wdb.create_custom_column("shelf_index", "Shelf index", "int")
            wdb.create_custom_column("story_arc", "Arc", "series")
            wdb.set_custom_column(1, "story_arc", "Drama", series_index=7)
            wdb.set_custom_column(2, "story_arc", "Drama", series_index="auto")
            self.assertEqual(
                wdb.add_custom_column_values(
                    1, "audience", "Adult, General", split=True
                ),
                2,
            )
            wdb.set_tags(1, ["One", "Two"])
            wdb.set_tags(2, ["One"])
            self.assertTrue(wdb.set_tags(1, ["Two"]))
        self.assertEqual(
            self._sql2(
                "SELECT l.book, t.name FROM books_tags_link l JOIN tags t ON t.id = l.tag ORDER BY l.book"
            ),
            [(1, "Two"), (2, "One")],
        )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(2, "#story_arc_index"), 8.0)

    def test_scoped_custom_item_rename_split_and_remove(self):
        with self._wdb() as wdb:
            wdb.set_custom_column(1, "audience", ["Old", "Second"])
            wdb.set_custom_column(2, "audience", ["Old"])
            self.assertEqual(
                wdb.rename_entity(
                    "#Audience",
                    "Old",
                    "First, Second",
                    restrict_to_book_ids=[1],
                    split_multi=True,
                ),
                1,
            )
            self.assertEqual(
                wdb.remove_entity_everywhere(
                    "#audience", "Old", restrict_to_book_ids=[1]
                ),
                0,
            )
            self.assertEqual(
                wdb.remove_entity_everywhere(
                    "#audience", "Old", restrict_to_book_ids=[2]
                ),
                1,
            )
            wdb.set_tags(1, ["Literal"])
            wdb.set_tags(2, ["Literal"])
            self.assertEqual(
                wdb.rename_entity(
                    "tags",
                    "Literal",
                    "Alpha, Beta",
                    restrict_to_book_ids=[1],
                    split_multi=True,
                ),
                1,
            )
            self.assertEqual(
                wdb.remove_entity_everywhere(
                    "tags", "Literal", restrict_to_book_ids=[]
                ),
                0,
            )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(set(db.field(1, "#audience")), {"First", "Second"})
            self.assertFalse(db.field(2, "#audience"))
            self.assertEqual(set(db.field(1, "tags")), {"Alpha", "Beta"})
            self.assertEqual(db.field(2, "tags"), ["Literal"])

    def test_scoped_enum_rename_and_builtin_series_use_preference(self):
        with self._wdb() as wdb:
            wdb.set_custom_column(1, "status", "Read")
            wdb.set_custom_column(2, "status", "Read")
            with self.assertRaises(ValueError):
                wdb.rename_entity("#status", "Read", None)
            with self.assertRaisesRegex(ValueError, "enumeration"):
                wdb.rename_entity("#status", "Read", "Unknown")
            self.assertEqual(
                wdb.rename_entity(
                    "#status", "Read", "Reading", restrict_to_book_ids=[1]
                ),
                1,
            )
            with wdb.batch():
                wdb.conn.execute(
                    "CREATE TABLE IF NOT EXISTS preferences (id INTEGER PRIMARY KEY, key TEXT UNIQUE, val TEXT)"
                )
                wdb.conn.execute(
                    "INSERT OR REPLACE INTO preferences (key, val) VALUES (?, ?)",
                    ("series_index_auto_increment", json.dumps("no_change")),
                )
            wdb.set_series(1, "Source", 20)
            wdb.set_series(2, "Target", 7)
            wdb.rename_entity("series", "Source", "Target", use_series_preference=True)
        self.assertEqual(
            self._sql2("SELECT series_index FROM books ORDER BY id"), [(20.0,), (7.0,)]
        )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(1, "#status"), "Reading")
            self.assertEqual(db.field(2, "#status"), "Read")

    def test_custom_series_renames_use_preference_and_are_rollback_safe(self):
        with self._wdb() as wdb:
            wdb.create_custom_column("story_arc", "Arc", "series")
            wdb.set_custom_column(1, "story_arc", "Origin", series_index=20)
            wdb.set_custom_column(2, "story_arc", "Destination", series_index=3)
            with wdb.batch():
                wdb.conn.execute(
                    "CREATE TABLE IF NOT EXISTS preferences (id INTEGER PRIMARY KEY, key TEXT UNIQUE, val TEXT)"
                )
                wdb.conn.execute(
                    "INSERT OR REPLACE INTO preferences (key, val) VALUES (?, ?)",
                    ("series_index_auto_increment", json.dumps("first_free")),
                )
            with self.assertRaisesRegex(RuntimeError, "abort"), wdb.batch():
                wdb.rename_entity(
                    "#story_arc", "Origin", "Destination", use_series_preference=True
                )
                raise RuntimeError("abort")
            with CalibreDB(self.db_path) as db:
                self.assertEqual(db.field(1, "#story_arc_index"), 20.0)
            self.assertEqual(
                wdb.rename_entity(
                    "#story_arc",
                    "Origin",
                    "Destination",
                    use_series_preference=True,
                ),
                1,
            )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(1, "#story_arc"), "Destination")
            self.assertEqual(db.field(1, "#story_arc_index"), 1.0)
            self.assertEqual(db.field(2, "#story_arc_index"), 3.0)

    def test_opf_backup_import_and_collision_free_export(self):
        from cquarry.export import export_books, plan_export
        from cquarry.opf import parse_opf

        with self._wdb() as wdb:
            wdb.create_custom_column("story_arc", "Arc", "series")
            one = wdb.add_book("The Sample", ["Named Author"], tags=["Alpha"])
            two = wdb.add_book("Another Book", ["Second Author"])
            wdb.set_custom_column(one, "story_arc", "Cycle", series_index=4)
            wdb.set_author_sort_name("Named Author", "Verbatim Author")
            failed = Path(wdb._book_dir_path(two), "metadata.opf")
            failed.mkdir()
            report = wdb.backup_metadata([two, one])
            self.assertEqual(report["written"], [one])
            self.assertIn(two, report["failed"])
            self.assertNotIn(
                one,
                {
                    row["book"]
                    for row in wdb.conn.execute("SELECT book FROM metadata_dirtied")
                },
            )
            self.assertIn(
                two,
                {
                    row["book"]
                    for row in wdb.conn.execute("SELECT book FROM metadata_dirtied")
                },
            )
            backup = Path(wdb._book_dir_path(one), "metadata.opf")
            self.assertEqual(
                parse_opf(backup.read_bytes())["author_sorts"],
                {"Named Author": "Verbatim Author"},
            )
            self.assertTrue(wdb.set_metadata_from_opf(two, backup))
        with tempfile.TemporaryDirectory() as output, CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(two, "#story_arc_index"), 4.0)
            self.assertEqual(db.get_book(two)["tags"], ["Alpha"])
            with self.assertRaises(FileExistsError):
                export_books(db, [one, two], output, template="{title}")
            self.assertEqual(list(Path(output).iterdir()), [])
            with self.assertRaisesRegex(ValueError, "outside"):
                plan_export(db, [one], self.temp_dir)
            exported = export_books(db, [one], output)
            self.assertEqual(len(exported), 1)
            self.assertEqual(
                parse_opf(exported[0].destination.read_bytes())["title"], "The Sample"
            )

    def test_export_publishes_without_hard_links(self):
        # Issue #220: a destination volume without hard-link support used
        # to refuse the whole export after planning succeeded (errno 95).
        # The no-clobber copy fallback publishes instead, and the staging
        # temp directories leave no residue.
        import errno
        from unittest import mock

        from cquarry.export import export_books

        with self._wdb() as wdb:
            book_id = wdb.add_book(
                "The Sample", ["Named Author"], formats=[self._epub()]
            )
        with tempfile.TemporaryDirectory() as output:
            with (
                CalibreDB(self.db_path) as db,
                mock.patch(
                    "os.link",
                    side_effect=OSError(errno.EOPNOTSUPP, "hard links unavailable"),
                ),
            ):
                exported = export_books(db, [book_id], output, template="{title}")
            self.assertEqual(len(exported), 2)
            self.assertTrue(Path(output, "The Sample.opf").is_file())
            self.assertTrue(Path(output, "The Sample.epub").is_file())
            self.assertEqual(
                Path(output, "The Sample.epub").read_bytes(), b"EPUBPAYLOAD"
            )
            self.assertEqual(
                [p.name for p in Path(output).rglob("*") if p.is_dir()], []
            )

    def test_export_plans_unicode_names_within_component_budget(self):
        # Issue #230: a CJK title of 90 characters encodes to ~270 bytes,
        # past the common 255-byte component limit; the old 100-CHARACTER
        # cap let planning succeed and the write fail with ENAMETOOLONG.
        # Generated names now fit the destination's byte budget with the
        # extension intact.
        from cquarry.export import export_books, plan_export

        with self._wdb() as wdb:
            book_id = wdb.add_book("文" * 90, ["作者"], formats=[self._epub()])
        with tempfile.TemporaryDirectory() as output, CalibreDB(self.db_path) as db:
            exported = plan_export(
                db, [book_id], output, template="{title}", asciiize=False
            )
            names = [entry.destination.name for entry in exported]
            for name in names:
                self.assertLessEqual(len(name.encode("utf-8")), 255)
            opf_name = next(name for name in names if name.endswith(".opf"))
            self.assertTrue(opf_name.endswith(".opf"))
            written = export_books(
                db, [book_id], output, template="{title}", asciiize=False
            )
            self.assertEqual(len(written), len(exported))
            for entry in written:
                self.assertTrue(entry.destination.is_file())

    def test_export_truncation_collision_refuses_in_planning(self):
        # Issue #230: titles that only differ past the byte cut plan to
        # the same destinations; the collision must surface in planning,
        # before anything is written.
        from cquarry.export import export_books

        with self._wdb() as wdb:
            wdb.add_book("文" * 90 + "甲", ["作者"], formats=[self._epub()])
            wdb.add_book(
                "文" * 90 + "乙", ["作者"], formats=[self._epub(payload=b"other")]
            )
        with tempfile.TemporaryDirectory() as output, CalibreDB(self.db_path) as db:
            with self.assertRaises(FileExistsError):
                export_books(db, [3, 4], output, template="{title}", asciiize=False)
            self.assertEqual(list(Path(output).iterdir()), [])

    def test_export_budget_probe_walks_to_an_existing_ancestor(self):
        # The #230 review pass: a fresh destination does not exist yet, so
        # the PC_NAME_MAX probe must answer from the nearest existing
        # ancestor rather than silently degrading to the fallback.
        import os as _os
        from unittest import mock as _mock

        from cquarry.export import _component_budget

        with tempfile.TemporaryDirectory() as base:
            fresh = Path(base, "not-yet", "dest")
            seen = []
            real_conf = _os.pathconf
            with _mock.patch(
                "os.pathconf",
                lambda p, n: seen.append(_os.fspath(p)) or real_conf(p, n),
            ):
                budget = _component_budget(fresh)
            self.assertGreater(budget, 0)
            self.assertEqual(seen, [base])

    def test_export_reports_oversized_extra_names_in_planning(self):
        # The #230 review pass: caller-supplied extra names are preserved,
        # never fitted; one that cannot fit the destination's budget is
        # reported before any write begins.
        from unittest import mock

        from cquarry.export import plan_export

        with self._wdb() as wdb:
            book_id = wdb.add_book("With Extras", ["Author"])
            data_dir = Path(wdb.book_dir_path(book_id), "data")
            data_dir.mkdir()
            (data_dir / ("x" * 100)).write_bytes(b"payload")
        with tempfile.TemporaryDirectory() as output, CalibreDB(self.db_path) as db:
            with (
                mock.patch("cquarry.export._component_budget", return_value=64),
                self.assertRaisesRegex(ValueError, "component limit"),
            ):
                plan_export(db, [book_id], output, template="{title}")
            self.assertEqual(list(Path(output).iterdir()), [])

    def test_trash_round_trip_keeps_changed_custom_metadata_and_annotations(self):
        from cquarry.opf import parse_opf

        with self._wdb() as wdb:
            with wdb.batch():
                wdb.conn.execute(
                    "CREATE TABLE IF NOT EXISTS annotations (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, user_type TEXT, user TEXT, timestamp REAL, annot_id TEXT, annot_type TEXT, annot_data TEXT, searchable_text TEXT)"
                )
                wdb.conn.execute(
                    "CREATE TRIGGER test_delete_annotations AFTER DELETE ON books BEGIN DELETE FROM annotations WHERE book=OLD.id; END"
                )
            book_id = wdb.add_book(
                "A Fresh Backup", ["Named Author"], formats=[self._epub()]
            )
            wdb.set_custom_column(book_id, "#status", "Read")
            wdb.merge_annotations(
                book_id,
                "EPUB",
                [
                    {
                        "type": "bookmark",
                        "title": "Here",
                        "timestamp": "2026-12-16T06:00:00Z",
                    }
                ],
            )
            wdb.backup_metadata([book_id])
            wdb.set_custom_column(book_id, "#status", "Reading")
            wdb.remove_book(book_id, delete_files="trash")
            backup = Path(self.temp_dir, ".caltrash", "b", str(book_id), "metadata.opf")
            self.assertEqual(
                parse_opf(backup.read_bytes())["custom_columns"]["#status"]["#value#"],
                "Reading",
            )
            wdb.move_book_from_trash(book_id)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(book_id, "#status"), "Reading")
            self.assertEqual(db.get_annotations(book_id)[0]["annot_id"], "Here")

    def test_add_book_three_token_author_has_no_mid_comma(self):
        # Issue #11 (the phase-2 import's report): the flip's assembly
        # comma-joined every token ("Kemp, Paul, S.") where upstream
        # spaces the given names behind the surname's comma; the row's
        # sort AND the book's recomputed author_sort together.
        with self._wdb() as wdb:
            book_id = wdb.add_book("Target Book", ["Paul S. Kemp"])
        self.assertEqual(book_id, 3)
        self.assertEqual(
            self._sql2("SELECT sort FROM authors WHERE name = 'Paul S. Kemp'"),
            [("Kemp, Paul S.",)],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 3"),
            [("Kemp, Paul S.",)],
        )
        # The layout builders take the display form either way.
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 3"),
            [("Paul S. Kemp/Target Book (3)",)],
        )

    def test_add_book_formats_placed_atomically_with_truthful_rows(self):
        source = self._epub(b"EXACT-PAYLOAD")
        with self._wdb() as wdb:
            book_id = wdb.add_book(
                "The Fifth Head of Data", ["Ann Leckie"], formats=[source]
            )
        name, size = self._sql2(
            "SELECT name, uncompressed_size FROM data WHERE book = ? AND format = 'EPUB'",
            (book_id,),
        )[0]
        self.assertEqual(name, "The Fifth Head of Data - Ann Leckie")
        self.assertEqual(size, len(b"EXACT-PAYLOAD"))
        placed = os.path.join(
            self.temp_dir, "Ann Leckie", "The Fifth Head of Data (3)", f"{name}.epub"
        )
        with open(placed, "rb") as f:
            self.assertEqual(f.read(), b"EXACT-PAYLOAD")
        # Copy only: the source survives untouched.
        with open(source, "rb") as f:
            self.assertEqual(f.read(), b"EXACT-PAYLOAD")

    def test_add_book_seeds_formats_queue_extraction_and_pages_scan(self):
        # The six-lens-audit gap: add_book inserted data rows directly, so
        # seeded formats never entered dirtied_formats or needs_scan;
        # upstream's own add path queues every data INSERT for extraction.
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            """
        )
        fts.commit()
        fts.close()
        source = self._epub(b"INDEXME")
        with self._wdb() as wdb:
            book_id = wdb.add_book(
                "The Fifth Head of Data", ["Ann Leckie"], formats=[source]
            )
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            self.assertEqual(
                {r[0] for r in fts.execute("SELECT format FROM dirtied_formats")},
                {"EPUB"},
            )
        finally:
            fts.close()
        self.assertEqual(
            self._sql2(
                "SELECT needs_scan FROM books_pages_link WHERE book = ?", (book_id,)
            ),
            [(1,)],
        )

    def test_failed_add_book_leaves_no_queue_entry(self):
        # The queue write joins the add's batch: a rolled-back add leaves
        # nothing behind for Calibre to chew on.
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            """
        )
        fts.commit()
        fts.close()
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(RuntimeError), wdb.batch():
            wdb.add_book(
                "The Fifth Head of Data",
                ["Ann Leckie"],
                formats=[self._epub(b"ROLLBACK")],
            )
            raise RuntimeError("boom")
        wdb.close()
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            self.assertEqual(
                fts.execute("SELECT COUNT(*) FROM dirtied_formats").fetchone()[0], 0
            )
        finally:
            fts.close()

    def test_add_book_cover_places_and_flags(self):
        # Issue #10: the seeded cover file is ALWAYS cover.jpg (upstream
        # reads only COVER_FILE_NAME); PNG source data lands there verbatim.
        for sig in (b"\xff\xd8\xff\xe0jpegbody", b"\x89PNG\r\n\x1a\nrest"):
            with self.subTest(sig=sig[:4]):
                with self._wdb() as wdb:
                    book_id = wdb.add_book(
                        "The Fifth Head of Data", ["Ann Leckie"], cover=sig
                    )
                rel_path = self._sql2(
                    "SELECT path FROM books WHERE id = ?", (book_id,)
                )[0][0]
                self.assertTrue(
                    os.path.isfile(os.path.join(self.temp_dir, rel_path, "cover.jpg"))
                )
                self.assertFalse(
                    os.path.exists(os.path.join(self.temp_dir, rel_path, "cover.png"))
                )
                with open(
                    os.path.join(self.temp_dir, rel_path, "cover.jpg"), "rb"
                ) as f:
                    self.assertEqual(f.read(), sig)
                self.assertEqual(
                    self._sql2("SELECT has_cover FROM books WHERE id = ?", (book_id,)),
                    [(1,)],
                )

    def test_add_book_cover_sniff_or_raise_writes_nothing(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.add_book(
                "The Fifth Head of Data",
                ["Ann Leckie"],
                cover=b"definitely not an image",
            )
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertFalse(os.path.isdir(os.path.join(self.temp_dir, "Ann Leckie")))

    def test_add_book_empty_title_and_no_authors_is_legal(self):
        with self._wdb() as wdb:
            book_id = wdb.add_book("   ", [])
        self.assertEqual(book_id, 3)
        title, author_sort, path = self._sql2(
            "SELECT title, author_sort, path FROM books WHERE id = 3"
        )[0]
        self.assertEqual(title, "Unknown")  # Calibre's own default
        self.assertEqual(author_sort, "")
        self.assertEqual(path, "Unknown/Unknown (3)")
        # No author links: exactly what find_authorless expects.
        self.assertEqual(
            self._count("SELECT COUNT(*) FROM books_authors_link WHERE book = 3"),
            0,
        )

    def test_add_book_full_seed(self):
        with self._wdb() as wdb:
            wdb.add_book(
                "The Fifth Head of Data",
                ["Ann Leckie"],
                formats=[self._epub()],
                identifiers={"ISBN": " 9780000000000 ", "GoodReads": "42"},
                language="English",
                pubdate="2001-02-03",
                publisher="Orbit",
            )
        row = self._sql2("SELECT pubdate, has_cover FROM books WHERE id = 3")[0]
        self.assertEqual(row[0], "2001-02-03 00:00:00+00:00")
        self.assertEqual(row[1], 0)  # no cover seeded, no cover catalogued
        self.assertEqual(
            self._sql2(
                "SELECT type, val FROM identifiers WHERE book = 3 ORDER BY type"
            ),
            [("goodreads", "42"), ("isbn", "9780000000000")],
        )
        self.assertEqual(
            self._sql2(
                "SELECT l.lang_code FROM books_languages_link bl JOIN languages l "
                "ON l.id = bl.lang_code WHERE bl.book = 3"
            ),
            [("eng",)],
        )
        self.assertEqual(
            self._sql2(
                "SELECT p.name FROM books_publishers_link pl JOIN publishers p "
                "ON p.id = pl.publisher WHERE pl.book = 3"
            ),
            [("Orbit",)],
        )
        self.assertEqual(
            self._sql2("SELECT format FROM data WHERE book = 3"), [("EPUB",)]
        )

    def test_add_book_duplicate_format_seed_raises(self):
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.add_book("T", ["A"], formats=[self._epub(), self._epub(b"other")])

    def test_add_book_refuses_byte_identical_reimport(self):
        # The 'never imported twice' invariant (CQ Phase 18 carve-out): a
        # file the library already catalogues cannot be added again, under
        # any title, before anything is written.
        source = self._epub(b"SAME-BYTES")
        with self._wdb() as wdb:
            wdb.add_book("The Fifth Head of Data", ["Ann Leckie"], formats=[source])
            with self.assertRaises(ValueError):
                wdb.add_book("Second Title", ["Other Author"], formats=[source])
            with self.assertRaises(ValueError):
                # Dry runs hit the same guard: refusal is a validation.
                wdb.add_book(
                    "Second Title", ["Other Author"], formats=[source], dry_run=True
                )
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 3)

    def test_add_book_same_size_different_bytes_is_allowed(self):
        # The guard compares content, not just the size pre-filter.
        with self._wdb() as wdb:
            wdb.add_book("A Book", ["Ann Leckie"], formats=[self._epub(b"0" * 32)])
            wdb.add_book("Another", ["Ann Leckie"], formats=[self._epub(b"1" * 32)])
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 4)
        self.assertEqual(self._count("SELECT COUNT(*) FROM data"), 2)

    def test_add_book_ascii_fold_transliterates_diacritics(self):
        # Issue #35: NFKD decomposition strips combining diacritics before
        # ASCII encoding ("Ünicode Tëst" -> "Unicode Test"); non-Latin
        # characters with no ASCII base still fold to '_'.
        with self._wdb() as wdb:
            book_id = wdb.add_book("Ünicode Tëst", ["John Le Carré"])
            cjk_id = wdb.add_book("東京", ["Ann Leckie"])
        path = self._sql2("SELECT path FROM books WHERE id = ?", (book_id,))[0][0]
        self.assertEqual(path, "John Le Carre/Unicode Test (3)")
        cjk_path = self._sql2("SELECT path FROM books WHERE id = ?", (cjk_id,))[0][0]
        self.assertEqual(cjk_path, "Ann Leckie/__ (4)")

    def test_add_book_existing_author_recases_to_incoming_spelling(self):
        # 1.28 (upstream change_case): an author spelling differing only by
        # case re-cases the shared row instead of silently reusing it; the
        # row's own sort is untouched (upstream's change_case writes only
        # the name column), so the book-level sort recomputes from the
        # stored sort key, not from the new spelling.
        with self._wdb() as wdb:
            wdb.add_book("The Fifth Head of Data", ["zed a. writer"])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM authors"), [(1,)])
        self.assertEqual(
            self._sql2("SELECT name, sort FROM authors"),
            [("zed a. writer", "Writer, Zed A.")],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 3"),
            [("Writer, Zed A.",)],
        )

    def test_add_book_dry_run_writes_nothing(self):
        source = self._epub()
        with self._wdb() as wdb:
            plan = wdb.add_book(
                "The Fifth Head of Data",
                ["Ann Leckie"],
                formats=[source],
                cover=b"\xff\xd8\xff\xe0jpegbody",
                dry_run=True,
            )
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["predicted_id"], 3)
        self.assertEqual(
            plan["books_row"]["path"], "Ann Leckie/The Fifth Head of Data (3)"
        )
        self.assertEqual(plan["books_row"]["sort"], "Fifth Head of Data, The")
        self.assertEqual(
            plan["authors"],
            [{"name": "Ann Leckie", "sort": "Leckie, Ann", "new": True}],
        )
        self.assertEqual(
            plan["formats"],
            [
                {
                    "format": "EPUB",
                    "filename": "The Fifth Head of Data - Ann Leckie.epub",
                    "size": len(b"EPUBPAYLOAD"),
                    "source": source,
                }
            ],
        )
        self.assertEqual(plan["cover"], "cover.jpg")
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertEqual(self._count("SELECT COUNT(*) FROM authors"), 1)
        self.assertEqual(self._count("SELECT COUNT(*) FROM metadata_dirtied"), 0)
        self.assertFalse(os.path.isdir(os.path.join(self.temp_dir, "Ann Leckie")))

    def test_add_book_dry_run_matches_new_and_existing_author_sorts(self):
        authors = ["Ann Leckie", "Zed A. Writer"]
        with self._wdb() as wdb:
            plan = wdb.add_book("Mixed authors", authors, dry_run=True)
            book_id = wdb.add_book("Mixed authors", authors)
        expected = "Leckie, Ann & Writer, Zed A."
        self.assertEqual(plan["author_sort_computed"], expected)
        self.assertEqual(plan["books_row"]["author_sort"], expected)
        self.assertEqual(
            plan["authors"],
            [
                {"name": "Ann Leckie", "sort": "Leckie, Ann", "new": True},
                {"name": "Zed A. Writer", "sort": "Writer, Zed A.", "new": False},
            ],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id=?", (book_id,)),
            [(expected,)],
        )

    def test_add_book_dry_run_prediction_tracks_adds(self):
        with self._wdb() as wdb:
            first = wdb.add_book("First", ["A"])
            plan = wdb.add_book("Second", ["A"], dry_run=True)
            second = wdb.add_book("Second", ["A"])
        self.assertEqual(plan["predicted_id"], first + 1)
        self.assertEqual(second, first + 1)

    def test_add_book_comma_author_reuses_piped_row(self):
        # Issue #5 at the add_book surface: an existing piped spelling
        # (the create path's own storage form) is linked, not collided
        # with at INSERT.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (2, 'Leckie| Ann', 'Leckie, Ann', '')")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            book_id = wdb.add_book("The Raven Tower", ["Leckie, Ann"])
        self.assertEqual(book_id, 3)
        self.assertEqual(self._count("SELECT COUNT(*) FROM authors"), 2)
        self.assertEqual(
            self._sql2("SELECT author FROM books_authors_link WHERE book = 3"),
            [(2,)],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 3"),
            [("Leckie, Ann",)],
        )

    def test_add_book_dry_run_reports_piped_row_as_existing(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO authors VALUES (2, 'Leckie| Ann', 'Custom, Sort', '')"
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            plan = wdb.add_book("The Raven Tower", ["Leckie, Ann"], dry_run=True)
        self.assertEqual(
            plan["authors"],
            [{"name": "Leckie, Ann", "sort": "Custom, Sort", "new": False}],
        )

    def test_add_book_comma_author_lays_out_display_form(self):
        # 1.27: the layout shows the display form (upstream's path inputs
        # are unserialized id-map entries); 1.26 laid out `Leckie_ Ann/`.
        source = self._epub()
        with self._wdb() as wdb:
            book_id = wdb.add_book("The Raven Tower", ["Leckie, Ann"], formats=[source])
        self.assertEqual(book_id, 3)
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 3"),
            [("Leckie, Ann/The Raven Tower (3)",)],
        )
        self.assertEqual(
            self._sql2("SELECT name FROM data WHERE book = 3"),
            [("The Raven Tower - Leckie, Ann",)],
        )
        self.assertTrue(os.path.isdir(os.path.join(self.temp_dir, "Leckie, Ann")))
        self.assertFalse(os.path.isdir(os.path.join(self.temp_dir, "Leckie_ Ann")))

    def test_set_authors_reuse_relays_underscore_layout_to_display(self):
        # The issue-#5 shape over a 1.26-era path column: the reuse write
        # re-lays the stored path to the display-form directory.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (2, 'Leckie| Ann', 'Leckie, Ann', '');
            UPDATE books SET path = 'Leckie_ Ann/Old Title (1)' WHERE id = 1;
            """
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1"),
            [("Leckie, Ann/Old Title (1)",)],
        )

    def test_add_book_pipe_author_normalizes_end_to_end(self):
        # 1.27 round trip: piped input -> display-normalized -> the create
        # path pipes commas back for storage -> the layout shows display.
        with self._wdb() as wdb:
            book_id = wdb.add_book("The Raven Tower", ["Leckie| Ann"])
        self.assertEqual(book_id, 3)
        self.assertEqual(
            self._sql2("SELECT name FROM authors WHERE id = 2"),
            [("Leckie| Ann",)],
        )
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 3"),
            [("Leckie, Ann/The Raven Tower (3)",)],
        )

    def test_add_book_failure_removes_rows_and_directory(self):
        # A format placement failing AFTER the row was inserted must undo
        # the SQL and take the created directory with it. (Issue #229: the
        # old squatter-on-the-destination construction is now refused
        # outright -- an occupied book directory never reaches placement
        # -- so the failure arm is exercised at the placement primitive.)
        from unittest import mock

        import cquarry._write_books as write_books

        book_dir = os.path.join(
            self.temp_dir, "Ann Leckie", "The Fifth Head of Data (3)"
        )
        with (
            self._wdb() as wdb,
            self.assertRaises(OSError),
            mock.patch.object(
                write_books, "_place_stream", side_effect=OSError(95, "injected")
            ),
        ):
            wdb.add_book(
                "The Fifth Head of Data", ["Ann Leckie"], formats=[self._epub()]
            )
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertEqual(self._count("SELECT COUNT(*) FROM authors"), 1)
        self.assertEqual(self._count("SELECT COUNT(*) FROM data"), 0)
        self.assertEqual(self._count("SELECT COUNT(*) FROM metadata_dirtied"), 0)
        self.assertFalse(os.path.exists(book_dir))

    def test_add_book_keeps_files_when_an_earlier_cover_write_fails_again(self):
        with self._wdb() as wdb:
            first = wdb.add_book("First", ["Author"])
            # A directory in place of cover.jpg blocks the deferred write.
            blocked = Path(wdb.book_dir_path(first), "cover.jpg")
            blocked.mkdir()
            with self.assertRaises(OSError):
                wdb.set_cover(first, _JPEG_1295)
            with self.assertRaises(OSError):
                wdb.add_book(
                    "Second", ["Author"], formats=[self._epub()], cover=_JPEG_1295
                )

            # The second book committed before the first book's cover was retried.
            ((path, stem),) = self._sql2(
                "SELECT books.path, data.name FROM books JOIN data ON books.id = data.book "
                "WHERE books.title = 'Second' AND data.format = 'EPUB'"
            )
            directory = Path(self.temp_dir, path)
            self.assertEqual((directory / f"{stem}.epub").read_bytes(), b"EPUBPAYLOAD")
            self.assertEqual((directory / "cover.jpg").read_bytes(), _JPEG_1295)

            blocked.rmdir()
            self.assertEqual(wdb.flush_pending_file_operations(), 1)
            self.assertEqual(blocked.read_bytes(), _JPEG_1295)

    def test_add_book_nested_failure_rolls_back_together(self):
        # add_book joined to a caller's batch: its OWN failure must remove
        # its files (inner compensation) while the outer batch undoes the
        # SQL. An outer failure AFTER a successful add is the documented
        # orphan window instead (the risks note in the roadmap).
        from unittest import mock

        import cquarry._write_books as write_books

        book_dir = os.path.join(self.temp_dir, "Ann Leckie", "Doomed (3)")
        with (
            self._wdb() as wdb,
            self.assertRaises(OSError),
            wdb.batch(),
            mock.patch.object(
                write_books, "_place_stream", side_effect=OSError(95, "injected")
            ),
        ):
            wdb.add_book("Doomed", ["Ann Leckie"], formats=[self._epub()])
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertEqual(self._count("SELECT COUNT(*) FROM authors"), 1)
        self.assertEqual(self._count("SELECT COUNT(*) FROM metadata_dirtied"), 0)
        self.assertFalse(os.path.isdir(book_dir))

    def test_batch_failure_after_add_removes_earlier_directories(self):
        # Two books in one shared batch; the second one fails on its format
        # placement. The SQL rollback used to strand the FIRST book's
        # directory on disk as an orphan that looks like a real book while
        # no row points at it; the outermost failed exit removes every
        # directory created inside the pass.
        from unittest import mock

        import cquarry._write_books as write_books

        kept_dir = os.path.join(self.temp_dir, "Ann Leckie", "Kept (3)")
        doomed_dir = os.path.join(self.temp_dir, "Ann Leckie", "Doomed (4)")
        with (
            self._wdb() as wdb,
            self.assertRaises(OSError),
            wdb.batch(),
            mock.patch.object(
                write_books, "_place_stream", side_effect=OSError(95, "injected")
            ),
        ):
            wdb.add_book("Kept", ["Ann Leckie"])
            wdb.add_book("Doomed", ["Ann Leckie"], formats=[self._epub()])
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 2)
        self.assertEqual(self._count("SELECT COUNT(*) FROM metadata_dirtied"), 0)
        self.assertFalse(os.path.isdir(kept_dir))
        self.assertFalse(os.path.isdir(doomed_dir))

    def test_failed_batch_never_touches_committed_books(self):
        # Only directories created INSIDE the failed batch compensate; a
        # book added (and committed) before the batch stays untouched.
        with self._wdb() as wdb:
            kept = wdb.add_book("Kept", ["Ann Leckie"])
            with self.assertRaises(ValueError), wdb.batch():
                wdb.add_tag(999, "Never")  # unknown book fails the pass
        kept_dir = os.path.join(self.temp_dir, "Ann Leckie", f"Kept ({kept})")
        self.assertTrue(os.path.isdir(kept_dir))
        self.assertEqual(self._count("SELECT COUNT(*) FROM books"), 3)
        # The kept add's OPF queue entry survives the later failed batch.
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(3,)])


class TestPathRelaying(_WriteSideFixture, unittest.TestCase):
    """C.1: update_title/set_authors re-lay the on-disk layout (dir rename,
    format-file renames to the new stem, emptied-parent removal), with the
    fs half deferred to the outermost commit inside a batch."""

    def _seed_layout(self, book_id, path, files):
        """Create the on-disk book directory with files and matching rows."""
        book_dir = os.path.join(self.temp_dir, *path.split("/"))
        os.makedirs(book_dir, exist_ok=True)
        rows = []
        for stem_ext, payload in files:
            with open(os.path.join(book_dir, stem_ext), "wb") as f:
                f.write(payload)
            stem, ext = stem_ext.rsplit(".", 1)
            rows.append((book_id, ext.upper(), len(payload), stem))
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE books SET path = ? WHERE id = ?", (path, book_id))
            conn.executemany(
                "INSERT INTO data (book, format, uncompressed_size, name) "
                "VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    def _dir(self, rel):
        return os.path.join(self.temp_dir, *rel.split("/"))

    def test_update_path_repairs_layout_without_changing_title_and_is_idempotent(self):
        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        with open(self._dir(f"{old}/cover.jpg"), "wb") as stream:
            stream.write(b"COVER")

        with self._wdb() as wdb:
            self.assertTrue(wdb.update_path(1))
            self.assertFalse(wdb.update_path(1))

        self.assertEqual(
            self._sql2("SELECT title, path FROM books WHERE id = 1"),
            [("Old Title", new)],
        )
        self.assertEqual(
            self._sql2("SELECT name FROM data WHERE book = 1"),
            [("Old Title - Zed A. Writer",)],
        )
        self.assertFalse(os.path.exists(self._dir(old)))
        with open(self._dir(f"{new}/Old Title - Zed A. Writer.epub"), "rb") as stream:
            self.assertEqual(stream.read(), b"EPUB")
        with open(self._dir(f"{new}/cover.jpg"), "rb") as stream:
            self.assertEqual(stream.read(), b"COVER")
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_update_path_unknown_book_does_not_change_other_rows(self):
        with self._wdb() as wdb:
            before = wdb.conn.execute(
                "SELECT id, path FROM books ORDER BY id"
            ).fetchall()
            with self.assertRaisesRegex(ValueError, "not found"):
                wdb.update_path(999)
            self.assertEqual(
                wdb.conn.execute("SELECT id, path FROM books ORDER BY id").fetchall(),
                before,
            )

    def test_update_path_removes_emptied_author_directory(self):
        self._seed_layout(
            1, "Legacy Author/Legacy Title (1)", [("Legacy.epub", b"EPUB")]
        )
        with self._wdb() as wdb:
            self.assertTrue(wdb.update_path(1))
        self.assertFalse(os.path.exists(self._dir("Legacy Author")))

    def test_cover_queued_before_path_repair_follows_the_book(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        with self._wdb() as wdb, wdb.batch():
            wdb.set_cover(1, _JPEG_1295)
            self.assertTrue(wdb.update_path(1))
        self.assertEqual(Path(self._dir(f"{new}/cover.jpg")).read_bytes(), _JPEG_1295)
        self.assertFalse(os.path.exists(self._dir(old)))

    def test_retry_keeps_files_after_cover_repair_and_title_move(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        final = "Zed A. Writer/New Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        with self._wdb() as wdb:
            with self.assertRaisesRegex(OSError, "retry"), wdb.batch():
                wdb.set_cover(1, _JPEG_1295)
                wdb.update_path(1)
                wdb.update_title(1, "New Title")

                def fail_flush():
                    raise OSError("retry")

                wdb._pending_post_commit.append(_QueuedCallback(fail_flush))
            with self.assertRaisesRegex(OSError, "retry"):
                wdb._flush_pending_post_commit()
        book_dir = Path(self._dir(final))
        self.assertEqual((book_dir / "cover.jpg").read_bytes(), _JPEG_1295)
        self.assertEqual(
            (book_dir / "New Title - Zed A. Writer.epub").read_bytes(), b"EPUB"
        )
        self.assertFalse(os.path.exists(self._dir(old)))

    def test_cover_removal_queued_before_path_repair_follows_the_book(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        Path(self._dir(f"{old}/cover.jpg")).write_bytes(_JPEG_1295)
        with self._wdb() as wdb:
            wdb.set_has_cover(1, True)
            with wdb.batch():
                self.assertTrue(wdb.remove_cover(1))
                self.assertTrue(wdb.update_path(1))
        self.assertFalse(os.path.exists(self._dir(f"{new}/cover.jpg")))

    def test_replacement_after_a_queued_relayout_requires_separate_batch(self):
        from pathlib import Path

        old = "Zed A. Writer/Old Title (1)"
        new = "Zed A. Writer/New Title (1)"
        self._seed_layout(1, old, [("Old Title - Zed A. Writer.epub", b"EPUB")])
        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"updated")
        with self._wdb() as wdb:
            with wdb.batch():
                wdb.update_title(1, "New Title")
                with self.assertRaisesRegex(ValueError, "separate batch"):
                    wdb.replace_format_file(1, "EPUB", replacement)
            path = Path(self._dir(f"{new}/New Title - Zed A. Writer.epub"))
            self.assertEqual(path.read_bytes(), b"EPUB")
            self.assertTrue(wdb.replace_format_file(1, "EPUB", replacement))
            self.assertEqual(path.read_bytes(), b"updated")

    def test_path_repair_after_same_book_replacement_requires_separate_batch(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"updated")
        with self._wdb() as wdb:
            with wdb.batch():
                wdb.replace_format_file(1, "EPUB", replacement)
                with self.assertRaisesRegex(ValueError, "separate batch"):
                    wdb.update_path(1)
            self.assertTrue(wdb.update_path(1))
        path = Path(
            self._dir("Zed A. Writer/Old Title (1)/Old Title - Zed A. Writer.epub")
        )
        self.assertEqual(path.read_bytes(), b"updated")

    def test_original_restore_before_path_repair_requires_separate_batch(self):
        from pathlib import Path

        old = "Legacy Author/Legacy Title (1)"
        self._seed_layout(
            1,
            old,
            [("Legacy.epub", b"modified"), ("Legacy.original_epub", b"original")],
        )
        with self._wdb() as wdb:
            with wdb.batch():
                self.assertTrue(wdb.restore_original_format(1, "ORIGINAL_EPUB"))
                with self.assertRaisesRegex(ValueError, "separate batch"):
                    wdb.update_path(1)
            self.assertTrue(wdb.update_path(1))
        path = Path(
            self._dir("Zed A. Writer/Old Title (1)/Old Title - Zed A. Writer.epub")
        )
        self.assertEqual(path.read_bytes(), b"original")

    def test_update_path_refuses_an_occupied_directory_without_losing_files(self):
        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        os.makedirs(self._dir(new))
        with open(self._dir(f"{new}/keep.txt"), "wb") as stream:
            stream.write(b"KEEP")

        with self._wdb() as wdb, self.assertRaisesRegex(ValueError, "occupied"):
            wdb.update_path(1)

        self.assertEqual(self._sql2("SELECT path FROM books WHERE id = 1"), [(old,)])
        self.assertTrue(os.path.isfile(self._dir(f"{old}/Legacy.epub")))
        with open(self._dir(f"{new}/keep.txt"), "rb") as stream:
            self.assertEqual(stream.read(), b"KEEP")

    def test_update_path_rolls_back_file_moves_when_a_batch_repair_fails(self):
        old = "Legacy Author/Legacy Title (1)"
        new = "Zed A. Writer/Old Title (1)"
        self._seed_layout(1, old, [("Legacy.epub", b"EPUB")])
        self._seed_layout(
            2, "Legacy Author/Legacy Title (2)", [("Missing.epub", b"EPUB")]
        )
        os.unlink(self._dir("Legacy Author/Legacy Title (2)/Missing.epub"))

        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(ValueError, "Missing.epub"),
            wdb.batch(),
        ):
            wdb.update_path(1)
            wdb.update_path(2)
            self.assertTrue(os.path.isfile(self._dir(f"{old}/Legacy.epub")))

        self.assertEqual(self._sql2("SELECT path FROM books WHERE id = 1"), [(old,)])
        self.assertTrue(os.path.isfile(self._dir(f"{old}/Legacy.epub")))
        self.assertFalse(os.path.exists(self._dir(new)))

    def test_update_title_moves_dir_and_format_files(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        # A non-format satellite file rides the directory rename.
        with open(self._dir("Zed A. Writer/Old Title (1)/cover.jpg"), "wb") as f:
            f.write(b"COVER")
        with self._wdb() as wdb:
            wdb.update_title(1, "New Title")
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
            "Zed A. Writer/New Title (1)",
        )
        self.assertEqual(
            self._sql2("SELECT name FROM data WHERE book = 1")[0][0],
            "New Title - Zed A. Writer",
        )
        self.assertFalse(os.path.exists(self._dir("Zed A. Writer/Old Title (1)")))
        new_dir = self._dir("Zed A. Writer/New Title (1)")
        self.assertTrue(os.path.isdir(new_dir))
        with open(os.path.join(new_dir, "New Title - Zed A. Writer.epub"), "rb") as f:
            self.assertEqual(f.read(), b"EPUB")
        self.assertTrue(os.path.exists(os.path.join(new_dir, "cover.jpg")))

    def test_set_authors_moves_dir_and_renames_stem(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        with self._wdb() as wdb:
            wdb.set_authors(1, ["Ann Leckie"])
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
            "Ann Leckie/Old Title (1)",
        )
        self.assertEqual(
            self._sql2("SELECT name FROM data WHERE book = 1")[0][0],
            "Old Title - Ann Leckie",
        )
        self.assertTrue(
            os.path.isfile(
                self._dir("Ann Leckie/Old Title (1)/Old Title - Ann Leckie.epub")
            )
        )
        # The emptied old author directory is removed.
        self.assertFalse(os.path.exists(self._dir("Zed A. Writer")))

    def test_batch_defers_the_fs_half_until_the_commit(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        with WritableCalibreDB(self.db_path) as wdb:
            with wdb.batch():
                wdb.update_title(1, "New Title")
                # In-transaction rows already point at the new layout...
                row = wdb.conn.execute("SELECT path FROM books WHERE id = 1").fetchone()
                self.assertEqual(row["path"], "Zed A. Writer/New Title (1)")
                # ...but the files have not moved yet.
                self.assertTrue(
                    os.path.exists(self._dir("Zed A. Writer/Old Title (1)"))
                )
            # After the commit, the filesystem caught up.
            self.assertTrue(os.path.exists(self._dir("Zed A. Writer/New Title (1)")))
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
            "Zed A. Writer/New Title (1)",
        )

    def test_failed_batch_drops_the_relay(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(RuntimeError), wdb.batch():
            wdb.update_title(1, "New Title")
            raise RuntimeError("boom")
        wdb.close()
        # Rows rolled back AND the layout untouched: no half-applied state.
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
            "Zed A. Writer/Old Title (1)",
        )
        self.assertTrue(os.path.exists(self._dir("Zed A. Writer/Old Title (1)")))
        self.assertFalse(os.path.exists(self._dir("Zed A. Writer/New Title (1)")))

    def test_failed_commit_leaves_rows_and_files_in_agreement(self):
        # The six-lens-audit catch: bare (non-batched) update_title/
        # set_authors applied the fs half BEFORE the commit, so a failed
        # commit diverged rows from files (remove_book's ordering was the
        # correct one). The re-lay queues now and lands only after COMMIT.
        class CommitFails:
            def __init__(self, conn):
                self._conn = conn

            def commit(self):
                raise sqlite3.OperationalError("database or disk is full")

            def __getattr__(self, name):
                return getattr(self._conn, name)

        for setter, new_rel in (
            ("update_title", "Zed A. Writer/New Title (1)"),
            ("set_authors", "Ann Leckie/Old Title (1)"),
        ):
            with self.subTest(setter=setter):
                # Each iteration seeds the same (book, format) row; the
                # v28-strict fixture's UNIQUE(book, format) (issue #255)
                # surfaced the previous iteration's surviving seed, so
                # the layout resets here.
                conn = sqlite3.connect(self.db_path)
                conn.execute("DELETE FROM data WHERE book = 1")
                conn.commit()
                conn.close()
                shutil.rmtree(
                    self._dir("Zed A. Writer/Old Title (1)"), ignore_errors=True
                )
                self._seed_layout(
                    1,
                    "Zed A. Writer/Old Title (1)",
                    [("Old Title - Zed A. Writer.epub", b"EPUB")],
                )
                wdb = WritableCalibreDB(self.db_path)
                wdb.conn = CommitFails(wdb.conn)
                with self.assertRaises(sqlite3.OperationalError):
                    if setter == "update_title":
                        wdb.update_title(1, "New Title")
                    else:
                        wdb.set_authors(1, ["Ann Leckie"])
                wdb.close()
                # The rollback reverted every row...
                self.assertEqual(
                    self._sql2("SELECT path FROM books WHERE id = 1")[0][0],
                    "Zed A. Writer/Old Title (1)",
                )
                self.assertEqual(
                    self._sql2("SELECT title FROM books WHERE id = 1")[0][0],
                    "Old Title",
                )
                # ...and the fs half never ran, so files agree with rows.
                self.assertTrue(
                    os.path.exists(self._dir("Zed A. Writer/Old Title (1)"))
                )
                self.assertFalse(os.path.exists(self._dir(new_rel)))
                self.assertEqual(wdb._pending_post_commit, [])

    def test_no_path_row_gets_the_db_only_correction(self):
        # Book 2 has no path and no directory (legacy rows): the setter
        # writes the computed path without touching the filesystem.
        with self._wdb() as wdb:
            wdb.update_title(2, "Other Title")
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 2")[0][0],
            "Zed A. Writer/Other Title (2)",
        )
        self.assertFalse(os.path.exists(self._dir("Zed A. Writer/Other Title (2)")))

    def test_title_and_author_relayout_refuse_occupied_destinations(self):
        old = Path(self._dir("Zed A. Writer/Old Title (1)"))
        source_path = old / "Old Title - Zed A. Writer.epub"
        self._seed_layout(
            1, "Zed A. Writer/Old Title (1)", [(source_path.name, b"EPUB")]
        )
        for directory, method, argument in (
            ("Zed A. Writer/New Title (1)", "update_title", "New Title"),
            ("Other Author/Old Title (1)", "set_authors", ["Other Author"]),
        ):
            with self.subTest(method=method), self._wdb() as wdb:
                target = Path(self._dir(directory))
                target.mkdir(parents=True)
                extra = target / "extra.txt"
                extra.write_bytes(b"keep")
                before = tuple(
                    wdb.conn.execute(
                        "SELECT title, author_sort, path FROM books WHERE id = 1"
                    ).fetchone()
                )
                with self.assertRaisesRegex(ValueError, "already occupied"):
                    getattr(wdb, method)(1, argument)
                with (
                    self.assertRaisesRegex(ValueError, "already occupied"),
                    wdb.dry_run() as (preview, _plan),
                ):
                    getattr(preview, method)(1, argument)
                after = tuple(
                    wdb.conn.execute(
                        "SELECT title, author_sort, path FROM books WHERE id = 1"
                    ).fetchone()
                )
                self.assertEqual(after, before)
                self.assertEqual(source_path.read_bytes(), b"EPUB")
                self.assertEqual(extra.read_bytes(), b"keep")

    def test_late_relayout_collision_keeps_both_directories_and_retry(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        old = Path(self._dir("Zed A. Writer/Old Title (1)"))
        target = Path(self._dir("Zed A. Writer/New Title (1)"))
        with self._wdb() as wdb:
            with self.assertRaisesRegex(ValueError, "already occupied"), wdb.batch():
                wdb.update_title(1, "New Title")
                target.mkdir()
            self.assertTrue(target.is_dir())
            self.assertEqual(
                (old / "Old Title - Zed A. Writer.epub").read_bytes(), b"EPUB"
            )
            self.assertEqual(
                [op.action for op in wdb.pending_file_operations()], ["relayout"]
            )
            target.rmdir()
            self.assertEqual(wdb.flush_pending_file_operations(), 1)
            self.assertEqual(
                (target / "New Title - Zed A. Writer.epub").read_bytes(), b"EPUB"
            )

    def test_chained_relayout_can_return_to_its_source_directory(self):
        self._seed_layout(
            1,
            "Zed A. Writer/Old Title (1)",
            [("Old Title - Zed A. Writer.epub", b"EPUB")],
        )
        with self._wdb() as wdb, wdb.batch():
            wdb.update_title(1, "Intermediate")
            wdb.update_title(1, "Old Title")
        source_path = Path(
            self._dir("Zed A. Writer/Old Title (1)/Old Title - Zed A. Writer.epub")
        )
        self.assertEqual(source_path.read_bytes(), b"EPUB")
        self.assertFalse(Path(self._dir("Zed A. Writer/Intermediate (1)")).exists())

    def test_failed_batch_drops_pending_removals_too(self):
        # The 1.18 regression pin: a failed batch must clear the deferred
        # removal queue, or a LATER successful batch would trash the files
        # of rows the rollback resurrected.
        self._seed_layout(
            2,
            "Zed A. Writer/Other (2)",
            [("Other - Zed A. Writer.epub", b"EPUB")],
        )
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(RuntimeError), wdb.batch():
            wdb.remove_book(2, delete_files="trash")
            raise RuntimeError("boom")
        self.assertEqual(wdb._pending_post_commit, [])  # dropped with the rollback
        wdb.close()
        # A later successful batch must NOT flush the stale removal.
        with self._wdb() as wdb2, wdb2.batch():
            wdb2.add_tag(1, "Safe")
        self.assertTrue(os.path.exists(self._dir("Zed A. Writer/Other (2)")))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books WHERE id = 2")[0][0], 1)


class TestOriginalFormat(unittest.TestCase):
    """C.8: save_original_format / restore_original_format (1.19)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            INSERT INTO authors VALUES (1, 'Zed A. Writer');
            INSERT INTO books_authors_link VALUES (1, 1, 1);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE books_pages_link (book INTEGER PRIMARY KEY,
                pages INTEGER DEFAULT 0 NOT NULL, needs_scan INTEGER NOT NULL DEFAULT 0);
            """
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (1, 'One', 'One')")
        conn.execute("INSERT INTO books_pages_link (book, pages) VALUES (1, 10)")
        conn.commit()
        conn.close()
        self.book_dir = os.path.join(self.temp_dir, "Zed A. Writer", "One (1)")
        os.makedirs(self.book_dir)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE books SET path = ? WHERE id = 1",
                ("Zed A. Writer/One (1)",),
            )
            conn.executemany(
                "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?,?,?,?)",
                [(1, "EPUB", 11, "One - Zed A. Writer")],
            )
            conn.commit()
        finally:
            conn.close()
        self.write_file("One - Zed A. Writer.epub", b"ORIGINAL-BYTES")
        # The sidecar, so the FTS queue assertions are real.
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            CREATE TABLE books_text (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL, err_msg TEXT DEFAULT '');
            """
        )
        fts.commit()
        fts.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def write_file(self, name, payload):
        with open(os.path.join(self.book_dir, name), "wb") as f:
            f.write(payload)

    def read_file(self, name):
        with open(os.path.join(self.book_dir, name), "rb") as f:
            return f.read()

    def fts_fmts(self):
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            return {r[0] for r in fts.execute("SELECT format FROM dirtied_formats")}
        finally:
            fts.close()

    def test_staging_failure_preserves_existing_file_and_cleans_up(self):
        from pathlib import Path
        from unittest.mock import patch

        from cquarry._write_paths import _place_bytes, _place_stream

        folder = Path(self.book_dir)
        destination = folder / "One - Zed A. Writer.epub"
        source = Path(self.temp_dir) / "backup.epub"
        source.write_bytes(b"new bytes")
        before = sorted(folder.iterdir())
        for install in (
            lambda: _place_stream(source, destination),
            lambda: _place_bytes(b"new bytes", destination),
        ):
            with (
                patch(
                    "os.replace",
                    side_effect=OSError("replace failed"),
                ),
                self.assertRaisesRegex(OSError, "replace failed"),
            ):
                install()
            self.assertEqual(destination.read_bytes(), b"ORIGINAL-BYTES")
            self.assertEqual(sorted(folder.iterdir()), before)

    def test_queued_replacement_refuses_format_removal(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaisesRegex(ValueError, "separate batch"),
            wdb.batch(),
        ):
            wdb.replace_format_file(1, "EPUB", replacement)
            wdb.remove_format(1, "epub")
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(self._data(), [("EPUB", 11, "One - Zed A. Writer")])

    def test_original_verbs_refuse_a_queued_replacement(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with WritableCalibreDB(self.db_path) as wdb:
            for verb, fmt in (
                (wdb.save_original_format, "EPUB"),
                (wdb.restore_original_format, "ORIGINAL_EPUB"),
            ):
                with (
                    self.subTest(verb=verb.__name__),
                    self.assertRaisesRegex(ValueError, "separate batch"),
                    wdb.batch(),
                ):
                    wdb.replace_format_file(1, "EPUB", replacement)
                    verb(1, fmt)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")

    def test_format_install_verifies_candidate_bytes_and_records_commit(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            seed = base / "old.epub"
            seed.write_bytes(b"old")
            candidate = base / "next.epub"
            candidate.write_bytes(b"new")
            pdf = base / "book.pdf"
            pdf.write_bytes(b"pdf")
            db_path = create_library(base / "library")
            expected = hashlib.sha256(b"new").hexdigest()
            with WritableCalibreDB(db_path) as writer:
                book = writer.add_book("Book", ["Author"], formats=[seed])
                target = Path(writer.catalogued_format_path(book, "EPUB"))
                with self.assertRaisesRegex(ValueError, "expected SHA-256"):
                    writer.replace_format_file(
                        book, "EPUB", candidate, expected_source_digest="0" * 64
                    )
                with (
                    self.assertRaisesRegex(ValueError, "digest changed after planning"),
                    writer.batch(),
                ):
                    writer.add_format_file(book, "PDF", pdf)
                    writer.replace_format_file(
                        book,
                        "EPUB",
                        candidate,
                        expected_source_digest=expected,
                        preserve_original=True,
                    )
                    candidate.write_bytes(b"bad")
                self.assertEqual(target.read_bytes(), b"old")
                self.assertEqual(tuple(target.parent.glob("*.original_epub")), ())
                self.assertEqual(tuple(target.parent.glob("*.pdf")), ())
                self.assertEqual(writer.last_format_install_receipts(), ())
                candidate.write_bytes(b"new")
                with writer.batch():
                    writer.replace_format_file(
                        book,
                        "EPUB",
                        candidate,
                        expected_source_digest=expected,
                        preserve_original=True,
                    )
                    writer.add_format_file(book, "PDF", pdf)
                    self.assertEqual(writer.last_format_install_receipts(), ())
                receipts = writer.last_format_install_receipts()
                self.assertEqual([item.format for item in receipts], ["EPUB", "PDF"])
                self.assertEqual(receipts[0].book_id, book)
                self.assertEqual(receipts[0].destination, os.fspath(target))
                self.assertEqual(receipts[0].size, 3)
                self.assertEqual(receipts[0].sha256, expected)
                self.assertEqual(receipts[1].sha256, hashlib.sha256(b"pdf").hexdigest())
                self.assertEqual(target.read_bytes(), b"new")

    def test_format_create_pins_source_even_without_expected_digest(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            candidate = base / "candidate.epub"
            candidate.write_bytes(b"new")
            db_path = create_library(base / "library")
            with WritableCalibreDB(db_path) as writer:
                book = writer.add_book("Book", ["Author"])
                with (
                    self.assertRaisesRegex(ValueError, "digest changed after planning"),
                    writer.batch(),
                ):
                    writer.add_format_file(book, "EPUB", candidate)
                    candidate.write_bytes(b"bad")
                self.assertEqual(writer.last_format_install_receipts(), ())
                self.assertEqual(
                    tuple(Path(writer.book_dir_path(book)).glob("*.epub")), ()
                )

    def test_replace_format_checks_expected_digest_and_source(self):
        import hashlib
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with WritableCalibreDB(self.db_path) as wdb:
            for fmt in ("", "ORIGINAL_EPUB"):
                with self.subTest(fmt=fmt), self.assertRaises(ValueError):
                    wdb.replace_format_file(1, fmt, replacement)
            with self.assertRaises(FileNotFoundError):
                wdb.replace_format_file(1, "EPUB", replacement.with_name("absent.epub"))
            with self.assertRaisesRegex(ValueError, "changed after planning"):
                wdb.replace_format_file(
                    1, "EPUB", replacement, expected_digest="0" * 64
                )
            self.assertEqual(
                self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES"
            )
            digest = hashlib.sha256(b"ORIGINAL-BYTES").hexdigest()
            self.assertTrue(
                wdb.replace_format_file(1, "EPUB", replacement, expected_digest=digest)
            )
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"replacement")

    def test_replace_format_keeps_the_name_and_saves_an_original(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"new EPUB")
        with WritableCalibreDB(self.db_path) as wdb, wdb.batch():
            wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
            self.assertEqual(
                self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES"
            )
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"new EPUB")
        self.assertEqual(
            self.read_file("One - Zed A. Writer.original_epub"), b"ORIGINAL-BYTES"
        )
        self.assertEqual(
            self._data(),
            [
                ("EPUB", 8, "One - Zed A. Writer"),
                ("ORIGINAL_EPUB", 14, "One - Zed A. Writer"),
            ],
        )

    def test_repairing_another_format_can_share_the_replacement_batch(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        self.write_file("Legacy.pdf", b"pdf")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_format(1, "PDF", "Legacy", 3)
            with wdb.batch():
                self.assertTrue(wdb.update_path(1))
                self.assertTrue(wdb.replace_format_file(1, "EPUB", replacement))
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"replacement")
        self.assertEqual(self.read_file("One - Zed A. Writer.pdf"), b"pdf")

    def test_sqlite_automatic_rollback_restores_files_and_discards_queue(self):
        from pathlib import Path
        from unittest.mock import patch

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with WritableCalibreDB(self.db_path) as wdb:
            connection = wdb.conn

            class AutoRollback:
                def __getattr__(self, name):
                    return getattr(connection, name)

                def commit(self):
                    connection.rollback()
                    raise sqlite3.OperationalError("database or disk is full")

            with (
                patch.object(wdb, "conn", AutoRollback()),
                self.assertRaisesRegex(sqlite3.OperationalError, "disk is full"),
                wdb.batch(),
            ):
                wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
                wdb._pending_post_commit.append(_QueuedCallback(lambda: None))
            self.assertEqual(wdb._pending_post_commit, [])
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertFalse(
            (Path(self.book_dir) / "One - Zed A. Writer.original_epub").exists()
        )

    def test_replace_format_preserves_original_without_hard_links(self):
        import errno
        from pathlib import Path
        from unittest.mock import patch

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch("os.link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")),
        ):
            wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"replacement")
        self.assertEqual(
            self.read_file("One - Zed A. Writer.original_epub"), b"ORIGINAL-BYTES"
        )

    def test_replace_format_rolls_back_the_original_copy_on_later_failure(self):
        import errno
        from pathlib import Path
        from unittest.mock import patch

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        other = Path(self.temp_dir) / "other.pdf"
        other.write_bytes(b"new pdf")
        self.write_file("One - Zed A. Writer.pdf", b"old pdf")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch("os.link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")),
        ):
            wdb.add_format(1, "PDF", "One - Zed A. Writer", 7)
            before = self._data()
            with self.assertRaises(OSError), wdb.batch():
                wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
                wdb.replace_format_file(1, "PDF", other)
                other.unlink()
        self.assertEqual(self._data(), before)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(self.read_file("One - Zed A. Writer.pdf"), b"old pdf")
        self.assertFalse(
            (Path(self.book_dir) / "One - Zed A. Writer.original_epub").exists()
        )

    def test_replace_format_refuses_untracked_original_file(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"replacement")
        self.write_file("One - Zed A. Writer.original_epub", b"uncatalogued")
        before = self._data()
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaisesRegex(ValueError, "already exists"),
        ):
            wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
        self.assertEqual(self._data(), before)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(
            self.read_file("One - Zed A. Writer.original_epub"), b"uncatalogued"
        )

    def test_caught_replacement_failure_rolls_back_its_original_row(self):
        from pathlib import Path
        from unittest.mock import patch

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"new EPUB")
        before = self._data()
        with WritableCalibreDB(self.db_path) as wdb, wdb.batch():
            with (
                patch.object(wdb, "set_format", side_effect=RuntimeError("failed")),
                self.assertRaisesRegex(RuntimeError, "failed"),
            ):
                wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
            self.assertEqual(wdb._savepoint_stack, [])
        self.assertEqual(self._data(), before)
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")

    def test_replace_format_rolls_back_files_and_rows_if_a_second_swap_fails(self):
        from pathlib import Path

        replacement = Path(self.temp_dir) / "replacement.epub"
        replacement.write_bytes(b"new EPUB")
        second = Path(self.temp_dir) / "second.pdf"
        second.write_bytes(b"new PDF")
        self.write_file("One - Zed A. Writer.pdf", b"old PDF")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_format(1, "PDF", "One - Zed A. Writer", 7)
            with self.assertRaises(OSError), wdb.batch():
                wdb.replace_format_file(1, "EPUB", replacement, preserve_original=True)
                wdb.replace_format_file(1, "PDF", second)
                second.unlink()
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(self.read_file("One - Zed A. Writer.pdf"), b"old PDF")
        self.assertFalse(
            (Path(self.book_dir) / "One - Zed A. Writer.original_epub").exists()
        )
        self.assertEqual(
            self._data(),
            [("EPUB", 11, "One - Zed A. Writer"), ("PDF", 7, "One - Zed A. Writer")],
        )

    def test_save_copies_bytes_to_an_original_row_and_file(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.save_original_format(1, "epub"))
        self.assertEqual(
            self._data(),
            [
                ("EPUB", 11, "One - Zed A. Writer"),
                ("ORIGINAL_EPUB", 14, "One - Zed A. Writer"),
            ],
        )
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(
            self.read_file("One - Zed A. Writer.original_epub"), b"ORIGINAL-BYTES"
        )
        # Mirrors upstream's trigger-on-any-insert: the original is queued
        # for extraction like any added format.
        self.assertIn("ORIGINAL_EPUB", self.fts_fmts())

    def test_save_misses_are_false_and_originals_are_rejected(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertFalse(wdb.save_original_format(1, "MOBI"))
            with self.assertRaises(ValueError):
                wdb.save_original_format(1, "ORIGINAL_EPUB")
            with self.assertRaises(ValueError):
                wdb.save_original_format(1, " ")

    def test_removing_a_queued_original_refuses_before_commit(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root, "fixture.epub")
            source.write_bytes(b"fixture")
            db_path = create_library(Path(root, "library"))
            with WritableCalibreDB(db_path) as wdb:
                book = wdb.add_book("Book", ["Author"], formats=[source])
                with self.assertRaisesRegex(ValueError, "separate batch"), wdb.batch():
                    self.assertTrue(wdb.save_original_format(book, "EPUB"))
                    wdb.remove_format(book, "ORIGINAL_EPUB")
                book_dir = Path(wdb.book_dir_path(book))
                self.assertEqual(list(book_dir.glob("*.original_epub")), [])
                self.assertEqual(wdb.pending_file_operations(), ())
                self.assertTrue(wdb.save_original_format(book, "EPUB"))
                self.assertTrue(wdb.restore_original_format(book, "ORIGINAL_EPUB"))
                self.assertEqual(list(book_dir.glob("*.original_epub")), [])

    def test_restore_swaps_bytes_back_and_removes_the_original(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.save_original_format(1, "EPUB"))
        # The repair swaps the EPUB file and re-catalogues it.
        self.write_file("One - Zed A. Writer.epub", b"REPAIRED-BYTES")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE data SET uncompressed_size = 14 WHERE book = 1 AND format = 'EPUB'"
            )
            conn.commit()
        finally:
            conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.restore_original_format(1, "ORIGINAL_EPUB"))
        # The original bytes are back under EPUB.
        self.assertEqual(self.read_file("One - Zed A. Writer.epub"), b"ORIGINAL-BYTES")
        self.assertEqual(self._data(), [("EPUB", 14, "One - Zed A. Writer")])
        self.assertFalse(
            os.path.exists(
                os.path.join(self.book_dir, "One - Zed A. Writer.original_epub")
            )
        )
        # The restored format is queued for FTS re-extraction; the
        # removed original's queue entry is gone.
        self.assertIn("EPUB", self.fts_fmts())
        self.assertNotIn("ORIGINAL_EPUB", self.fts_fmts())

    def test_restore_without_an_original_is_false(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertFalse(wdb.restore_original_format(1, "ORIGINAL_EPUB"))
            with self.assertRaises(ValueError):
                wdb.restore_original_format(1, "EPUB")

    def test_save_first_on_a_fresh_connection_keeps_later_verbs_queueing(self):
        # The six-lens-audit HIGH: save_original_format opened its batch
        # without the sidecar attach, leaving the nested add_format/set_format
        # to attach INSIDE the transaction; on SQLite builds that forbid that
        # (pre-3.21.0) the failure was caught and _fts_state=False was cached
        # for the whole connection, silently killing queueing for every later
        # format verb. The save must attach up front so the connection keeps
        # queueing.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.save_original_format(1, "EPUB"))
            self.assertTrue(wdb.set_format(1, "EPUB", "One - Zed A. Writer", 99))
        self.assertEqual({"ORIGINAL_EPUB", "EPUB"}, self.fts_fmts())

    def test_save_queues_even_when_attach_inside_a_transaction_raises(self):
        # The audit's poison trigger, simulated: an SQLite build with the
        # pre-3.21.0 rule (in-transaction ATTACH raises). The queue must
        # still fill, because the attach already happened before the batch.
        class NoAttachInTransaction:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql.lstrip().upper().startswith("ATTACH") and (
                    self._conn.in_transaction
                ):
                    raise sqlite3.OperationalError(
                        "cannot ATTACH database within transaction"
                    )
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn = NoAttachInTransaction(wdb.conn)
            self.assertTrue(wdb.save_original_format(1, "EPUB"))
        self.assertIn("ORIGINAL_EPUB", self.fts_fmts())

    def _data(self):
        return sorted(
            self._sql_rows("SELECT format, uncompressed_size, name FROM data")
        )

    def _sql_rows(self, sql):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(sql).fetchall()]
        finally:
            conn.close()


class TestAuthorSortNameAndLinkMap(_WriteSideFixture, unittest.TestCase):
    """set_author_sort_name and set_link_map: the link/sort column writers
    (1.25, Phase 17 item 14)."""

    def test_author_sort_name_recomputes_affected_books(self):
        with self._wdb() as wdb:
            affected = wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed")
        self.assertEqual(affected, 2)  # books 1 and 2 share the author
        self.assertEqual(
            self._sql2("SELECT sort FROM authors WHERE id=1"), [("Writer, Zed",)]
        )
        for book_id in (1, 2):
            self.assertEqual(
                self._sql2("SELECT author_sort FROM books WHERE id=?", (book_id,)),
                [("Writer, Zed",)],
            )

    def test_author_sort_name_resolves_nocase(self):
        with self._wdb() as wdb:
            self.assertEqual(wdb.set_author_sort_name("zed a. writer", "W, Z.A."), 2)

    def test_author_sort_name_honest_noop(self):
        # The docstring promised this from day one; the 1.25 body never
        # compared (it touched and queued every book of the author). The
        # 1.26 body honors it -- and the fixture's stored sort IS
        # 'Writer, Zed A.', so the very first call is the no-op.
        with self._wdb() as wdb:
            self.assertEqual(
                wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed A."), 0
            )
            self.assertEqual(
                self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)]
            )
            self.assertEqual(
                wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed"), 2
            )
            self.assertEqual(
                wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed"), 0
            )

    def test_author_sort_name_rejects_empty_and_unknown(self):
        with self._wdb() as wdb:
            with self.assertRaises(ValueError):
                wdb.set_author_sort_name("Zed A. Writer", "")
            with self.assertRaises(ValueError):
                wdb.set_author_sort_name("Ghost Author", "G, A")

    def test_author_sort_name_queues_opf_resync(self):
        with self._wdb() as wdb:
            wdb.set_author_sort_name("Zed A. Writer", "Writer, Zed")
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_set_link_map_author(self):
        with self._wdb() as wdb:
            affected = wdb.set_link_map(
                "authors", {"Zed A. Writer": "https://example.com/zed"}
            )
        self.assertEqual(affected, 2)
        self.assertEqual(
            self._sql2("SELECT link FROM authors WHERE id=1"),
            [("https://example.com/zed",)],
        )

    def test_set_link_map_clears_with_none_and_skips_existing(self):
        with self._wdb() as wdb:
            wdb.set_link_map("authors", {"Zed A. Writer": "https://a"})
            wdb.conn.execute("DELETE FROM metadata_dirtied")
            wdb.conn.commit()
            self.assertEqual(wdb.set_link_map("authors", {"Zed A. Writer": None}), 2)
            self.assertEqual(self._sql2("SELECT link FROM authors WHERE id=1"), [("",)])
            self.assertEqual(
                self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
                [(1,), (2,)],
            )
            self.assertEqual(wdb.set_link_map("authors", {"Zed A. Writer": None}), 0)
            wdb.set_link_map(
                "authors",
                {"Zed A. Writer": "https://b"},
                only_set_if_no_existing_link=True,
            )
            self.assertEqual(
                self._sql2("SELECT link FROM authors WHERE id=1"), [("https://b",)]
            )
            wdb.set_link_map(
                "authors",
                {"Zed A. Writer": "https://c"},
                only_set_if_no_existing_link=True,
            )
            self.assertEqual(
                self._sql2("SELECT link FROM authors WHERE id=1"), [("https://b",)]
            )

    def test_clear_link_in_created_custom_column(self):
        with self._wdb() as wdb:
            cid = wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.set_custom_column(1, "shelf", "Top")
            wdb.set_link_map("#shelf", {"Top": "https://example.com/top"})
            wdb.conn.execute("DELETE FROM metadata_dirtied")
            wdb.conn.commit()
            self.assertEqual(wdb.set_link_map("#shelf", {"Top": None}), 1)
            self.assertEqual(wdb.set_link_map("#shelf", {"Top": None}), 0)
        self.assertEqual(self._sql2(f"SELECT link FROM custom_column_{cid}"), [("",)])
        self.assertEqual(self._sql2("SELECT book FROM metadata_dirtied"), [(1,)])

    def test_set_link_map_all_entity_kinds_and_honest_noop(self):
        with self._wdb() as wdb:
            wdb.add_tag(1, "Space")
            self.assertEqual(wdb.set_link_map("tags", {"Space": "https://t"}), 1)
            # Same link again: 0 books affected.
            self.assertEqual(wdb.set_link_map("tags", {"Space": "https://t"}), 0)

    def test_tag_link_and_removal_resolve_exact_case_before_fallback(self):
        with self._wdb() as wdb:
            wdb.add_tag(1, "Fiction")
            # The case-variant duplicate needs a case-sensitive UNIQUE
            # (issue #255): real v28's COLLATE NOCASE forbids the pair,
            # so the tags table is rebuilt in the pre-v28 shape this
            # resolution scenario repairs.
            wdb.conn.executescript(
                """
                DROP TABLE tags;
                CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                    link TEXT NOT NULL DEFAULT '');
                INSERT INTO tags (id, name, link) VALUES (1, 'Fiction', '');
                INSERT INTO tags (id, name, link) VALUES (2, 'FICTION', '');
                """
            )
            wdb.conn.execute(
                "INSERT INTO books_tags_link (book, tag) "
                "SELECT 2, id FROM tags WHERE name = 'FICTION'"
            )
            wdb.conn.commit()
            self.assertEqual(
                wdb.set_link_map("tags", {"FICTION": "https://example.com"}), 1
            )
            self.assertEqual(
                self._sql2("SELECT name, link FROM tags ORDER BY name"),
                [("FICTION", "https://example.com"), ("Fiction", "")],
            )
            self.assertTrue(wdb.remove_tag(2, "FICTION"))
            self.assertEqual(self._sql2("SELECT name FROM tags"), [("Fiction",)])
            self.assertEqual(wdb.remove_entity_everywhere("tags", "fiction"), 1)

    def test_set_link_map_unknown_value_and_kind_raise(self):
        with self._wdb() as wdb:
            with self.assertRaises(ValueError):
                wdb.set_link_map("authors", {"Ghost Author": "https://x"})
            with self.assertRaises(ValueError):
                wdb.set_link_map("languages", {"eng": "https://x"})

    def test_set_link_map_custom_column_values(self):
        # custom_column_3 (#audience) exists in the fixture schema with its
        # link column; seed one value linked to book 1.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO custom_column_3 (id, value) VALUES (1, 'YA')")
        conn.execute(
            "INSERT INTO books_custom_column_3_link (book, value) VALUES (1, 1)"
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            affected = wdb.set_link_map("#audience", {"YA": "https://gr/ya"})
        self.assertEqual(affected, 1)
        self.assertEqual(
            self._sql2("SELECT link FROM custom_column_3 WHERE id=1"),
            [("https://gr/ya",)],
        )


class TestCopyBookFromLibrary(unittest.TestCase):
    """copy_book_from_library: the blessed cross-library copy (1.25,
    Phase 17 item 17), modeled on upstream copy_one_book."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.src_path = os.path.join(self.temp_dir, "src", "metadata.db")
        self.dest_path = os.path.join(self.temp_dir, "dest", "metadata.db")
        os.makedirs(os.path.dirname(self.src_path))
        os.makedirs(os.path.dirname(self.dest_path))
        # The destination starts as an empty library (same DDL, no rows,
        # plus the insert trigger add_book's creation path relies on).
        dest_conn = sqlite3.connect(self.dest_path)
        dest_conn.executescript(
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
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
            CREATE TRIGGER books_insert_trg AFTER INSERT ON books
            BEGIN
                UPDATE books SET sort = title_sort(NEW.title),
                    last_modified = uuid4() WHERE id = NEW.id;
            END;
            """
        )
        dest_conn.commit()
        dest_conn.close()
        # Source: a fully-dressed book with real format and cover files.
        conn = sqlite3.connect(self.src_path)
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
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
            INSERT INTO books (id, title, sort, author_sort, timestamp, pubdate,
                series_index, path, has_cover) VALUES
                (1, 'Ancillary Justice', 'Ancillary Justice', 'Leckie, Ann & Writer, Zed',
                 '2020-05-01 00:00:00+00:00', '2013-10-01 00:00:00+00:00', 2.0,
                 'Leckie, Ann/Ancillary Justice (1)', 1);
            INSERT INTO authors VALUES (1, 'Ann Leckie', 'Leckie, Ann', ''), (2, 'Zed A. Writer', 'Writer, Zed', '');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (1, 2);
            INSERT INTO tags VALUES (1, 'SciFi'), (2, 'Award');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (1, 2);
            INSERT INTO series (id, name, sort) VALUES (1, 'Imperial Radch', 'Imperial Radch');
            INSERT INTO books_series_link (book, series) VALUES (1, 1);
            INSERT INTO publishers (id, name, sort) VALUES (1, 'Orbit', 'Orbit');
            INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1);
            INSERT INTO ratings VALUES (1, 8);
            INSERT INTO books_ratings_link (book, rating) VALUES (1, 1);
            INSERT INTO languages VALUES (1, 'eng');
            INSERT INTO books_languages_link (book, lang_code, item_order) VALUES (1, 1, 0);
            INSERT INTO comments (book, text) VALUES (1, '<p>A mind-ship novel</p>');
            INSERT INTO data (book, format, uncompressed_size, name) VALUES (1, 'EPUB', 11, 'Ancillary Justice - Leckie, Ann');
            INSERT INTO identifiers (book, type, val) VALUES (1, 'isbn', '9781590178884');
            """
        )
        conn.commit()
        conn.close()
        book_dir = os.path.join(
            self.temp_dir, "src", "Leckie, Ann", "Ancillary Justice (1)"
        )
        os.makedirs(book_dir)
        with open(
            os.path.join(book_dir, "Ancillary Justice - Leckie, Ann.epub"), "wb"
        ) as f:
            f.write(b"EPUB-BYTES!")
        with open(os.path.join(book_dir, "cover.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff\xe0jpegdata")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _dest_counts(self):
        conn = sqlite3.connect(self.dest_path)
        try:
            return (
                conn.execute("SELECT COUNT(*) FROM books").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM authors").fetchone()[0],
            )
        finally:
            conn.close()

    def test_copy_preserves_literal_title_and_author_sort_equal_to_display(self):
        with contextlib.closing(sqlite3.connect(self.src_path)) as conn, conn:
            conn.execute("UPDATE books SET title = 'The Book', sort = 'The Book'")
            conn.execute("UPDATE authors SET sort = name WHERE id = 1")
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            new_id = dest.copy_book_from_library(src, 1)
        with CalibreDB(self.dest_path) as db:
            row = db.get_book(new_id)
            self.assertEqual(row["title_sort"], "The Book")
            self.assertEqual(row["author_sorts"][0], "Ann Leckie")

    def test_add_book_preview_uses_the_stored_identifier_values(self):
        with WritableCalibreDB(self.dest_path) as wdb:
            preview = wdb.add_book(
                "Book", ["Author"], identifiers={"is:bn": "1,2"}, dry_run=True
            )
            self.assertEqual(preview["identifiers"], {"isbn": "1|2"})
            for identifiers in ({"k": None}, {":,": "123"}):
                with (
                    self.subTest(identifiers=identifiers),
                    self.assertRaises(ValueError),
                ):
                    wdb.add_book(
                        "Book", ["Author"], identifiers=identifiers, dry_run=True
                    )

    def test_builtin_link_map_without_custom_columns(self):
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            dest.copy_book_from_library(src, 1)
            self.assertEqual(
                dest.set_link_map("authors", {"Ann Leckie": "https://example.org"}), 1
            )

    def test_copy_carries_every_core_field(self):
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            new_id = dest.copy_book_from_library(src, 1)
        with CalibreDB(self.dest_path) as check:
            row = check.get_book(new_id, include_comments=True)
            self.assertEqual(row["title"], "Ancillary Justice")
            self.assertEqual(row["title_sort"], "Ancillary Justice")
            self.assertEqual(row["authors"], ["Ann Leckie", "Zed A. Writer"])
            self.assertEqual(row["author_sorts"], ["Leckie, Ann", "Writer, Zed"])
            self.assertEqual(row["author_sort"], "Leckie, Ann & Writer, Zed")
            # Tag ORDER is link-id order per library, not part of the copy
            # contract; the set is what carries over.
            self.assertEqual(sorted(row["tags"]), ["Award", "SciFi"])
            self.assertEqual(row["series"], "Imperial Radch")
            self.assertEqual(row["series_index"], 2.0)
            self.assertEqual(row["publisher"], "Orbit")
            self.assertEqual(row["rating"], 8)
            self.assertEqual(row["languages"], ["eng"])
            self.assertEqual(row["identifiers"], {"isbn": "9781590178884"})
            self.assertEqual(row["comments"], "<p>A mind-ship novel</p>")
            self.assertTrue(row["pubdate"].startswith("2013-10-01"))
            self.assertTrue(row["timestamp"].startswith("2020-05-01"))
            self.assertTrue(row["has_cover"])
            fmts = check.get_formats(new_id)
            self.assertIn("EPUB", fmts)
            self.assertEqual(fmts["EPUB"]["size_bytes"], 11)
        dest_dir = os.path.dirname(self.dest_path)
        copied = os.path.join(dest_dir, row["path"], "cover.jpg")
        with open(copied, "rb") as f:
            self.assertEqual(f.read(), b"\xff\xd8\xff\xe0jpegdata")

    def test_copy_of_legacy_png_only_source_carries_no_cover(self):
        # Issue #10: the source cover reads cover.jpg-only (upstream's
        # COVER_FILE_NAME read), so a legacy png-only source book -- written
        # by pre-1.28.3 set_cover -- copies WITHOUT a cover instead of
        # carrying bytes Calibre could never display. Heal the source first
        # when the art should ride along.
        book_dir = os.path.join(
            self.temp_dir, "src", "Leckie, Ann", "Ancillary Justice (1)"
        )
        os.unlink(os.path.join(book_dir, "cover.jpg"))
        with open(os.path.join(book_dir, "cover.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nlegacy")
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            new_id = dest.copy_book_from_library(src, 1)
        with CalibreDB(self.dest_path) as check:
            row = check.get_book(new_id)
            self.assertFalse(row["has_cover"])
            self.assertIsNone(check.get_cover_path(new_id))
        self.assertFalse(
            os.path.exists(
                os.path.join(os.path.dirname(self.dest_path), row["path"], "cover.png")
            )
        )

    def test_missing_format_file_rolls_everything_back(self):
        conn = sqlite3.connect(self.src_path)
        conn.execute("UPDATE data SET name = 'vanished'")
        conn.commit()
        conn.close()
        with (
            CalibreDB(self.src_path) as src,
            WritableCalibreDB(self.dest_path) as dest,
            self.assertRaises(FileNotFoundError),
        ):
            dest.copy_book_from_library(src, 1)
        self.assertEqual(self._dest_counts(), (0, 0))

    def test_unknown_source_book_raises(self):
        with (
            CalibreDB(self.src_path) as src,
            WritableCalibreDB(self.dest_path) as dest,
            self.assertRaises(ValueError),
        ):
            dest.copy_book_from_library(src, 999)

    def test_preserve_timestamp_false_leaves_now(self):
        with CalibreDB(self.src_path) as src, WritableCalibreDB(self.dest_path) as dest:
            new_id = dest.copy_book_from_library(src, 1, preserve_timestamp=False)
        with CalibreDB(self.dest_path) as check:
            row = check.get_book(new_id)
            self.assertFalse(row["timestamp"].startswith("2020-05-01"))


class TestAuthorCreationParity(unittest.TestCase):
    """New author rows follow upstream's creation path (1.26, D5): the
    name stores comma-as-pipe and the sort is author_to_author_sort's
    flip -- the pre-1.26 verbatim defaults rested on the wrong claim
    that upstream's flip runs only on GUI edits."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        _make_simple_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)  # the insert trigger calls title_sort/uuid4
        conn.executescript(
            """
            ALTER TABLE books ADD COLUMN author_sort TEXT;
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            INSERT INTO books (id, title, sort) VALUES (1, 'Target', 'Target');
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

    def test_new_comma_author_stores_piped_name_and_flipped_sort(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Leckie| Ann", "Leckie, Ann")],
        )
        # The book-level author_sort joins the stored sort keys.
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Leckie, Ann",)],
        )

    def test_existing_rows_keep_their_sorts(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'Hand Tuned', 'Custom, Sort')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Hand Tuned"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Hand Tuned", "Custom, Sort")],
        )

    def test_plain_names_are_unchanged(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Ann Leckie"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Ann Leckie", "Leckie, Ann")],
        )

    def test_three_token_new_author_spaces_the_given_names(self):
        # Issue #11: the flip's assembly comma-joined every token
        # ("Egremont, Carlton, III"); upstream writes the comma after the
        # surname only and spaces the given names behind it.
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Carlton Egremont III"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Carlton Egremont III", "Egremont, Carlton III")],
        )
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Egremont, Carlton III",)],
        )

    def test_comma_name_reuses_existing_piped_row(self):
        # Issue #5: the pipe-import artifact exists as the create path
        # stores names; the comma display form must resolve to it instead
        # of colliding with it at INSERT.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Leckie, Ann')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT id, name, sort FROM authors"),
            [(1, "Leckie| Ann", "Leckie, Ann")],
        )
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [(1,)],
        )
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Leckie, Ann",)],
        )

    def test_piped_reuse_keeps_hand_tuned_sort(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Hand Tuned, Sort')"
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Leckie| Ann", "Hand Tuned, Sort")],
        )
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Hand Tuned, Sort",)],
        )

    def test_same_display_name_does_not_rewrite_piped_author(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with wdb.conn:
                wdb.conn.execute(
                    "INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Leckie, Ann')"
                )
            wdb.set_authors(1, ["Leckie, Ann"])
            self.assertEqual(
                wdb.rename_entity("authors", "Leckie, Ann", "Leckie, Ann"), 0
            )
        self.assertEqual(self._sql("SELECT name FROM authors"), [("Leckie| Ann",)])

    def test_piped_row_recases_to_display_form(self):
        # 1.28 (upstream change_case): a case-different display input
        # re-cases the shared row. Since 1.29.4 (issue #19) the stored
        # spelling follows Calibre's serialization invariant -- the
        # re-case UPDATE pipes the comma exactly like the INSERT path
        # and upstream's AuthorsTable write does -- so the all-caps
        # piped row converges to the display-cased PIPED spelling; the
        # row's sort is untouched either way.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'LECKIE| ANN', 'Leckie, Ann')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT id, name, sort FROM authors"),
            [(1, "Leckie| Ann", "Leckie, Ann")],
        )

    def test_comma_row_wins_over_piped_variant(self):
        # Both spellings exist (rename_entity leaves comma rows verbatim):
        # the raw-form match takes precedence and the piped row is left
        # untouched.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (1, 'Leckie, Ann', 'Leckie, Ann');
            INSERT INTO authors VALUES (2, 'Leckie| Ann', 'Leckie, Ann');
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie, Ann"])
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [(1,)],
        )
        # The relink orphaned the piped variant; the standard prune takes it.
        self.assertEqual(
            self._sql("SELECT id, name FROM authors"), [(1, "Leckie, Ann")]
        )

    def test_set_author_sort_name_resolves_display_form(self):
        # 1.27: the comma spelling reaches a piped row (the 1.26.3-era trap).
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Wrong, Sort');
            INSERT INTO books_authors_link VALUES (1, 1, 1);
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.set_author_sort_name("Leckie, Ann", "Leckie, Ann")
        self.assertEqual(n, 1)
        self.assertEqual(
            self._sql("SELECT name, sort FROM authors"),
            [("Leckie| Ann", "Leckie, Ann")],
        )
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Leckie, Ann",)],
        )

    def test_remove_entity_resolves_display_form(self):
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)  # the books INSERT trigger calls title_sort/uuid4
        conn.executescript(
            """
            INSERT INTO authors VALUES
                (1, 'Leckie| Ann', 'Leckie, Ann'), (2, 'Solo', 'Solo');
            INSERT INTO books (id, title, sort, author_sort) VALUES
                (2, 'Second', 'Second', 'x');
            INSERT INTO books_authors_link VALUES (1, 1, 1), (2, 2, 2);
            INSERT INTO authors VALUES (3, 'Zed', 'Zed');
            INSERT INTO books_authors_link VALUES (3, 2, 3);
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.remove_entity_everywhere("authors", "Leckie, Ann")
        self.assertEqual(n, 1)
        self.assertEqual(self._sql("SELECT COUNT(*) FROM authors"), [(2,)])
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [],
        )
        # Book 1 has no remaining authors: author_sort joins to ''.
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"), [("",)]
        )

    def test_rename_entity_resolves_display_form_and_merges_piped_target(self):
        # Renaming a misspelled author to the comma display form of an
        # existing piped row MERGES into it (the survivor keeps its stored
        # piped name, exactly upstream's replace path).
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(
            """
            INSERT INTO authors VALUES
                (1, 'Leckie| Ann', 'Leckie, Ann'),
                (2, 'Leckie, Anne', 'Anne, Leckie');
            INSERT INTO books_authors_link VALUES (1, 1, 2);
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.rename_entity("authors", "Leckie, Anne", "Leckie, Ann")
        self.assertEqual(n, 1)
        self.assertEqual(
            self._sql("SELECT id, name FROM authors"), [(1, "Leckie| Ann")]
        )
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [(1,)],
        )
        # The merge recomputed the book's author_sort from the survivor.
        self.assertEqual(
            self._sql("SELECT author_sort FROM books WHERE id = 1"),
            [("Leckie, Ann",)],
        )

    def test_rename_entity_resolves_piped_old_name(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'Leckie| Ann', 'Leckie, Ann')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.rename_entity("authors", "Leckie, Ann", "Ann Leckie")
        self.assertEqual(n, 0)  # book 1 has no links: renamed, nothing re-laid
        self.assertEqual(self._sql("SELECT name FROM authors"), [("Ann Leckie",)])

    def test_pipe_input_normalizes_and_reuses_comma_row(self):
        # 1.27: a pipe-bearing input is display-normalized first (upstream's
        # authors write adapter flips pipes to commas), so it reuses the
        # comma row instead of INSERTing a duplicate.
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO authors VALUES (1, 'Leckie, Ann', 'Leckie, Ann')")
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_authors(1, ["Leckie| Ann"])
        self.assertEqual(
            self._sql("SELECT author FROM books_authors_link WHERE book = 1"),
            [(1,)],
        )
        self.assertEqual(self._sql("SELECT COUNT(*) FROM authors"), [(1,)])

    def test_set_link_map_resolves_display_form(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT,
                is_multiple TEXT NOT NULL DEFAULT '', editable BOOL,
                display TEXT DEFAULT '{}', normalized BOOL NOT NULL DEFAULT 0,
                mark_for_delete BOOL NOT NULL DEFAULT 0
            );
            ALTER TABLE authors ADD COLUMN link TEXT DEFAULT '';
            INSERT INTO authors (id, name, sort, link) VALUES
                (1, 'Leckie| Ann', 'Leckie, Ann', '');
            INSERT INTO books_authors_link VALUES (1, 1, 1);
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(self.db_path) as wdb:
            n = wdb.set_link_map("authors", {"Leckie, Ann": "https://example.com/ann"})
        self.assertEqual(n, 1)
        self.assertEqual(
            self._sql("SELECT link FROM authors WHERE id = 1"),
            [("https://example.com/ann",)],
        )


class TestCaseChangeParity(_WriteSideFixture, unittest.TestCase):
    """1.28 (issue #6): the name-taking setters re-case a shared entity row
    when the requested spelling differs only by case -- upstream's
    ``allow_case_change=True`` write default (``set_field`` ->
    ``get_db_id``/``change_case``, db/write.py), replacing the
    reuse-as-is shape spec §5 deviation 12 used to document. Every book
    linked to the renamed row is touched and queued for OPF resync; authors
    additionally recompute sorts and re-lay their books' on-disk layout."""

    def setUp(self):
        super().setUp()
        # Several tests here resolve rows AMONG case-variant duplicates --
        # a state a real v28 catalogue cannot hold (COLLATE NOCASE
        # UNIQUE), which is why the shared fixture is v28-strict now
        # (issue #255). The rows only legacy or external SQL can produce
        # are exactly what these resolvers exist to repair, so the name
        # tables carry a pre-v28, case-sensitive UNIQUE for this class,
        # with the base seed re-applied.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            DROP TABLE authors;
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
            DROP TABLE series;
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
            DROP TABLE publishers;
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
            INSERT INTO authors VALUES (1, 'Zed A. Writer', 'Writer, Zed A.', '');
            """
        )
        conn.commit()
        conn.close()

    def _seed_publisher(self, name: str = "Daw Books") -> None:
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO publishers VALUES (1, ?, 'Daw Books', '')", (name,))
        conn.execute("INSERT INTO books_publishers_link VALUES (1, 1, 1)")
        conn.execute("INSERT INTO books_publishers_link VALUES (2, 2, 1)")
        conn.commit()
        conn.close()

    def test_set_publisher_case_variant_recases_shared_row(self):
        # The issue's live scenario: DAW Books vs Daw Books.
        self._seed_publisher()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_publisher(1, "DAW Books"))
        self.assertEqual(
            self._sql2("SELECT id, name FROM publishers"), [(1, "DAW Books")]
        )
        self.assertEqual(
            self._sql2("SELECT book FROM books_publishers_link ORDER BY book"),
            [(1,), (2,)],
        )
        # Both books show the new spelling; both queue for OPF resync.
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_set_series_case_variant_recases_and_keeps_indexes(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO series VALUES (1, 'imperial radch', 'radch, imperial', '')"
        )
        conn.execute("INSERT INTO books_series_link VALUES (1, 1, 1)")
        conn.execute("INSERT INTO books_series_link VALUES (2, 2, 1)")
        conn.execute("UPDATE books SET series_index = 3.0 WHERE id = 1")
        conn.execute("UPDATE books SET series_index = 5.0 WHERE id = 2")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_series(1, "Imperial Radch"))
        self.assertEqual(
            self._sql2("SELECT id, name FROM series"), [(1, "Imperial Radch")]
        )
        # A re-case is an in-place rename: every index stays.
        self.assertEqual(
            self._sql2("SELECT id, series_index FROM books ORDER BY id"),
            [(1, 3.0), (2, 5.0)],
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_set_authors_case_variant_updates_stale_sorts_only(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE authors SET name = 'zed a. writer' WHERE id = 1")
        # Book 1 is the calling book (recomputes unconditionally); book 2's
        # stored sort is a stale all-caps variant of the recomputed one;
        # book 3's is hand-tuned beyond case and must survive the re-case.
        # The recompute flows from the row's stored sort ("Writer, Zed
        # A."), which the re-case deliberately does not rewrite.
        conn.execute("UPDATE books SET author_sort = 'WRITER, ZED A.' WHERE id = 2")
        conn.execute("UPDATE books SET path = 'zed a. writer/Other (2)' WHERE id = 2")
        conn.execute(
            "INSERT INTO books (id, title, sort, author_sort) "
            "VALUES (3, 'Third', 'Third', 'W., Zed')"
        )
        conn.execute("INSERT INTO books_authors_link VALUES (3, 3, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_authors(1, ["Zed A. Writer"]))
        self.assertEqual(
            self._sql2("SELECT id, name, sort FROM authors"),
            [(1, "Zed A. Writer", "Writer, Zed A.")],
        )
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 1"),
            [("Writer, Zed A.",)],
        )
        # The stale variant on the other book follows the re-case...
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 2"),
            [("Writer, Zed A.",)],
        )
        # ...its directory re-lays to the new spelling...
        self.assertEqual(
            self._sql2("SELECT path FROM books WHERE id = 2"),
            [("Zed A. Writer/Other (2)",)],
        )
        # ...and the hand-tuned sort on book 3 survives untouched (upstream's
        # strcmp rule), though the book is still touched and queued.
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 3"),
            [("W., Zed",)],
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,), (3,)],
        )

    def test_add_tag_case_variant_recases_shared_row(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO tags VALUES (1, 'sci-fi', '')")
        conn.execute("INSERT INTO books_tags_link VALUES (1, 1, 1)")
        conn.execute("INSERT INTO books_tags_link VALUES (2, 2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.add_tag(1, "Sci-Fi"))
        self.assertEqual(self._sql2("SELECT id, name FROM tags"), [(1, "Sci-Fi")])
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM books_tags_link WHERE tag = 1"), [(2,)]
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_add_tag_case_variant_already_linked_returns_true(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO tags VALUES (1, 'sci-fi', '')")
        conn.execute("INSERT INTO books_tags_link VALUES (1, 1, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            # The link exists; the re-case is the change.
            self.assertTrue(wdb.add_tag(1, "Sci-Fi"))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(1,)])

    def test_remove_tag_case_variant_removes(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO tags VALUES (1, 'ROC', '')")
        conn.execute("INSERT INTO books_tags_link VALUES (1, 1, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.remove_tag(1, "roc"))
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM tags"), [(0,)])
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_tags_link"), [(0,)])

    def test_set_custom_column_case_variant_recases_shared_value(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO custom_column_3 VALUES (1, 'ya', '')")
        conn.execute("INSERT INTO books_custom_column_3_link VALUES (1, 1)")
        conn.execute("INSERT INTO books_custom_column_3_link VALUES (2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_custom_column(1, "audience", ["YA"]))
        self.assertEqual(
            self._sql2("SELECT id, value FROM custom_column_3"), [(1, "YA")]
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_add_custom_column_values_case_variant_no_duplicate_link(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO custom_column_3 VALUES (1, 'ya', '')")
        conn.execute("INSERT INTO books_custom_column_3_link VALUES (1, 1)")
        conn.execute("INSERT INTO books_custom_column_3_link VALUES (2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            # The book already links the row under the old spelling: zero
            # links added, but the re-case still lands and touches everyone.
            self.assertEqual(wdb.add_custom_column_values(1, "audience", ["YA"]), 0)
        self.assertEqual(
            self._sql2("SELECT id, value FROM custom_column_3"), [(1, "YA")]
        )
        self.assertEqual(
            self._sql2("SELECT book FROM books_custom_column_3_link ORDER BY book"),
            [(1,), (2,)],
        )
        self.assertEqual(
            self._sql2("SELECT book FROM metadata_dirtied ORDER BY book"),
            [(1,), (2,)],
        )

    def test_set_custom_column_case_variant_items_dedupe(self):
        # Within one call, case-variant items collapse to the first
        # spelling (upstream many_many's uniq(vals, kmap)); no UNIQUE fight.
        with self._wdb() as wdb:
            wdb.set_custom_column(1, "audience", ["ya", "YA", "YA"])
        self.assertEqual(self._sql2("SELECT value FROM custom_column_3"), [("ya",)])

    def test_language_codes_reuse_without_recasing(self):
        # Language codes are canonical spellings, not display names: an
        # odd-case stored row is reused as-is (upstream keys them exactly).
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO languages VALUES (1, 'ENG', '')")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_languages(1, ["eng"]))
        self.assertEqual(
            self._sql2("SELECT id, lang_code FROM languages"), [(1, "ENG")]
        )

    def test_batch_rollback_undoes_case_rename(self):
        self._seed_publisher()
        with self._wdb() as wdb, self.assertRaises(RuntimeError), wdb.batch():
            wdb.set_publisher(1, "DAW Books")
            raise RuntimeError("boom")
        self.assertEqual(
            self._sql2("SELECT id, name FROM publishers"), [(1, "Daw Books")]
        )
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM metadata_dirtied"), [(0,)])

    # ------------------------------------------------------------------
    # Issue #19: the resolver's NOCASE-first probe on tables holding
    # PRE-EXISTING case-variant rows (legacy fragmentation, binary
    # UNIQUE) picked the lower-id variant and the re-case UPDATE then
    # collided with the exact spelling's own row. The exact spelling
    # resolves first now, matching add_tag/_write_pattern_a.
    # ------------------------------------------------------------------

    def test_exact_spelling_resolves_among_case_duplicates_publisher(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO publishers (id, name, sort) VALUES (1, 'daw', 'daw')")
        conn.execute("INSERT INTO publishers (id, name, sort) VALUES (2, 'DAW', 'DAW')")
        # The old variant stays linked, so the orphan prune can't eat it:
        # both rows must survive the exact-spelling resolve untouched.
        conn.execute("INSERT INTO books_publishers_link VALUES (2, 2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_publisher(1, "DAW"))
        self.assertEqual(
            self._sql2("SELECT id, name FROM publishers ORDER BY id"),
            [(1, "daw"), (2, "DAW")],
        )
        self.assertEqual(
            self._sql2("SELECT publisher FROM books_publishers_link ORDER BY book"),
            [(2,), (1,)],
        )

    def test_exact_spelling_resolves_among_case_duplicates_series(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO series (id, name, sort) VALUES (1, 'daw', 'daw')")
        conn.execute("INSERT INTO series (id, name, sort) VALUES (2, 'DAW', 'DAW')")
        conn.execute("INSERT INTO books_series_link VALUES (2, 2, 1)")
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_series(1, "DAW"))
        self.assertEqual(
            self._sql2("SELECT id, name FROM series ORDER BY id"),
            [(1, "daw"), (2, "DAW")],
        )
        self.assertEqual(
            self._sql2("SELECT series FROM books_series_link ORDER BY book"),
            [(2,), (1,)],
        )

    def test_exact_spelling_resolves_among_case_duplicates_author(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (3, 'daw', 'daw', '');
            INSERT INTO authors VALUES (4, 'DAW', 'DAW', '');
            INSERT INTO books_authors_link VALUES (3, 2, 3)
            """
        )
        # Book 2 keeps the old variant linked, so the orphan prune cannot
        # eat it: both rows survive the exact-spelling resolve untouched.
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_authors(1, ["DAW"]))
        self.assertEqual(
            self._sql2("SELECT id, name FROM authors ORDER BY id"),
            [(1, "Zed A. Writer"), (3, "daw"), (4, "DAW")],
        )
        self.assertEqual(
            self._sql2("SELECT author FROM books_authors_link WHERE book = 1"),
            [(4,)],
        )

    def test_exact_across_spellings_wins_on_doubly_fragmented_table(self):
        # The review pass over issue #19: rows 'LECKIE, ANN' (the
        # rename_entity verbatim comma shape, case-variant) and
        # 'Leckie| Ann' (the requested spelling's piped create shape)
        # coexisting -- legacy/external SQL only, no cquarry verb
        # produces this. A per-candidate probe resolved the comma
        # variant's NOCASE hit and the piped re-case UPDATE then
        # collided with row 4's UNIQUE spelling; the exact piped row
        # must win resolution instead, with no re-case at all.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO authors VALUES (3, 'LECKIE, ANN', 'Leckie, Ann', '');
            INSERT INTO authors VALUES (4, 'Leckie| Ann', 'Leckie, Ann', '');
            INSERT INTO books_authors_link VALUES (3, 2, 3)
            """
        )
        conn.commit()
        conn.close()
        with self._wdb() as wdb:
            self.assertTrue(wdb.set_authors(1, ["Leckie, Ann"]))
        # The exact piped row (id 4) is the one linked; the case-variant
        # comma row (still linked through book 2) stays untouched.
        self.assertEqual(
            self._sql2("SELECT author FROM books_authors_link WHERE book = 1"),
            [(4,)],
        )
        self.assertEqual(
            self._sql2("SELECT id, name FROM authors ORDER BY id"),
            [(1, "Zed A. Writer"), (3, "LECKIE, ANN"), (4, "Leckie| Ann")],
        )


class TestPipedAuthorRoundTrip(unittest.TestCase):
    """add_book stores the piped create shape; every read API must answer
    the display (comma) spelling (issue #23). The write side is only the
    fixture generator here; the fixes live in the read paths."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(_ADD_BOOK_SCHEMA)
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_add_book_comma_author_round_trips(self):
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Round Trip", ["Leckie, Ann"])
            wdb.add_tag(bid, "SciFi")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search('authors:="Leckie, Ann"'), {bid})
            self.assertEqual(
                db.find_candidate_duplicates("Round Trip", ["Leckie, Ann"]),
                [{"id": bid, "matched_by": "title_author"}],
            )
            self.assertEqual(db.get_entity_book_ids("authors", "Leckie, Ann"), {bid})
            self.assertEqual(db.precedent_tags(["Leckie, Ann"]), ["SciFi"])
            # The hydrated rows keep the raw piped storage (compat contract).
            row = next(b for b in db.get_all_books() if b["id"] == bid)
            self.assertEqual(row["authors"], ["Leckie| Ann"])


class TestSetSeriesIndex(unittest.TestCase):
    """set_series_index: the bare index correction (1.23, the approved
    write API). Updates books.series_index in place; the link row stays."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT, series_index REAL, path TEXT, has_cover INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,
                book INTEGER, series INTEGER, UNIQUE(book));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,
                book INTEGER, rating INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY,
                book INTEGER, publisher INTEGER);
            INSERT INTO books (id, title, series_index) VALUES (1, 'One', 3.0);
            INSERT INTO books (id, title) VALUES (2, 'No Series');
            INSERT INTO series (id, name) VALUES (1, 'Wing');
            INSERT INTO books_series_link (book, series) VALUES (1, 1);
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_updates_the_index_in_place(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.set_series_index(1, 7.5))
            self.assertEqual(
                wdb.conn.execute(
                    "SELECT series_index FROM books WHERE id = 1"
                ).fetchone()[0],
                7.5,
            )
            # The link row survives: no delete-and-reinsert.
            self.assertIsNotNone(
                wdb.conn.execute(
                    "SELECT 1 FROM books_series_link WHERE book = 1"
                ).fetchone()
            )
            self.assertEqual(
                [r[0] for r in wdb.conn.execute("SELECT book FROM metadata_dirtied")],
                [1],
            )

    def test_equal_value_is_an_honest_noop(self):
        with WritableCalibreDB(self.db_path) as wdb:
            stamp = wdb.conn.execute(
                "SELECT last_modified FROM books WHERE id = 1"
            ).fetchone()[0]
            self.assertFalse(wdb.set_series_index(1, 3.0))
            self.assertEqual(
                wdb.conn.execute(
                    "SELECT last_modified FROM books WHERE id = 1"
                ).fetchone()[0],
                stamp,
            )
            self.assertEqual(
                wdb.conn.execute("SELECT COUNT(*) FROM metadata_dirtied").fetchone()[0],
                0,
            )

    def test_requires_a_series(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError) as cm:
                wdb.set_series_index(2, 1.0)
            self.assertIn("no series", str(cm.exception))

    def test_none_raises(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertRaises(ValueError, wdb.set_series_index, 1, None)

    def test_composes_inside_a_batch(self):
        with (
            self.assertRaises(RuntimeError),
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
        ):
            wdb.set_series_index(1, 9.0)
            raise RuntimeError("roll it back")
        with closing(sqlite3.connect(self.db_path)) as check:
            self.assertEqual(
                check.execute("SELECT series_index FROM books WHERE id = 1").fetchone()[
                    0
                ],
                3.0,
            )


class TestAddBookDefaultsAndLanguageSort(unittest.TestCase):
    """Issue #35 items 2, 4, and 5 (write side): new_book_tags & custom-column
    display.default_value in add_book, language-aware title_sort with triggers,
    and display.is_names ampersand splitting on write."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL DEFAULT 'Unknown',
                sort TEXT, timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                pubdate TIMESTAMP DEFAULT CURRENT_TIMESTAMP, series_index REAL NOT NULL DEFAULT 1.0,
                author_sort TEXT, isbn TEXT DEFAULT '', lccn TEXT DEFAULT '',
                path TEXT NOT NULL DEFAULT '', flags INTEGER NOT NULL DEFAULT 1,
                uuid TEXT, has_cover BOOL DEFAULT 0, last_modified TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TRIGGER books_insert_trg AFTER INSERT ON books BEGIN
                UPDATE books SET sort = title_sort(NEW.title), uuid = uuid4() WHERE id = NEW.id;
            END;
            CREATE TRIGGER books_update_trg AFTER UPDATE ON books BEGIN
                UPDATE books SET sort = title_sort(NEW.title) WHERE id = NEW.id AND OLD.title <> NEW.title;
            END;
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, sort TEXT, link TEXT NOT NULL DEFAULT '', UNIQUE(name));
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, author INTEGER NOT NULL, UNIQUE(book, author));
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, UNIQUE(name));
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, tag INTEGER NOT NULL, UNIQUE(book, tag));
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, sort TEXT, UNIQUE(name));
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, publisher INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, sort TEXT, UNIQUE(name));
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, series INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER CHECK(rating > -1 AND rating < 11), UNIQUE(rating));
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, rating INTEGER NOT NULL, UNIQUE(book, rating));
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT NOT NULL COLLATE NOCASE, UNIQUE(lang_code));
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, lang_code INTEGER NOT NULL, item_order INTEGER NOT NULL DEFAULT 0, UNIQUE(book, lang_code));
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, type TEXT NOT NULL DEFAULT 'isbn' COLLATE NOCASE, val TEXT NOT NULL COLLATE NOCASE, UNIQUE(book, type));
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT NOT NULL COLLATE NOCASE, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE, uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL, UNIQUE(book, format));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, val TEXT NOT NULL);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL, datatype TEXT NOT NULL, mark_for_delete BOOL DEFAULT 0 NOT NULL,
                editable BOOL DEFAULT 1 NOT NULL, display TEXT DEFAULT '{}' NOT NULL,
                is_multiple BOOL DEFAULT 0 NOT NULL, normalized BOOL NOT NULL);
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_add_book_applies_new_book_tags_and_custom_defaults(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO preferences (key, val) VALUES ('new_book_tags', ?)",
                (json.dumps(["Inbox", "Fresh"]),),
            )
            wdb.conn.commit()
            wdb.create_custom_column(
                "status",
                "Status",
                "enumeration",
                display={"enum_values": ["Unread", "Read"], "default_value": "Unread"},
            )
            wdb.create_custom_column(
                "score", "Score", "int", display={"default_value": 0}
            )
            wdb.create_custom_column(
                "reviewed", "Reviewed", "bool", display={"default_value": False}
            )
            wdb.create_custom_column(
                "added_at", "Added At", "datetime", display={"default_value": "now"}
            )
            wdb.create_custom_column(
                "bad_enum",
                "Bad Enum",
                "enumeration",
                display={"enum_values": ["A"], "default_value": "NOT_LISTED"},
            )
            wdb.create_custom_column(
                "narrators",
                "Narrators",
                "text",
                is_multiple=True,
                display={"is_names": True, "default_value": "Alice & Bob"},
            )
            wdb.create_custom_column(
                "readonly",
                "ReadOnly",
                "text",
                editable=False,
                display={"default_value": "skip-me"},
            )

            plan = wdb.add_book("New Arrival", ["Ann Leckie"], dry_run=True)
            self.assertEqual(plan["new_book_tags"], ["Inbox", "Fresh"])
            self.assertEqual(
                {
                    label: value
                    for label, value in plan["custom_column_defaults"].items()
                    if label != "added_at"
                },
                {
                    "status": "Unread",
                    "score": 0,
                    "reviewed": 0,
                    "narrators": ["Alice", "Bob"],
                },
            )
            self.assertIsInstance(plan["custom_column_defaults"]["added_at"], str)
            explicit = wdb.add_book("Explicit Tags", [], tags=[], dry_run=True)
            self.assertNotIn("new_book_tags", explicit)
            self.assertEqual(explicit["custom_column_defaults"]["status"], "Unread")
            skipped = wdb.add_book(
                "No Defaults", [], apply_defaults=False, dry_run=True
            )
            self.assertNotIn("new_book_tags", skipped)
            self.assertNotIn("custom_column_defaults", skipped)
            self.assertEqual(
                wdb.conn.execute("SELECT count(*) FROM books").fetchone()[0], 0
            )
            bid = wdb.add_book("New Arrival", ["Ann Leckie"])
            skipped_id = wdb.add_book(
                "No Defaults", ["Ann Leckie"], apply_defaults=False
            )

        with CalibreDB(self.db_path) as db:
            book = db.get_book(bid)
            self.assertEqual(set(book["tags"]), {"Inbox", "Fresh"})
            self.assertEqual(db.field(bid, "#status"), "Unread")
            self.assertEqual(db.field(bid, "#score"), 0)
            self.assertEqual(db.field(bid, "#reviewed"), 0)
            self.assertIsNotNone(db.field(bid, "#added_at"))
            self.assertIsNone(db.field(bid, "#bad_enum"))
            self.assertEqual(db.field(bid, "#narrators"), ["Alice", "Bob"])
            self.assertIsNone(db.field(bid, "#readonly"))

            # apply_defaults=False skips both preferences and custom defaults.
            book2 = db.get_book(skipped_id)
            self.assertEqual(book2["tags"], [])
            self.assertIsNone(db.field(skipped_id, "#status"))
            self.assertIsNone(db.field(skipped_id, "#score"))

    def test_language_aware_title_sort_survives_triggers_on_add_and_update(self):
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Le Petit Prince", ["Antoine"], language="French")
            plan = wdb.add_book(
                "Der Prozess", ["Franz Kafka"], language="deu", dry_run=True
            )
            self.assertEqual(plan["books_row"]["sort"], "Prozess, Der")
            wdb.update_title(bid, "L'Étranger")

        with CalibreDB(self.db_path) as db:
            row = db.get_book(bid)
            self.assertEqual(row["title_sort"], "Étranger, L'")

    def test_per_language_articles_preference_honored_in_write(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO preferences (key, val) VALUES ('per_language_title_sort_articles', ?)",
                (json.dumps({"eng": [r"Ye\s+"]}),),
            )
            wdb.conn.commit()
            bid = wdb.add_book("Ye Olde Chronicle", ["Author"], language="eng")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_book(bid)["title_sort"], "Olde Chronicle, Ye")

    def test_is_names_bare_string_write_splits_on_ampersand_not_comma(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.create_custom_column(
                "editors",
                "Editors",
                "text",
                is_multiple=True,
                display={"is_names": True},
            )
            bid = wdb.add_book("Anthology", ["Various"], apply_defaults=False)
            wdb.set_custom_column(bid, "editors", "Leckie, Ann & Palmer, Ada")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(bid, "#editors"), ["Leckie, Ann", "Palmer, Ada"])


class TestRelayoutCollision(unittest.TestCase):
    """Issue #27: renaming a book must never silently overwrite a distinct
    file that already occupies the new format stem. The relayout preserves
    the occupant beside the book under a marked collision name instead;
    case-only renames (samefile) still rename in place."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT,
                last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER UNIQUE);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT UNIQUE);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
                editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
                is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
            );
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TRIGGER books_delete_trg AFTER DELETE ON books
            BEGIN
                DELETE FROM books_authors_link WHERE book = OLD.id;
                DELETE FROM books_tags_link WHERE book = OLD.id;
                DELETE FROM books_publishers_link WHERE book = OLD.id;
                DELETE FROM books_series_link WHERE book = OLD.id;
                DELETE FROM books_ratings_link WHERE book = OLD.id;
                DELETE FROM books_languages_link WHERE book = OLD.id;
                DELETE FROM data WHERE book = OLD.id;
            END;
            INSERT INTO books (id, title) VALUES (1, 'Doomed'), (2, 'Kept');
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

    def _seed_epub(self, payload):
        src = os.path.join(self.temp_dir, "seed.epub")
        with open(src, "wb") as f:
            f.write(payload)
        return src

    def _book_dir(self, book_id):
        (rel,) = self._sql(f"SELECT path FROM books WHERE id = {book_id}")[0]
        return os.path.join(self.temp_dir, *rel.split("/"))

    def _collide(self, wdb):
        """One book 'Old Title' by Audit with a real EPUB, plus a distinct
        file planted at the post-rename stem inside its directory."""
        official = b"official original bytes"
        bid = wdb.add_book("Old Title", ["Audit"], formats=[self._seed_epub(official)])
        book_dir = self._book_dir(bid)
        planted = os.path.join(book_dir, "New Title - Audit.epub")
        with open(planted, "wb") as f:
            f.write(b"distinct occupant payload")
        return bid, book_dir, official

    def test_rename_preserves_a_distinct_occupant(self):
        wdb = WritableCalibreDB(self.db_path)
        bid, book_dir, official = self._collide(wdb)
        wdb.update_title(bid, "New Title")
        # The whole directory moved with the rename; the planted occupant
        # moved with it.
        new_dir = self._book_dir(bid)
        catalogued = os.path.join(new_dir, "New Title - Audit.epub")
        spared = os.path.join(new_dir, "New Title - Audit.collision-1.epub")
        # The catalogued row points at the new stem, whose file holds the
        # OFFICIAL bytes ...
        self.assertEqual(
            self._sql(
                f"SELECT b.path, d.name FROM data d JOIN books b ON b.id = d.book "
                f"WHERE d.book = {bid}"
            ),
            [(f"Audit/New Title ({bid})", "New Title - Audit")],
        )
        self.assertFalse(
            os.path.exists(os.path.join(book_dir, "Old Title - Audit.epub"))
        )
        with open(catalogued, "rb") as f:
            self.assertEqual(f.read(), official)
        # ... and the displaced occupant survives beside it, identified by
        # the marked collision name.
        self.assertTrue(os.path.isfile(spared))
        with open(spared, "rb") as f:
            self.assertEqual(f.read(), b"distinct occupant payload")
        wdb.close()

    def test_batched_rename_preserves_too(self):
        # The rename lands through the deferred flush at the batch commit;
        # the preserve runs there exactly the same.
        wdb = WritableCalibreDB(self.db_path)
        bid, _book_dir, official = self._collide(wdb)
        with wdb.batch():
            wdb.update_title(bid, "New Title")
        new_dir = self._book_dir(bid)
        spared = os.path.join(new_dir, "New Title - Audit.collision-1.epub")
        with open(os.path.join(new_dir, "New Title - Audit.epub"), "rb") as f:
            self.assertEqual(f.read(), official)
        self.assertTrue(os.path.isfile(spared))
        wdb.close()

    def test_chained_same_batch_rename_preserves_at_the_final_stem(self):
        # Two renames in one pass, with the distinct occupant planted at
        # the FINAL stem: only the last relayout collides, and the
        # preserve still runs at the flush.
        wdb = WritableCalibreDB(self.db_path)
        official = b"official original bytes"
        bid = wdb.add_book("Old Title", ["Audit"], formats=[self._seed_epub(official)])
        book_dir = self._book_dir(bid)
        planted = os.path.join(book_dir, "Second New - Audit.epub")
        with open(planted, "wb") as f:
            f.write(b"distinct occupant payload")
        with wdb.batch():
            wdb.update_title(bid, "First New")
            wdb.update_title(bid, "Second New")
        new_dir = self._book_dir(bid)
        spared = os.path.join(new_dir, "Second New - Audit.collision-1.epub")
        self.assertEqual(
            self._sql(f"SELECT name FROM data WHERE book = {bid}"),
            [("Second New - Audit",)],
        )
        with open(os.path.join(new_dir, "Second New - Audit.epub"), "rb") as f:
            self.assertEqual(f.read(), official)
        self.assertTrue(os.path.isfile(spared))
        with open(spared, "rb") as f:
            self.assertEqual(f.read(), b"distinct occupant payload")
        wdb.close()

    def test_case_only_rename_still_renames_in_place(self):
        wdb = WritableCalibreDB(self.db_path)
        official = b"official original bytes"
        bid = wdb.add_book("Old Title", ["Audit"], formats=[self._seed_epub(official)])
        wdb.update_title(bid, "old title")
        book_dir = self._book_dir(bid)
        # No occupant exists at the case-differing stem (case-sensitive
        # fs): a plain rename, no collision file.
        with open(os.path.join(book_dir, "old title - Audit.epub"), "rb") as f:
            self.assertEqual(f.read(), official)
        self.assertEqual(
            self._sql(f"SELECT name FROM data WHERE book = {bid}"),
            [("old title - Audit",)],
        )
        self.assertFalse(
            os.path.exists(os.path.join(book_dir, "old title - Audit.collision-1.epub"))
        )
        wdb.close()


class TestDuplicateCandidateMap(unittest.TestCase):
    """Issue #26: the byte-identical duplicate check consults a snapshot
    map built once per writer (Calibre's real schema has no index on
    data), maintained incrementally by add_book's own inserts, and
    rebuilt whenever the drift net (total_changes / PRAGMA data_version)
    smells an unhooked mutation -- so a B-book import stops paying one
    full data scan per input while the never-imported-twice invariant
    stays absolute."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT,
                last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER UNIQUE);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT UNIQUE);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
                editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
                is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
            );
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TRIGGER books_delete_trg AFTER DELETE ON books
            BEGIN
                DELETE FROM books_authors_link WHERE book = OLD.id;
                DELETE FROM books_tags_link WHERE book = OLD.id;
                DELETE FROM books_publishers_link WHERE book = OLD.id;
                DELETE FROM books_series_link WHERE book = OLD.id;
                DELETE FROM books_ratings_link WHERE book = OLD.id;
                DELETE FROM books_languages_link WHERE book = OLD.id;
                DELETE FROM data WHERE book = OLD.id;
            END;
            INSERT INTO books (id, title) VALUES (1, 'Doomed'), (2, 'Kept');
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _seed_epub(self, payload):
        src = os.path.join(self.temp_dir, "seed.epub")
        with open(src, "wb") as f:
            f.write(payload)
        return src

    def test_bulk_adds_build_the_map_once(self):
        # The scaling fix: N add_book calls in one batch run ONE snapshot
        # build total, not one data query per input.
        wdb = WritableCalibreDB(self.db_path)
        builds = []
        wdb.conn.set_trace_callback(
            lambda s: (
                builds.append(s) if "FROM data WHERE name IS NOT NULL" in s else None
            )
        )
        with wdb.batch():
            for n in range(4):
                wdb.add_book(
                    f"Book {n}", ["Audit"], formats=[self._seed_epub(bytes([n]) * 64)]
                )
        wdb.conn.set_trace_callback(None)
        self.assertEqual(len(builds), 1)
        wdb.close()

    def test_same_batch_duplicate_refused(self):
        # The map's incremental append: the second add of the same bytes
        # in one batch must refuse even though the probe never re-queried.
        payload = b"same bytes twice"
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(ValueError), wdb.batch():
            wdb.add_book("First", ["Audit"], formats=[self._seed_epub(payload)])
            wdb.add_book("Second", ["Audit"], formats=[self._seed_epub(payload)])
        wdb.close()

    def test_drift_rebuild_sees_unhooked_writes(self):
        # add_format does not maintain the map; the total_changes drift
        # net must force a rebuild so its row participates in the next
        # probe. (The drift net is what keeps a missed hook safe.) The
        # duplicate bytes arrive as a .pdf so the (format, size) key
        # matches the side-loaded row's.
        payload = b"inserted behind the map"
        wdb = WritableCalibreDB(self.db_path)
        bid = wdb.add_book(
            "Warmup", ["Audit"], formats=[self._seed_epub(b"warmup bytes" * 8)]
        )
        # The warmup probe built the map BEFORE this row existed.
        wdb.add_format(bid, "PDF", "side loaded", len(payload))
        book_dir = os.path.join(self.temp_dir, "Audit", f"Warmup ({bid})")
        os.makedirs(book_dir, exist_ok=True)
        with open(os.path.join(book_dir, "side loaded.pdf"), "wb") as f:
            f.write(payload)
        pdf = os.path.join(self.temp_dir, "dup.pdf")
        with open(pdf, "wb") as f:
            f.write(payload)
        with self.assertRaises(ValueError):
            wdb.add_book("Dup", ["Audit"], formats=[pdf])
        wdb.close()

    def test_external_committed_row_is_seen(self):
        # PRAGMA data_version covers another connection's committed
        # writes, which total_changes cannot see.
        payload = b"external writer bytes"
        wdb = WritableCalibreDB(self.db_path)
        wdb.add_book(
            "Warmup", ["Audit"], formats=[self._seed_epub(b"warmup bytes" * 8)]
        )
        ext = sqlite3.connect(self.db_path)
        ext.execute("UPDATE books SET path = 'Audit/Warmup (1)' WHERE id = 1")
        ext.commit()
        ext.close()
        os.makedirs(os.path.join(self.temp_dir, "Audit", "Warmup (1)"), exist_ok=True)
        with open(
            os.path.join(self.temp_dir, "Audit", "Warmup (1)", "side.pdf"), "wb"
        ) as f:
            f.write(payload)
        ext = sqlite3.connect(self.db_path)
        ext.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) "
            "VALUES (1, 'PDF', ?, 'side')",
            (len(payload),),
        )
        ext.commit()
        ext.close()
        pdf = os.path.join(self.temp_dir, "dup.pdf")
        with open(pdf, "wb") as f:
            f.write(payload)
        with self.assertRaises(ValueError):
            wdb.add_book("Dup", ["Audit"], formats=[pdf])
        wdb.close()


class TestDuplicateMapDriftEdges(unittest.TestCase):
    """Review-pass regressions for the issue-#26 snapshot map: a nested
    author re-case relayout must not be swallowed by add_book's closing
    sync, and NULL-format rows must not crash the build."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT,
                last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER UNIQUE);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT UNIQUE);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
                editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
                is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
            );
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TRIGGER books_delete_trg AFTER DELETE ON books
            BEGIN
                DELETE FROM books_authors_link WHERE book = OLD.id;
                DELETE FROM books_tags_link WHERE book = OLD.id;
                DELETE FROM books_publishers_link WHERE book = OLD.id;
                DELETE FROM books_series_link WHERE book = OLD.id;
                DELETE FROM books_ratings_link WHERE book = OLD.id;
                DELETE FROM books_languages_link WHERE book = OLD.id;
                DELETE FROM data WHERE book = OLD.id;
            END;
            INSERT INTO books (id, title) VALUES (1, 'Doomed'), (2, 'Kept');
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _seed_epub(self, payload):
        src = os.path.join(self.temp_dir, "seed.epub")
        with open(src, "wb") as f:
            f.write(payload)
        return src

    def test_author_recase_relayout_stays_a_duplicate_source(self):
        # The reviewer's exact sequence: a lowercase author row from an
        # earlier add, then an add_book resolving the same author in the
        # display case re-cases the ROW and re-lays every OTHER book by
        # that author (UPDATE data SET name). The closing sync used to
        # swallow that drift, leaving stale pre-rename stems in the map,
        # so a byte-identical re-import of a re-laid format slipped
        # through the never-imported-twice invariant.
        payload = b"recase then duplicate"
        wdb = WritableCalibreDB(self.db_path)
        bid = wdb.add_book(
            "First Title", ["ann leckie"], formats=[self._seed_epub(payload)]
        )
        self.assertEqual(
            self._sql(self._db_path(), "SELECT name FROM authors WHERE id = 1"),
            [("ann leckie",)],
        )
        # The display-case spelling hits the NOCASE fallback, re-cases the
        # row, and re-lays book `bid` inside this add's batch.
        wdb.add_book(
            "Second Title",
            ["Ann Leckie"],
            formats=[self._seed_epub(b"other bytes" * 8)],
        )
        self.assertEqual(
            self._sql(self._db_path(), "SELECT name FROM authors WHERE id = 1"),
            [("Ann Leckie",)],
        )
        self.assertEqual(
            self._sql(
                self._db_path(),
                f"SELECT name FROM data WHERE book = {bid}",
            ),
            [("First Title - Ann Leckie",)],
        )
        # The re-laid format's bytes must still refuse a re-import: the
        # map was invalidated by the relayout and rebuilt with fresh stems.
        dup = self._seed_epub(payload)
        with self.assertRaises(ValueError):
            wdb.add_book("Dup", ["Ann Leckie"], formats=[dup])
        wdb.close()

    def test_null_format_row_is_skipped_not_fatal(self):
        # A hand-built or corrupt row with a NULL format never matched the
        # old per-probe query; the snapshot build must skip it too instead
        # of raising AttributeError out of add_book.
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO books (id, title, path) VALUES (3, 'Broken', 'X/Broken (3)')"
        )
        conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) "
            "VALUES (3, NULL, 12, 'weird')"
        )
        conn.commit()
        conn.close()
        wdb = WritableCalibreDB(self.db_path)
        new_id = wdb.add_book(
            "Fine", ["Audit"], formats=[self._seed_epub(b"fine bytes" * 8)]
        )
        self.assertTrue(new_id > 0)
        wdb.close()

    def _db_path(self):
        return self.db_path

    def _sql(self, db_path, query):
        conn = sqlite3.connect(db_path)
        try:
            return [tuple(r) for r in conn.execute(query).fetchall()]
        finally:
            conn.close()


class TestWriteValidationGaps(unittest.TestCase):
    """Issues #173/#174/#175/#177/#178/#180: format-code and filename
    validation on the remaining registration entry points, pubdate error
    types, dry-run/live parity in add_book, hard-link-free filesystems,
    multi-segment path repair, and atomic trash-rescue copies."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        self.lib = lib

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def _epub(self, name="a.epub", payload=b"BYTES"):
        path = os.path.join(self.temp_dir, name)
        with open(path, "wb") as f:
            f.write(payload)
        return path

    # --- #178: pubdate error types ----------------------------------------

    def test_normalize_pubdate_type_errors(self):
        from cquarry._write_tx import _normalize_pubdate

        for bad in (12345, True, 3.14, []):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                _normalize_pubdate(bad)
        with self._wdb() as wdb:
            book = wdb.add_book("Dated", ["Author"])
            with self.assertRaises(TypeError):
                wdb.set_pubdate(book, 12345)
            with self.assertRaises(TypeError):
                wdb.set_timestamp(book, 12345)
            with self.assertRaises(TypeError):
                wdb.add_book("Bad Date", ["Author"], pubdate=12345)

    # --- #174: format-code validation gaps ---------------------------------

    def test_add_book_rejects_invalid_format_codes(self):
        colon = self._epub("bad.ep:ub", b"COLON")
        space = self._epub("sp.a b", b"SPACE")
        with self._wdb() as wdb:
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], formats=[colon], dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], formats=[colon])
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], formats=[space])
            # Nothing was written by the refused calls.
            self.assertEqual(
                wdb.conn.execute("SELECT COUNT(*) FROM books").fetchone()[0], 0
            )

    def test_trash_removal_refuses_untrashable_format_codes(self):
        epub = self._epub()
        with self._wdb() as wdb:
            book = wdb.add_book("Trash Code", ["Author"], formats=[epub])
            # The registrars refuse creating such a row now (#174); a row
            # that predates the guard (raw SQL, an old cquarry) must still
            # be refused at the trash plan instead of stranding the file
            # post-commit.
            conn = sqlite3.connect(self.db_path)
            register_udfs(conn)
            conn.execute(
                "INSERT INTO data (book, format, name, uncompressed_size) "
                "VALUES (?, 'A B', 'Legacy', 5)",
                (book,),
            )
            conn.commit()
            conn.close()
            with self.assertRaises(ValueError):
                wdb.remove_format(book, "A B", delete_files="trash")
            # The EPUB row survived the refused plan.
            self.assertIn(
                "EPUB",
                [
                    r[0]
                    for r in wdb.conn.execute(
                        "SELECT format FROM data WHERE book=?", (book,)
                    ).fetchall()
                ],
            )

    def test_move_book_from_trash_skips_unresolvable_files(self):
        with self._wdb() as wdb:
            epub = self._epub()
            book = wdb.add_book("Restore Skip", ["Author"], formats=[epub])
            wdb.remove_book(book, delete_files="trash")
            trash_entry = os.path.join(self.lib, ".caltrash", "b", str(book))
            # A stray file whose extension cannot form a resolvable format
            # must not abort the recovery (issue #174).
            with open(os.path.join(trash_entry, "bad.ep:ub"), "wb") as f:
                f.write(b"STRAY")
            wdb.move_book_from_trash(book)
            rows = [
                dict(r)
                for r in wdb.conn.execute(
                    "SELECT format, name FROM data WHERE book=?", (book,)
                )
            ]
            self.assertEqual([r["format"] for r in rows], ["EPUB"])
            # The stray file was skipped, not registered, and the book's
            # real format is catalogued and resolvable.
            self.assertTrue(os.path.isfile(wdb.catalogued_format_path(book, "EPUB")))

    # --- #173: hard-link-free filesystem fallbacks --------------------------

    def test_add_format_file_create_without_hard_links(self):
        import errno
        from unittest.mock import patch

        source = self._epub("linkless.epub", b"LINKLESS")
        with self._wdb() as wdb:
            wdb.add_book("Linkless Add", ["Author"])
        with (
            self._wdb() as wdb,
            patch("os.link", side_effect=OSError(errno.EPERM, "no hard links")),
        ):
            self.assertTrue(wdb.add_format_file(1, "EPUB", source, replace=True))
        with self._wdb() as wdb:
            self.assertTrue(wdb.catalogued_format_path(1, "EPUB").endswith(".epub"))
            with open(wdb.catalogued_format_path(1, "EPUB"), "rb") as f:
                self.assertEqual(f.read(), b"LINKLESS")

    def test_remove_format_trash_without_hard_links(self):
        import errno
        from unittest.mock import patch

        epub = self._epub("trash-linkless.epub", b"TRASH ME")
        with self._wdb() as wdb:
            book = wdb.add_book("Linkless Trash", ["Author"], formats=[epub])
            book_dir = wdb.book_dir_path(book)
        with (
            self._wdb() as wdb,
            patch("os.link", side_effect=OSError(errno.EPERM, "no hard links")),
        ):
            self.assertTrue(wdb.remove_format(book, "EPUB", delete_files="trash"))
        # The row is gone, the file landed in the trash, and nothing is
        # stranded in the book directory.
        self.assertEqual(self._fmt_rows(book), [])
        trashed = os.path.join(self.lib, ".caltrash", "f", str(book), "epub")
        with open(trashed, "rb") as f:
            self.assertEqual(f.read(), b"TRASH ME")
        self.assertEqual(os.listdir(book_dir), [])

    def _fmt_rows(self, book_id):
        conn = sqlite3.connect(self.db_path)
        try:
            return [
                tuple(r)
                for r in conn.execute(
                    "SELECT format FROM data WHERE book=?", (book_id,)
                ).fetchall()
            ]
        finally:
            conn.close()

    # --- #175: multi-segment path repair ------------------------------------

    def test_update_path_repairs_deep_legacy_layout(self):
        epub = self._epub("deep.epub", b"DEEP")
        with self._wdb() as wdb:
            book = wdb.add_book("Deep Book", ["Author"], formats=[epub])
            old_rel = f"Author/SubFolder/Deep Book ({book})"
            old_dir = os.path.join(self.lib, *old_rel.split("/"))
            os.makedirs(os.path.dirname(old_dir), exist_ok=True)
            shutil.move(wdb.book_dir_path(book), old_dir)
            conn = sqlite3.connect(self.db_path)
            conn.execute("UPDATE books SET path = ? WHERE id = ?", (old_rel, book))
            conn.commit()
            conn.close()
            self.assertTrue(wdb.update_path(book))
            with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
                stored = conn.execute(
                    "SELECT path FROM books WHERE id=?", (book,)
                ).fetchone()[0]
            self.assertEqual(stored, f"Author/Deep Book ({book})")
            self.assertTrue(os.path.isfile(wdb.catalogued_format_path(book, "EPUB")))
            self.assertFalse(os.path.exists(old_dir))
            # Traversal rows stay refused.
            conn = sqlite3.connect(self.db_path)
            conn.execute(
                "UPDATE books SET path = '../../esc/X (1)' WHERE id = ?", (book,)
            )
            conn.commit()
            conn.close()
            with self.assertRaises(ValueError):
                wdb.update_path(book)

    # --- #177: dry-run/live parity -------------------------------------------

    def test_tags_plan_matches_apply(self):
        # Review pass on #177: the plan and the apply must carry the SAME
        # list -- a raw list with a blank tag planned cleaned but raised
        # at apply (set_tags refuses blanks), so the cleaned list rides
        # both sides of the split.
        with self._wdb() as wdb:
            plan = wdb.add_book(
                "T", ["A"], tags=["  SciFi  ", "", "A  B"], dry_run=True
            )
            self.assertEqual(plan["tags"], ["SciFi", "A B"])
            book = wdb.add_book("T2", ["A"], tags=["  SciFi  ", "", "A  B"])
            self.assertIsNotNone(book)
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            stored = conn.execute("SELECT name FROM tags ORDER BY name").fetchall()
        self.assertEqual([r[0] for r in stored], ["A B", "SciFi"])

    def test_dossier_guards_poisoned_rows(self):
        # Issue #188: one poisoned row renders the metadata with no file
        # section instead of aborting the whole detail batch.
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.execute(
            "INSERT INTO books (id, title, sort, path, has_cover)"
            " VALUES (9, 'Poisoned', 'Poisoned', '../../esc/X (9)', 1)"
        )
        conn.commit()
        conn.close()
        with CalibreDB(self.db_path) as db:
            d = db.get_book_dossier(9)
            self.assertIsNotNone(d)
            self.assertEqual(d["book"]["path"], "")
            self.assertIsNone(d["cover_path"])
            self.assertEqual(d["formats"], {})

    def test_dry_run_parity_with_live_validation(self):
        colon = self._epub("colon2.ep:ub", b"X")
        with self._wdb() as wdb:
            plan = wdb.add_book("T", ["A"], series="   ", dry_run=True)
            self.assertNotIn("series", plan)
            plan = wdb.add_book("T", ["A"], language="   ", dry_run=True)
            self.assertIsNone(plan["language"])
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], rating=99.0, dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], rating=float("nan"), dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], author_sort="", dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], title_sort="", dry_run=True)
            with self.assertRaises(ValueError):
                wdb.add_book(
                    "T", ["A"], series="S", series_index=float("nan"), dry_run=True
                )
            with self.assertRaises(ValueError):
                wdb.add_book("T", ["A"], formats=[colon], dry_run=True)
            plan = wdb.add_book("T", ["A"], tags=["  SciFi  ", ""], dry_run=True)
            self.assertEqual(plan["tags"], ["SciFi"])

    def test_automerge_dry_run_does_not_attach_fts(self):
        epub = self._epub("merge.epub", b"MERGE")
        with self._wdb() as wdb:
            book = wdb.add_book("Merge Target", ["Author"], formats=[epub])
            other = self._epub("merge2.epub", b"MERGE2")
            self._fts_state_before = wdb._fts_state
            plan = wdb.add_book(
                "Merge Target",
                ["Author"],
                formats=[other],
                automerge="overwrite",
                merge_into=book,
                dry_run=True,
            )
            self.assertTrue(plan["dry_run"])
            self.assertEqual(wdb._fts_state, self._fts_state_before)

    # --- #180: atomic trash-rescue copies ------------------------------------

    def test_copy_format_from_trash_never_truncates_the_destination(self):
        import resource

        big = self._epub("big.epub", b"PK\x03\x04" + b"x" * (256 * 1024))
        with self._wdb() as wdb:
            book = wdb.add_book("Rescue", ["Author"], formats=[big])
            wdb.remove_format(book, "EPUB", delete_files="trash")
            dest = os.path.join(self.temp_dir, "recovered.epub")
            with open(dest, "wb") as f:
                f.write(b"PRE-EXISTING 21 BYTES")
            old = resource.getrlimit(resource.RLIMIT_FSIZE)
            try:
                resource.setrlimit(resource.RLIMIT_FSIZE, (8192, old[1]))
                with self.assertRaises(OSError):
                    wdb.copy_format_from_trash(book, "EPUB", dest)
            finally:
                resource.setrlimit(resource.RLIMIT_FSIZE, old)
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), b"PRE-EXISTING 21 BYTES")
            # The success path still places identical bytes.
            self.assertTrue(wdb.copy_format_from_trash(book, "EPUB", dest))
            with open(dest, "rb") as f:
                self.assertEqual(f.read()[:4], b"PK\x03\x04")

    # --- #247: export component ordering, template split, label lookup ----

    def test_export_reserved_name_guard_runs_after_truncation(self):
        from cquarry.export import _export_component

        # "CON" + 50 accented chars fits the 4-byte budget to raw "CON"
        # -- a reserved device name -- when the guard runs before the
        # byte fit. Guarding after truncation prefixes it instead.
        self.assertEqual(
            _export_component(
                "CON" + "é" * 50,
                asciiize=False,
                lowercase=False,
                replace_whitespace=False,
                byte_budget=4,
            ),
            "_CON",
        )
        # A reserved stem with an extension: the prefixed form exceeds a
        # tight budget and re-fits inside it, keeping the underscore.
        fitted = _export_component(
            "CON.txt",
            asciiize=False,
            lowercase=False,
            replace_whitespace=False,
            byte_budget=6,
        )
        self.assertEqual(fitted, "_CON.t")
        self.assertLessEqual(len(fitted.encode("utf-8")), 6)

    def test_export_fallback_respects_byte_budget(self):
        from cquarry.export import _export_component

        # A 4-byte emoji behind a 3-byte budget truncates to "" and the
        # old 7-byte "Unknown" fallback escaped the budget.
        self.assertEqual(
            _export_component(
                "😀",
                asciiize=False,
                lowercase=False,
                replace_whitespace=False,
                byte_budget=3,
            ),
            "Unk",
        )

    def test_export_template_splits_outside_braces(self):
        from cquarry.export import plan_export

        with self._wdb() as wdb:
            book_id = wdb.add_book("Dated Book", ["Author"], pubdate="2024-06-15")
        with tempfile.TemporaryDirectory() as output, CalibreDB(self.db_path) as db:
            # A strftime spec containing "/" stays inside its segment; the
            # RENDERED slash still sanitizes to "_" per _export_component,
            # so the spec plans one "2024_06" directory instead of
            # crashing with an unbalanced-brace TemplateError.
            exported = plan_export(
                db, [book_id], output, template="{pubdate:%Y/%m}/{title}"
            )
            relatives = [entry.destination.relative_to(output) for entry in exported]
            self.assertTrue(
                any(str(rel).startswith("2024_06/") for rel in relatives),
                relatives,
            )
            # A quoted literal containing "/" survives the split the same
            # way and sanitizes in the component.
            exported = plan_export(
                db,
                [book_id],
                output,
                template="{ifempty(tags, 'Fic/SF')}/{title}",
            )
            relatives = [
                str(entry.destination.relative_to(output)) for entry in exported
            ]
            self.assertTrue(any("Fic_SF/" in rel for rel in relatives), relatives)

    def test_export_custom_label_lookup_is_case_insensitive(self):
        from cquarry.export import plan_export

        with self._wdb() as wdb:
            book_id = wdb.add_book("Shelved", ["Author"])
            wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.set_custom_column(book_id, "shelf", "SF")
        with tempfile.TemporaryDirectory() as output, CalibreDB(self.db_path) as db:
            # The template spells the label with a different case; the
            # engine matches #labels case-insensitively everywhere else.
            exported = plan_export(db, [book_id], output, template="{#Shelf}/{title}")
            relatives = [
                str(entry.destination.relative_to(output)) for entry in exported
            ]
            self.assertTrue(any(rel.startswith("SF/") for rel in relatives), relatives)


class TestOpfRoundTripGuards(unittest.TestCase):
    """Issues #238/#243: every emitted OPF is well-formed XML 1.0, and
    the round-trip preserves what the rows actually hold -- language-less
    books stay language-less, custom-column keys normalize, non-finite
    series indexes yield None, and restore extras refuse to mutate
    non-editable columns or hostile annotation envelopes."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        self.lib = lib

    def test_metadata_to_opf_strips_xml_illegal_characters(self):
        from cquarry.opf import metadata_to_opf, parse_opf

        xml = metadata_to_opf(
            {
                "id": 1,
                "title": "Book\x0cTitle",
                "authors": ["Author\x1fName"],
                "comments": "Line1\x0bLine2",
                "tags": ["Tag\x00Gone"],
            },
        )
        parsed = parse_opf(xml)  # a non-well-formed sidecar raised before
        self.assertEqual(parsed["title"], "BookTitle")
        self.assertEqual(parsed["comments"], "Line1Line2")
        self.assertEqual(parsed["tags"], ["TagGone"])
        # Legal whitespace and valid Unicode survive untouched.
        kept = parse_opf(
            metadata_to_opf(
                {"id": 1, "title": "A\tB\nC Dashé", "authors": ["X"]},
            )
        )
        self.assertEqual(kept["title"], "A\tB\nC Dashé")

    def test_backup_restore_round_trips_control_characters(self):
        from cquarry.write import WritableCalibreDB, restore_database

        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Scraped Book", ["Alice"])
            wdb.set_comments(bid, "<p>Hello\x0cWorld</p>")
            wdb.add_tag(bid, "Tag\x0bSplit")
            wdb.backup_metadata(book_ids=[bid])
        os.unlink(self.db_path)
        result = restore_database(self.lib)
        self.assertEqual(result["restored"], 1)
        self.assertEqual(result["failed"], 0)

    def test_languageless_book_round_trips_empty(self):
        from cquarry.db import CalibreDB
        from cquarry.integrity import find_bad_language_codes
        from cquarry.write import WritableCalibreDB, restore_database

        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("No Lang Book", ["Alice"])
            wdb.backup_metadata(book_ids=[bid])
        os.unlink(self.db_path)
        restore_database(self.lib)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_book(bid)["languages"], [])
            self.assertEqual(find_bad_language_codes(db), [])

    def test_custom_column_defs_prefix_mismatch_no_dup_or_drop(self):
        from cquarry.opf import metadata_to_opf, parse_opf

        # A "#" key against a bare def and the reverse: one emitted
        # <meta> per column, the value found either way (issue #243).
        xml = metadata_to_opf(
            {"id": 1, "title": "T", "custom_columns": {"#shelf": "SF"}},
            custom_column_defs={"shelf": {"datatype": "text", "colnum": 1}},
        )
        self.assertEqual(xml.count("calibre:user_metadata:#shelf"), 1)
        self.assertEqual(parse_opf(xml)["custom_columns"]["#shelf"]["#value#"], "SF")
        xml = metadata_to_opf(
            {"id": 1, "title": "T", "custom_columns": {"shelf": "SF"}},
            custom_column_defs={"#shelf": {"datatype": "text", "colnum": 1}},
        )
        self.assertEqual(xml.count("calibre:user_metadata:#shelf"), 1)
        self.assertEqual(parse_opf(xml)["custom_columns"]["#shelf"]["#value#"], "SF")

    def test_parse_opf_rejects_nonfinite_series_index(self):
        from cquarry.opf import metadata_to_opf, parse_opf

        for bad in (float("inf"), float("nan")):
            xml = metadata_to_opf(
                {
                    "id": 1,
                    "title": "T",
                    "series": "S",
                    "series_index": bad,
                    "authors": ["A"],
                },
            )
            self.assertIsNone(parse_opf(xml)["series_index"], bad)

    def test_restore_rejects_hostile_annotation_envelope(self):
        from cquarry.write import WritableCalibreDB, restore_database

        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Annotated", ["Alice"])
            wdb.backup_metadata(book_ids=[bid])
        backup = os.path.join(self.lib, "Alice", "Annotated (1)", "metadata.opf")
        # A hand-edited sidecar carrying an envelope merge_annotations()
        # would refuse: the restore path must enforce the same rule
        # instead of merging rows directly (issue #243).
        text = (
            Path(backup)
            .read_text(encoding="utf-8")
            .replace(
                "</metadata>",
                '<meta name="calibre:annotation" content="{&quot;format&quot;: '
                "&quot;EPUB&quot;, &quot;user_type&quot;: &quot;../evil&quot;, "
                "&quot;user&quot;: &quot;x&quot;, &quot;annotation&quot;: "
                '{&quot;type&quot;: &quot;highlight&quot;}}"/></metadata>',
            )
        )
        Path(backup).write_text(text, encoding="utf-8")
        os.unlink(self.db_path)
        restore_database(self.lib)  # must not crash the restore
        with WritableCalibreDB(self.db_path) as wdb:
            rows = wdb.conn.execute(
                "SELECT COUNT(*) FROM annotations WHERE user_type = '../evil'"
            ).fetchone()[0]
        self.assertEqual(rows, 0)


class TestExportPlanNegatives(unittest.TestCase):
    """Issue #255 negatives for plan_export's rejection paths."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        with WritableCalibreDB(self.db_path) as wdb:
            self.book_id = wdb.add_book("Export Me", ["Author"])

    def test_file_destination_raises(self):
        from cquarry.export import plan_export

        blocker = Path(self.temp_dir, "blocker.txt")
        blocker.write_text("not a directory", encoding="utf-8")
        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            plan_export(db, [self.book_id], blocker)

    def test_slash_only_template_raises(self):
        from cquarry.export import plan_export

        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            plan_export(db, [self.book_id], Path(self.temp_dir, "out"), template="/")

    def test_unknown_book_id_raises(self):
        from cquarry.export import plan_export

        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            plan_export(db, [9999], Path(self.temp_dir, "out"))


class TestPostCommitQueueSurface(unittest.TestCase):
    """Issue #254: the public inspection and retry surface over the
    post-commit tail, and the pathless-book diagnostic."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")

    def test_pending_accessor_describes_a_tail(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.pending_file_operations(), ())

            def _boom():
                raise OSError("simulated flush failure")

            wdb._pending_post_commit.append(_QueuedCallback(_boom))
            ops = wdb.pending_file_operations()
            self.assertEqual(len(ops), 1)
            self.assertEqual(ops[0].action, "fs_op")
            self.assertEqual(ops[0].book_id, 0)
            wdb._pending_post_commit.clear()

    def test_flush_retries_a_tail_outside_a_batch(self):
        with WritableCalibreDB(self.db_path) as wdb:
            book = wdb.add_book("Tail", ["Author"])
            # A queued fs op whose first attempt fails, then succeeds:
            # the caller's retry completes committed work without a new
            # write batch.
            attempts = []

            def _flaky():
                attempts.append(1)
                if len(attempts) == 1:
                    raise OSError("transient")
                (Path(self.temp_dir, "done.marker")).write_bytes(b"1")

            wdb._pending_post_commit.append(_QueuedCallback(_flaky))
            with self.assertRaises(OSError):
                wdb.flush_pending_file_operations()
            self.assertEqual(len(wdb.pending_file_operations()), 1)
            self.assertEqual(wdb.flush_pending_file_operations(), 1)
            self.assertEqual(wdb.pending_file_operations(), ())
            self.assertTrue(Path(self.temp_dir, "done.marker").is_file())
            self.assertEqual(attempts, [1, 1])
            _ = book

    def test_pending_accessor_passes_cover_previews_through(self):
        cover = os.path.join(self.temp_dir, "cover.jpg")
        with open(cover, "wb") as handle:
            handle.write(b"\xff\xd8\xff\xe0fake")
        with WritableCalibreDB(self.db_path) as wdb:
            book = wdb.add_book("Covered", ["Author"], cover=cover)
            with wdb.batch():
                wdb.remove_cover(book)
                ops = wdb.pending_file_operations()
                self.assertEqual(
                    [(op.action, op.book_id) for op in ops],
                    [("delete_cover", book)],
                )

    def test_flush_refuses_inside_a_batch(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
            self.assertRaises(RuntimeError),
        ):
            wdb.flush_pending_file_operations()

    def test_catalogued_format_path_names_a_pathless_book(self):
        with WritableCalibreDB(self.db_path) as wdb:
            book = wdb.add_book("Pathless", ["Author"])
            wdb.conn.execute("UPDATE books SET path = '' WHERE id = ?", (book,))
            wdb.conn.execute(
                "INSERT INTO data (book, format, uncompressed_size, name) "
                "VALUES (?, 'EPUB', 2, 'stem')",
                (book,),
            )
            wdb.conn.commit()
            with self.assertRaises(ValueError) as caught:
                wdb.catalogued_format_path(book, "EPUB")
            self.assertIn(f"Book {book} has no path", str(caught.exception))


class TestUnrecognizedOpfTags(unittest.TestCase):
    """Issue #257 (Rulibre prior art, Brandon's always-on option):
    parse_opf() reports every <metadata> child it did not consume, and
    restore_database()'s report aggregates them by name with the books
    carrying them."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.lib = lib
        self.db_path = os.path.join(lib, "metadata.db")

    def test_clean_opf_reports_nothing(self):
        from cquarry.opf import metadata_to_opf, parse_opf

        parsed = parse_opf(
            metadata_to_opf({"id": 1, "title": "T", "authors": ["A"], "tags": ["x"]})
        )
        self.assertEqual(parsed["unrecognized"], [])

    def test_supported_calibre_meta_and_unknown_property(self):
        from cquarry.opf import metadata_to_opf, parse_opf

        xml = metadata_to_opf(
            {
                "id": 1,
                "title": "Book",
                "authors": ["Alice"],
                "custom_columns": {"#score": {"value": 3}},
            },
            custom_column_defs={"#score": {"label": "score", "datatype": "int"}},
            link_maps={"authors": {"Alice": "https://example.com/author"}},
            user_categories={"Favorites": [["Alice", "authors"]]},
            annotations=[{"format": "EPUB", "user": "local"}],
        )
        self.assertEqual(parse_opf(xml)["unrecognized"], [])
        extra = (
            '<meta name="calibre:publication_type" content="book"/>'
            '<meta property="dcterms:modified">2026-12-25</meta>'
            '<meta name="calibre:future_unknown_field" content="value"/>'
        )
        parsed = parse_opf(xml.replace("</metadata>", extra + "</metadata>"))
        self.assertEqual(
            parsed["unrecognized"],
            [
                "meta:calibre:future_unknown_field",
                "meta:calibre:publication_type",
                "meta:dcterms:modified",
            ],
        )

    def test_publisher_links_survive_opf_apply_and_recovery(self):
        from cquarry.write import restore_database

        link = "https://example.com/publisher"
        with WritableCalibreDB(self.db_path) as wdb:
            book = wdb.add_book("Book", ["Alice"], publisher="Press")
            wdb.set_link_map("publishers", {"Press": link})
            wdb.backup_metadata(book_ids=[book])
            xml = (Path(wdb.book_dir_path(book)) / "metadata.opf").read_text(
                encoding="utf-8"
            )
            self.assertIn("&quot;publisher&quot;", xml)
            for spelling in ("publisher", "publishers"):
                wdb.set_link_map("publishers", {"Press": None})
                wdb.set_metadata_from_opf(
                    book,
                    xml.replace("&quot;publisher&quot;", f"&quot;{spelling}&quot;"),
                )
                self.assertEqual(
                    wdb._opf_reader().get_all_link_maps_for_book(book)["publisher"],
                    {"Press": link},
                )
        restore_database(self.lib)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                db.get_all_link_maps_for_book(book)["publisher"], {"Press": link}
            )

    def test_unknown_tags_surface_without_touching_standard_fields(self):
        from cquarry.opf import parse_opf

        xml = (
            "<?xml version='1.0' encoding='utf-8'?>"
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"'
            ' unique-identifier="uuid_id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"'
            ' xmlns:opf="http://www.idpf.org/2007/opf">'
            "<dc:title>T</dc:title>"
            '<dc:creator opf:role="aut">A</dc:creator>'
            '<dc:contributor opf:role="edt">Ed</dc:contributor>'
            '<meta name="plugin:custom-thing" content="{}"/>'
            '<meta name="calibre:timestamp" content="2024-01-01"/>'
            "<weird-element/>"
            "</metadata></package>"
        )
        parsed = parse_opf(xml)
        self.assertEqual(
            parsed["unrecognized"],
            ["dc:contributor", "meta:plugin:custom-thing", "weird-element"],
        )
        self.assertEqual(parsed["title"], "T")
        self.assertEqual(parsed["authors"], ["A"])
        self.assertEqual(parsed["timestamp"], "2024-01-01")

    def test_non_author_creator_roles_surface(self):
        # The author filter silently drops editors and translators; the
        # scan flags the role so the loss is visible (issue #257 review
        # fix: a bare dc:creator continue used to skip them).
        from cquarry.opf import parse_opf

        xml = (
            "<?xml version='1.0' encoding='utf-8'?>"
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0"'
            ' unique-identifier="uuid_id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"'
            ' xmlns:opf="http://www.idpf.org/2007/opf">'
            "<dc:title>T</dc:title>"
            '<dc:creator opf:role="aut">A</dc:creator>'
            '<dc:creator opf:role="edt">Ed</dc:creator>'
            "</metadata></package>"
        )
        parsed = parse_opf(xml)
        self.assertEqual(parsed["unrecognized"], ["dc:creator (role=edt)"])
        self.assertEqual(parsed["authors"], ["A"])

    def test_restore_report_aggregates_by_name(self):
        from cquarry.write import WritableCalibreDB, restore_database

        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_book("Book", ["Alice"])
            wdb.backup_metadata(book_ids=[1])
        sidecar = Path(self.lib, "Alice", "Book (1)", "metadata.opf")
        text = sidecar.read_text(encoding="utf-8").replace(
            "</metadata>",
            '<meta name="plugin:custom-thing" content="{}"/>'
            '<meta name="calibre:publication_type" content="book"/>'
            "<dc:contributor>Ed</dc:contributor></metadata>",
        )
        sidecar.write_text(text, encoding="utf-8")
        os.unlink(self.db_path)
        report = restore_database(self.lib, dry_run=True)
        self.assertEqual(
            report["unrecognized_meta"],
            {
                "dc:contributor": [1],
                "meta:plugin:custom-thing": [1],
                "meta:calibre:publication_type": [1],
            },
        )


class TestRemovalsAndPerfCaches(unittest.TestCase):
    """Issues #240/#260: the accidental helpers.deprecated export is gone
    and the dead _trash_root is deleted; the backup/composite/search
    perf fixes actually collapse their redundant work."""

    def test_deprecated_export_removed(self):
        import cquarry.helpers

        self.assertNotIn("deprecated", cquarry.helpers.__all__)

    def test_trash_root_helper_removed(self):
        from cquarry._write_trash import _TrashMixin

        self.assertFalse(hasattr(_TrashMixin, "_trash_root"))

    def test_backup_metadata_hydrates_once(self):
        from cquarry._write_opf import _OpfWritesMixin

        with WritableCalibreDB(self.db_path) as wdb:
            for n in range(3):
                wdb.add_book(f"Book {n}", ["Author"])
            calls = []
            original = _OpfWritesMixin._opf_reader

            def counting(self):
                calls.append(1)
                return original(self)

            _OpfWritesMixin._opf_reader = counting
            try:
                wdb.backup_metadata(all_books=True)
            finally:
                _OpfWritesMixin._opf_reader = original
        self.assertEqual(len(calls), 1)

    def test_composite_row_reuses_the_single_memo(self):
        from unittest.mock import patch

        with CalibreDB(self.db_path) as db:
            db.refresh()
            with patch.object(
                CalibreDB, "get_book", autospec=True, side_effect=CalibreDB.get_book
            ) as spy:
                db._composite_row(1)
                db._composite_row(1)
            self.assertEqual(spy.call_count, 1)

    def test_composite_row_uses_hydrated_bulk_cache(self):
        from unittest.mock import patch

        with CalibreDB(self.db_path) as db:
            db.get_all_books()  # hydrates _books_cache
            with patch.object(
                CalibreDB, "get_book", autospec=True, side_effect=CalibreDB.get_book
            ) as spy:
                row = db._composite_row(1)
            self.assertEqual(spy.call_count, 0)
            self.assertIsNotNone(row)

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        with WritableCalibreDB(self.db_path) as wdb:
            self.one = wdb.add_book("First", ["Alice"])
            self.two = wdb.add_book("Second", ["Bob"])


class TestCatalogueNumericGuards(unittest.TestCase):
    def test_boolean_numeric_inputs_and_missing_identifier_book_are_refused(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = create_library(root / "Library")
        with WritableCalibreDB(path) as wdb:
            book = wdb.add_book("Known", ["Alice"], series="Story", series_index=5)
            wdb.create_custom_column("saga", "Saga", "series")
            wdb.set_custom_column(book, "#saga", "Epic", series_index=8)
            for name, args, kwargs in (
                ("set_rating", (book, True), {}),
                ("set_series", (book, "Story", True), {}),
                ("set_series_index", (book, False), {}),
                ("set_custom_series_index", (book, "#saga", True), {}),
                ("set_custom_column", (book, "#saga", "Epic"), {"series_index": True}),
                ("set_pages", (book, True), {}),
                ("set_pages", (book, 1), {"algorithm": True}),
                ("set_pages", (book, 1), {"format_size": True}),
                ("add_format", (book, "EPUB", "stem", True), {}),
                ("set_format", (book, "EPUB", "stem", True), {}),
                ("add_book", ("Another", ["Alice"]), {"rating": True}),
                (
                    "add_book",
                    ("Another", ["Alice"]),
                    {"series": "Story", "series_index": True, "dry_run": True},
                ),
                ("expire_trash", (True,), {}),
            ):
                with (
                    self.subTest(name=name, kwargs=kwargs),
                    self.assertRaises(TypeError),
                ):
                    getattr(wdb, name)(*args, **kwargs)
            for age in (float("nan"), float("inf")):
                with self.assertRaisesRegex(ValueError, "finite"):
                    wdb.expire_trash(age)
            with self.assertRaisesRegex(
                ValueError, "requires a nonempty custom series"
            ):
                wdb.set_custom_column(book, "#saga", "   ", series_index=2.0)
            with self.assertRaisesRegex(ValueError, "not found"):
                wdb.set_identifiers(9999, {})
            self.assertEqual(wdb.set_identifiers(book, {}), 0)
        with CalibreDB(path) as db:
            self.assertEqual(db.field(book, "#saga_index"), 8.0)
            self.assertEqual(db.get_book(book)["series_index"], 5.0)


class TestOpfNullCustom384(unittest.TestCase):
    """Issue #384: a sparse OPF's null custom-column slots must not wipe
    the destination book's populated values."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")

    def test_null_custom_slot_preserves_destination_value(self):
        with WritableCalibreDB(self.db_path) as wdb:
            donor = wdb.add_book("Donor", ["A"])
            target = wdb.add_book("Target", ["B"])
            wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.set_custom_column(target, "shelf", "Top")
        with CalibreDB(self.db_path) as db:
            # book_to_opf() emits every library custom column, with a
            # null #value# for the donor's unset slot.
            sparse = db.book_to_opf(donor)
        self.assertIn("&quot;#value#&quot;: null", sparse)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_metadata_from_opf(target, sparse)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(target, "#shelf"), "Top")

    def test_explicit_custom_value_still_applies(self):
        with WritableCalibreDB(self.db_path) as wdb:
            donor = wdb.add_book("Donor", ["A"])
            target = wdb.add_book("Target", ["B"])
            wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.set_custom_column(donor, "shelf", "Kept")
        with CalibreDB(self.db_path) as db:
            populated = db.book_to_opf(donor)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.set_metadata_from_opf(target, populated)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(target, "#shelf"), "Kept")
