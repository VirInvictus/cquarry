"""Logical catalogue evidence against disposable Calibre databases."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from cquarry.catalogue import (
    CatalogueDiffPolicy,
    CatalogueEvidenceError,
    CatalogueSnapshot,
    capture_catalogue,
    catalogue_field,
    diff_catalogues,
)
from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB, create_library


class TestCatalogueEvidence(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        create_library(self.root)
        self.path = self.root / "metadata.db"
        with WritableCalibreDB(self.path) as writer:
            writer.create_custom_column("review", "Review", "text")
            self.a = writer.add_book("Private title", ["Zed", "Ada"], tags=["Shared"])
            self.b = writer.add_book("Another title", ["Zed"], tags=["Shared"])
            writer.set_languages(self.a, ["ell", "eng"])
            writer.set_custom_column(self.a, "review", "Secret status")
            writer.set_comments(self.a, "<p>Private annotation-like content</p>")
            writer.saved_search_add("Private saved search", "tags:Shared")
            writer.add_format(self.a, "EPUB", "private format name", 17)

    def capture(self, **kwargs):
        with CalibreDB(self.path) as db:
            return capture_catalogue(db, **kwargs)

    def test_digest_roundtrip_with_scoped_details(self):
        snapshot = self.capture()
        raw = json.dumps(snapshot.to_dict())
        for hint in (
            "Private title",
            "Secret status",
            "Shared",
            "private format",
            "annotation-like",
            str(self.root),
            "Private saved search",
            "Zed",
        ):
            self.assertNotIn(hint, raw)
        self.assertEqual(CatalogueSnapshot.from_dict(json.loads(raw)), snapshot)

        detail = self.capture(detail_book_ids=(self.a,))
        self.assertEqual(detail.digest, snapshot.digest)
        values = {
            item.field: json.loads(item.detail_json) for item in detail.books[0].fields
        }
        self.assertEqual([x["name"] for x in values["authors"]], ["Zed", "Ada"])
        self.assertEqual([x["lang_code"] for x in values["languages"]], ["ell", "eng"])
        self.assertEqual(values["formats"][0]["uncompressed_size"], 17)
        self.assertTrue(
            all(item.detail_json is None for item in detail.books[1].fields)
        )
        tampered = detail.to_dict()
        tampered["books"][0]["fields"][0]["detail_json"] = "null"
        with self.assertRaisesRegex(CatalogueEvidenceError, "detail digest"):
            CatalogueSnapshot.from_dict(tampered)

    def test_approved_add_and_unexpected_cascade(self):
        before = self.capture()
        with WritableCalibreDB(self.path) as writer:
            new = writer.add_book("Added title", ["A new author"])
        after = self.capture()
        policy = CatalogueDiffPolicy(added=frozenset({new}))
        approved = diff_catalogues(before, after, policy=policy)
        self.assertTrue(approved.verified)
        missing = diff_catalogues(before, before, policy=policy)
        self.assertFalse(missing.verified)
        self.assertEqual(missing.missing_add_ids, (new,))
        self.assertEqual(
            [(item.book_id, item.operation) for item in approved.books], [(new, "add")]
        )
        with WritableCalibreDB(self.path) as writer:
            writer.set_link_map("authors", {"Zed": "https://example.invalid/author"})
        changed = diff_catalogues(before, self.capture(), policy=policy)
        self.assertFalse(changed.verified)
        self.assertEqual(changed.unexpected_book_ids, (self.a, self.b))
        self.assertEqual(changed.cascade_book_ids, (self.a, self.b))

    def test_field_policy_and_queue_modes(self):
        with WritableCalibreDB(self.path) as writer, writer.batch():
            writer.conn.execute("DELETE FROM metadata_dirtied")
        before = self.capture()
        with WritableCalibreDB(self.path) as writer:
            writer.set_custom_column(self.a, "review", "Changed status")
        current = self.capture()
        change = diff_catalogues(before, current)
        fields = {item.field: item.disposition for item in change.books[0].fields}
        custom = catalogue_field("custom", "review")
        self.assertEqual(fields[custom], "unexpected")
        self.assertEqual(fields["queue.metadata_dirtied"], "bookkeeping")
        update = ((self.a, frozenset({custom})),)
        self.assertTrue(
            diff_catalogues(
                before, current, policy=CatalogueDiffPolicy(updates=update)
            ).verified
        )
        self.assertFalse(
            diff_catalogues(
                before,
                current,
                policy=CatalogueDiffPolicy(updates=update, queue_changes="forbid"),
            ).verified
        )
        ignored = diff_catalogues(
            before,
            current,
            policy=CatalogueDiffPolicy(updates=update, queue_changes="ignore"),
        )
        self.assertTrue(ignored.verified)
        self.assertEqual([field.field for field in ignored.books[0].fields], [custom])

    def test_identity_scope_removal_and_optional_coverage(self):
        baseline = self.capture(book_ids=[self.b], include_sidecars=True)
        with WritableCalibreDB(self.path) as writer:
            writer.remove_book(self.b)
        current = self.capture(book_ids=[self.b], include_sidecars=True)
        removal = diff_catalogues(
            baseline, current, policy=CatalogueDiffPolicy(removed=frozenset({self.b}))
        )
        self.assertTrue(removal.books[0].expected)
        self.assertFalse(removal.verified)
        self.assertIn("fts", removal.unknown_coverage)
        self.assertIn("notes", removal.unknown_coverage)
        with self.assertRaisesRegex(CatalogueEvidenceError, "different book scopes"):
            diff_catalogues(current, self.capture())
        with tempfile.TemporaryDirectory() as other:
            create_library(other)
            with CalibreDB(Path(other) / "metadata.db") as db:
                unrelated = capture_catalogue(db)
        with self.assertRaisesRegex(CatalogueEvidenceError, "different libraries"):
            diff_catalogues(current, unrelated)

    def test_supported_sidecars_and_optional_table_loss(self):
        with closing(sqlite3.connect(self.root / "full-text-search.db")) as conn, conn:
            conn.execute(
                "CREATE TABLE books_text (book, format, text_hash, searchable_text)"
            )
            conn.execute("CREATE TABLE dirtied_formats (book, format)")
            conn.execute(
                "INSERT INTO books_text VALUES (?, 'EPUB', 'digest', 'private prose')",
                (self.a,),
            )
        sidecar = self.root / ".calnotes"
        sidecar.mkdir()
        with closing(sqlite3.connect(sidecar / "notes.db")) as conn, conn:
            conn.execute("CREATE TABLE notes (item, colname, doc)")
            conn.execute("INSERT INTO notes VALUES (1, 'authors', 'private note')")
        before = self.capture(include_sidecars=True)
        self.assertNotIn("private note", json.dumps(before.to_dict()))
        self.assertTrue(diff_catalogues(before, before).verified)
        with closing(sqlite3.connect(self.root / "full-text-search.db")) as conn, conn:
            conn.execute("UPDATE books_text SET text_hash = 'different'")
        after = self.capture(include_sidecars=True)
        self.assertEqual(diff_catalogues(before, after).unexpected_book_ids, (self.a,))
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP TABLE last_read_positions")
        missing = diff_catalogues(after, self.capture(include_sidecars=True))
        self.assertIn("reading_positions", missing.unknown_coverage)
        self.assertFalse(missing.verified)

    def test_scoped_sql_matches_the_unfiltered_scan(self):
        # Issue #592: a scoped capture filters in SQL, with the same digests.
        with WritableCalibreDB(self.path) as writer:
            writer.create_custom_column("stars", "Stars", "int")
            writer.create_custom_column("saga", "Saga", "series")
            for book in (self.a, self.b):
                writer.set_custom_column(book, "stars", book)
                writer.set_custom_column(book, "saga", "Cycle", series_index=2.0)
                writer.set_identifier(book, "isbn", f"978{book}")
        with closing(sqlite3.connect(self.root / "full-text-search.db")) as conn, conn:
            conn.executescript(
                "CREATE TABLE books_text (id INTEGER PRIMARY KEY, book INTEGER,"
                " format TEXT, text_hash TEXT);"
                "CREATE TABLE dirtied_formats (book INTEGER, format TEXT);"
            )
            for book in (self.a, self.b):
                conn.execute(
                    "INSERT INTO books_text (book, format, text_hash)"
                    " VALUES (?, 'EPUB', 'x')",
                    (book,),
                )
                conn.execute("INSERT INTO dirtied_formats VALUES (?, 'PDF')", (book,))
        for scope in ([self.a], [self.b, self.a], [self.a, 999], []):
            options = {
                "book_ids": scope,
                "detail_book_ids": [b for b in scope if b != 999],
                "include_sidecars": True,
            }
            with (
                self.subTest(scope=scope),
                mock.patch(
                    "cquarry.catalogue._scoped", lambda _scope, _column: ("", ())
                ),
            ):
                unfiltered = self.capture(**options)
            with self.subTest(scope=scope), CalibreDB(self.path) as db:
                queries = []
                db.conn.set_trace_callback(queries.append)
                scoped = capture_catalogue(db, **options)
                db.conn.set_trace_callback(None)
                self.assertEqual(scoped, unfiltered)
                reads = [
                    q
                    for q in queries
                    if q.startswith("SELECT")
                    and any(
                        f"FROM {table}" in q
                        for table in ("books", "data", "annotations", "custom_column_")
                    )
                ]
                self.assertGreater(len(reads), 10)
                for query in reads:
                    self.assertIn("IN (SELECT value FROM json_each(", query)


class TestCustomColumnStorage(unittest.TestCase):
    """Issue #321: coverage follows the storage that should exist."""

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(root)
        with WritableCalibreDB(self.path) as writer:
            self.book = writer.add_book("Test Book", ["Alice"])
            writer.create_custom_column(
                "comp", "Comp", "composite", display={"composite_template": "{title}"}
            )
            writer.create_custom_column("mood", "Mood", "text")
            writer.create_custom_column("count", "Count", "int")
            writer.set_custom_column(self.book, "mood", "Calm")
            writer.set_custom_column(self.book, "count", 3)

    def _sql(self, *statements):
        with closing(sqlite3.connect(self.path)) as conn:
            for statement in statements:
                conn.execute(statement)
            conn.commit()

    def _capture(self):
        with CalibreDB(self.path) as db:
            return capture_catalogue(db)

    def test_composite_without_a_table_is_complete_evidence(self):
        self._sql("DROP TABLE custom_column_1")
        snapshot = self._capture()
        self.assertFalse([c for c in snapshot.coverage if "unavailable" in c])
        self.assertTrue(diff_catalogues(snapshot, snapshot).verified)
        self._sql(
            """UPDATE custom_columns SET display = '{"composite_template": "{id}"}'
            WHERE label = 'comp'"""
        )
        changed = diff_catalogues(snapshot, self._capture())
        self.assertFalse(changed.verified)

    def test_missing_stored_column_is_still_unavailable(self):
        for label, table in (
            ("count", "custom_column_3"),
            ("mood", "books_custom_column_2_link"),
        ):
            self._sql(f"DROP TABLE {table}")
            snapshot = self._capture()
            self.assertIn(
                "unavailable." + catalogue_field("custom", label), snapshot.coverage
            )
            self.assertFalse(diff_catalogues(snapshot, snapshot).verified)

    def test_link_table_decides_the_layout(self):
        before = self._capture()
        self._sql("UPDATE custom_columns SET normalized = 1 - normalized")
        after = self._capture()
        self.assertEqual(before.coverage, after.coverage)
        self.assertEqual(before.books, after.books)
