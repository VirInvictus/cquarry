"""Merging books: annotations (issue #513)."""

import json
import os
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB, create_library


def _bookmark(title, pos="", month=1, **extra):
    found = {
        "type": "bookmark",
        "title": title,
        "timestamp": f"2026-{month:02}-01T00:00:00+00:00",
    }
    return found | ({"pos": pos, "pos_type": "epubcfi"} if pos else {}) | extra


def _removed(title, month=1):
    return _bookmark(title, month=month, removed=True)


def _highlight(uuid, text="", month=1, **extra):
    return {
        "type": "highlight",
        "uuid": uuid,
        "timestamp": f"2026-{month:02}-01T00:00:00+00:00",
        "highlighted_text": text,
    } | extra


class _MergeCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.library = os.path.join(self.temp_dir, "library")
        self.db_path = create_library(self.library)

    def _source(self, name, data):
        path = os.path.join(self.temp_dir, name)
        Path(path).write_bytes(data)
        return path

    def _wdb(self):
        return closing(WritableCalibreDB(self.db_path))

    def _book(self, title, **formats):
        with self._wdb() as wdb:
            book_id = wdb.add_book(title, ["Ann Author"])
            for fmt, data in formats.items():
                wdb.add_format_file(book_id, fmt, self._source(f"{title}.{fmt}", data))
        return book_id

    def _annotate(
        self, book_id, *annotations, fmt="EPUB", user_type="local", user="viewer"
    ):
        """Store payloads exactly as given, as Calibre's viewer does."""
        with self._wdb() as wdb, wdb.batch():
            wdb._merge_annotation_rows(book_id, fmt, user_type, user, list(annotations))

    def _raw_annotation(self, book_id, kind, identity, data, fmt="EPUB"):
        with self._wdb() as wdb, wdb.batch():
            wdb.conn.execute(
                "INSERT INTO annotations (book, format, user_type, user, timestamp, "
                "annot_id, annot_type, annot_data) VALUES (?, ?, 'local', 'viewer', 1, ?, ?, ?)",
                (book_id, fmt, identity, kind, data),
            )

    def _payloads(self, book_id, *, fmt="EPUB", user="viewer"):
        with CalibreDB(self.db_path) as db:
            return [
                row["annot_data"]
                for row in db.get_annotations(book_id)
                if row["format"] == fmt and row["user"] == user
            ]

    def _places(self, book_id, **scope):
        return {
            a["title"]: a.get("pos")
            for a in self._payloads(book_id, **scope)
            if a["type"] == "bookmark" and not a.get("removed")
        }

    def _merge(self, dest_id, *src_ids, **options):
        with self._wdb() as wdb:
            return wdb.merge_book_annotations(dest_id, src_ids, **options)

    def _snapshot(self):
        """Every row of every user table and every library file."""
        with self._wdb() as wdb:
            rows = list(wdb.conn.iterdump())
        files = {
            os.path.relpath(path, self.library): path.read_bytes()
            for path in Path(self.library).rglob("*")
            if path.is_file() and not path.name.startswith("metadata.db")
        }
        return rows, files


