"""Regression coverage for catalogue reads, search, and exports."""

import contextlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cquarry._db_annotations import _extract_folded_snippet
from cquarry.db import CalibreDB
from cquarry.export import _export_component, plan_export
from cquarry.helpers import db_uri_ro
from cquarry.integrity import (
    check_library_disk,
    find_formatless,
    find_missing_format_files,
)
from cquarry.search import ParseException, SearchEngine
from cquarry.write import WritableCalibreDB, create_library


class _FailingRead:
    """Inject one SQLite read failure while preserving the rest of the handle."""

    def __init__(self, target, table, message):
        self.target = target
        self.table = table
        self.message = message

    def execute(self, sql, *args):
        if self.table.lower() in sql.lower():
            raise sqlite3.OperationalError(self.message)
        return self.target.execute(sql, *args)

    def cursor(self):
        return _FailingRead(self.target.cursor(), self.table, self.message)

    def __getattr__(self, name):
        return getattr(self.target, name)


class TestCatalogueReadRegressions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.library = self.root / "Library"
        self.db_path = create_library(
            self.library,
            custom_columns=[{"label": "saga", "name": "Saga", "datatype": "series"}],
        )
        self.source = self.root / "sample.epub"
        self.source.write_bytes(b"fixture")
        with WritableCalibreDB(self.db_path) as writer:
            self.first = writer.add_book(
                "First", ["Rivera,Sam"], tags=["Café"], formats=[self.source]
            )
            self.second = writer.add_book("Second", ["Patina"], tags=["Other"])
            writer.set_custom_column(self.first, "#saga", "Story", series_index=2.5)
            writer.set_identifier(self.first, "ref", "Part 123")
            writer.set_preference(
                "user_categories",
                {
                    "Chosen": [
                        ["cafe", "Tags"],
                        ["rivera, Sam", "author"],
                        ["x", "unknown"],
                    ]
                },
            )
            writer.set_preference(
                "saved_searches", {"Part selection": 'identifiers:ref:~"Part [0-9]+"'}
            )

    def test_exact_author_matching_ignores_comma_padding(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search('authors:"=Rivera, Sam"'), {self.first})
            self.assertEqual(db.search('author:="Rivera,Sam"'), {self.first})
            self.assertEqual(db.search('authors:="Rivera"'), set())

    def test_quoted_identifiers_and_full_operand_validation(self):
        with CalibreDB(self.db_path) as db:
            for query in (
                'identifiers:ref:~"Part [0-9]+"',
                'identifiers:ref:^"part 123"',
            ):
                with self.subTest(query=query):
                    self.assertEqual(db.search(query), {self.first})
            with self.assertRaises(ParseException):
                db.search('title:="no such title" and rating:invalid')
            compiled = db.compile_search("")
            empty = ~compiled
            self.assertNotEqual(empty.expression, compiled.expression)
            self.assertEqual(empty.evaluate(), set())
            self.assertEqual(db.search(empty.expression), set())
            self.assertEqual((~empty).evaluate(), {self.first, self.second})

    def test_stored_identifier_operand_is_screened(self):
        with CalibreDB(self.db_path) as db:
            engine = SearchEngine(db, safe_regex=True)
            self.assertEqual(engine.search('search:"Part selection"'), {self.first})
            compiled = engine.compile('search:"Part selection"')
            with patch.object(
                engine, "_screen_regex", wraps=engine._screen_regex
            ) as screen:
                self.assertEqual(compiled.evaluate(), {self.first})
            screen.assert_any_call("Part [0-9]+")

    def test_user_category_members_use_search_comparisons(self):
        with CalibreDB(self.db_path) as db:
            membership = db.user_categories_for_books([self.second, self.first])
            self.assertEqual(db.search("@Chosen:true"), {self.first})
            self.assertEqual(
                membership[self.first]["Chosen"],
                [["cafe", "Tags"], ["rivera, Sam", "author"]],
            )
            self.assertEqual(membership[self.second]["Chosen"], [])

    def test_user_categories_share_the_engine_until_refresh(self):
        with (
            CalibreDB(self.db_path) as db,
            patch(
                "cquarry._db_search_provider.SearchEngine", wraps=SearchEngine
            ) as make,
        ):
            first = db.user_categories_for_books([self.first])
            self.assertTrue(first[self.first]["Chosen"])
            other = db.user_categories_for_books([self.second])
            self.assertEqual(other[self.second]["Chosen"], [])
            self.assertEqual(make.call_count, 1)
            db.refresh()
            self.assertEqual(db.user_categories_for_books([self.first]), first)
            self.assertEqual(make.call_count, 2)

    def test_empty_annotation_export_skips_titles(self):
        with CalibreDB(self.db_path) as db:
            queries = []
            db.conn.set_trace_callback(queries.append)
            self.assertEqual(db.export_annotations_markdown(), "")
            self.assertFalse(any("from books" in q.lower() for q in queries), queries)

    def test_warm_annotation_export_uses_the_book_index(self):
        note = {
            "type": "highlight",
            "uuid": "warm",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "highlighted_text": "A quotation",
        }
        with WritableCalibreDB(self.db_path) as writer:
            writer.merge_annotations(self.first, "EPUB", [note])
        with CalibreDB(self.db_path) as db:
            expected = db.export_annotations_markdown(book_ids=[self.first])
            self.assertIn("# First", expected)
            db.get_all_books()
            queries = []
            db.conn.set_trace_callback(queries.append)
            with patch.object(db, "_books_cache") as books:
                actual = db.export_annotations_markdown(book_ids=[self.first])
                books.__iter__.assert_not_called()
            self.assertEqual(actual, expected)
            self.assertFalse(any("from books" in q.lower() for q in queries), queries)

    def test_scoped_identifier_node_counts_spelling_outside_scope(self):
        with WritableCalibreDB(self.db_path) as writer:
            writer.conn.execute(
                "INSERT INTO identifiers (book, type, val) VALUES (?, 'REF', 'Other')",
                (self.second,),
            )
            writer.conn.commit()
        with CalibreDB(self.db_path) as db:
            (node,) = db.get_categories(book_ids=[self.first])["identifiers"]
            self.assertEqual(node["name"], "ref")
            self.assertEqual(node["id_set"], {self.first})
            self.assertEqual(node["search_expression"], "")

    def test_blank_format_rows_never_contribute_a_format_or_size(self):
        with WritableCalibreDB(self.db_path) as writer:
            writer.conn.executemany(
                "INSERT INTO data (book, format, name, uncompressed_size) VALUES (?, ?, 'Second', 42)",
                [(self.second, format) for format in ("", "   ", ".")],
            )
            writer.conn.commit()
        with CalibreDB(self.db_path) as db:
            single = db.get_book(self.second)
            bulk = next(row for row in db.get_all_books() if row["id"] == self.second)
            for row in (single, bulk):
                self.assertEqual(row["formats"], [])
                self.assertIsNone(row["size"])
            self.assertIn(self.second, find_formatless(db))

    def test_blank_dates_and_uuid_sort_last_in_both_directions(self):
        with WritableCalibreDB(self.db_path) as writer:
            writer.conn.execute(
                "UPDATE books SET timestamp = ' ', pubdate = '', last_modified = ' ', uuid = '' WHERE id = ?",
                (self.second,),
            )
            writer.conn.execute(
                "UPDATE books SET timestamp = '2000-01-02', pubdate = '2000-01-02', last_modified = '2000-01-02' WHERE id = ?",
                (self.first,),
            )
            writer.conn.commit()
        with CalibreDB(self.db_path) as db:
            for field in ("timestamp", "pubdate", "last_modified", "uuid"):
                for descending in (False, True):
                    with self.subTest(field=field, descending=descending):
                        self.assertEqual(
                            [
                                row["id"]
                                for row in db.list_books(
                                    sort=field, descending=descending
                                )
                            ],
                            [self.first, self.second],
                        )

    @unittest.skipUnless(os.name == "posix", "POSIX double-slash paths")
    def test_double_slash_path_is_a_file_not_an_authority(self):
        qualified = "//" + os.fspath(self.db_path).lstrip("/")
        with contextlib.closing(sqlite3.connect(db_uri_ro(qualified), uri=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM books").fetchone()[0], 2)

    def test_parity_disk_scan_ignores_fts_journal(self):
        (self.library / "full-text-search.db-journal").touch()
        with CalibreDB(self.db_path) as db:
            result = check_library_disk(db, parity=True)
        self.assertNotIn("full-text-search.db-journal", result["invalid_authors"])

    def test_trash_summary_ignores_unknown_opf_encoding(self):
        entry = self.library / ".caltrash" / "b" / "999"
        entry.mkdir(parents=True)
        (entry / "metadata.opf").write_bytes(
            b'<?xml version="1.0" encoding="nonexistent"?>'
            b"<package><metadata><title>Unreadable</title></metadata></package>"
        )
        (entry / "book.epub").write_bytes(b"format bytes")
        with CalibreDB(self.db_path) as db:
            (row,) = db.list_trash()
        self.assertEqual(row["book_id"], 999)
        self.assertEqual(row["category"], "book")
        self.assertIsNone(row["title"])
        self.assertIsNone(row["author"])
        self.assertEqual(row["formats"], ["EPUB"])
        self.assertEqual(row["files"], ["book.epub", "metadata.opf"])

    @unittest.skipUnless(os.name == "posix", "symlinks require platform support")
    def test_trash_summary_ignores_symlinked_sidecars(self):
        sidecar = self.root / "fixture.json"
        sidecar.write_text(json.dumps({"title": "External fixture"}), encoding="utf-8")
        entry = self.library / ".caltrash" / "b" / "999"
        entry.mkdir(parents=True)
        (entry / "metadata.json").symlink_to(sidecar)
        with CalibreDB(self.db_path) as db:
            (row,) = db.list_trash()
            self.assertIsNone(row["title"])
            self.assertFalse(row["restorable"])

    def test_export_rows_resolves_paths_in_one_bulk_query(self):
        with CalibreDB(self.db_path) as db:
            db.get_all_books()
            db.get_custom_columns()
            expected = db.get_format_path(self.first, "EPUB")
            statements = []
            db.conn.set_trace_callback(statements.append)
            rows = db.export_rows(
                ids=[self.first], include_paths=True, include_custom=False
            )
            db.conn.set_trace_callback(None)
            self.assertEqual(rows[0]["format_paths"], {"EPUB": expected})
            self.assertEqual(len(statements), 1, statements)
            self.assertIn("FROM data d JOIN books", statements[0])

    def test_multi_book_export_accepts_iterators_and_keeps_one_format_query(self):
        from unittest.mock import patch

        from cquarry.export import export_books

        with CalibreDB(self.db_path) as db:
            db.get_all_books()
            target = self.root / "bulk"
            statements = []
            db.conn.set_trace_callback(statements.append)
            with patch.object(
                db, "get_format_path", wraps=db.get_format_path
            ) as single:
                plan = plan_export(
                    db,
                    iter([self.first, self.second, self.first]),
                    target,
                    save_cover=False,
                    write_opf=False,
                    save_extra_files=False,
                )
            single.assert_not_called()
            self.assertEqual(
                sum("FROM data d JOIN books" in sql for sql in statements), 1
            )
            copied = export_books(
                db,
                iter([self.first, self.second]),
                target,
                save_cover=False,
                write_opf=False,
                save_extra_files=False,
            )
            self.assertEqual(copied, plan)
            self.assertEqual(
                [row.destination.read_bytes() for row in copied], [b"fixture"]
            )

    def test_multi_book_export_checks_each_selected_format_that_bulk_omits(self):
        from unittest.mock import patch

        with CalibreDB(self.db_path) as db:
            with (
                patch.object(
                    db,
                    "get_formats_bulk",
                    return_value={self.first: {"PDF": {"path": "a second format"}}},
                ),
                patch.object(
                    db, "get_format_path", side_effect=ValueError("unsafe format path")
                ) as single,
                self.assertRaisesRegex(ValueError, "unsafe format path"),
            ):
                plan_export(db, [self.first, self.second], self.root / "output")
            single.assert_called_once_with(self.first, "EPUB")

    def test_export_uses_custom_series_index_and_legal_windows_stem(self):
        with CalibreDB(self.db_path) as db:
            (operation,) = plan_export(
                db,
                [self.first],
                self.root / "output",
                template="{#saga}-{#saga_index}",
                save_cover=False,
                write_opf=False,
            )
        self.assertEqual(operation.destination.name, "Story-2.5.epub")
        self.assertEqual(
            _export_component(
                "CON.extension",
                asciiize=False,
                lowercase=False,
                replace_whitespace=False,
                byte_budget=5,
            ),
            "_CON",
        )

    def test_catalogue_errors_surface_without_emptying_caches(self):
        for method, table, args in (
            ("get_custom_columns", "FROM custom_columns", ()),
            ("get_virtual_libraries", "FROM preferences", ()),
            ("get_saved_searches", "FROM preferences", ()),
            ("get_annotations", "FROM annotations", (self.first,)),
            ("_annotations_text", "FROM annotations", (self.first,)),
            ("field", "FROM comments", (self.first, "comments")),
            ("field", "books_custom_column_1_link", (self.first, "#saga_index")),
            ("field", "FROM books_pages_link", (self.first, "pages")),
            ("get_all_books", "a.sort", ()),
            ("get_all_books", "item_order", ()),
            ("get_all_books", "uncompressed_size", ()),
            ("get_book", "a.sort", (self.first,)),
            ("get_book", "item_order", (self.first,)),
            ("get_book", "uncompressed_size", (self.first,)),
            ("get_formats", "uncompressed_size", (self.first,)),
            ("get_formats_bulk", "uncompressed_size", ()),
            ("format_path_index", "FROM data", ()),
            ("_format_size_groups", "FROM data", ()),
            ("get_format_stats", "FROM data", ()),
            ("get_categories", "FROM custom_column_1", ()),
            ("get_tag_browser_counts", "sqlite_master", ()),
            ("get_tag_browser_counts", "FROM custom_columns", ()),
            ("get_tag_browser_counts", "tag_browser_tags", ()),
            ("get_entities", "FROM tags", ("tags",)),
            ("get_comments", "FROM comments", ()),
            ("get_identifiers", "FROM identifiers", (self.first,)),
            ("get_page_metadata", "books_pages_link", ()),
            ("get_all_link_maps_for_book", "FROM books_tags_link", (self.first,)),
            (
                "get_all_link_maps_for_book",
                "books_custom_column_1_link",
                (self.first,),
            ),
            ("get_library_uuid", "FROM library_id", ()),
            ("schema_version", "user_version", ()),
            ("get_plugin_data", "FROM books_plugin_data", (self.first,)),
            ("get_dirtied_books", "FROM metadata_dirtied", ()),
            ("get_annotations_dirtied_books", "FROM annotations_dirtied", ()),
            ("get_feeds", "FROM feeds", ()),
        ):
            for message in ("database is locked", "disk I/O error"):
                with (
                    self.subTest(method=method, message=message),
                    CalibreDB(self.db_path) as db,
                ):
                    with (
                        patch.object(db, "conn", _FailingRead(db.conn, table, message)),
                        self.assertRaisesRegex(sqlite3.OperationalError, message),
                    ):
                        getattr(db, method)(*args)
                    # The failure must leave no degraded value in a cache.
                    with CalibreDB(self.db_path) as fresh:
                        self.assertEqual(
                            getattr(db, method)(*args), getattr(fresh, method)(*args)
                        )

    def test_trailing_dot_format_codes_are_skipped_by_every_reader(self):
        with WritableCalibreDB(self.db_path) as writer:
            writer.conn.execute(
                "INSERT INTO data (book, format, name, uncompressed_size) "
                "VALUES (?, 'epub.', 'Second', 42)",
                (self.second,),
            )
            writer.conn.commit()
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_book(self.second)["formats"], [])
            self.assertEqual(db.get_formats(self.second), {})
            self.assertNotIn(self.second, db.get_formats_bulk())
            self.assertNotIn(self.second, db.format_path_index().values())
            self.assertIn(self.second, find_formatless(db))
            self.assertNotIn(
                self.second, [r["book_id"] for r in find_missing_format_files(db)]
            )
        with WritableCalibreDB(self.db_path) as writer:
            writer.conn.execute("UPDATE data SET format = '../x' WHERE name = 'Second'")
            writer.conn.commit()
        with CalibreDB(self.db_path) as db, self.assertRaises(ValueError):
            db.get_formats(self.second)

    def test_content_search_rejects_folded_empty_queries_and_surfaces_io(self):
        with CalibreDB(self.db_path) as db:
            for snippets in (False, True):
                with self.assertRaises(ValueError):
                    db.search_book_text("\u0301", snippets=snippets)
            for message in ("database is locked", "disk I/O error"):
                with (
                    patch.object(
                        db,
                        "_fts_connect",
                        return_value=_FailingRead(db.conn, "FROM books_text", message),
                    ),
                    self.assertRaisesRegex(sqlite3.OperationalError, message),
                ):
                    db.search_book_text("fixture")

    def test_ascii_and_unicode_snippet_match_boundaries(self):
        self.assertEqual(
            _extract_folded_snippet(
                "An ASCII Cafe. Extra", "café", match_start="[", match_end="]"
            ),
            "An ASCII [Cafe]. Extra",
        )
        self.assertEqual(
            _extract_folded_snippet(
                "A Unicode Cafe\u0301. Extra", "café", match_start="[", match_end="]"
            ),
            "A Unicode [Cafe\u0301]. Extra",
        )


if __name__ == "__main__":
    unittest.main()
