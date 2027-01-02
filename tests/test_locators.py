"""Passage locators verified against the exact bytes on disk (issue #306)."""

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace

from cquarry.annotations import build_cfi_range, collapse_cfi
from cquarry.db import CalibreDB
from cquarry.locators import (
    BoundedQuote,
    DjVuPage,
    EpubCfi,
    EpubTextOffset,
    PdfPage,
    ResolvedPassage,
    ResolverAnswer,
    anchor_identity,
    codepoint_index,
    href_key,
    locators_from_snapshot,
    make_locator,
    to_readium_locator,
    utf16_units,
    verify_locator,
)
from cquarry.reading_state import snapshot_reading_state
from cquarry.write import WritableCalibreDB, create_library

_CFIDB = "epubcfi(/6/4!/4/2:24)"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS dirtied_formats (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    format TEXT NOT NULL COLLATE NOCASE, in_progress INTEGER NOT NULL DEFAULT FALSE,
    UNIQUE(book, format));
CREATE TABLE IF NOT EXISTS books_text (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    timestamp REAL NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
    format_hash TEXT NOT NULL COLLATE NOCASE, format_size INTEGER NOT NULL DEFAULT 0,
    searchable_text TEXT NOT NULL DEFAULT '', text_size INTEGER NOT NULL DEFAULT 0,
    text_hash TEXT NOT NULL COLLATE NOCASE DEFAULT '', err_msg TEXT DEFAULT '',
    UNIQUE(book, format));