class TestMergeBookAnnotations(_MergeCase):
    def test_only_identical_files_carry(self):
        # Calibre's test_merging_annotations_within_library.
        books = [
            self._book(f"B{n}", EPUB=b"same file", PDF=b"edition %d" % n)
            for n in (1, 2, 3)
        ]
        for n, book_id in enumerate(books, 1):
            for fmt in ("EPUB", "PDF"):
                self._annotate(book_id, _bookmark(str(n)), fmt=fmt)
        report = self._merge(books[0], *books[1:])
        self.assertEqual(set(self._places(books[0])), {"1", "2", "3"})
        self.assertEqual(set(self._places(books[0], fmt="PDF")), {"1"})
        self.assertEqual(report["written"], 2)
        self.assertEqual(
            [
                (e["book"], e["format"], e["reason"], e["bookmarks"], e["highlights"])
                for e in report["uncarried"]
            ],
            [(book, "PDF", "file_differs", 1, 0) for book in books[1:]],
        )
        # The sources keep theirs.
        self.assertEqual(set(self._places(books[1])), {"2"})

    def test_bookmarks_never_replace_or_delete_another(self):
        # Calibre's test_merging_bookmarks_within_library.
        one, two, three = (self._book(f"B{n}", EPUB=b"same") for n in (1, 2, 3))
        self._annotate(
            one,
            _bookmark("collides", "a"),
            _bookmark("deleted in source", "a"),
            _removed("deleted later", month=3),
            _removed("deleted earlier"),
        )
        self._annotate(
            two,
            _bookmark("collides", "b", 2),
            _bookmark("collides (2)", "c"),
            _removed("deleted in source", month=2),
            _bookmark("deleted later", "b", 2),
            _bookmark("deleted earlier", "b", 2),
        )
        # Already present, under the original and under the new title.
        self._annotate(
            three, _bookmark("collides", "b"), _bookmark("collides (2)", "c")
        )
        report = self._merge(one, two, three)
        self.assertEqual(
            self._places(one),
            {
                "collides": "a",
                "collides (2)": "c",
                "collides (3)": "b",
                "deleted in source": "a",
                "deleted later (2)": "b",
                "deleted earlier": "b",
            },
        )
        self.assertEqual(
            report["carried"][0]["renamed"],
            {"collides": "collides (3)", "deleted later": "deleted later (2)"},
        )
        self.assertEqual(
            (report["carried"][1]["written"], report["carried"][1]["unchanged"]), (0, 2)
        )

    def test_merging_again_changes_nothing(self):
        # Calibre's test_automerge_bookmarks_with_the_same_title.
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        self._annotate(one, _bookmark("one", "a"))
        self._annotate(two, _bookmark("one", "b", 2), _highlight("h1", "Text"))
        self.assertEqual(self._merge(one, two)["written"], 2)
        before = self._snapshot()
        self.assertEqual(self._merge(one, two)["written"], 0)
        self.assertEqual(self._snapshot(), before)

    def test_newest_highlight_wins_with_deletions(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        self._annotate(
            one,
            _highlight("older", "Mine"),
            _highlight("newer", "Mine", 3),
            _highlight("deleted there", "Mine"),
        )
        self._annotate(
            two,
            _highlight("older", "Theirs", 2, notes="N", custom={"kept": [1]}),
            _highlight("newer", "Theirs", 2),
            _highlight("deleted there", month=2, removed=True),
        )
        self._merge(one, two)
        found = {a["uuid"]: a for a in self._payloads(one)}
        # Fields this library does not know survive the copy.
        self.assertEqual(
            found["older"],
            _highlight("older", "Theirs", 2, notes="N", custom={"kept": [1]}),
        )
        self.assertEqual(found["newer"]["highlighted_text"], "Mine")
        self.assertTrue(found["deleted there"]["removed"])
        with CalibreDB(self.db_path) as db:
            self.assertEqual(
                [r["book"] for r in db.search_annotations("Theirs", book_ids=[one])],
                [one],
            )
            self.assertIn(one, db.get_annotations_dirtied_books())

    def test_each_reader_merges_with_their_own(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        self._annotate(one, _bookmark("x", "a"), user_type="web", user="Jo")
        self._annotate(two, _bookmark("x", "b"), user_type="web", user="Sam")
        self._annotate(two, _bookmark("x", "c"))
        self._merge(one, two)
        for user, place in (("Jo", "a"), ("Sam", "b"), ("viewer", "c")):
            self.assertEqual(self._places(one, user=user), {"x": place})

    def test_reasons_for_what_stays_behind(self):
        one = self._book("One", EPUB=b"same", PDF=b"x")
        two = self._book("Two", EPUB=b"same", PDF=b"x", MOBI=b"m")
        self._annotate(two, _highlight("h"), _bookmark("b", "a"), fmt="MOBI")
        # Only deletion markers: nothing live is lost, so nothing is reported.
        self._annotate(two, _highlight("gone", removed=True), fmt="MOBI", user="other")
        self._annotate(two, _highlight("p"), fmt="PDF")
        self._raw_annotation(two, "highlight", "bad", "{not json")
        self._raw_annotation(
            two,
            "highlight",
            "untimed",
            json.dumps({"type": "highlight", "uuid": "untimed"}),
        )
        self._raw_annotation(
            two, "last-read", "last-read", json.dumps({"type": "last-read"})
        )
        with CalibreDB(self.db_path) as db:
            os.unlink(db.get_formats(one)["PDF"]["path"])
        report = self._merge(one, two)
        self.assertEqual(report["written"], 0)
        self.assertEqual(
            {
                e["format"]: (
                    e["reason"],
                    e.get("highlights"),
                    e.get("bookmarks"),
                    e.get("count"),
                )
                for e in report["uncarried"]
            },
            {
                "MOBI": ("no_format", 1, 1, None),
                "PDF": ("file_missing", 1, 0, None),
                "EPUB": ("unreadable", None, None, 2),
            },
        )
        self.assertEqual(len(report["uncarried"]), 3)

    def test_an_unreadable_stored_bookmark_keeps_its_title(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        self._raw_annotation(one, "bookmark", "x", "{not json")
        self._annotate(two, _bookmark("x"))
        self.assertEqual(self._merge(one, two)["carried"][0]["renamed"], {"x": "x (2)"})

    def test_format_added_in_the_same_batch(self):
        one, two = self._book("One"), self._book("Two", EPUB=b"same")
        self._annotate(two, _highlight("h", "Kept"))
        with CalibreDB(self.db_path) as db:
            source = db.get_formats(two)["EPUB"]["path"]
        with self._wdb() as wdb, wdb.batch():
            wdb.add_format_file(one, "EPUB", source)
            self.assertEqual(wdb.merge_book_annotations(one, [two])["written"], 1)
            wdb.remove_book(two, delete_files="trash")
        self.assertEqual([a["uuid"] for a in self._payloads(one)], ["h"])

    def test_a_replaced_format_compares_with_its_replacement(self):
        one, two = self._book("One", EPUB=b"old"), self._book("Two", EPUB=b"same")
        self._annotate(two, _highlight("h"))
        with self._wdb() as wdb, wdb.batch():
            wdb.replace_format_file(one, "EPUB", self._source("new", b"same"))
            self.assertEqual(wdb.merge_book_annotations(one, [two])["uncarried"], [])

    def test_refuses_after_a_queued_move(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        for moved in (one, two):
            with (
                self.subTest(moved=moved),
                self._wdb() as wdb,
                self.assertRaisesRegex(ValueError, "separate batch"),
                wdb.batch(),
            ):
                wdb.update_title(moved, "Renamed")
                wdb.merge_book_annotations(one, [two])

    def test_dry_run_reports_the_same_and_writes_nothing(self):
        one = self._book("One", EPUB=b"same")
        two = self._book("Two", EPUB=b"same", PDF=b"x")
        self._annotate(one, _bookmark("x", "a"))
        self._annotate(two, _bookmark("x", "b"), _highlight("h"))
        self._annotate(two, _highlight("p"), fmt="PDF")
        before = self._snapshot()
        planned = self._merge(one, two, dry_run=True)
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(self._merge(one, two), planned)

    def test_failed_batch_changes_nothing(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        self._annotate(two, _highlight("h"))
        before = self._snapshot()
        with (
            self._wdb() as wdb,
            self.assertRaisesRegex(RuntimeError, "abort"),
            wdb.batch(),
        ):
            wdb.merge_book_annotations(one, [two])
            wdb.remove_book(two, delete_files="trash")
            raise RuntimeError("abort")
        self.assertEqual(self._snapshot(), before)

    def test_rejects_bad_books(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        for sources in ([], [one], [two, one], [99]):
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                self._merge(one, *sources)
        with self.assertRaises(ValueError):
            self._merge(99, two)
        with self.assertRaises(TypeError):
            self._merge(two, True)


if __name__ == "__main__":
    unittest.main()
