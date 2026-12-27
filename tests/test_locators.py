"""Passage locators verified against the exact bytes on disk (issue #306)."""

import hashlib
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace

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
        self.assertEqual(
            anchor_identity(PdfPage(3, coordinates=(1.5, 2.0))),
            anchor_identity(PdfPage(3, coordinates=(1.5, 2.0))),
        )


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

    def _sidecar_row(self, sha1=None):
        sidecar = os.path.join(os.path.dirname(self.path), "full-text-search.db")
        with closing(sqlite3.connect(sidecar)) as conn, conn:
            conn.executescript(_SCHEMA)
            if sha1 is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO books_text (book, timestamp, format,"
                    " format_hash) VALUES (?, 1.0, 'EPUB', ?)",
                    (self.book, sha1),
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


if __name__ == "__main__":
    unittest.main()