"""


def _witness(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TestLocatorConstruction(unittest.TestCase):
    def test_digest_is_deterministic_and_recorded(self):
        locator = make_locator(
            book_uuid="uuid-1",
            format="epub",
            representation_digest="a" * 64,
            anchor=EpubCfi(_CFIDB),
        )
        again = make_locator(
            book_uuid="uuid-1",
            format="EPUB",
            representation_digest="A" * 64,
            anchor=EpubCfi(_CFIDB),
        )
        self.assertEqual(locator, again)
        self.assertEqual(locator.digest(), again.digest())
        self.assertEqual(locator.to_dict()["locator_digest"], locator.digest())

    def test_locator_metadata_and_anchor_text_must_encode_as_utf8(self):
        base = {
            "book_uuid": "book",
            "format": "EPUB",
            "representation_digest": "a" * 64,
            "anchor": EpubCfi(_CFIDB),
        }
        for changes in (
            {"book_uuid": "\ud800"},
            {"library_uuid": "\ud800"},
            {"extraction_version": "\ud800"},
            {"format": "\ud800"},
            {"anchor": EpubTextOffset(0, 0, "code_points", href="\ud800")},
            {"anchor": PdfPage(1, printed_label="\ud800")},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(ValueError, "UTF-8"),
            ):
                make_locator(**(base | changes))

    def test_quote_witness_must_match_text(self):
        quote = BoundedQuote("exact words", "code_points", _witness("exact words"))
        self.assertEqual(quote.witness_digest, _witness("exact words"))
        with self.assertRaises(ValueError):
            make_locator(
                book_uuid="u",
                format="EPUB",
                representation_digest="a" * 64,
                anchor=EpubCfi(_CFIDB),
                quote=BoundedQuote("exact words", "code_points", "b" * 64),
            )

    def test_quote_bound_is_enforced(self):
        locator = make_locator(
            book_uuid="u",
            format="EPUB",
            representation_digest="a" * 64,
            anchor=EpubCfi(_CFIDB),
            quote=BoundedQuote("x" * 12, "code_points", _witness("x" * 12)),
            max_quote_chars=12,
        )
        self.assertEqual(locator.quote.text, "x" * 12)
        with self.assertRaises(ValueError):
            make_locator(
                book_uuid="u",
                format="EPUB",
                representation_digest="a" * 64,
                anchor=EpubCfi(_CFIDB),
                quote=BoundedQuote("y", "code_points", _witness("y")),
                max_quote_chars=0,
            )

    def test_quote_convention_is_validated(self):
        with self.assertRaises(ValueError):
            make_locator(
                book_uuid="u",
                format="EPUB",
                representation_digest="a" * 64,
                anchor=EpubCfi(_CFIDB),
                quote=BoundedQuote("t", "characters", _witness("t")),
            )

    def test_non_finite_coordinates_are_refused(self):
        # A locator whose documented serialization crashes must never
        # construct (review finding, 2026-12-27).
        for bad in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                make_locator(
                    book_uuid="u",
                    format="PDF",
                    representation_digest="a" * 64,
                    anchor=PdfPage(1, coordinates=(bad, 1.0)),
                )

    def test_wrong_types_are_type_errors(self):
        with self.assertRaises(TypeError):
            make_locator(
                book_uuid="u",
                format=7,
                representation_digest="a" * 64,
                anchor=EpubCfi(_CFIDB),
            )
        with self.assertRaises(TypeError):
            make_locator(
                book_uuid="u",
                format="EPUB",
                representation_digest=None,
                anchor=EpubCfi(_CFIDB),
            )

    def test_malformed_locators_are_refused(self):
        cases = [
            {
                "book_uuid": "u",
                "format": "EPUB",
                "representation_digest": "zz",
                "anchor": EpubCfi(_CFIDB),
            },
            {
                "book_uuid": "u",
                "format": "EPUB",
                "representation_digest": "a" * 64,
                "anchor": EpubCfi("not a cfi at all"),
            },
            {
                "book_uuid": "u",
                "format": "EPUB",
                "representation_digest": "a" * 64,
                "anchor": EpubTextOffset(-1, 0, "code_points"),
            },
            {
                "book_uuid": "u",
                "format": "EPUB",
                "representation_digest": "a" * 64,
                "anchor": EpubTextOffset(0, -4, "code_points"),
            },
            {
                "book_uuid": "u",
                "format": "EPUB",
                "representation_digest": "a" * 64,
                "anchor": EpubTextOffset(0, 4, "characters"),
            },
            {
                "book_uuid": "u",
                "format": "EPUB",
                "representation_digest": "a" * 64,
                "anchor": PdfPage(0),
            },
            {
                "book_uuid": "u",
                "format": "EPUB",
                "representation_digest": "a" * 64,
                "anchor": DjVuPage(0),
            },
            {
                "book_uuid": "  ",
                "format": "EPUB",
                "representation_digest": "a" * 64,
                "anchor": EpubCfi(_CFIDB),
            },
        ]
        for case in cases:
            with self.assertRaises(ValueError):
                make_locator(**case)
        with self.assertRaises(TypeError):
            make_locator(
                book_uuid="u",
                format="EPUB",
                representation_digest="a" * 64,
                anchor="epubcfi(/4)",
            )

    def test_printed_label_is_recorded_never_inferred(self):
        physical = make_locator(
            book_uuid="u",
            format="PDF",
            representation_digest="a" * 64,
            anchor=PdfPage(12, printed_label="vii"),
        )
        self.assertEqual(physical.anchor.printed_label, "vii")
        self.assertEqual(anchor_identity(physical.anchor), anchor_identity(PdfPage(12)))
        self.assertNotIn("vii", anchor_identity(physical.anchor))

    def test_anchor_identities_are_position_only(self):
        self.assertEqual(anchor_identity(EpubCfi(_CFIDB)), f"epub-cfi:{_CFIDB}")
        self.assertEqual(
            anchor_identity(EpubTextOffset(2, 10, "utf16_units")),
            "epub-text:2:10:utf16_units",
        )
        self.assertEqual(anchor_identity(DjVuPage(7)), "djvu-page:7")
        identity = anchor_identity(PdfPage(3, coordinates=(1.5, 2.0)))
        self.assertEqual(identity, "pdf-page:3:1.5,2.0")
        self.assertEqual(identity, anchor_identity(PdfPage(3, "iii", (1.5, 2.0))))


class TestOffsetMath(unittest.TestCase):
    def test_astral_characters_cost_two_units(self):
        text = "a\U0001f600b"  # a, astral emoji, b
        self.assertEqual(utf16_units(text, 1), 1)
        self.assertEqual(utf16_units(text, 2), 3)
        self.assertEqual(utf16_units(text, 3), 4)
        self.assertEqual(codepoint_index(text, 3), 2)
        self.assertEqual(codepoint_index(text, 4), 3)
        self.assertEqual(codepoint_index(text, utf16_units(text, 3)), 3)

    def test_combining_marks_cost_one_unit(self):
        text = "e\u0301clair"  # e + combining acute
        self.assertEqual(utf16_units(text, 2), 2)
        self.assertEqual(codepoint_index(text, 1), 1)
        self.assertEqual(codepoint_index(text, 2), 2)

    def test_hebrew_rtl_round_trips(self):
        text = (
            "\u05d1\u05e8\u05d5\u05da \u05d4\u05d5\u05d0 \u05d4\u05de\u05e7\u05d5\u05dd"
        )
        for index in range(len(text) + 1):
            self.assertEqual(codepoint_index(text, utf16_units(text, index)), index)

    def test_mid_surrogate_offset_is_refused(self):
        text = "a\U0001f600b"
        with self.assertRaises(ValueError):
            codepoint_index(text, 2)
        with self.assertRaises(ValueError):
            codepoint_index(text, 99)
        with self.assertRaises(ValueError):
            utf16_units(text, 99)
        with self.assertRaises(ValueError):
            utf16_units(text, -1)

    def test_end_of_text_is_a_position(self):
        self.assertEqual(codepoint_index("ab", 2), 2)


class TestHrefKey(unittest.TestCase):
    def test_decodes_percent_encoding_and_drops_fragments(self):
        self.assertEqual(href_key("chapter%20one.xhtml#frag"), "chapter one.xhtml")
        self.assertEqual(href_key("a#b#c"), "a")

    def test_hostile_content_stays_opaque(self):
        hostile = "x<?xml bom><!DOCTYPE b [<!ENTITY a 'aaaa'>]>&a;.xhtml"
        self.assertEqual(href_key(hostile), hostile)
        self.assertEqual(href_key("%zz"), "%zz")

    def test_requires_a_string(self):
        with self.assertRaises(TypeError):
            href_key(None)


class TestVerify(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(self.root, "lib"))
        self.data = b"epub bytes one"
        source = os.path.join(self.root, "Alpha.epub")
        with open(source, "wb") as f:
            f.write(self.data)
        with WritableCalibreDB(self.path) as wdb:
            self.book = wdb.add_book("Alpha", ["A"], formats=[source])
        with CalibreDB(self.path) as db:
            self.uuid = db.get_book(self.book)["uuid"]
            self.digest = db.format_hash(self.book, "EPUB")

    def _sidecar_row(self, sha1=None, size=None):
        sidecar = os.path.join(os.path.dirname(self.path), "full-text-search.db")
        with closing(sqlite3.connect(sidecar)) as conn, conn:
            conn.executescript(_SCHEMA)
            if sha1 is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO books_text (book, timestamp, format,"
                    " format_hash, format_size) VALUES (?, 1.0, 'EPUB', ?, ?)",
                    (self.book, sha1, len(self.data) if size is None else size),
                )

    def _locator(self, **kwargs):
        base = {
            "book_uuid": self.uuid,
            "format": "EPUB",
            "representation_digest": self.digest,
            "anchor": EpubCfi(_CFIDB),
        }
        base.update(kwargs)
        return make_locator(**base)

    def _verify(self, locator, resolvers=None, **kwargs):
        with CalibreDB(self.path) as db:
            return verify_locator(db, locator, resolvers, **kwargs)

    def test_verified_with_matching_quote(self):
        quote = BoundedQuote("the passage", "code_points", _witness("the passage"))
        locator = self._locator(quote=quote)

        def resolver(anchor, representation, loc):
            return ResolverAnswer(
                "resolved", (ResolvedPassage("the passage", "code_points", 24),)
            )

        result = self._verify(locator, {EpubCfi: resolver})
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.representation_state, "verified")
        (passage,) = result.resolved
        self.assertEqual(passage.text, "the passage")

    def test_unsupported_without_resolver(self):
        result = self._verify(self._locator())
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(result.representation_state, "verified")
        self.assertEqual(result.resolved, ())
        # mapping dispatch: only PdfPage has a resolver, the CFI does not
        mapping = {PdfPage: lambda *a: ResolverAnswer("resolved")}
        result = self._verify(self._locator(), mapping)
        self.assertEqual(result.status, "unsupported")

    def test_relocated_bytes_are_stale(self):
        locator = self._locator()
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(self.book, "EPUB")
        with open(stored, "wb") as f:
            f.write(b"epub bytes two")
        result = self._verify(locator)
        self.assertEqual(result.status, "stale")
        self.assertEqual(result.representation_state, "stale")

    def test_unresolved_when_passage_differs(self):
        # a different translation: the anchor resolves to other words
        quote = BoundedQuote("the passage", "code_points", _witness("the passage"))
        locator = self._locator(quote=quote)

        def resolver(anchor, representation, loc):
            return ResolverAnswer(
                "resolved", (ResolvedPassage("el pasaje", "code_points", 24),)
            )

        result = self._verify(locator, {EpubCfi: resolver})
        self.assertEqual(result.status, "unresolved")
        self.assertIn("witness", result.reason)

    def test_ambiguous_on_repeated_passage(self):
        def resolver(anchor, representation, loc):
            return ResolverAnswer(
                "resolved",
                (
                    ResolvedPassage("same", "code_points"),
                    ResolvedPassage("same", "code_points"),
                ),
            )

        result = self._verify(self._locator(), {EpubCfi: resolver})
        self.assertEqual(result.status, "ambiguous")

    def test_unresolved_when_resolver_finds_nothing(self):
        result = self._verify(
            self._locator(),
            {EpubCfi: lambda *a: ResolverAnswer("unresolved", detail="no match")},
        )
        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "no match")

    def test_resolver_exception_is_reported_not_raised(self):
        def resolver(anchor, representation, loc):
            raise SyntaxError("malformed XML in spine member")

        result = self._verify(self._locator(), {EpubCfi: resolver})
        self.assertEqual(result.status, "unknown")
        self.assertIn("SyntaxError", result.reason)

    def test_unsafe_path_and_unregistered_format_have_distinct_states(self):
        from unittest.mock import patch

        with CalibreDB(self.path) as db:
            locator = self._locator()
            self.assertEqual(
                verify_locator(db, replace(locator, format="PDF")).representation_state,
                "absent",
            )
            with patch.object(
                db, "get_format_path", side_effect=ValueError("unsafe format path")
            ):
                self.assertEqual(
                    verify_locator(db, locator).representation_state, "unreadable"
                )

    def test_unknown_book_and_absent_file(self):
        locator = self._locator(book_uuid="no-such-uuid")
        result = self._verify(locator)
        self.assertEqual(result.status, "unknown")
        self.assertIn("UUID", result.reason)
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(self.book, "EPUB")
        os.unlink(stored)
        result = self._verify(self._locator())
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.representation_state, "absent")

    def test_text_index_states(self):
        locator = self._locator()
        self._sidecar_row(hashlib.sha1(self.data).hexdigest())
        result = self._verify(locator)
        self.assertEqual(result.text_index, "aligned")
        self._sidecar_row("0" * 40)
        result = self._verify(locator)
        self.assertEqual(result.text_index, "stale")
        self._sidecar_sql("DELETE FROM books_text")
        result = self._verify(locator)
        self.assertEqual(result.text_index, "absent")
        self._sidecar_sql("DROP TABLE books_text")
        result = self._verify(locator)
        self.assertEqual(result.text_index, "unreadable")
        result = self._verify(locator, check_text_index=False)
        self.assertEqual(result.text_index, "not_checked")

    def _sidecar_sql(self, sql):
        sidecar = os.path.join(os.path.dirname(self.path), "full-text-search.db")
        with closing(sqlite3.connect(sidecar)) as conn, conn:
            conn.execute(sql)

    def test_no_sidecar_is_not_checked(self):
        result = self._verify(self._locator())
        self.assertEqual(result.text_index, "not_checked")


class TestFromSnapshot(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(self.root, "lib"))
        source = os.path.join(self.root, "Alpha.epub")
        with open(source, "wb") as f:
            f.write(b"epub bytes")
        with WritableCalibreDB(self.path) as wdb:
            self.book = wdb.add_book("Alpha", ["A"], formats=[source])
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT INTO annotations (book, format, user_type, user,"
                " timestamp, annot_id, annot_type, annot_data)"
                " VALUES (?, 'EPUB', 'local', 'viewer', 1.0, 'a1', 'highlight', ?)",
                (
                    self.book,
                    (
                        '{"type": "highlight", "highlighted_text": "kept words",'
                        ' "start_cfi": "epubcfi(/6/4!/4/2:0)",'
                        ' "end_cfi": "epubcfi(/6/4!/4/2:9)"}'
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO annotations (book, format, user_type, user,"
                " timestamp, annot_id, annot_type, annot_data)"
                " VALUES (?, 'EPUB', 'local', 'viewer', 1.0, 'pdfish',"
                " 'highlight', ?)",
                (
                    self.book,
                    (
                        '{"type": "highlight", "highlighted_text": "pdf words",'
                        ' "start_cfi": "page 3 paragraph 2"}'
                    ),
                ),
            )
        with CalibreDB(self.path) as db:
            self.snapshot = snapshot_reading_state(
                db, self.book, "EPUB", include_payload=True
            )

    def test_callers_can_build_a_range_from_separate_snapshot_points(self):
        with CalibreDB(self.path) as db:
            locators = locators_from_snapshot(db, self.snapshot)
        start, end = (
            locator.anchor.cfi
            for locator in locators
            if isinstance(locator.anchor, EpubCfi)
        )
        range_cfi = build_cfi_range(start, end)
        self.assertEqual(range_cfi, "epubcfi(/6/4!/4/2,:0,:9)")
        self.assertEqual(collapse_cfi(range_cfi), start)
        self.assertEqual(collapse_cfi(range_cfi, to_end=True), end)

    def test_a_snapshot_keeps_offset_ranges(self):
        cfi = "epubcfi(/6/4!/4/2,:0,:9)"
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT INTO annotations (book, format, user_type, user, timestamp,"
                " annot_id, annot_type, annot_data)"
                " VALUES (?, 'EPUB', 'local', 'viewer', 2.0, 'range', 'highlight', ?)",
                (
                    self.book,
                    json.dumps(
                        {
                            "type": "highlight",
                            "highlighted_text": "whole range",
                            "start_cfi": cfi,
                        }
                    ),
                ),
            )
        with CalibreDB(self.path) as db:
            snapshot = snapshot_reading_state(
                db, self.book, "EPUB", include_payload=True
            )
            found = {
                locator.anchor.cfi: locator.quote.text
                for locator in locators_from_snapshot(db, snapshot)
            }
        self.assertEqual(found.get(cfi), "whole range")

    def test_empty_snapshot_still_validates_quote_limit(self):
        empty = replace(self.snapshot, anchors=(), annotations_payload=())
        with CalibreDB(self.path) as db:
            for limit, error in ((0, ValueError), (True, TypeError), (None, TypeError)):
                with self.subTest(limit=limit), self.assertRaises(error):
                    locators_from_snapshot(db, empty, max_quote_chars=limit)

    def test_builds_locators_with_quote_from_snapshot(self):
        with CalibreDB(self.path) as db:
            locators = locators_from_snapshot(db, self.snapshot)
        self.assertEqual(len(locators), 2)  # start and end of the live highlight
        self.assertEqual(
            {locator.anchor.cfi for locator in locators},
            {"epubcfi(/6/4!/4/2:0)", "epubcfi(/6/4!/4/2:9)"},
        )
        self.assertEqual(locators[0].quote.text, "kept words")
        self.assertEqual(locators[0].quote.witness_digest, _witness("kept words"))
        self.assertEqual(locators[0].representation_digest, self.snapshot.format_digest)

    def test_requires_payload_and_digest(self):
        with CalibreDB(self.path) as db:
            summary = snapshot_reading_state(db, self.book, "EPUB")
            with self.assertRaises(ValueError):
                locators_from_snapshot(db, summary)
            digestless = replace(
                self.snapshot, format_digest=None, format_state="absent"
            )
            with self.assertRaises(ValueError):
                locators_from_snapshot(db, digestless)

    def test_the_same_annot_id_across_users_does_not_swap_quotes(self):
        # Two annotations sharing one annot_id, from different users:
        # keying rows by annot_id alone swapped or dropped quotes (#361).
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT INTO annotations (book, format, user_type, user,"
                " timestamp, annot_id, annot_type, annot_data)"
                " VALUES (?, 'EPUB', 'local', 'other-reader', 0.5, 'a1',"
                " 'bookmark', ?)",
                (self.book, '{"type": "bookmark", "pos": "epubcfi(/6/4!/4/4)"}'),
            )
        with CalibreDB(self.path) as db:
            snapshot = snapshot_reading_state(
                db, self.book, "EPUB", include_payload=True
            )
            locators = locators_from_snapshot(db, snapshot)
        by_cfi = {locator.anchor.cfi: locator for locator in locators}
        self.assertEqual(by_cfi["epubcfi(/6/4!/4/2:0)"].quote.text, "kept words")
        self.assertEqual(by_cfi["epubcfi(/6/4!/4/2:9)"].quote.text, "kept words")
        # The bookmark keeps its own locator, with no borrowed quote.
        self.assertIsNone(by_cfi["epubcfi(/6/4!/4/4)"].quote)

    def test_lone_surrogate_in_payload_raises_valueerror(self):
        # The JSON escape keeps the surrogate through SQLite and the
        # payload parse; the witness construction must surface it as the
        # contract error, not a raw UnicodeEncodeError (#385).
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT INTO annotations (book, format, user_type, user,"
                " timestamp, annot_id, annot_type, annot_data)"
                " VALUES (?, 'EPUB', 'local', 'viewer', 1.0, 'surro',"
                " 'highlight', ?)",
                (
                    self.book,
                    (
                        '{"type": "highlight", "highlighted_text": "\\ud800",'
                        ' "start_cfi": "epubcfi(/6/4!/4/2:0)"}'
                    ),
                ),
            )
        with CalibreDB(self.path) as db:
            snapshot = snapshot_reading_state(
                db, self.book, "EPUB", include_payload=True
            )
            with self.assertRaises(ValueError):
                locators_from_snapshot(db, snapshot)


class TestLocators361Regressions(TestVerify):
    """Issue #361: full-parse anchors, strict construction, resolver
    verdicts, and the honest text-index states."""

    def test_trailing_garbage_is_not_a_parseable_cfi(self):
        for bad in (
            "/4/2<script>alert(1)</script>",
            "epubcfi(/4/2)extra",
            "/4/2 xyz",
            "/4/2junk",
            "/4/2\n",
        ):
            with self.assertRaises(ValueError, msg=bad):
                make_locator(
                    book_uuid="b",
                    format="EPUB",
                    representation_digest="a" * 64,
                    anchor=EpubCfi(bad),
                )

    def test_ranges_without_a_step_in_each_endpoint_are_accepted(self):
        # Issue #580: build_cfi_range() writes these.
        point = "epubcfi(/6/4!/4/2%s)"
        built = build_cfi_range(point % ":0", point % ":10")
        self.assertEqual(built, "epubcfi(/6/4!/4/2,:0,:10)")
        good = (built, "epubcfi(/6/4!/4/2,,:10)", "epubcfi(/6/4!/4,/2:1,/4:3)")
        for cfi in good:
            with self.subTest(cfi=cfi):
                locator = make_locator(
                    book_uuid="b",
                    format="EPUB",
                    representation_digest="a" * 64,
                    anchor=EpubCfi(cfi),
                )
                self.assertEqual(locator.anchor.cfi, cfi)
        for bad in (
            "epubcfi(/6/4,:a,:10)",
            "epubcfi(/6/4!/4/2,:0,:10)extra",
            "epubcfi(/6/4!/4/2,:0,:10)\n",
            "epubcfi(/6/4!/4/2,:0)",
            "epubcfi(,:0,:10)",
            "epubcfi()",
        ):
            with self.subTest(cfi=bad), self.assertRaises(ValueError):
                make_locator(
                    book_uuid="b",
                    format="EPUB",
                    representation_digest="a" * 64,
                    anchor=EpubCfi(bad),
                )

    def test_wrong_types_raise_typeerror_per_the_contract(self):
        for kwargs, exc in (
            ({"book_uuid": 123}, TypeError),
            ({"library_uuid": 123}, TypeError),
            ({"extraction_version": 123}, TypeError),
            ({"anchor": EpubCfi(123)}, TypeError),
            ({"max_quote_chars": True}, TypeError),
        ):
            base = {
                "book_uuid": "b",
                "format": "EPUB",
                "representation_digest": "a" * 64,
                "anchor": EpubCfi("/4/2"),
            }
            base.update(kwargs)
            with self.assertRaises(exc, msg=kwargs):
                make_locator(**base)
        with self.assertRaises(ValueError):
            make_locator(
                book_uuid="b",
                format="EPUB",
                representation_digest="a" * 64,
                anchor=EpubCfi("/4/2"),
                max_quote_chars=-5,
            )
        with self.assertRaises(ValueError):
            make_locator(
                book_uuid="b",
                format="EPUB",
                representation_digest="a" * 64,
                anchor=PdfPage(1, printed_label="   "),
            )

    def test_a_lone_surrogate_quote_is_refused(self):
        with self.assertRaises(ValueError):
            make_locator(
                book_uuid="b",
                format="EPUB",
                representation_digest="a" * 64,
                anchor=EpubCfi("/4/2"),
                quote=BoundedQuote("\ud800word", "code_points", _witness("x")),
            )

    def test_an_unknown_resolver_outcome_never_verifies(self):
        locator = self._locator()
        for answer in (
            ResolverAnswer("bogus", ()),
            None,
            {"outcome": "resolved"},
        ):
            result = self._verify(
                locator,
                resolvers=lambda *a, _answer=answer: _answer,
            )
            self.assertEqual(result.status, "unknown", answer)

    def test_text_index_states_honor_dirty_failed_and_size(self):
        import hashlib as _hashlib

        locator = self._locator()
        self._sidecar_row(_hashlib.sha1(self.data).hexdigest())
        result = self._verify(locator)
        self.assertEqual(result.text_index, "aligned")
        # A queued re-extraction means the index is not aligned even
        # though the hash matches (#361).
        with (
            closing(
                sqlite3.connect(
                    os.path.join(os.path.dirname(self.path), "full-text-search.db")
                )
            ) as conn,
            conn,
        ):
            conn.execute(
                "INSERT OR REPLACE INTO dirtied_formats (book, format)"
                " VALUES (?, 'EPUB')",
                (self.book,),
            )
        self.assertEqual(self._verify(locator).text_index, "dirty")
        # A recorded error is failed, and a size drift is stale.
        with (
            closing(
                sqlite3.connect(
                    os.path.join(os.path.dirname(self.path), "full-text-search.db")
                )
            ) as conn,
            conn,
        ):
            conn.execute("DELETE FROM dirtied_formats")
            conn.execute(
                "UPDATE books_text SET err_msg = 'boom', format_size = 0"
                " WHERE book = ?",
                (self.book,),
            )
        self.assertEqual(self._verify(locator).text_index, "failed")
        with (
            closing(
                sqlite3.connect(
                    os.path.join(os.path.dirname(self.path), "full-text-search.db")
                )
            ) as conn,
            conn,
        ):
            conn.execute(
                "UPDATE books_text SET err_msg = '', format_size = 999 WHERE book = ?",
                (self.book,),
            )
        self.assertEqual(self._verify(locator).text_index, "stale")


class TestLocators385Regressions(TestVerify):
    """Issue #385: pre-extraction dirty state and payload text guards."""

    def test_dirtied_without_books_text_reports_dirty(self):
        # A newly added format sits in dirtied_formats before its first
        # extraction; "absent" claimed the index described nothing rather
        # than that it was about to (#385).
        locator = self._locator()
        self._sidecar_row(hashlib.sha1(self.data).hexdigest())
        self.assertEqual(self._verify(locator).text_index, "aligned")
        self._sidecar_sql("DELETE FROM books_text")
        self._sidecar_sql(
            f"INSERT INTO dirtied_formats (book, format) VALUES ({self.book}, 'EPUB')"
        )
        self.assertEqual(self._verify(locator).text_index, "dirty")

    def test_dirtied_format_match_is_case_insensitive(self):
        locator = self._locator()
        self._sidecar_row(hashlib.sha1(self.data).hexdigest())
        self._sidecar_sql(
            f"INSERT INTO dirtied_formats (book, format) VALUES ({self.book}, 'epub')"
        )
        self.assertEqual(self._verify(locator).text_index, "dirty")


