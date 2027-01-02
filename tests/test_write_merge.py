"""Merging books and their annotations (issue #513)."""

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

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
        """Every row of every user table, and every file but cquarry's own
        journal and staging leftovers."""
        with self._wdb() as wdb:
            rows = list(wdb.conn.iterdump())
        files = {
            os.path.relpath(path, self.library): path.read_bytes()
            for path in Path(self.library).rglob("*")
            if path.is_file()
            and not path.name.startswith("metadata.db")
            and not path.parent.name.startswith(".cquarry-")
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

    def test_malformed_live_highlight_text_is_uncarried_by_both_merge_apis(self):
        # Use raw rows: public annotation import already validates text values.
        for api in ("merge_book_annotations", "merge_books"):
            with self.subTest(api=api):
                kept = self._book(f"{api} kept", EPUB=b"identical")
                source = self._book(f"{api} source", EPUB=b"identical")
                missing = _highlight("missing")
                del missing["highlighted_text"]
                valid = [
                    missing,
                    _highlight("empty", "", notes=""),
                    _highlight(
                        "text", "Cafe\u0301", notes="note", extra={"kept": True}
                    ),
                    _highlight("deleted", None, removed=True, notes=["old notes"]),
                    _bookmark("bookmark"),
                ]
                malformed = []
                for i, value in enumerate(
                    (None, 0, False, [], {}, 7, ["bad"], {"key": 1})
                ):
                    malformed.extend(
                        (
                            _highlight(f"bad-text-{i}", value),
                            _highlight(f"bad-notes-{i}", "text", notes=value),
                        )
                    )
                for payload in valid + malformed:
                    kind = payload["type"]
                    identity = payload["uuid" if kind == "highlight" else "title"]
                    self._raw_annotation(source, kind, identity, json.dumps(payload))

                before = self._snapshot()
                unreadable = {
                    "book": source,
                    "format": "EPUB",
                    "user_type": "local",
                    "user": "viewer",
                    "reason": "unreadable",
                    "count": len(malformed),
                }
                with self._wdb() as wdb:
                    merge = getattr(wdb, api)
                    if api == "merge_books":
                        # The default cannot remove a source containing unreadable
                        # rows. An explicitly kept source can carry usable rows.
                        refused = merge(kept, [source], dry_run=True)
                        self.assertEqual(
                            refused["annotations"]["uncarried"], [unreadable]
                        )
                        self.assertEqual(
                            refused["problems"],
                            [
                                {
                                    "book": source,
                                    "kind": "annotations",
                                    "name": "EPUB",
                                    "reason": "unreadable",
                                }
                            ],
                        )
                        with self.assertRaisesRegex(ValueError, "unreadable"):
                            merge(kept, [source])
                        options = {"sources": "keep"}
                    else:
                        options = {}
                    planned = merge(kept, [source], dry_run=True, **options)
                    self.assertEqual(self._snapshot(), before)
                    annotations = (
                        planned["annotations"] if api == "merge_books" else planned
                    )
                    self.assertEqual(annotations["written"], len(valid))
                    self.assertEqual(annotations["uncarried"], [unreadable])
                    self.assertEqual(merge(kept, [source], **options), planned)

                self.assertCountEqual(self._payloads(kept), valid)
                self.assertCountEqual(self._payloads(source), valid + malformed)
                if api == "merge_books":
                    # Only an explicit drop may remove the unreadable source.
                    with self._wdb() as wdb:
                        dropped = wdb.merge_books(
                            kept, [source], uncarried="drop", dry_run=True
                        )
                        self.assertEqual(
                            dropped["annotations"]["uncarried"], [unreadable]
                        )
                        self.assertEqual(dropped["problems"], [])
                        self.assertEqual(
                            dropped["warnings"],
                            [
                                {
                                    "book": source,
                                    "kind": "annotations",
                                    "name": "EPUB",
                                    "reason": "unreadable",
                                }
                            ],
                        )
                        self.assertEqual(
                            wdb.merge_books(kept, [source], uncarried="drop"), dropped
                        )
                    with CalibreDB(self.db_path) as db:
                        self.assertIsNone(db.get_book(source))
                with self._wdb() as wdb:
                    indexed = dict(
                        wdb.conn.execute(
                            "SELECT annot_id, searchable_text FROM annotations "
                            "WHERE book = ?",
                            (kept,),
                        )
                    )
                self.assertEqual(
                    indexed,
                    {
                        "missing": "",
                        "empty": "",
                        "text": "Café\n\x1f\nnote",
                        "deleted": "",
                        "bookmark": "bookmark",
                    },
                )

    def test_an_unreadable_stored_bookmark_keeps_its_title(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        self._raw_annotation(one, "bookmark", "x", "{not json")
        self._annotate(two, _bookmark("x"))
        self.assertEqual(self._merge(one, two)["carried"][0]["renamed"], {"x": "x (2)"})

    def _reads(self, dest, *sources):
        """The report, and the books whose annotations and formats were read."""
        with (
            self._wdb() as wdb,
            mock.patch.object(
                wdb, "_annotation_rows", wraps=wdb._annotation_rows
            ) as rows,
            mock.patch.object(wdb, "_format_files", wraps=wdb._format_files) as files,
        ):
            report = wdb.merge_book_annotations(dest, sources, dry_run=True)
        read = [[call.args[0] for call in m.call_args_list] for m in (rows, files)]
        return report, *read

    def test_the_kept_books_annotations_are_read_once(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        three = self._book("Three", EPUB=b"same")
        for user in range(4):
            self._annotate(one, _highlight("old"), user=f"reader {user}")
            self._annotate(two, _highlight("new"), user=f"reader {user}")
            self._annotate(three, _highlight("new", month=2), user=f"reader {user}")
        report, rows, files = self._reads(one, two, three)
        self.assertEqual((report["written"], len(report["carried"])), (8, 8))
        self.assertEqual(rows.count(one), 1)
        self.assertCountEqual(files, [one, two, three])

    def test_nothing_to_carry_reads_nothing_more(self):
        one, two = self._book("One", EPUB=b"kept"), self._book("Two", EPUB=b"other")
        bare = self._book("Bare", EPUB=b"kept")
        self._annotate(one, _highlight("old"))
        self._annotate(two, _highlight("new"))
        report, rows, files = self._reads(one, two, bare)
        self.assertEqual(report["uncarried"][0]["reason"], "file_differs")
        self.assertNotIn(one, rows)
        self.assertNotIn(bare, files)

    def test_another_readers_bad_row_does_not_stop_a_merge(self):
        one, two = self._book("One", EPUB=b"same"), self._book("Two", EPUB=b"same")
        self._annotate(one, _highlight("old"), user="someone else")
        self._annotate(two, _highlight("new"))
        with self._wdb() as wdb:
            wdb.conn.execute(
                "UPDATE annotations SET timestamp = 'x' WHERE book = ?", (one,)
            )
            wdb.conn.commit()
        self.assertEqual(self._merge(one, two)["written"], 1)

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


def _jpeg(name):
    return b"\xff\xd8\xff\xe0" + name.encode()


class _BookMergeCase(_MergeCase):
    def setUp(self):
        super().setUp()
        self.kept = self._book("Kept", EPUB=b"kept epub")
        self.other = self._book("Other", EPUB=b"other epub", PDF=b"other pdf")

    def _merge_books(self, *src_ids, dest=None, **options):
        with self._wdb() as wdb:
            return wdb.merge_books(
                dest or self.kept, src_ids or [self.other], **options
            )

    def _files(self, book_id):
        with CalibreDB(self.db_path) as db:
            folder = Path(self.library, db.get_book(book_id)["path"])
        return {
            path.relative_to(folder).as_posix(): path.read_bytes()
            for path in folder.rglob("*")
            if path.is_file() and path.name != "metadata.opf"
        }

    def _add_files(self, book_id, **files):
        """Write loose files into a book's folder; ``__`` stands for ``/``."""
        with self._wdb() as wdb:
            folder = Path(wdb.book_dir_path(book_id))
        for name, data in files.items():
            path = folder / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return folder

    def _rich(self):
        """Give the source something for every step of a merge."""
        self._add_files(self.other, data__notes=b"n", loose=b"l")
        with self._wdb() as wdb:
            wdb.set_cover(self.other, _jpeg("other"))
            wdb.add_tag(self.other, "Fiction")
            wdb.set_comments(self.other, "<p>Other</p>")
        self._annotate(self.other, _highlight("h"), fmt="PDF")


class TestMergeBooks(_BookMergeCase):
    def test_merges_everything_and_trashes_the_source(self):
        self._rich()
        report = self._merge_books()
        self.assertEqual(
            self._files(self.kept),
            {
                "Kept - Ann Author.epub": b"kept epub",
                "Kept - Ann Author.pdf": b"other pdf",
                "cover.jpg": _jpeg("other"),
                "data/notes": b"n",
                "loose": b"l",
            },
        )
        with CalibreDB(self.db_path) as db:
            row = db.get_book(self.kept, include_comments=True)
            self.assertIsNone(db.get_book(self.other))
        self.assertEqual(
            (row["title"], row["tags"], row["comments"], row["has_cover"]),
            ("Kept", ["Fiction"], "<p>Other</p>", 1),
        )
        self.assertEqual(
            [a["uuid"] for a in self._payloads(self.kept, fmt="PDF")], ["h"]
        )
        self.assertTrue(Path(self.library, ".caltrash", "b", str(self.other)).is_dir())
        self.assertEqual(
            report["formats"],
            {
                "added": [{"book": self.other, "format": "PDF"}],
                "skipped": [
                    {
                        "book": self.other,
                        "format": "EPUB",
                        "reason": "kept_book_has_it",
                    }
                ],
            },
        )
        self.assertEqual(
            (report["cover"], report["removed"]), (self.other, [self.other])
        )
        self.assertEqual((report["problems"], report["warnings"]), ([], []))

    def test_extra_files_follow_upstream_conflict_names(self):
        # Calibre's test_merging_extra_files.
        third = self._book("Third")
        self._add_files(self.kept, one=b"1:one", sub__one=b"1:sub/one")
        self._add_files(
            self.other, one=b"2:one", sub__one=b"2:sub/one", two__two=b"2:two/two"
        )
        self._add_files(third, one=b"3:one", sub__one=b"3:sub/one", three=b"3:three")
        self._merge_books(self.other, third)
        self.assertEqual(
            {k: v.decode() for k, v in self._files(self.kept).items() if b":" in v},
            {
                "one": "1:one",
                "sub/one": "1:sub/one",
                "merge conflict/one": "2:one",
                "sub/merge conflict/one": "2:sub/one",
                "two/two": "2:two/two",
                "three": "3:three",
                "merge conflict 1/one": "3:one",
                "sub/merge conflict 1/one": "3:sub/one",
            },
        )

    def test_a_file_in_the_place_of_a_folder(self):
        self._add_files(self.kept, notes=b"a file", x__y=b"a folder")
        self._add_files(self.other, notes__a=b"1", x=b"2")
        self._merge_books()
        files = self._files(self.kept)
        self.assertEqual(files["merge conflict/notes/a"], b"1")
        self.assertEqual(files["merge conflict/x"], b"2")

    def test_kept_book_wins_and_gaps_are_filled(self):
        third = self._book("Third")
        with self._wdb() as wdb:
            wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.create_custom_column("marks", "Marks", "text", is_multiple=True)
            wdb.create_custom_column("saga", "Saga", "series")
            wdb.create_custom_column("read", "Read", "bool")
            wdb.set_tags(self.kept, ["SF"])
            wdb.set_tags(self.other, ["SF", "Art"])
            wdb.set_comments(self.kept, "<p>A</p>")
            wdb.set_comments(self.other, "<p>B</p>")
            wdb.set_comments(third, "<p>A</p>")
            wdb.set_identifier(self.kept, "isbn", "1")
            wdb.set_identifier(self.other, "isbn", "2")
            wdb.set_identifier(self.other, "goodreads", "3")
            wdb.set_series(self.other, "Saga", 4)
            wdb.set_series(third, "Later", 9)
            wdb.set_rating(third, 4.5)
            wdb.set_custom_column(self.kept, "#shelf", "Mine")
            wdb.set_custom_column(self.other, "#shelf", "Theirs")
            wdb.set_custom_column(self.kept, "#marks", ["a"])
            wdb.set_custom_column(self.other, "#marks", ["a", "b"])
            wdb.set_custom_column(third, "#saga", "Cycle", series_index=2.5)
            wdb.set_custom_column(self.other, "#read", False)
        report = self._merge_books(self.other, third)
        with CalibreDB(self.db_path) as db:
            row = db.get_book(self.kept, include_comments=True)
            found = {
                label: db.field(self.kept, label)
                for label in ("#shelf", "#marks", "#saga", "#saga_index", "#read")
            }
        self.assertEqual(sorted(row["tags"]), ["Art", "SF"])
        self.assertEqual(row["comments"], "<p>A</p>\n\n<p>B</p>")
        self.assertEqual(row["identifiers"], {"isbn": "1", "goodreads": "3"})
        self.assertEqual(
            (row["series"], row["series_index"], row["rating"]), ("Saga", 4.0, 9)
        )
        self.assertEqual(
            found,
            {
                "#shelf": "Mine",
                "#marks": ["a", "b"],
                "#saga": "Cycle",
                "#saga_index": 2.5,
                "#read": 0,
            },
        )
        self.assertEqual(report["fields"]["#saga"], {"old": None, "new": "Cycle"})
        self.assertNotIn("#shelf", report["fields"])

    def test_unknown_title_and_authors_take_the_sources_with_sort_keys(self):
        with self._wdb() as wdb:
            unknown = wdb.add_book("Unknown", ["Unknown"])
            wdb.set_title_sort(self.other, "By Hand")
            wdb.set_author_sort(self.other, "Hand, By")
        self._add_files(self.other, data__notes=b"n")
        self._merge_books(dest=unknown)
        with CalibreDB(self.db_path) as db:
            row = db.get_book(unknown)
        self.assertEqual(
            (row["title"], row["title_sort"], row["authors"], row["author_sort"]),
            ("Other", "By Hand", ["Ann Author"], "Hand, By"),
        )
        # The folder moved with what the merge had just put in it.
        self.assertEqual(row["path"], f"Ann Author/Other ({unknown})")
        self.assertEqual(
            self._files(unknown),
            {
                "Other - Ann Author.epub": b"other epub",
                "Other - Ann Author.pdf": b"other pdf",
                "data/notes": b"n",
            },
        )

    def test_a_loose_file_never_takes_a_renamed_formats_place(self):
        # The title fill renames the kept MOBI to the loose file's name.
        with self._wdb() as wdb:
            unknown = wdb.add_book("Unknown", ["Unknown"])
            wdb.add_format_file(unknown, "MOBI", self._source("m", b"kept mobi"))
        for name in ("Other - Ann Author.mobi", "other - ann author.MOBI"):
            self._add_files(self.other, **{name: name.encode()})
        self._merge_books(dest=unknown)
        files = self._files(unknown)
        self.assertEqual(files["Other - Ann Author.mobi"], b"kept mobi")
        self.assertLessEqual(
            {b"Other - Ann Author.mobi", b"other - ann author.MOBI"},
            set(files.values()),
        )

    def _store_identifiers(self, book_id, **identifiers):
        """Store identifier types verbatim, as a damaged library may."""
        with self._wdb() as wdb, wdb.batch():
            wdb.conn.executemany(
                "INSERT INTO identifiers (book, type, val) VALUES (?, ?, ?)",
                [(book_id, kind, value) for kind, value in identifiers.items()],
            )

    def test_identifier_types_match_in_any_case(self):
        third = self._book("Third")
        self._store_identifiers(self.kept, isbn="kept", ASIN="kept")
        self._store_identifiers(self.other, ISBN="other", asin="other", DOI="10.1/a,b")
        self._store_identifiers(third, doi="third", Goodreads="third")
        expected = {
            "isbn": "kept",
            "ASIN": "kept",
            "doi": "10.1/a|b",
            "goodreads": "third",
        }
        planned = self._merge_books(self.other, third, dry_run=True)
        self.assertEqual(planned["fields"]["identifiers"]["new"], expected)
        self.assertEqual(self._merge_books(self.other, third), planned)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_identifiers(self.kept), expected)

    def test_a_conflicting_identifier_alone_is_no_change(self):
        self._store_identifiers(self.kept, isbn="kept")
        self._store_identifiers(self.other, ISBN="other")
        self.assertNotIn("identifiers", self._merge_books()["fields"])
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_identifiers(self.kept), {"isbn": "kept"})

    def test_whitespace_names_match_the_preview(self):
        with self._wdb() as wdb:
            unknown = wdb.add_book("Unknown", ["Unknown"])
            source = wdb.add_book("Blank", ["Real Author"])
            wdb.conn.execute(
                "UPDATE books SET title = ' ', author_sort = '' WHERE id = ?", (source,)
            )
            wdb.conn.execute("UPDATE authors SET sort = ' ' WHERE name = 'Real Author'")
            wdb.conn.commit()
        planned = self._merge_books(source, dest=unknown, dry_run=True)
        self.assertNotIn("title", planned["fields"])
        self.assertEqual(planned["fields"]["author_sort"]["new"], "Real Author")
        self.assertEqual(self._merge_books(source, dest=unknown), planned)

    def test_blank_sort_keys_are_worked_out(self):
        for blank in ("", "  ", None):
            with self.subTest(blank=blank):
                with self._wdb() as wdb:
                    unknown = wdb.add_book("Unknown", ["Unknown"])
                    source = wdb.add_book("The Real Title", ["Real Author"])
                    wdb.conn.execute(
                        "UPDATE books SET sort = ?, author_sort = ? WHERE id = ?",
                        (blank, blank, source),
                    )
                    wdb.conn.commit()
                planned = self._merge_books(source, dest=unknown, dry_run=True)
                self.assertEqual(planned["problems"], [])
                self.assertEqual(self._merge_books(source, dest=unknown), planned)
                with CalibreDB(self.db_path) as db:
                    book = db.get_book(unknown)
                self.assertEqual(
                    (book["title_sort"], book["author_sort"]),
                    ("Real Title, The", "Author, Real"),
                )
                self.assertEqual(
                    (
                        planned["fields"]["title_sort"]["new"],
                        planned["fields"]["author_sort"]["new"],
                    ),
                    (book["title_sort"], book["author_sort"]),
                )

    def test_dates_up_to_the_sentinel_count_as_missing(self):
        # Upstream's is_date_undefined, not only the two stored sentinels.
        with self._wdb() as wdb:
            wdb.set_pubdate(self.other, "2001-02-03")
        for stored, fills in (
            (None, True),
            ("0101-01-01T00:00:00+00:00", True),
            ("0100-06-01T00:00:00+00:00", True),
            ("0001-01-01T00:00:00+00:00", True),
            ("0101-01-02T00:00:00+00:00", False),
            ("1850-01-01T00:00:00+00:00", False),
        ):
            with self.subTest(stored=stored), self._wdb() as wdb:
                wdb.conn.execute(
                    "UPDATE books SET pubdate = ? WHERE id = ?", (stored, self.kept)
                )
                wdb.conn.commit()
                report = wdb.merge_books(self.kept, [self.other], dry_run=True)
                self.assertEqual("pubdate" in report["fields"], fills)

    def test_covers(self):
        third = self._book("Third")
        with self._wdb() as wdb:
            for book_id in (self.kept, self.other, third):
                wdb.set_cover(book_id, _jpeg(str(book_id)))
        self._add_files(self.kept, **{"data__cover-001.jpg": b"used"})
        options = {"sources": "keep", "save_alternate_covers": True}
        report = self._merge_books(self.other, third, dry_run=True, **options)
        self.assertEqual(
            (report["cover"], [(f["book"], f["written_as"]) for f in report["files"]]),
            (None, [(self.other, "data/cover-002.jpg"), (third, "data/cover-003.jpg")]),
        )
        self._merge_books(self.other, third, replace_cover=True, **options)
        files = self._files(self.kept)
        self.assertEqual(files["cover.jpg"], _jpeg(str(self.other)))
        self.assertEqual(files["data/cover-002.jpg"], _jpeg(str(self.kept)))
        self.assertEqual(files["data/cover-003.jpg"], _jpeg(str(third)))

    def test_blocked_alternate_cover_parent_refuses_without_changes(self):
        with self._wdb() as wdb:
            wdb.set_cover(self.kept, _jpeg("kept"))
            wdb.set_cover(self.other, _jpeg("other"))
        self._add_files(self.kept, data=b"loose data")
        before = self._snapshot()
        code = (
            "import json, sys\n"
            "from cquarry.write import WritableCalibreDB\n"
            "db, kept, other, mode, dry_run = sys.argv[1:]\n"
            "with WritableCalibreDB(db) as wdb:\n"
            "    try:\n"
            "        report = wdb.merge_books(int(kept), [int(other)], "
            "save_alternate_covers=True, sources=mode, uncarried='drop', "
            "dry_run=dry_run == 'True')\n"
            "        print(json.dumps(report))\n"
            "    except ValueError as error:\n"
            "        print(json.dumps({'error': str(error)}))\n"
        )
        source = str(Path(__file__).resolve().parents[1] / "src")
        for mode in ("trash", "keep"):
            for dry_run in (True, False):
                with self.subTest(mode=mode, dry_run=dry_run):
                    done = subprocess.run(
                        [
                            sys.executable,
                            "-c",
                            code,
                            self.db_path,
                            str(self.kept),
                            str(self.other),
                            mode,
                            str(dry_run),
                        ],
                        env=dict(os.environ, PYTHONPATH=source),
                        timeout=10,
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    report = json.loads(done.stdout)
                    if dry_run:
                        self.assertEqual(len(report["problems"]), 1)
                        self.assertEqual(report["problems"][0]["book"], self.kept)
                        self.assertEqual(report["problems"][0]["name"], "data")
                        self.assertIn(
                            "alternate cover", report["problems"][0]["reason"]
                        )
                    else:
                        self.assertIn("cannot hold alternate cover", report["error"])
                    self.assertEqual(self._snapshot(), before)
        self.assertEqual(self._merge_books(dry_run=True)["problems"], [])
        self.assertEqual(self._snapshot(), before)

    def test_original_formats_come_along(self):
        with self._wdb() as wdb:
            wdb.save_original_format(self.other, "PDF")
        self._merge_books()
        files = self._files(self.kept)
        self.assertEqual(files["Kept - Ann Author.original_pdf"], b"other pdf")
        with self._wdb() as wdb, self.assertRaises(ValueError):
            wdb.add_format_file(
                self.kept, "ORIGINAL_MOBI", self._source("x", b"x"), replace=False
            )

    def test_source_choices(self):
        self._rich()
        others = {"permanent": self.other, "keep": self._book("Extra", PDF=b"p")}
        self._add_files(others["keep"], data__more=b"m")
        before = self._files(others["keep"])
        for sources, book_id in others.items():
            report = self._merge_books(book_id, sources=sources)
            self.assertEqual(report["removed"], [] if sources == "keep" else [book_id])
        self.assertEqual(self._files(others["keep"]), before)
        # Kept sources still give up copies of their files, unlike Calibre.
        self.assertEqual(self._files(self.kept)["data/more"], b"m")
        self.assertFalse(Path(self.library, ".caltrash", "b").exists())
        self.assertFalse(
            Path(self.library, "Ann Author", f"Other ({self.other})").exists()
        )

    def test_without_metadata(self):
        self._rich()
        report = self._merge_books(metadata=False)
        self.assertEqual((report["fields"], report["cover"]), ({}, None))
        self.assertIn("data/notes", self._files(self.kept))
        self.assertEqual(len(self._payloads(self.kept, fmt="PDF")), 1)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_book(self.kept)["tags"], [])

    def test_dry_run_matches_the_merge_and_writes_nothing(self):
        self._rich()
        before = self._snapshot()
        planned = self._merge_books(dry_run=True)
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(self._merge_books(), planned)

    def test_rejects_bad_options(self):
        for options in (
            {"sources": "bin"},
            {"uncarried": "ignore"},
            {"metadata": False, "replace_cover": True},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self._merge_books(**options)
        with self.assertRaises(ValueError):
            self._merge_books(self.kept)


class TestMergeConflicts(_BookMergeCase):
    """Issue #557: the report lists single values a source loses."""

    def _conflicts(self, *src_ids, **options):
        planned = self._merge_books(*src_ids, dry_run=True, **options)["conflicts"]
        self.assertEqual(json.loads(json.dumps(planned)), planned)
        live = self._merge_books(*src_ids, **options)["conflicts"]
        self.assertEqual(live, planned)
        self.assertEqual(len({c["field"] for c in planned}), len(planned))
        return {c.pop("field"): c for c in planned}

    def test_builtin_values_that_lose_are_listed(self):
        with self._wdb() as wdb:
            for book, name, rating in ((self.kept, "K", 2), (self.other, "O", 4)):
                wdb.set_publisher(book, name)
                wdb.set_rating(book, rating)
                wdb.set_identifier(book, "isbn", name)
                wdb.set_tags(book, [name])
                wdb.set_comments(book, name)
            wdb.set_authors(self.other, ["Someone Else"])
            wdb.set_series(self.kept, "Saga", 1)
            wdb.set_series(self.other, "Cycle", 2)
            wdb.set_pubdate(self.kept, "2001-01-01")
            wdb.set_pubdate(self.other, "2002-02-02")
        with CalibreDB(self.db_path) as db:
            rows = {b: db.get_book(b) for b in (self.kept, self.other)}
        found = self._conflicts()
        self.assertEqual(
            set(found),
            {
                "title",
                "authors",
                "publisher",
                "rating",
                "series",
                "pubdate",
                "identifiers:isbn",
            },
        )
        for name in ("title", "authors", "publisher", "rating", "series", "pubdate"):
            with self.subTest(field=name):
                kept = rows[self.kept][name]
                lost = {"book": self.other, "value": rows[self.other][name]}
                if name == "series":
                    lost["index"] = 2.0
                self.assertEqual(
                    found[name], {"kept": kept, "chosen": kept, "incoming": [lost]}
                )

    def test_equal_and_empty_values_are_not_conflicts(self):
        with self._wdb() as wdb:
            wdb.update_title(self.other, "Kept")
            wdb.set_publisher(self.kept, "Only here")
            wdb.set_series(self.other, "Only there", 3)
            wdb.set_pubdate(self.kept, "2001-01-01 02:00:00+02:00")
            wdb.set_pubdate(self.other, "2001-01-01 00:00:00+00:00")
            wdb.set_identifier(self.kept, "isbn", "1")
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO identifiers (book, type, val) VALUES (?, 'ISBN', '1')",
                (self.other,),
            )
        self.assertEqual(self._conflicts(), {})

    def test_a_later_source_loses_to_an_earlier_one(self):
        third = self._book("Kept", MOBI=b"third")
        with self._wdb() as wdb:
            wdb.update_title(self.other, "Kept")
            wdb.set_publisher(self.other, "First")
            wdb.set_publisher(third, "Second")
        self.assertEqual(
            self._conflicts(self.other, third),
            {
                "publisher": {
                    "kept": None,
                    "chosen": "First",
                    "incoming": [{"book": third, "value": "Second"}],
                }
            },
        )

    def test_an_index_conflicts_only_within_one_series(self):
        with self._wdb() as wdb:
            wdb.update_title(self.other, "Kept")
            wdb.set_series(self.kept, "Saga", 1)
            wdb.set_series(self.other, "Saga", 2)
        self.assertEqual(
            self._conflicts(),
            {
                "series_index": {
                    "kept": 1.0,
                    "chosen": 1.0,
                    "incoming": [{"book": self.other, "value": 2.0}],
                }
            },
        )

    def test_a_filled_series_without_an_index_counts_as_the_first(self):
        # Issue #585: the merge writes 1 for a source index that is NULL.
        third = self._book("Kept", MOBI=b"third")
        with self._wdb() as wdb:
            wdb.update_title(self.other, "Kept")
            column = wdb.create_custom_column("saga", "Saga", "series")
            for book in (self.other, third):
                wdb.set_custom_column(book, "saga", "Cycle", series_index=1.0)
            wdb.conn.execute(
                f"UPDATE books_custom_column_{column}_link SET extra = NULL "
                "WHERE book = ?",
                (self.other,),
            )
            wdb.conn.commit()
        options = {"dry_run": True}
        report = self._merge_books(self.other, third, **options)
        self.assertEqual(report["conflicts"], [])
        with self._wdb() as wdb:
            wdb.set_custom_series_index(third, "saga", 2.0)
        self.assertEqual(
            self._conflicts(self.other, third),
            {
                "#saga_index": {
                    "kept": None,
                    "chosen": 1.0,
                    "incoming": [{"book": third, "value": 2.0}],
                }
            },
        )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.field(self.kept, "#saga_index"), 1.0)

    def test_an_unknown_source_title_fills_nothing(self):
        with self._wdb() as wdb:
            wdb.update_title(self.kept, "Unknown")
            wdb.update_title(self.other, "Unknown")
            wdb.set_title_sort(self.other, "Custom Sort")
        fields = self._merge_books()["fields"]
        self.assertNotIn("title", fields)
        self.assertNotIn("title_sort", fields)

    def test_custom_columns(self):
        with self._wdb() as wdb:
            wdb.update_title(self.other, "Kept")
            wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.create_custom_column("marks", "Marks", "text", is_multiple=True)
            wdb.create_custom_column("saga", "Saga", "series")
            wdb.create_custom_column("read", "Read", "bool")
            wdb.create_custom_column("count", "Count", "int")
            wdb.create_custom_column("note", "Note", "comments")
            wdb.create_custom_column("empty", "Empty", "text")
            for book, shelf, read, count in (
                (self.kept, "A", False, 0),
                (self.other, "B", True, 5),
            ):
                wdb.set_custom_column(book, "shelf", shelf)
                wdb.set_custom_column(book, "marks", [shelf])
                wdb.set_custom_column(book, "read", read)
                wdb.set_custom_column(book, "count", count)
                wdb.set_custom_column(book, "note", shelf)
                wdb.set_custom_column(book, "saga", "Cycle")
                wdb.set_custom_series_index(book, "saga", count + 1)
            wdb.set_custom_column(self.other, "empty", "filled")
        found = self._conflicts()
        self.assertEqual(
            {
                name: (c["chosen"], c["incoming"][0]["value"])
                for name, c in found.items()
            },
            {
                "#shelf": ("A", "B"),
                "#read": (False, True),
                "#count": (0, 5),
                "#saga_index": (1.0, 6.0),
            },
        )

    def test_dated_and_numeric_custom_columns(self):
        with self._wdb() as wdb:
            wdb.update_title(self.other, "Kept")
            column = wdb.create_custom_column("same", "Same", "datetime")
            wdb.create_custom_column("when", "When", "datetime")
            wdb.create_custom_column("cost", "Cost", "float")
            wdb.create_custom_column("mark", "Mark", "rating")
            for book, same, when, cost, mark in (
                (self.kept, "2020-01-01T00:00:00+00:00", "2020-01-01", 1.5, 2),
                (self.other, "2020-01-01T02:00:00+02:00", "2020-01-02", 2.5, 4),
            ):
                wdb.set_custom_column(book, "same", same)
                wdb.set_custom_column(book, "when", when)
                wdb.set_custom_column(book, "cost", cost)
                wdb.set_custom_column(book, "mark", mark)
            # As another tool may store it: an offset, or none at all.
            wdb.conn.execute(
                f"UPDATE custom_column_{column} SET value = ? WHERE book = ?",
                ("2020-01-01 02:00:00+02:00", self.other),
            )
            wdb.conn.commit()
        found = self._conflicts()
        self.assertEqual(found.keys(), {"#when", "#cost", "#mark"})
        self.assertEqual(
            [
                (found[n]["chosen"], found[n]["incoming"][0]["value"])
                for n in ("#cost", "#mark")
            ],
            [(1.5, 2.5), (2.0, 4.0)],
        )
        self.assertTrue(found["#when"]["incoming"][0]["value"].startswith("2020-01-02"))

    def test_a_blank_kept_title_that_wins_is_listed(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.create_function("title_sort", 1, lambda value: value)
            conn.create_function("uuid4", 0, lambda: "x")
            conn.execute("UPDATE books SET title = '  ' WHERE id = ?", (self.kept,))
        report = self._merge_books(dry_run=True)
        self.assertNotIn("title", report["fields"])
        (conflict,) = report["conflicts"]
        self.assertEqual((conflict["field"], conflict["kept"]), ("title", None))
        self.assertEqual(conflict["incoming"], [{"book": self.other, "value": "Other"}])

    def test_odd_rows_lose_nothing_silently(self):
        def identifier(book, kind, value):
            return (
                "INSERT INTO identifiers (book, type, val) VALUES (?, ?, ?)",
                (book, kind, value),
            )

        with self._wdb() as wdb:
            wdb.update_title(self.other, "Kept")
            wdb.set_authors(self.other, ["Unknown", "Jane Doe"])
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.create_function("title_sort", 1, lambda value: value)
            for statement in (
                identifier(self.kept, "isbn", ""),
                identifier(self.other, "isbn", "978"),
                identifier(self.other, "doi", "1"),
                identifier(self.other, "doi:", "2"),
            ):
                conn.execute(*statement)
            # No offset means UTC, so these two are the same date.
            for book, date in (
                (self.kept, "2001-01-01 00:00:00"),
                (self.other, "2001-01-01 00:00:00+00:00"),
            ):
                conn.execute("UPDATE books SET pubdate = ? WHERE id = ?", (date, book))
        found = self._conflicts()
        self.assertEqual(set(found), {"authors", "identifiers:isbn", "identifiers:doi"})
        self.assertEqual(
            found["authors"]["incoming"][0]["value"], ["Unknown", "Jane Doe"]
        )
        self.assertEqual(
            found["identifiers:isbn"],
            {
                "kept": None,
                "chosen": "",
                "incoming": [{"book": self.other, "value": "978"}],
            },
        )
        self.assertEqual(
            (
                found["identifiers:doi"]["chosen"],
                found["identifiers:doi"]["incoming"][0]["value"],
            ),
            ("1", "2"),
        )

    def test_no_metadata_means_no_conflicts(self):
        self.assertEqual(self._conflicts(metadata=False), {})


class TestMergeBooksRefusals(_BookMergeCase):
    def _refuses(self, text, *, droppable):
        """The merge writes nothing, and the same problem shows in a dry run."""
        before = self._snapshot()
        with self.assertRaisesRegex(ValueError, text):
            self._merge_books()
        report = self._merge_books(dry_run=True)
        self.assertEqual(len(report["problems"]), 1)
        self.assertRegex(report["problems"][0]["reason"], text)
        dropped = self._merge_books(dry_run=True, uncarried="drop")
        self.assertEqual(len(dropped["warnings"]), 1 if droppable else 0)
        self.assertEqual(len(dropped["problems"]), 0 if droppable else 1)
        self.assertEqual(self._snapshot(), before)

    def _refuses_unreadable_extra(self, operation, target, relpath, reason):
        before = self._snapshot()
        original = operation[0]
        real_call = operation[1]

        def denied(path, *args, **kwargs):
            if path == str(target):
                raise PermissionError(13, "Permission denied", path)
            return real_call(path, *args, **kwargs)

        for mode in ("keep", "trash", "permanent"):
            for uncarried in ("refuse", "drop"):
                with self.subTest(mode=mode, uncarried=uncarried):
                    options = {"sources": mode, "uncarried": uncarried}
                    with mock.patch(original, side_effect=denied):
                        report = self._merge_books(dry_run=True, **options)
                        self.assertEqual(len(report["problems"]), 1)
                        problem = report["problems"][0]
                        self.assertEqual(problem["book"], self.other)
                        self.assertEqual(problem["name"], relpath)
                        self.assertIn(reason, problem["reason"])
                        with self.assertRaisesRegex(ValueError, reason):
                            self._merge_books(**options)
                    self.assertEqual(self._snapshot(), before)

    def test_refuses_unreadable_extra_directory(self):
        folder = self._add_files(self.other, data__private__notes=b"important")
        self._refuses_unreadable_extra(
            ("os.scandir", os.scandir),
            folder / "data" / "private",
            "data/private",
            "cannot inspect directory",
        )

    def test_refuses_unreadable_extra_file(self):
        folder = self._add_files(self.other, data__notes=b"important")
        self._refuses_unreadable_extra(
            ("builtins.open", open),
            folder / "data" / "notes",
            "data/notes",
            "cannot read file",
        )

    def test_refuses_an_unreadable_source_cover(self):
        # Issue #584. The kept book has a cover, so this one is not even used.
        with self._wdb() as wdb:
            wdb.set_cover(self.kept, _jpeg("kept"))
            wdb.set_cover(self.other, _jpeg("other"))
            folder = Path(wdb.book_dir_path(self.other))
        self._refuses_unreadable_extra(
            ("builtins.open", open), folder / "cover.jpg", "cover.jpg", "cannot read"
        )

    def test_refuses_an_unreadable_kept_cover_it_would_copy(self):
        with self._wdb() as wdb:
            wdb.set_cover(self.kept, _jpeg("kept"))
            wdb.set_cover(self.other, _jpeg("other"))
            cover = str(Path(wdb.book_dir_path(self.kept)) / "cover.jpg")
        before, real = self._snapshot(), open

        def denied(path, *args, **kwargs):
            if path == cover:
                raise PermissionError(13, "Permission denied", path)
            return real(path, *args, **kwargs)

        options = {"replace_cover": True, "save_alternate_covers": True}
        with mock.patch("builtins.open", side_effect=denied):
            report = self._merge_books(dry_run=True, **options)
            with self.assertRaisesRegex(ValueError, "cannot read file"):
                self._merge_books(**options)
            # A cover that is only replaced never has to be read.
            replaced = self._merge_books(dry_run=True, replace_cover=True)
        self.assertEqual(
            [(p["book"], p["kind"], p["name"]) for p in report["problems"]],
            [(self.kept, "cover", "cover.jpg")],
        )
        self.assertEqual(replaced["problems"], [])
        self.assertEqual(self._snapshot(), before)

    def _share_folder(self, first, second):
        with self._wdb() as wdb, wdb.batch():
            wdb.conn.execute(
                "UPDATE books SET path = (SELECT path FROM books WHERE id = ?) "
                "WHERE id = ?",
                (first, second),
            )

    def test_refuses_shared_source_with_destination(self):
        self._share_folder(self.kept, self.other)
        self._refuses("shared", droppable=False)

    def test_refuses_shared_source_with_unrelated_book(self):
        third = self._book("Retained", EPUB=b"retained epub")
        self._share_folder(third, self.other)
        before = self._snapshot()
        for mode in ("trash", "permanent"):
            with self.subTest(mode=mode):
                report = self._merge_books(
                    metadata=False, sources=mode, dry_run=True, uncarried="drop"
                )
                self.assertEqual(len(report["problems"]), 1)
                self.assertEqual(report["problems"][0]["book"], self.other)
                self.assertIn("shared", report["problems"][0]["reason"])
                self.assertIn(str(third), report["problems"][0]["reason"])
                with self.assertRaisesRegex(ValueError, "shared"):
                    self._merge_books(metadata=False, sources=mode, uncarried="drop")
                self.assertEqual(self._snapshot(), before)

    def _refuses_shared_destination(self, dest, source, third, **options):
        before = self._snapshot()
        for mode in ("keep", "trash", "permanent"):
            with self.subTest(mode=mode):
                report = self._merge_books(
                    source,
                    dest=dest,
                    dry_run=True,
                    sources=mode,
                    uncarried="drop",
                    **options,
                )
                conflicts = [
                    p
                    for p in report["problems"]
                    if p["book"] == dest and "shared" in p["reason"]
                ]
                self.assertEqual(len(conflicts), 1)
                self.assertIn(str(third), conflicts[0]["reason"])
                with self.assertRaisesRegex(ValueError, "shared"):
                    self._merge_books(
                        source, dest=dest, sources=mode, uncarried="drop", **options
                    )
                self.assertEqual(self._snapshot(), before)

    def test_refuses_cover_write_to_shared_destination(self):
        source = self._book("Cover source")
        third = self._book("Retained")
        with self._wdb() as wdb:
            wdb.set_cover(self.kept, _jpeg("kept"))
            wdb.set_cover(source, _jpeg("source"))
        self._share_folder(self.kept, third)
        with self._wdb() as wdb, wdb.batch():
            wdb.conn.execute("UPDATE books SET has_cover = 1 WHERE id = ?", (third,))

        self._refuses_shared_destination(self.kept, source, third, replace_cover=True)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(Path(db.get_cover_path(third)).read_bytes(), _jpeg("kept"))

    def test_refuses_format_and_extra_files_in_shared_destination(self):
        third = self._book("Retained")
        self._share_folder(self.kept, third)
        self._refuses_shared_destination(self.kept, self.other, third, metadata=False)
        source = self._book("Extra source")
        self._add_files(source, loose=b"extra")
        self._refuses_shared_destination(self.kept, source, third, metadata=False)

    def test_refuses_relayout_of_shared_destination(self):
        with self._wdb() as wdb:
            dest = wdb.add_book("Unknown", ["Ann Author"])
        third = self._book("Retained")
        source = self._book("New title")
        self._share_folder(dest, third)
        self._refuses_shared_destination(dest, source, third)

        with self._wdb() as wdb:
            dest = wdb.add_book("Kept title", ["Unknown"])
        third = self._book("Retained again")
        self._share_folder(dest, third)
        self._refuses_shared_destination(dest, source, third)

    def test_refuses_a_move_into_an_occupied_folder(self):
        # The title and the author each move the folder, so the folder the
        # first move passes through counts as well.
        for folder in ("Ann Author/Other", "Unknown/Other"):
            with self._wdb() as wdb:
                unknown = wdb.add_book("Unknown", ["Unknown"])
            occupied = Path(self.library, f"{folder} ({unknown})")
            occupied.mkdir(parents=True)
            (occupied / "mine.txt").write_bytes(b"mine")
            before = self._snapshot()
            for sources in ("trash", "keep"):
                with self.subTest(folder=folder, sources=sources):
                    options = {"dest": unknown, "sources": sources}
                    report = self._merge_books(dry_run=True, **options)
                    self.assertEqual(
                        [(p["book"], p["name"]) for p in report["problems"]],
                        [(unknown, "folder")],
                    )
                    self.assertIn("already occupied", report["problems"][0]["reason"])
                    with self.assertRaisesRegex(ValueError, "already occupied"):
                        self._merge_books(uncarried="drop", **options)
                    self.assertEqual(self._snapshot(), before)

    def test_refuses_a_move_into_another_rows_folder(self):
        with self._wdb() as wdb, wdb.batch():
            unknown = wdb.add_book("Unknown", ["Ann Author"])
            third = wdb.add_book("Third", ["Ann Author"])
            wdb.conn.execute(
                "UPDATE books SET path = ? WHERE id = ?",
                (f"ann author\\OTHER ({unknown})", third),
            )
        before = self._snapshot()
        report = self._merge_books(dest=unknown, dry_run=True)
        self.assertIn("already occupied", report["problems"][0]["reason"])
        with self.assertRaisesRegex(ValueError, "already occupied"):
            self._merge_books(dest=unknown)
        self.assertEqual(self._snapshot(), before)

    def test_row_only_merge_into_shared_destination_is_allowed(self):
        source = self._book("Tags source")
        third = self._book("Retained")
        self._share_folder(self.kept, third)
        with self._wdb() as wdb:
            wdb.add_tag(source, "Fiction")
        before = self._files(third)
        report = self._merge_books(source, sources="keep", dry_run=True)
        self.assertEqual(report["problems"], [])
        self._merge_books(source, sources="keep")
        self.assertEqual(self._files(third), before)
        with CalibreDB(self.db_path) as db:
            self.assertIn("Fiction", db.get_book(self.kept)["tags"])

    def test_shared_folder_uses_both_separator_spellings(self):
        with self._wdb() as wdb, wdb.batch():
            kept_path = wdb.conn.execute(
                "SELECT path FROM books WHERE id = ?", (self.kept,)
            ).fetchone()[0]
            wdb.conn.execute(
                "UPDATE books SET path = ? WHERE id = ?",
                (kept_path.replace("/", "\\"), self.other),
            )
        self._refuses("shared", droppable=False)

    def test_remove_book_refuses_files_of_a_shared_folder(self):
        self._share_folder(self.kept, self.other)
        before = self._snapshot()
        with self._wdb() as wdb:
            for mode in ("trash", "permanent"):
                with (
                    self.subTest(mode=mode),
                    self.assertRaisesRegex(ValueError, "shared"),
                ):
                    wdb.remove_book(self.other, delete_files=mode)
        self.assertEqual(self._snapshot(), before)
        # A rows-only repair is still allowed and leaves the retained files.
        kept_files = self._files(self.kept)
        with self._wdb() as wdb:
            wdb.remove_book(self.other)
        self.assertEqual(self._files(self.kept), kept_files)
        with CalibreDB(self.db_path) as db:
            self.assertIsNone(db.get_book(self.other))

    def test_shared_folder_refuses_when_the_sources_are_kept(self):
        self._share_folder(self.kept, self.other)
        before = self._snapshot()
        with self.assertRaisesRegex(ValueError, "shared"):
            self._merge_books(sources="keep", uncarried="drop")
        self.assertEqual(self._snapshot(), before)

    def test_shared_folder_ignores_case(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.conn.execute(
                "UPDATE books SET path = (SELECT upper(path) FROM books WHERE id = ?) "
                "WHERE id = ?",
                (self.kept, self.other),
            )
        self._refuses("shared", droppable=False)

    def test_last_book_in_a_shared_folder_can_be_trashed(self):
        self._share_folder(self.kept, self.other)
        kept_files = self._files(self.kept)
        with self._wdb() as wdb, wdb.batch():
            wdb.remove_book(self.other)
            wdb.remove_book(self.kept, delete_files="trash")
        trashed = Path(self.library, ".caltrash", "b", str(self.kept))
        for name, data in kept_files.items():
            self.assertEqual((trashed / name).read_bytes(), data)

    def test_annotations_in_another_edition(self):
        self._annotate(self.other, _highlight("h"))
        self._refuses("file_differs", droppable=True)
        self.assertEqual(self._merge_books(uncarried="drop")["removed"], [self.other])

    def test_kept_sources_lose_nothing_so_nothing_is_refused(self):
        self._annotate(self.other, _highlight("h"))
        report = self._merge_books(sources="keep")
        self.assertEqual((report["problems"], len(report["warnings"])), ([], 1))

    def test_kept_format_without_a_usable_file(self):
        folder = self._add_files(self.kept)
        (folder / "Kept - Ann Author.epub").write_bytes(b"")
        self._refuses("missing or empty", droppable=False)

    def test_occupied_trash_folder(self):
        os.makedirs(os.path.join(self.library, ".caltrash", "b", str(self.other)))
        self._refuses("already occupied", droppable=False)

    def test_untracked_file_at_the_format_path(self):
        self._add_files(self.kept, **{"Kept - Ann Author.pdf": b"untracked"})
        self._refuses("Untracked file", droppable=False)

    @unittest.skipIf(sys.platform == "win32", "symlinks need a privilege on Windows")
    def test_linked_source_cover_is_not_carried(self):
        outside = Path(self._source("outside.jpg", _jpeg("outside")))
        with self._wdb() as wdb:
            wdb.set_cover(self.other, _jpeg("source"))
        source = self._add_files(self.other) / "cover.jpg"
        source.unlink()
        source.symlink_to(outside)
        expected = {
            "book": self.other,
            "kind": "cover",
            "name": "cover.jpg",
            "reason": "it is a link",
        }
        # The linked cover cannot be the primary cover, nor an alternate
        # once the kept book has a regular cover.
        for alternate in (False, True):
            with self.subTest(alternate=alternate):
                if alternate:
                    with self._wdb() as wdb:
                        wdb.set_cover(self.kept, _jpeg("kept"))
                before = self._snapshot()
                options = {"save_alternate_covers": alternate}
                report = self._merge_books(dry_run=True, **options)
                self.assertEqual(report["problems"], [expected])
                self.assertIsNone(report["cover"])
                self.assertEqual(report["files"], [])
                with self.assertRaisesRegex(ValueError, "it is a link"):
                    self._merge_books(**options)
                self.assertEqual(self._snapshot(), before)
                report = self._merge_books(sources="keep", **options)
                self.assertEqual(report["warnings"], [expected])
                self.assertIsNone(report["cover"])
                self.assertEqual(report["files"], [])
                self.assertEqual(outside.read_bytes(), _jpeg("outside"))
        report = self._merge_books(sources="permanent", uncarried="drop")
        self.assertEqual(report["warnings"], [expected])
        self.assertEqual(self._files(self.kept)["cover.jpg"], _jpeg("kept"))
        self.assertEqual(outside.read_bytes(), _jpeg("outside"))

    @unittest.skipIf(sys.platform == "win32", "symlinks need a privilege on Windows")
    def test_linked_destination_cover_blocks_preview_and_live_write(self):
        outside = Path(self._source("outside.jpg", _jpeg("outside")))
        with self._wdb() as wdb:
            wdb.set_cover(self.other, _jpeg("source"))
        for name in ("cover.jpg", "cover.png"):
            with self.subTest(name=name):
                target = self._add_files(self.kept) / name
                target.symlink_to(outside)
                before = self._snapshot()
                options = {"sources": "keep", "uncarried": "drop"}
                report = self._merge_books(dry_run=True, **options)
                self.assertEqual(len(report["problems"]), 1)
                problem = report["problems"][0]
                self.assertEqual(
                    (problem["book"], problem["kind"], problem["name"]),
                    (self.kept, "cover", name),
                )
                self.assertIn("Linked path", problem["reason"])
                with self.assertRaisesRegex(
                    ValueError, "merge would lose or overwrite"
                ):
                    self._merge_books(**options)
                self.assertEqual(self._snapshot(), before)
                self.assertTrue(target.is_symlink())
                self.assertEqual(outside.read_bytes(), _jpeg("outside"))
                target.unlink()

    def test_unreadable_cover(self):
        with self._wdb() as wdb:
            wdb.set_cover(self.other, _jpeg("x"))
        self._add_files(self.other, **{"cover.jpg": b"not an image"})
        self._refuses("not a JPEG or PNG", droppable=True)

    def test_value_the_column_does_not_accept(self):
        with self._wdb() as wdb:
            wdb.create_custom_column(
                "state", "State", "enumeration", display={"enum_values": ["a", "b"]}
            )
            wdb.set_custom_column(self.other, "#state", "a")
            wdb.set_custom_column_metadata("#state", display={"enum_values": ["b"]})
        self._refuses("not a permitted value", droppable=True)

    def test_column_that_is_not_editable(self):
        with self._wdb() as wdb:
            wdb.create_custom_column("shelf", "Shelf", "text")
            wdb.set_custom_column(self.other, "#shelf", "x")
            wdb.set_custom_column_metadata("#shelf", editable=False)
        self._refuses("not editable", droppable=True)

    @unittest.skipIf(sys.platform == "win32", "symlinks need a privilege on Windows")
    def test_linked_file(self):
        folder = self._add_files(self.other)
        os.symlink(self._source("target", b"x"), folder / "link")
        self._refuses("it is a link", droppable=True)

    def test_other_file_changes_in_the_batch(self):
        for book_id in (self.kept, self.other):
            with (
                self.subTest(book=book_id),
                self._wdb() as wdb,
                self.assertRaisesRegex(ValueError, "separate batch"),
                wdb.batch(),
            ):
                wdb.set_cover(book_id, _jpeg("x"))
                wdb.merge_books(self.kept, [self.other])

    def test_failure_at_any_step_changes_nothing(self):
        self._rich()
        before = self._snapshot()
        for step in (
            "_add_format_file",
            "set_cover",
            "set_comments",
            "add_tag",
            "_merge_annotation_rows",
            "remove_book",
            "_touch_book",
            "_commit_file_changes",
        ):
            with (
                self.subTest(step=step),
                self._wdb() as wdb,
                mock.patch.object(wdb, step, side_effect=RuntimeError("stop")),
                self.assertRaisesRegex(RuntimeError, "stop"),
            ):
                wdb.merge_books(self.kept, [self.other])
            self.assertEqual(self._snapshot(), before)

    def test_failure_while_copying_files_changes_nothing(self):
        from cquarry import _write_merge

        self._rich()
        before = self._snapshot()
        publish = _write_merge._publish_no_clobber
        calls = []

        def second_fails(source, target):
            calls.append(target)
            if len(calls) == 2:
                raise OSError("disk full")
            publish(source, target)

        with (
            self._wdb() as wdb,
            mock.patch.object(_write_merge, "_publish_no_clobber", second_fails),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            wdb.merge_books(self.kept, [self.other])
        self.assertEqual(self._snapshot(), before)
        # The empty data folder the copy created is gone too.
        with self._wdb() as wdb:
            self.assertFalse(Path(wdb.book_dir_path(self.kept), "data").exists())


class TestMergeBooksCrashes(_BookMergeCase):
    """The process dies at a checkpoint; recovery settles on one side."""

    def _crash(self, point, *, first=""):
        code = (
            "import sys; from cquarry.write import WritableCalibreDB\n"
            "db, kept, other = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])\n"
            "with WritableCalibreDB(db) as wdb, wdb.batch():\n"
            f"    {first or 'pass'}\n"
            "    wdb.merge_books(kept, [other])\n"
        )
        source = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
        env = dict(os.environ, CQUARRY_TEST_CRASH_AFTER=point, PYTHONPATH=source)
        done = subprocess.run(
            [sys.executable, "-c", code, self.db_path, str(self.kept), str(self.other)],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(done.returncode, 97, done.stderr)

    def _recover(self):
        with self._wdb() as wdb:
            wdb.recover_interrupted()

    def _forget_commit_marker(self):
        """Put the journals in the window between SQLite's commit and the marker."""
        for path in Path(self.library, ".cquarry-journal").glob("*.json"):
            record = json.loads(path.read_text())
            record.pop("committed", None)
            path.write_text(json.dumps(record))

    def _check_checkpoints(self, points, *, held):
        with self._wdb() as wdb:
            wdb.backup_metadata(all_books=True)
        copy = os.path.join(self.temp_dir, "copy")
        shutil.copytree(self.library, copy)
        before = self._snapshot()
        self._merge_books()
        merged = self._files(self.kept)
        for point in points:
            with self.subTest(point=point):
                shutil.rmtree(self.library)
                shutil.copytree(copy, self.library)
                self._crash(point)
                with self._wdb() as wdb:
                    reports = wdb.recover_interrupted()
                self.assertEqual(list(Path(self.library).rglob(".cquarry-merge-*")), [])
                waiting = {r.ops[0].kind for r in reports if r.verdict == "held"}
                if point == "post_commit":
                    self.assertEqual(waiting, set())
                    self.assertEqual(self._files(self.kept), merged)
                    with CalibreDB(self.db_path) as db:
                        self.assertIsNone(db.get_book(self.other))
                else:
                    self.assertLessEqual(waiting, held)
                    self.assertEqual(self._snapshot(), before)

    def test_every_checkpoint_converges(self):
        self._rich()
        with self._wdb() as wdb:
            wdb.remove_cover(self.other)
        self._check_checkpoints(
            ("journal_intent", "journal_installed", "pre_commit", "post_commit"),
            held=set(),
        )

    def test_a_cover_record_waits_for_a_person(self):
        # No row shows whether a cover write committed, so an early crash holds
        # that one record. Nothing was written for it, and the rest recovers.
        self._rich()
        self._check_checkpoints(
            ("journal_noted", "journal_installed", "pre_commit", "post_commit"),
            held={"cover_write"},
        )

    def _copy_journal(self):
        """Classify only the journal of the copied files."""
        with self._wdb() as wdb:
            (report,) = [
                r
                for r in wdb.recovery_status()
                if r.ops and r.ops[0].kind == "file_create"
            ]
        return report

    def test_rows_decide_when_the_marker_was_never_written(self):
        self._add_files(self.other, data__notes=b"n", loose=b"l")
        self._crash("post_commit")
        self._forget_commit_marker()
        self.assertEqual(self._copy_journal().verdict, "converged_after")
        # Something else wrote the book since: never guess, never delete.
        with closing(WritableCalibreDB(self.db_path)) as wdb:
            wdb.conn.execute(
                "UPDATE books SET last_modified = '2030-01-01 00:00:00+00:00' WHERE id = ?",
                (self.kept,),
            )
            wdb.conn.commit()
        self.assertEqual(self._copy_journal().verdict, "held")
        self._recover()
        self.assertEqual(self._files(self.kept)["data/notes"], b"n")

    def test_an_earlier_edit_in_the_batch_never_misleads_recovery(self):
        # The earlier edit moves the stamp the merge records as "before".
        self._add_files(self.other, data__notes=b"n")
        for point, marker, verdict in (
            ("post_commit", False, "converged_after"),
            ("pre_commit", True, "held"),
        ):
            with self.subTest(point=point):
                self._crash(point, first="wdb.set_comments(kept, 'x')")
                if not marker:
                    self._forget_commit_marker()
                self.assertEqual(self._copy_journal().verdict, verdict)
            self.doCleanups()
            self.setUp()
            self._add_files(self.other, data__notes=b"n")

    def test_a_changed_copy_is_held_after_a_rollback(self):
        self._add_files(self.other, data__notes=b"n")
        self._crash("pre_commit")
        folder = self._add_files(self.kept, data__notes=b"edited since")
        self.assertEqual(self._copy_journal().verdict, "held")
        self._recover()
        self.assertEqual((folder / "data/notes").read_bytes(), b"edited since")


if __name__ == "__main__":
    unittest.main()
