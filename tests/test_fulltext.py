"""Full-text answers bound to the current files (issue #305)."""

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from cquarry.db import CalibreDB
from cquarry.fulltext import search_text_evidence, text_coverage
from cquarry.write import WritableCalibreDB, create_library

_SCHEMA = """
CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    format TEXT NOT NULL COLLATE NOCASE, in_progress INTEGER NOT NULL DEFAULT FALSE,
    UNIQUE(book, format));
CREATE TABLE books_text (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    timestamp REAL NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
    format_hash TEXT NOT NULL COLLATE NOCASE, format_size INTEGER NOT NULL DEFAULT 0,
    searchable_text TEXT NOT NULL DEFAULT '', text_size INTEGER NOT NULL DEFAULT 0,
    text_hash TEXT NOT NULL COLLATE NOCASE DEFAULT '', err_msg TEXT DEFAULT '',
    UNIQUE(book, format));
"""


class TestFullText(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(self.root, "lib"))
        self.sidecar = os.path.join(os.path.dirname(self.path), "full-text-search.db")
        with closing(sqlite3.connect(self.sidecar)) as conn:
            conn.executescript(_SCHEMA)

    def test_linked_index_is_unreadable_without_opening_it(self):
        book, _ = self._book("reference")
        for exists in (True, False):
            with self.subTest(exists=exists):
                if not exists:
                    os.unlink(self.sidecar)
                with (
                    mock.patch.object(
                        Path,
                        "is_symlink",
                        autospec=True,
                        side_effect=lambda path: path == Path(self.sidecar),
                    ),
                    mock.patch("cquarry.fulltext._open_ro_with_snapshot") as open_index,
                ):
                    with CalibreDB(self.path) as db:
                        self.assertEqual(
                            text_coverage(db, book_ids=[book]).sidecar, "unreadable"
                        )
                    open_index.assert_not_called()

    def _book(self, title, text=None, fmt="EPUB", *, err="", index=True):
        source = os.path.join(self.root, f"{title}.{fmt.lower()}")
        with open(source, "wb") as f:
            f.write(title.encode() * 9)
        with WritableCalibreDB(self.path) as wdb:
            book = wdb.add_book(title, ["A"], formats=[source])
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(book, fmt)
        with open(stored, "rb") as f:
            data = f.read()
        with closing(sqlite3.connect(self.sidecar)) as conn, conn:
            conn.execute("DELETE FROM dirtied_formats")
            if index:
                conn.execute(
                    "INSERT INTO books_text (book, timestamp, format, format_hash, "
                    "format_size, searchable_text, text_size, text_hash, err_msg) "
                    "VALUES (?, 1.5, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        book,
                        fmt,
                        hashlib.sha1(data).hexdigest(),
                        len(data),
                        text or "",
                        len(text or ""),
                        hashlib.sha1((text or "").encode()).hexdigest() if text else "",
                        err,
                    ),
                )
        return book, stored

    def _sql(self, sql, *params):
        with closing(sqlite3.connect(self.sidecar)) as conn, conn:
            conn.execute(sql, params)

    def _search(self, query, books, **kwargs):
        with CalibreDB(self.path) as db:
            return search_text_evidence(db, query, book_ids=books, **kwargs)

    def _status(self, book, **kwargs):
        with CalibreDB(self.path) as db:
            (entry,) = text_coverage(db, book_ids=[book], **kwargs).entries
        return entry

    def test_verified_match_and_true_zero(self):
        book, path = self._book("One", "The café opened early.")
        report = self._search("CAFE", [book])
        self.assertEqual((report.outcome, report.verified_matches), ("found", 1))
        self.assertIn("café", report.matches[0].snippet)
        (entry,) = report.coverage.entries
        self.assertEqual(entry.status, "verified")
        with CalibreDB(self.path) as db:
            self.assertEqual(entry.source_sha256, db.format_hash(book, "EPUB"))
            self.assertEqual(report.coverage.library_uuid, db.get_library_uuid())
        self.assertEqual(entry.source_size, os.path.getsize(path))
        self.assertEqual(self._search("absent phrase", [book]).outcome, "no_matches")

    def test_format_lookup_is_batched_for_coverage_and_search(self):
        books = [self._book(f"Book {i}", "quartz")[0] for i in range(5)]
        for search in (False, True):
            with self.subTest(search=search), CalibreDB(self.path) as db:
                db.get_all_books()
                db._get_all_book_ids()
                queries = []
                db.conn.set_trace_callback(queries.append)
                if search:
                    report = search_text_evidence(db, "quartz", book_ids=books)
                    self.assertEqual(report.verified_matches, len(books))
                    coverage = report.coverage
                else:
                    coverage = text_coverage(db, book_ids=books)
                self.assertEqual(
                    [e.status for e in coverage.entries], ["verified"] * len(books)
                )
                # One format lookup and the library UUID, independent of scope size.
                self.assertLessEqual(len(queries), 2, queries)

    def test_cold_evidence_scan_reads_only_selected_books(self):
        selected, _ = self._book("Selected", "quartz")
        uncovered, _ = self._book("Uncovered", fmt="PDF", index=False)
        for i in range(8):
            self._book(f"Unselected {i}", "quartz")
        for scope in ([selected], [uncovered], [uncovered, selected, selected]):
            for search in (False, True):
                with (
                    self.subTest(search=search, scope=scope),
                    CalibreDB(self.path) as db,
                ):

                    def scan(search=search, scope=scope):
                        if search:
                            return search_text_evidence(
                                db, "quartz", book_ids=scope, formats=["EPUB"]
                            )
                        return text_coverage(db, book_ids=scope, formats=["EPUB"])

                    queries = []
                    db.conn.set_trace_callback(queries.append)
                    cold = scan()
                    coverage = cold.coverage if search else cold
                    self.assertEqual(coverage.scope, tuple(sorted(set(scope))))
                    self.assertEqual(
                        coverage.uncovered_ids,
                        (uncovered,) if uncovered in scope else (),
                    )
                    self.assertEqual(
                        [(e.book_id, e.format, e.status) for e in coverage.entries],
                        [(selected, "EPUB", "verified")] if selected in scope else [],
                    )
                    if search:
                        self.assertEqual(cold.verified_matches, int(selected in scope))
                    self.assertIsNone(db._books_cache)
                    self.assertIsNone(db._all_ids_cache)
                    # Every read of catalogue books or formats must have an explicit scope.
                    scoped = [
                        q for q in queries if "FROM books" in q or "FROM data" in q
                    ]
                    self.assertTrue(scoped, queries)
                    for query in scoped:
                        self.assertIn("IN (SELECT value FROM json_each(", query)
                        self.assertIn(json.dumps(sorted(set(scope))), query)
                    db.conn.set_trace_callback(None)
                    db.get_all_books()
                    db._get_all_book_ids()
                    self.assertEqual(cold, scan())

    def test_cold_evidence_safe_formats_and_uncovered_books(self):
        first, _ = self._book("First", "quartz")
        second, _ = self._book("Second", "quartz", fmt="PDF")
        with WritableCalibreDB(self.path) as wdb:
            damaged = wdb.add_book("Damaged", ["A"])
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE data SET format = 'ePuB' WHERE book = ?", (first,))
            conn.executemany(
                "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, 0, 'unused')",
                ((first, "../escape"), (damaged, ""), (damaged, "../escape")),
            )
        with CalibreDB(self.path) as db:
            scope = [damaged, second, first]
            cold = search_text_evidence(db, "quartz", book_ids=scope)
            self.assertEqual(
                [(e.book_id, e.format, e.status) for e in cold.coverage.entries],
                [(first, "EPUB", "verified"), (second, "PDF", "verified")],
            )
            self.assertEqual(cold.coverage.uncovered_ids, (damaged,))
            db.get_all_books()
            warm = search_text_evidence(db, "quartz", book_ids=scope)
            self.assertEqual(cold, warm)

    def test_cold_evidence_missing_data_table_still_surfaces_error(self):
        book, _ = self._book("One", "quartz")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("ALTER TABLE data RENAME TO former_data")
        with (
            CalibreDB(self.path) as db,
            mock.patch("cquarry.fulltext._digests") as digests,
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "no such table: data"
            ):
                text_coverage(db, book_ids=[book])
            with self.assertRaisesRegex(ValueError, "No such book IDs"):
                text_coverage(db, book_ids=[999], max_books=0)
            with self.assertRaisesRegex(
                ValueError, "max_books must be a positive integer"
            ):
                text_coverage(db, book_ids=[book], max_books=0)
            digests.assert_not_called()

    def test_cold_evidence_legacy_schema_without_uuid(self):
        book, _ = self._book("Legacy", "quartz")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP VIEW meta")
            conn.execute("DROP TRIGGER books_insert_trg")
            conn.execute("ALTER TABLE books DROP COLUMN uuid")
        with CalibreDB(self.path) as db:
            cold = text_coverage(db, book_ids=[book])
            self.assertEqual(
                (cold.entries[0].book_uuid, cold.entries[0].status), ("", "verified")
            )
            db.get_all_books()
            self.assertEqual(cold, text_coverage(db, book_ids=[book]))

    def test_cold_evidence_scope_rejects_unknown_and_non_integer_ids(self):
        book, _ = self._book("Selected", "quartz")
        for search in (False, True):
            for scope, error in (
                ([book, 999, 998], ValueError),
                ([book, True], TypeError),
                ([book, str(book)], TypeError),
            ):
                with (
                    self.subTest(search=search, scope=scope),
                    CalibreDB(self.path) as db,
                    mock.patch("cquarry.fulltext._digests") as digests,
                ):
                    with self.assertRaises(error) as caught:
                        if search:
                            search_text_evidence(db, "quartz", book_ids=scope)
                        else:
                            text_coverage(db, book_ids=scope)
                    if error is ValueError:
                        self.assertEqual(
                            str(caught.exception), "No such book IDs (2): 998, 999"
                        )
                    digests.assert_not_called()
                    self.assertIsNone(db._all_ids_cache)
                    self.assertIsNone(db._books_cache)

    def test_scope_validation_precedes_book_limit_and_file_reads(self):
        book, _ = self._book("One", "quartz")
        other, _ = self._book("Two", "quartz")
        with (
            CalibreDB(self.path) as db,
            mock.patch("cquarry.fulltext._digests") as digests,
        ):
            with self.assertRaisesRegex(ValueError, "No such book IDs"):
                text_coverage(db, book_ids=[book, 999], max_books=0)
            with self.assertRaisesRegex(ValueError, "more than max_books=1"):
                text_coverage(db, book_ids=[book, other], max_books=1)
            with self.assertRaisesRegex(
                ValueError, "max_books must be a positive integer"
            ):
                text_coverage(db, book_ids=[book], max_books=True)
            digests.assert_not_called()

    def test_phrases_match_across_line_breaks(self):
        book, _ = self._book("One", "a quick\n\n  brown fox")
        report = self._search(" quick  brown ", [book])
        self.assertEqual(report.outcome, "found")
        self.assertIn("quick brown", report.matches[0].snippet)

    def test_same_size_change_makes_the_text_stale(self):
        book, path = self._book("One", "needle here")
        size = os.path.getsize(path)
        with open(path, "wb") as f:
            f.write(b"z" * size)
        report = self._search("needle", [book])
        self.assertEqual((report.outcome, report.total_matches), ("inconclusive", 1))
        self.assertEqual(
            (report.matches[0].status, report.verified_matches), ("stale", 0)
        )
        self.assertEqual(self._search("other", [book]).outcome, "inconclusive")

    def test_each_gap_has_its_own_status(self):
        dirty, _ = self._book("Dirty", "text")
        self.assertEqual(self._status(dirty).status, "verified")
        self._sql(
            "INSERT INTO dirtied_formats (book, format) VALUES (?, 'epub')", dirty
        )
        self.assertEqual(self._status(dirty).status, "dirty")
        failed, _ = self._book("Failed", err="no text")
        absent, _ = self._book("Absent", index=False)
        comic, _ = self._book("Comic", fmt="CBZ", index=False)
        gone, path = self._book("Gone", "text")
        os.remove(path)
        legacy, _ = self._book("Legacy", "text")
        self._sql("UPDATE books_text SET format_hash = 'abc' WHERE book = ?", legacy)
        tampered, _ = self._book("Tampered", "text")
        self._sql(
            "UPDATE books_text SET searchable_text = 'new' WHERE book = ?", tampered
        )
        for book, status in (
            (failed, "failed"),
            (absent, "absent"),
            (comic, "unsupported"),
            (gone, "unreadable"),
            (legacy, "unknown"),
            (tampered, "unknown"),
        ):
            with self.subTest(status):
                self.assertEqual(self._status(book).status, status)

    def test_mixed_scope_is_not_a_clean_negative(self):
        good, _ = self._book("Good", "words")
        bad, _ = self._book("Bad", index=False)
        with WritableCalibreDB(self.path) as wdb:
            empty = wdb.add_book("Empty", ["A"])
        self.assertEqual(self._search("zzz", [good]).outcome, "no_matches")
        self.assertEqual(self._search("zzz", [good, bad]).outcome, "inconclusive")
        report = self._search("zzz", [good, empty])
        self.assertEqual(report.outcome, "inconclusive")
        self.assertEqual(report.coverage.uncovered_ids, (empty,))
        self.assertEqual(self._search("words", [good, bad]).outcome, "found")
        self.assertEqual(
            self._search("words", [good], formats=["PDF"]).outcome, "inconclusive"
        )

    def test_missing_corrupt_and_locked_sidecars(self):
        book, _ = self._book("One", "words")
        with closing(sqlite3.connect(self.sidecar)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            with CalibreDB(self.path) as db:
                db.SNAPSHOT_LEASH = 0.3
                report = search_text_evidence(db, "words", book_ids=[book])
            lock.rollback()
        self.assertEqual(
            (report.outcome, report.coverage.sidecar), ("inconclusive", "unreadable")
        )
        with open(self.sidecar, "wb") as f:
            f.write(b"not a database" * 99)
        report = self._search("words", [book])
        self.assertEqual(
            (report.outcome, report.coverage.sidecar), ("inconclusive", "unreadable")
        )
        os.remove(self.sidecar)
        report = self._search("words", [book])
        self.assertEqual(
            (report.outcome, report.coverage.sidecar), ("inconclusive", "missing")
        )
        self.assertEqual(report.coverage.counts["absent"], 1)

    def test_pages_are_stable_and_totals_cover_every_page(self):
        books = [self._book(f"B{n}", "shared words")[0] for n in range(4)]
        first = self._search("shared", books, limit=3)
        second = self._search("shared", books, offset=3, limit=3)
        self.assertEqual([m.book_id for m in first.matches + second.matches], books)
        self.assertEqual((first.total_matches, second.total_matches), (4, 4))
        self.assertEqual(json.loads(json.dumps(first.to_dict()))["outcome"], "found")

    def test_bad_requests_are_refused(self):
        book, _ = self._book("One", "words")
        for query, books, kwargs in (
            (" ", [book], {}),
            ("words", [], {}),
            ("words", [999], {}),
            ("words", [book], {"max_books": 0}),
            ("words", [book], {"formats": []}),
            ("words", [book], {"snippet_size": 65}),
            ("words", [book], {"offset": -1}),
        ):
            with (
                self.subTest(query=query, books=books, **kwargs),
                self.assertRaises(ValueError),
            ):
                self._search(query, books, **kwargs)

    def test_nothing_is_written(self):
        book, _ = self._book("One", "words")
        paths = [Path(self.path), Path(self.sidecar)]
        before = [path.read_bytes() for path in paths]
        self._search("words", [book])
        self.assertEqual(before, [path.read_bytes() for path in paths])


class TestFulltext363Regressions(unittest.TestCase):
    """Issue #363: validation."""

    def test_bool_max_books_and_non_string_queries_are_refused(self):
        import tempfile

        from cquarry.db import CalibreDB
        from cquarry.fulltext import search_text_evidence
        from cquarry.write import create_library

        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, True)
        path = create_library(root + "/lib")
        with CalibreDB(path) as db:
            with self.assertRaises(ValueError):
                search_text_evidence(db, "x", book_ids=[1], max_books=True)
            with self.assertRaises(TypeError):
                search_text_evidence(db, 123, book_ids=[1])


if __name__ == "__main__":
    unittest.main()