class TestLocators392Regressions(unittest.TestCase):
    """Issue #392: bounded surrounding context on BoundedQuote, digest
    stability for context-free locators, and the advisory Readium
    Locator projection."""

    def _quote(self, before=None, after=None):
        return BoundedQuote(
            "highlighted words",
            "code_points",
            hashlib.sha256(b"highlighted words").hexdigest(),
            before=before,
            after=after,
        )

    def _locator(self, quote, anchor=None):
        return make_locator(
            book_uuid="11111111-1111-4111-8111-111111111111",
            format="EPUB",
            representation_digest="a" * 64,
            anchor=anchor or EpubCfi("epubcfi(/6/4!/4/2:0)"),
            quote=quote,
        )

    def test_context_rides_only_when_recorded(self):
        plain = self._locator(self._quote())
        recorded = self._locator(self._quote(before="before words ", after=" after"))
        plain_quote = plain.to_dict()["quote"]
        self.assertNotIn("before", plain_quote)
        self.assertNotIn("after", plain_quote)
        self.assertEqual(
            sorted(plain_quote),
            ["offset_convention", "text", "witness_digest"],
        )
        self.assertEqual(recorded.to_dict()["quote"]["before"], "before words ")
        # context is locator identity: different digests
        self.assertNotEqual(plain.digest(), recorded.digest())

    def test_context_validation(self):
        with self.assertRaises(TypeError):
            self._locator(self._quote(before=5))
        with self.assertRaises(ValueError):
            self._locator(self._quote(before="bad \ud800"))
        with self.assertRaises(ValueError):
            self._locator(self._quote(after="x" * 201))
        # the context cap is a per-call bound, not a constant
        with self.assertRaises(ValueError):
            make_locator(
                book_uuid="11111111-1111-4111-8111-111111111111",
                format="EPUB",
                representation_digest="a" * 64,
                anchor=EpubCfi("epubcfi(/6/4)"),
                quote=self._quote(before="x" * 6),
                max_context_chars=5,
            )
        with self.assertRaises(TypeError):
            make_locator(
                book_uuid="11111111-1111-4111-8111-111111111111",
                format="EPUB",
                representation_digest="a" * 64,
                anchor=EpubCfi("epubcfi(/6/4)"),
                quote=self._quote(),
                max_context_chars=True,
            )

    def test_readium_projection(self):
        projected = to_readium_locator(
            self._locator(self._quote(before="prior ", after="next"))
        )
        self.assertEqual(
            projected["href"], "urn:uuid:11111111-1111-4111-8111-111111111111"
        )
        self.assertEqual(projected["locations"]["fragments"], ["epubcfi(/6/4!/4/2:0)"])
        self.assertEqual(
            projected["text"],
            {
                "highlight": "highlighted words",
                "before": "prior ",
                "after": "next",
            },
        )
        self.assertEqual(projected["cquarry"]["representation_digest"], "a" * 64)
        # a text-offset anchor with a known href uses it as the fragment
        offset = to_readium_locator(
            self._locator(
                self._quote(),
                anchor=EpubTextOffset(4, 12, "code_points", href="chapter1.xhtml"),
            )
        )
        self.assertEqual(offset["locations"]["fragments"], ["chapter1.xhtml"])
        self.assertEqual(offset["cquarry"]["text_anchor"]["offset"], 12)
        # pages keep their printed number in the extension
        page = to_readium_locator(
            self._locator(
                self._quote(),
                anchor=PdfPage(7, printed_label="vii", coordinates=(1.0, 2.0)),
            )
        )
        self.assertEqual(page["locations"], {"fragments": ["page=7"], "position": 7})
        self.assertEqual(page["cquarry"]["coordinates"], [1.0, 2.0])
        self.assertEqual(page["cquarry"]["page"], 7)
        self.assertEqual(page["cquarry"]["printed_label"], "vii")


if __name__ == "__main__":
    unittest.main()
