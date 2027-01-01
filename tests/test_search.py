"""Tests for the search engine: grammar (parser), matching, and DB integration.

The grammar cases are adapted from Calibre's own search_query_parser_test.py so
the parser stays faithful to Calibre's syntax. The matching battery runs against
an in-memory provider (no DB), and a final block exercises the full stack via a
temporary SQLite fixture shaped like a Calibre metadata.db.
"""

import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta

from cquarry.db import CalibreDB
from cquarry.search import DT_BOOL, ParseException, SearchEngine, _Parser

# --- In-memory provider for engine tests -----------------------------------

BOOKS = {
    1: {
        "title": "A Game of Thrones",
        "authors": ["George R. R. Martin"],
        "tags": ["Fic.Fantasy.Epic"],
        "series": "A Song of Ice and Fire",
        "publisher": "Bantam",
        "rating": 5,
        "formats": ["EPUB"],
        "languages": ["eng"],
        "pubdate": "1996-08-01",
        "timestamp": "2024-01-10",
        "cover": True,
        "identifiers": {"isbn": "9780553103540"},
        "comments": "A sprawling fantasy epic",
    },
    2: {
        "title": "Mistborn",
        "authors": ["Brandon Sanderson"],
        "tags": ["Fic.Fantasy"],
        "series": "Mistborn",
        "publisher": "Tor",
        "rating": 4,
        "formats": ["EPUB", "MOBI"],
        "languages": ["eng"],
        "pubdate": "2006-07-17",
        "timestamp": "2025-03-01",
        "cover": True,
        "identifiers": {"isbn": "9780765311788", "goodreads": "68428"},
        "comments": "Allomancy and heists",
    },
    3: {
        "title": "Dune",
        "authors": ["Frank Herbert"],
        "tags": ["Fic.SciFi"],
        "series": "",
        "publisher": "Chilton",
        "rating": None,
        "formats": ["PDF"],
        "languages": ["eng"],
        "pubdate": "1965-08-01",
        "timestamp": "2023-06-01",
        "cover": False,
        "identifiers": {},
        "comments": "",
    },
    4: {
        "title": "Beär Facts",
        "authors": ["A. Author"],
        "tags": ["NonFic.Nature"],
        "series": "",
        "publisher": "P",
        "rating": 3,
        "formats": ["EPUB"],
        "languages": ["fra"],
        "pubdate": "2020-01-01",
        "timestamp": "2025-05-01",
        "cover": True,
        "identifiers": {},
        "comments": "",
    },
}
VLS = {
    "Fantasy": 'tags:"Fic.Fantasy"',
    "Epic": 'tags:"Fic.Fantasy.Epic"',
    "Loop": "vl:Loop",
}
SAVED = {
    "HF": "tags:Fic.Fantasy",
    "Nested": 'search:"HF" or author:Herbert',
    "SelfLoop": "search:SelfLoop",
}


class _FakeProvider:
    def all_ids(self):
        return set(BOOKS)

    def field(self, book_id, location):
        return BOOKS[book_id].get(location)

    def vl_expression(self, name):
        low = name.lower()
        return next(
            (v for k, v in VLS.items() if k.lower() == low),
            None,
        )

    def saved_search(self, name):
        low = name.lower()
        return next(
            (v for k, v in SAVED.items() if k.lower() == low),
            None,
        )

    def custom_locations(self):
        return {}


def _engine():
    return SearchEngine(_FakeProvider())


class TestParser(unittest.TestCase):
    """Grammar fidelity: parse() should build the right AST."""

    def setUp(self):
        self.locations = _engine().locations

    def parse(self, expr):
        return _Parser(self.locations).parse(expr)

    def test_bare_word_is_all(self):
        self.assertEqual(self.parse("Dysfunction"), ["token", "all", "Dysfunction"])

    def test_super_quotes(self):
        # The 1.18 pin: """...""" super-quotes shield quotes/parens/escapes
        # from the lexer (upstream's documented escape hatch, gui.rst:445).
        # The span (quotes included) is hex-shielded into one bare word, so
        # `location:"""..."""` lexes and parses as one token+query.
        self.assertEqual(
            self.parse('title:"""a "b" (c)"""'), ["token", "title", 'a "b" (c)']
        )
        # Escapes and parens survive verbatim inside the span (the escape
        # replacement cycle runs after the docstring pass, on the rest).
        self.assertEqual(
            self.parse('comments:"""((escapes \\" stay)"""'),
            ["token", "comments", '((escapes \\" stay)'],
        )
        # A super-quote among ordinary tokens.
        self.assertEqual(
            self.parse('title:"""Weird (Title) Here""" or tags:Foo'),
            ["or", ["token", "title", "Weird (Title) Here"], ["token", "tags", "Foo"]],
        )
        # Upstream's span regex is the "at least one character" idiom
        # (..*?), so a one-character span IS super-quoted; only an empty
        # span falls through to the plain lexer.
        self.assertEqual(self.parse('title:"""x"""'), ["token", "title", "x"])

    def test_super_quotes_engine_match(self):
        books = {
            1: {
                "title": 'Heavy "Metal" (Deluxe)',
                "authors": [],
                "tags": [],
                "comments": "",
                "identifiers": {},
                "cover": False,
            },
            2: {
                "title": "Plain Title",
                "authors": [],
                "tags": [],
                "comments": "",
                "identifiers": {},
                "cover": False,
            },
        }

        class _QProvider:
            def all_ids(self):
                return set(books)

            def field(self, book_id, location):
                return books[book_id].get(location)

            def vl_expression(self, name):
                return None

            def saved_search(self, name):
                return None

            def custom_locations(self):
                return {}

        engine = SearchEngine(_QProvider())
        self.assertEqual(engine.search('title:"""Heavy "Metal" (Deluxe)"""'), {1})
        self.assertEqual(engine.search('title:"""(Deluxe)"""'), {1})
        self.assertEqual(engine.search('title:"""a "b" (c)"""'), set())
        # The pre-1.18 pain point: the same text without super-quotes
        # mis-tokenizes (an absorbed prefix, bare words, an unbalanced
        # trailing quote), ending in a parse error instead of a query.
        self.assertRaises(ParseException, engine.search, 'title:"a "b"')

    def test_location_token(self):
        self.assertEqual(
            self.parse("title:Dysfunction"), ["token", "title", "Dysfunction"]
        )

    def test_quoted_after_location(self):
        self.assertEqual(
            self.parse('tags:"=Fic.Fantasy"'), ["token", "tags", "=Fic.Fantasy"]
        )

    def test_unknown_location_keeps_colons(self):
        # 'london' is not a known location -> whole thing is an 'all' term
        self.assertEqual(self.parse("london:thames"), ["token", "all", "london:thames"])

    def test_known_location_keeps_trailing_colons(self):
        self.assertEqual(
            self.parse("publisher:london:thames"),
            ["token", "publisher", "london:thames"],
        )

    def test_quoted_word_is_all(self):
        self.assertEqual(self.parse('"(1977)"'), ["token", "all", "(1977)"])

    def test_escaped_quote_in_value(self):
        # S\"calzi -> the value contains a literal double quote
        self.assertEqual(self.parse(r"S\"calzi"), ["token", "all", 'S"calzi'])

    def test_boolean_and_not(self):
        self.assertEqual(
            self.parse("tags:Fic AND NOT tags:Horror"),
            ["and", ["token", "tags", "Fic"], ["not", ["token", "tags", "Horror"]]],
        )

    def test_implicit_and(self):
        self.assertEqual(
            self.parse("tags:Fic tags:Fantasy"),
            ["and", ["token", "tags", "Fic"], ["token", "tags", "Fantasy"]],
        )

    def test_or(self):
        self.assertEqual(
            self.parse("tags:Fic OR tags:NonFic"),
            ["or", ["token", "tags", "Fic"], ["token", "tags", "NonFic"]],
        )

    def test_grouping(self):
        self.assertEqual(
            self.parse("NOT(tags:Fic.Romance OR tags:Fic.Contemporary)"),
            [
                "not",
                [
                    "or",
                    ["token", "tags", "Fic.Romance"],
                    ["token", "tags", "Fic.Contemporary"],
                ],
            ],
        )

    def test_missing_paren_raises(self):
        with self.assertRaises(ParseException):
            self.parse("(tags:Fic OR tags:NonFic")


class TestMatching(unittest.TestCase):
    """Matcher semantics against the in-memory provider."""

    def setUp(self):
        self.e = _engine()

    def s(self, q):
        return self.e.search(q)

    def test_hierarchical_anchored(self):
        # cquarry invariant: Fic.Fantasy matches Fic.Fantasy and Fic.Fantasy.*
        self.assertEqual(self.s("tags:Fic.Fantasy"), {1, 2})
        self.assertEqual(self.s("tags:Fic"), {1, 2, 3})

    def test_exact_tag(self):
        self.assertEqual(self.s('tags:"=Fic.Fantasy"'), {2})

    def test_boolean_semantics(self):
        self.assertEqual(self.s("tags:Fic AND NOT tags:Fic.SciFi"), {1, 2})
        self.assertEqual(self.s("tags:Fic.Fantasy OR tags:Fic.SciFi"), {1, 2, 3})
        self.assertEqual(
            self.s("(tags:Fic OR tags:NonFic) AND NOT tags:Gaming"), {1, 2, 3, 4}
        )

    def test_authors_substring_and_exact(self):
        self.assertEqual(self.s("author:Sanderson"), {2})
        self.assertEqual(self.s('authors:"George R. R. Martin"'), {1})

    def test_all_field_substring(self):
        self.assertEqual(self.s("Dune"), {3})
        self.assertEqual(self.s("Allomancy"), {2})  # matches comments

    def test_text_search_folds_query_once(self):
        from unittest.mock import patch

        from cquarry.search import _fold

        token = "UniqueMissingToken"
        for pattern in ("{}", "title:{}", "tags:{}"):
            with (
                self.subTest(pattern=pattern),
                patch("cquarry.search._fold", wraps=_fold) as fold,
            ):
                self.assertEqual(self.s(pattern.format(token)), set())
                self.assertEqual(
                    sum(call.args == (token,) for call in fold.call_args_list), 1
                )

    def test_numeric_rating(self):
        self.assertEqual(self.s("rating:5"), {1})
        self.assertEqual(self.s("rating:>=4"), {1, 2})
        self.assertEqual(self.s("rating:true"), {1, 2, 4})
        self.assertEqual(self.s("rating:false"), {3})

    def test_date_relational(self):
        self.assertEqual(self.s("pubdate:1996"), {1})
        self.assertEqual(self.s("pubdate:>2000"), {2, 4})
        self.assertEqual(self.s("date:>=2025-01-01"), {2, 4})  # date == timestamp added

    def test_bool_cover(self):
        self.assertEqual(self.s("cover:false"), {3})
        self.assertEqual(self.s("cover:true"), {1, 2, 4})

    def test_formats_and_languages(self):
        self.assertEqual(self.s("formats:MOBI"), {2})
        self.assertEqual(self.s("languages:fra"), {4})

    def test_text_references_scan_only_narrowed_candidates(self):
        class Tracking(_FakeProvider):
            def __init__(self):
                self.scanned = []

            def field(self, book_id, location):
                if location == "tags":
                    self.scanned.append(book_id)
                return super().field(book_id, location)

            def vl_expression(self, name):
                return "not tags:Fic.Fantasy"

            def saved_search(self, name):
                return "not tags:Fic.Fantasy"

        for ref in ("vl:Outside", "search:Outside"):
            with self.subTest(ref=ref):
                provider = Tracking()
                self.assertEqual(
                    SearchEngine(provider).search(f"title:Dune and {ref}"), {3}
                )
                self.assertEqual(provider.scanned, [3])

    def test_scoped_reference_preserves_errors_in_fallible_branches(self):
        class Referenced(_FakeProvider):
            def saved_search(self, name):
                return "tags:Fic.Fantasy and vl:Unknown"

        engine = SearchEngine(Referenced())
        with self.assertRaisesRegex(ParseException, "Unknown virtual library"):
            engine.search("title:Dune and search:Saved")

    def test_identifier_queries_are_folded_once(self):
        from unittest.mock import patch

        from cquarry.search import _fold

        with patch("cquarry.search._fold", wraps=_fold) as fold:
            self.assertEqual(self.e.search("identifiers:goodreads:684"), {2})
        self.assertEqual(
            [call.args for call in fold.call_args_list].count(("goodreads",)), 2
        )
        self.assertEqual([call.args for call in fold.call_args_list].count(("684",)), 1)

    def test_identifiers(self):
        self.assertEqual(self.s("identifiers:isbn:true"), {1, 2})
        self.assertEqual(self.s("identifiers:goodreads:true"), {2})
        self.assertEqual(self.s("identifiers:9780"), {1, 2})  # value substring
        self.assertEqual(self.s("isbn:9780765311788"), {2})
        self.assertEqual(self.s("identifiers:false"), {3, 4})

    def test_identifiers_presence_gate_is_case_insensitive(self):
        # The 1.18 pin: the presence gate folded the value but the selection
        # compared the raw one, so uppercase TRUE/FALSE silently inverted
        # (returning the complement of the right answer).
        self.assertEqual(self.s("identifiers:isbn:TRUE"), {1, 2})
        self.assertEqual(self.s("identifiers:isbn:False"), {3, 4})
        self.assertEqual(self.s("identifiers:GOODREADS:True"), {2})

    def test_identifier_prefixes_search_for_literal_boolean_values(self):
        class Identifiers(_FakeProvider):
            def field(self, book_id, location):
                if location == "identifiers":
                    return {
                        1: {"isbn": "9780123456789"},
                        2: {"isbn": "true"},
                        4: {"isbn": "false"},
                    }.get(book_id, {})
                return super().field(book_id, location)

        engine = SearchEngine(Identifiers())
        self.assertEqual(engine.search("identifiers:isbn:=true"), {2})
        self.assertEqual(engine.search(r"identifiers:isbn:\true"), {2})
        self.assertEqual(engine.search("identifiers:isbn:=false"), {4})
        self.assertEqual(engine.search(r"identifiers:isbn:\false"), {4})
        self.assertEqual(engine.search("identifiers:isbn:true"), {1, 2, 4})
        self.assertEqual(engine.search("identifiers:isbn:false"), {3})

    def test_date_rejects_extra_components(self):
        with self.assertRaises(ParseException):
            self.s("pubdate:2024-06-15-999")

    def test_accent_insensitive(self):
        self.assertEqual(self.s("Bear"), {4})  # query 'Bear' matches 'Beär'

    def test_regex_matchkind_matches_and_raises(self):
        # The `~` match kind: stdlib re, case-insensitive; a malformed
        # pattern surfaces as a ParseException, never a raw re.error.
        self.assertEqual(self.s("title:~^A Game"), {1})
        self.assertEqual(self.s("title:~^mist"), {2})
        self.assertEqual(self.s("authors:~r\\."), {1})  # George R. R. Martin
        with self.assertRaises(ParseException):
            self.s("title:~([unclosed")

    def test_every_regex_compile_failure_is_a_parse_error(self):
        # Issue #510: re raises more than re.error for a bad pattern.
        for pattern in ("x(?a)y", "(?a)(?u)x", "(?a)x", "a{99999999999999}"):
            for query in (
                f'title:"~{pattern}"',
                f'tags:"~{pattern}"',
                f'"~{pattern}"',
                f'identifiers:"~{pattern}:x"',
            ):
                with (
                    self.subTest(query=query),
                    self.assertRaisesRegex(ParseException, "regular expression"),
                ):
                    self.s(query)
        # Unquoted parentheses are grouping, so this is three search terms
        # and never reaches the regex compiler.
        self.assertEqual(self.s("title:~x(?a)y"), set())

    def test_vl_reference_and_recursion(self):
        self.assertEqual(self.s("vl:Fantasy"), {1, 2})
        self.assertEqual(self.s("vl:Epic"), {1})
        with self.assertRaises(ParseException):
            self.s("vl:Loop")

    def test_empty_query_is_all(self):
        self.assertEqual(self.s(""), {1, 2, 3, 4})
        self.assertEqual(self.s("   "), {1, 2, 3, 4})


# --- Full-stack integration over a temporary Calibre-shaped DB --------------

_SCHEMA = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
    timestamp TEXT, pubdate TEXT, has_cover INT, last_modified TEXT,
    series_index REAL DEFAULT 1.0, path TEXT, uuid TEXT);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT);
CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT, name TEXT, uncompressed_size INT DEFAULT 0);
CREATE TABLE identifiers (book INT, type TEXT, val TEXT);
CREATE TABLE comments (book INT, text TEXT);
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple BOOL);
-- A normalized single-valued enumeration: value table + link table, like Calibre.
CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
CREATE TABLE books_custom_column_1_link (book INT, value INT);
"""


def _build_fixture(path):
    con = sqlite3.connect(path)
    con.executescript(_SCHEMA)
    cur = con.cursor()
    # Two authors, three books, a series with a gap and a half-index novella.
    cur.executemany(
        "INSERT INTO authors (id,name,sort) VALUES (?,?,?)",
        [(1, "Ann Leckie", "Leckie, Ann"), (2, "Frank Herbert", "Herbert, Frank")],
    )
    cur.executemany(
        "INSERT INTO books (id,title,sort,author_sort,timestamp,pubdate,has_cover,last_modified,series_index,path,uuid) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                1,
                "Ancillary Justice",
                "Ancillary Justice",
                "Leckie, Ann",
                "2024-01-01",
                "2013-10-01",
                1,
                "2024-01-01",
                1.0,
                "Ann Leckie/Ancillary Justice (1)",
                "u1",
            ),
            (
                2,
                "Ancillary Sword",
                "Ancillary Sword",
                "Leckie, Ann",
                "2024-02-01",
                "2014-10-01",
                1,
                "2024-02-01",
                2.0,
                "Ann Leckie/Ancillary Sword (2)",
                "u2",
            ),
            (
                3,
                "Dune",
                "Dune",
                "Herbert, Frank",
                "2024-03-01",
                "1965-08-01",
                0,
                "2024-03-01",
                1.0,
                "Frank Herbert/Dune (3)",
                "u3",
            ),
        ],
    )
    cur.executemany(
        "INSERT INTO books_authors_link (book,author) VALUES (?,?)",
        [(1, 1), (2, 1), (3, 2)],
    )
    cur.executemany(
        "INSERT INTO tags (id,name) VALUES (?,?)",
        [(1, "Fic.SciFi"), (2, "Fic.SciFi.Space"), (3, "Award.Hugo")],
    )
    cur.executemany(
        "INSERT INTO books_tags_link (book,tag) VALUES (?,?)",
        [(1, 2), (1, 3), (2, 2), (3, 1)],
    )
    cur.execute("INSERT INTO series (id,name) VALUES (1,'Imperial Radch')")
    cur.executemany(
        "INSERT INTO books_series_link (book,series) VALUES (?,?)", [(1, 1), (2, 1)]
    )
    cur.executemany("INSERT INTO ratings (id,rating) VALUES (?,?)", [(1, 8), (2, 10)])
    cur.executemany(
        "INSERT INTO books_ratings_link (book,rating) VALUES (?,?)", [(1, 1), (3, 2)]
    )
    cur.execute("INSERT INTO publishers (id,name) VALUES (1,'Orbit')")
    cur.execute("INSERT INTO books_publishers_link (book,publisher) VALUES (1,1)")
    cur.execute("INSERT INTO languages (id,lang_code) VALUES (1,'eng')")
    cur.executemany(
        "INSERT INTO books_languages_link (book,lang_code) VALUES (?,?)",
        [(1, 1), (2, 1), (3, 1)],
    )
    cur.executemany(
        "INSERT INTO data (book,format,name,uncompressed_size) VALUES (?,?,?,?)",
        [(1, "EPUB", "x", 2097152), (3, "PDF", "y", 5242880)],
    )
    cur.execute(
        "INSERT INTO identifiers (book,type,val) VALUES (1,'isbn','9781841499789')"
    )
    cur.execute(
        "INSERT INTO comments (book,text) VALUES (1,'A space opera about identity')"
    )
    cur.execute(
        "INSERT INTO preferences (key,val) VALUES ('virtual_libraries', ?)",
        ('{"SciFi": "tags:\\"Fic.SciFi\\"", "Hugo": "tags:Award.Hugo"}',),
    )
    cur.execute(
        "INSERT INTO preferences (key,val) VALUES ('saved_searches', ?)",
        (
            '{"Award Winners": "tags:Award.Hugo", "Chain": "search:\\"Award Winners\\""}',
        ),
    )
    cur.execute(
        "INSERT INTO preferences (key,val) VALUES ('virt_libs_hidden', ?)",
        ('["SciFi"]',),
    )
    cur.execute(
        "INSERT INTO preferences (key,val) VALUES ('virt_libs_order', ?)",
        ('{"Hugo": 0, "SciFi": 1}',),
    )
    # Normalized enumeration custom column "Status" (#status): book 1 = Read.
    cur.execute(
        "INSERT INTO custom_columns (id,label,name,datatype,is_multiple) "
        "VALUES (1,'status','Status','enumeration',0)"
    )
    cur.executemany(
        "INSERT INTO custom_column_1 (id,value) VALUES (?,?)",
        [(1, "Read"), (2, "To Read")],
    )
    cur.execute("INSERT INTO books_custom_column_1_link (book,value) VALUES (1,1)")
    # Direct int custom column labelled pages (#pages): book 3 = 412 pages.
    cur.execute(
        "INSERT INTO custom_columns (id,label,name,datatype,is_multiple) "
        "VALUES (2,'pages','Pages','int',0)"
    )
    cur.execute(
        "CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, book INT,"
        " value INT, link TEXT DEFAULT '');"
    )
    cur.execute("INSERT INTO custom_column_2 (book,value) VALUES (3, 412)")
    con.commit()
    con.close()


class TestIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fd, cls.path = tempfile.mkstemp(suffix=".db", prefix="cq_test_")
        os.close(fd)
        _build_fixture(cls.path)

    @classmethod
    def tearDownClass(cls):
        os.unlink(cls.path)

    def setUp(self):
        self.db = CalibreDB(self.path)

    def tearDown(self):
        self.db.close()

    def test_search_hierarchy(self):
        # The fixture sanity check rides along with the first real assert.
        self.assertEqual(len(self.db.get_all_books()), 3)
        self.assertEqual(self.db.search("tags:Fic.SciFi"), {1, 2, 3})
        self.assertEqual(self.db.search('tags:"=Fic.SciFi"'), {3})

    def test_search_author_rating_identifier(self):
        self.assertEqual(self.db.search("author:Leckie"), {1, 2})
        self.assertEqual(self.db.search("rating:5"), {3})  # internal 10 -> 5 stars
        self.assertEqual(self.db.search("rating:4"), {1})  # internal 8 -> 4 stars
        self.assertEqual(self.db.search("isbn:9781841499789"), {1})
        self.assertEqual(self.db.search("opera"), {1})  # comments via 'all'

    def test_fractional_rating_comparisons(self):
        self.assertEqual(self.db.search("rating:>3.5"), {1, 3})
        self.assertEqual(self.db.search("rating:4.3"), set())

    def test_nonfinite_numeric_operands_are_parse_errors(self):
        # Reject non-finite values even after scaling a finite operand (#358, #455).
        for field in ("rating", "size", "series_index"):
            for operand in ("nan", "!=nan", "<inf", "!=inf", "-inf", "1e309", "1e308k"):
                with (
                    self.subTest(field=field, operand=operand),
                    self.assertRaises(ParseException),
                ):
                    self.db.search(f"{field}:{operand}")

    def test_resolve_vl(self):
        self.assertEqual(self.db.resolve_vl("SciFi"), {1, 2, 3})
        self.assertEqual(self.db.resolve_vl("Hugo"), {1})
        with self.assertRaises(ValueError):
            self.db.resolve_vl("Nope")

    def test_get_all_series_gap_and_python_aggregation(self):
        series = {s["name"]: s for s in self.db.get_all_series()}
        radch = series["Imperial Radch"]
        self.assertEqual(radch["book_count"], 2)
        self.assertEqual(radch["max_index"], 2.0)
        self.assertEqual(radch["indices"], "1.0,2.0")

    def test_normalized_custom_column(self):
        # Regression: a normalized single-valued enumeration is stored via a
        # link table, not directly. It must load and be searchable by #label.
        self.assertEqual(self.db.load_custom_column("Status"), {1: "Read"})
        self.assertEqual(self.db.search("#status:=Read"), {1})
        self.assertEqual(self.db.search("#status:Read"), {1})  # contains too

    def test_new_builtin_locations(self):
        # title_sort / series_sort / size / pages resolve end-to-end.
        self.assertEqual(self.db.search("title_sort:Ancillary"), {1, 2})
        self.assertEqual(self.db.search('series_sort:"Imperial Radch [1]"'), {1})
        self.assertEqual(self.db.search("size:>3000000"), {3})  # 5 MB PDF
        self.assertEqual(self.db.search("pages:>400"), {3})  # via #pages column
        self.assertEqual(self.db.search("pages:100"), set())

    def test_size_and_pages_in_books_rows(self):
        books = {b["id"]: b for b in self.db.get_all_books()}
        self.assertEqual(books[1]["size"], 2097152)
        self.assertIsNone(books[2]["size"])

    def test_resolve_saved_search(self):
        self.assertEqual(self.db.resolve_saved_search("Award Winners"), {1})
        self.assertEqual(self.db.resolve_saved_search("award winners"), {1})
        with self.assertRaises(ValueError):
            self.db.resolve_saved_search("Nope")

    def test_search_interpolates_saved_searches(self):
        self.assertEqual(self.db.search('search:"Award Winners"'), {1})
        # Chain references another saved search.
        self.assertEqual(self.db.search("search:Chain"), {1})
        with self.assertRaises(ParseException):
            self.db.search("search:Missing")

    def test_strict_unknown_vl_in_query(self):
        with self.assertRaises(ParseException):
            self.db.search("vl:DoesNotExist")

    def test_resolve_vl_case_insensitive(self):
        self.assertEqual(self.db.resolve_vl("scifi"), {1, 2, 3})
        self.assertEqual(self.db.vl_expression("SCIFI"), 'tags:"Fic.SciFi"')

    def test_resolve_vl_and_saved_search_strip_quotes_and_padding(self):
        # A quoted or padded KNOWN name used to raise bare StopIteration /
        # ValueError because the guard and the lookup normalized differently.
        self.assertEqual(self.db.resolve_vl('"SciFi"'), {1, 2, 3})
        self.assertEqual(self.db.resolve_vl("  Hugo  "), {1})
        self.assertEqual(self.db.resolve_saved_search('"Award Winners"'), {1})
        self.assertEqual(self.db.resolve_saved_search("  award winners  "), {1})
        # Unknown names (quoted or not) still raise ValueError.
        with self.assertRaises(ValueError):
            self.db.resolve_vl('"Nope"')
        with self.assertRaises(ValueError):
            self.db.resolve_saved_search('"Nope"')

    def test_get_saved_searches(self):
        sss = self.db.get_saved_searches()
        self.assertIn("Award Winners", sss)
        self.assertEqual(sss["Chain"], 'search:"Award Winners"')

    def test_get_vl_ui_state(self):
        state = self.db.get_vl_ui_state()
        self.assertEqual(state["hidden"], ["SciFi"])
        self.assertEqual(state["order"], {"Hugo": 0, "SciFi": 1})


# --- Phase 4 parity features -------------------------------------------------


class TestLanguageCanonicalization(unittest.TestCase):
    """languages:English canonicalizes to the stored ISO code eng."""

    def setUp(self):
        self.engine = _engine()

    def s(self, q):
        return self.engine.search(q)

    def test_english_matches_eng(self):
        self.assertEqual(self.s("languages:English"), {1, 2, 3})

    def test_french(self):
        self.assertEqual(self.s("language:French"), {4})

    def test_exact_language_prefix_keeps_exactness(self):
        class Languages(_FakeProvider):
            def all_ids(self):
                return {1, 2, 3}

            def field(self, book_id, location):
                if location == "languages":
                    return {1: ["jpn"], 2: ["eng"], 3: ["eng_gb"]}[book_id]
                return super().field(book_id, location)

        engine = SearchEngine(Languages())
        self.assertEqual(engine.search("languages:=ja"), {1})
        self.assertEqual(engine.search("languages:=English"), {2})
        self.assertEqual(engine.search("languages:English,Japanese"), set())
        self.assertEqual(
            engine.search("languages:=English or languages:=Japanese"), {1, 2}
        )

    def test_case_insensitive_and_alias(self):
        self.assertEqual(self.s("lang:eNgLiSh"), {1, 2, 3})

    def test_unknown_token_passes_through(self):
        # Raw codes and unknown names still behave as substring text.
        self.assertEqual(self.s("languages:eng"), {1, 2, 3})
        self.assertEqual(self.s("languages:zzz"), set())


class TestCountOperator(unittest.TestCase):
    """#<relop><count> compares the number of values in multi-valued fields."""

    def setUp(self):
        self.engine = _engine()

    def s(self, q):
        return self.engine.search(q)

    def test_formats_greater_than(self):
        # book 2 has EPUB+MOBI; everyone else has exactly one format.
        self.assertEqual(self.s("formats:#>1"), {2})

    def test_identifiers_count(self):
        self.assertEqual(self.s("identifiers:#>=1"), {1, 2})
        self.assertEqual(self.s("identifiers:#=0"), {3, 4})

    def test_bare_hash_is_literal_text_not_a_count(self):
        # '#abc' carries no relop: upstream text-searches the literal string
        # instead of raising an invalid-count error (a 2026-09-09 parity fix;
        # this used to raise ParseException).
        self.assertEqual(self.s("formats:#abc"), set())
        self.assertEqual(self.s("formats:#>1"), {2})  # real counts still work

    def test_huge_count_is_a_parse_error_not_a_leak(self):
        # Python's int-string conversion limit raises ValueError on a
        # digit run past 4300; upstream converts every conversion failure
        # to ParseException (#358).
        with self.assertRaises(ParseException):
            self.s("tags:#>" + "9" * 5000)


class TestRecursionGuard(unittest.TestCase):
    """Grammar-valid adversarial queries escape as ParseException, never as
    a raw RecursionError (upstream converts RuntimeError at its parse site
    and its VL site)."""

    def setUp(self):
        self.e = _engine()

    def test_deep_nesting_raises_parseexception(self):
        with self.assertRaises(ParseException):
            self.e.search("(" * 1000 + "tags:Fic" + ")" * 1000)

    def test_long_or_chain_raises_parseexception(self):
        with self.assertRaises(ParseException):
            self.e.search(" OR ".join(["tags:Fic"] * 5000))

    def test_deep_vl_chain_raises_parseexception(self):
        class ChainProvider(_FakeProvider):
            def vl_expression(self, name):
                low = name.lower()
                for i in range(400):
                    if low == f"chain{i}".lower():
                        return f"vl:chain{i + 1}"
                return next((v for k, v in VLS.items() if k.lower() == low), None)

        with self.assertRaises(ParseException):
            SearchEngine(ChainProvider()).search("vl:chain0")

    def test_deep_saved_search_chain_raises_parseexception(self):
        class SSChainProvider(_FakeProvider):
            def saved_search(self, name):
                low = name.lower()
                for i in range(400):
                    if low == f"link{i}":
                        return f"search:link{i + 1}"
                return next((v for k, v in SAVED.items() if k.lower() == low), None)

        with self.assertRaises(ParseException):
            SearchEngine(SSChainProvider()).search("search:link0")

    def test_normal_queries_still_work(self):
        self.assertEqual(self.e.search("tags:Fic.Fantasy"), {1, 2})
        self.assertEqual(self.e.search("vl:Fantasy"), {1, 2})


class TestSearchParityFixes(unittest.TestCase):
    """The 2026-09-08 parity-gap batch, each behavior checked against the
    upstream search_query_parser.py / db/search.py."""

    def setUp(self):
        self.e = _engine()

    def s(self, q):
        return self.e.search(q)

    def test_empty_location_query_matches_nothing(self):
        # `title:` used to match presence (all books) while upstream and
        # cquarry's own `tags:` returned nothing; upstream returns the empty
        # set for an empty query after ANY location.
        self.assertEqual(self.s("title:"), set())
        self.assertEqual(self.s("tags:"), set())
        self.assertEqual(self.s("vl:"), set())
        self.assertEqual(self.s("pubdate:"), set())  # was the dateless set
        # The top-level empty query still returns everything.
        self.assertEqual(self.s(""), {1, 2, 3, 4})

    def test_invalid_boolean_query_raises(self):
        # Upstream's BooleanSearch raises instead of silently matching
        # nothing.
        with self.assertRaises(ParseException):
            self.s("cover:maybe")
        self.assertEqual(self.s("cover:true"), {1, 2, 4})

    def test_two_letter_language_codes_canonicalize(self):
        self.assertEqual(self.s("languages:fr"), {4})
        self.assertEqual(self.s("languages:ja"), set())  # no jpn books
        self.assertEqual(self.s("languages:jpn"), set())  # nor any codes

    def test_component_exact_match_strips_components(self):
        # The component list upstream matches against is STRIPPED; cquarry
        # compared raw split parts, so "..Cherryh" missed "C.J. Cherryh"-shaped
        # values whose later components carry a leading space.
        self.assertEqual(self.s('tags:"=..Fantasy"'), {1, 2})
        self.assertEqual(self.s('tags:"=..Epic"'), {1})
        self.assertEqual(self.s('authors:"=..Author"'), {4})  # 'A. Author'
        self.assertEqual(self.s('authors:"=..Sanderson"'), set())

    def test_all_sweep_covers_formats_languages_and_numeric(self):
        # Upstream's bare-term sweep includes formats, languages (with
        # canonicalization) and exact-equality probes on numeric fields;
        # dates match nothing in the sweep.
        self.assertEqual(self.s("EPUB"), {1, 2, 4})
        self.assertEqual(self.s("french"), {4})  # languages canonicalized
        self.assertEqual(self.s("Sanderson"), {2})  # authors via text
        self.assertEqual(self.s("1965"), set())  # dates are not swept
        self.assertEqual(self.s("5"), {1})  # book 1 rated 5 stars
        # "3" matches book 4 via the rating probe (the fake provider has no
        # id/size fields; the real view probes series_index, rating, pages
        # and size the same way -- id is excluded from the sweep, upstream
        # parity since 1.18).
        self.assertEqual(self.s("3"), {4})

    def test_all_sweep_bare_true_false_is_the_presence_test(self):
        # The 1.18 pin, with the 1.26 `false` correction: a bare true/false
        # term is upstream's presence branch across the sweep (DS:848-866),
        # not a substring match. Every fixture book has a title, so true
        # matches everything; false is upstream's missing-AT-LEAST-ONE --
        # a book whose title is blank somewhere in the sweep's field list
        # (comments, identifiers, cover...) qualifies, so the answer is
        # the books with blank comments rather than nothing.
        # Under upstream's missing-AT-LEAST-ONE semantics the answer is
        # every book missing any swept field (a book lacking publisher or
        # comments qualifies) -- the audit's 'nearly every book'. The two
        # fully-blank fixture books (3, 4) are certainly in.
        self.assertEqual(self.s("true"), {1, 2, 3, 4})
        self.assertEqual(self.s("false"), {1, 2, 3, 4})

    def test_all_sweep_presence_counts_identifiers_and_cover(self):
        # Isolated sweep: books with no text at all -- identifiers and the
        # cover flag are the only presence signals, and identifier KEYS are
        # never text-matched by a bare term (the old spec claim, corrected
        # in 1.18 to match upstream DS:808-818).
        books = {
            1: {
                "title": "",
                "authors": [],
                "tags": [],
                "comments": "",
                "identifiers": {"isbn": "x"},
                "cover": False,
            },
            2: {
                # The complete book: present in EVERY swept field (the
                # author_sort key included -- it is one of the swept
                # fields), so it is the one title missing from all:false.
                "title": "t",
                "authors": ["a"],
                "author_sort": "a",
                "series": "s",
                "publisher": "p",
                "tags": ["t"],
                "comments": "c",
                "formats": ["EPUB"],
                "languages": ["eng"],
                "identifiers": {"goodreads": "y"},
                "cover": True,
            },
            3: {
                "title": "",
                "authors": [],
                "tags": [],
                "comments": "",
                "identifiers": {},
                "cover": False,
            },
        }

        class _BareProvider:
            def all_ids(self):
                return set(books)

            def field(self, book_id, location):
                return books[book_id].get(location)

            def vl_expression(self, name):
                return None

            def saved_search(self, name):
                return None

            def custom_locations(self):
                return {}

        engine = SearchEngine(_BareProvider())
        self.assertEqual(engine.search("true"), {1, 2})
        # Upstream's missing-AT-LEAST-ONE semantics: only the complete
        # book (2) stays out; books 1 and 3 each miss swept fields.
        self.assertEqual(engine.search("false"), {1, 3})
        # Identifier KEYS join the text sweep (the 1.26 audit: upstream's
        # matcher iterates the identifiers dict, i.e. its keys -- the 1.18
        # comment claiming otherwise was wrong about upstream). Book 1
        # carries the isbn KEY; a bare `isbn` matches it. Values never
        # sweep: book 1's value "x" matches nothing.
        self.assertEqual(engine.search("isbn"), {1})
        self.assertEqual(engine.search("x"), set())
        self.assertEqual(engine.search("=isbn"), {1})

    def test_search_with_exact_prefix_resolves_saved_search(self):
        # Upstream removeprefix's the '=' before the saved-search lookup;
        # cquarry used to report a KNOWN search as unknown.
        self.assertEqual(self.s("search:=HF"), {1, 2})
        self.assertEqual(self.s('search:="HF"'), {1, 2})

    def test_identifier_presence_uses_exact_true_false_only(self):
        # yes/no/checked are literal values in identifier search, not
        # presence tests (upstream's keypair set is exactly true/false).
        self.assertEqual(self.s("isbn:true"), {1, 2})
        self.assertEqual(self.s("isbn:yes"), set())
        self.assertEqual(self.s("identifiers:goodreads:true"), {2})

    def test_whitespace_only_value_is_not_present(self):
        class WSProvider(_FakeProvider):
            def all_ids(self):
                return {1, 5}

            def field(self, book_id, location):
                if book_id == 5 and location == "title":
                    return "   "
                return BOOKS[book_id].get(location)

        e = SearchEngine(WSProvider())
        self.assertEqual(e.search("title:true"), {1})
        self.assertEqual(e.search("title:false"), {5})

    def test_rating_scale_single_convention(self):
        # The builtin rating is star-scaled in the engine; custom rating
        # columns join it (covered end-to-end in test_db, pinned here via
        # the builtin to keep the fake provider honest).
        self.assertEqual(self.s("rating:5"), {1})


class TestSlashDateSeparators(unittest.TestCase):
    def setUp(self):
        self.s = lambda q: _engine().search(q)

    def test_exact_day_with_slashes(self):
        self.assertEqual(self.s("pubdate:=1965/08/01"), {3})

    def test_month_precision_with_slashes(self):
        self.assertEqual(self.s("pubdate:2006/07"), {2})

    def test_relational_with_slashes(self):
        self.assertEqual(self.s("pubdate:>1996/07/01"), {1, 2, 4})


class TestBooleanKeywords(unittest.TestCase):
    def setUp(self):
        self.s = lambda q: _engine().search(q)

    def test_cover_takes_true_false_and_numbers_only(self):
        # The 1.26 audit (D4): upstream types cover as a numeric field with
        # exactly true/false special-cased -- the 1.18-1.25 behavior ran
        # cover through the full boolean vocabulary, which upstream never
        # had. The vocabulary words raise on cover like any non-numeric.
        self.assertEqual(self.s("cover:true"), {1, 2, 4})
        self.assertEqual(self.s("cover:false"), {3})
        self.assertEqual(self.s("cover:1"), {1, 2, 4})
        self.assertEqual(self.s("cover:0"), {3})
        for word in ("checked", "unchecked", "blank", "empty", "yes", "_checked"):
            with self.assertRaises(ParseException):
                self.s(f"cover:{word}")

    def test_checked_and_unchecked(self):
        # The vocabulary lives on bool CUSTOM columns (upstream's tristate
        # fields), pinned through a provider registering one. The shared
        # engine has no bool column, so its #flag queries answer nothing
        # (unknown locations match nothing) instead of raising.
        books = {1: {"#flag": 1}, 2: {"#flag": 0}, 3: {"#flag": None}}

        class _BoolP:
            def all_ids(self):
                return set(books)

            def field(self, book_id, location):
                return books[book_id].get(location)

            def vl_expression(self, name):
                return None

            def saved_search(self, name):
                return None

            def custom_locations(self):
                return {"#flag": DT_BOOL}

        e = SearchEngine(_BoolP())
        # cquarry's documented twostate behavior (spec 5.9): False and
        # None both answer the false-side vocabulary.
        self.assertEqual(e.search("#flag:checked"), {1})
        self.assertEqual(e.search("#flag:unchecked"), {2, 3})
        self.assertEqual(e.search("#flag:_blank"), {2, 3})
        self.assertEqual(e.search("#flag:empty"), {2, 3})

    def test_blank_and_empty_mean_false(self):
        self.assertRaises(ParseException, self.s, "cover:blank")
        self.assertRaises(ParseException, self.s, "cover:empty")

    def test_underscore_variants(self):
        self.assertRaises(ParseException, self.s, "cover:_checked")
        self.assertRaises(ParseException, self.s, "cover:_blank")

    def test_tristate_rating_keywords(self):
        # 1.18 parity pin: numerics take exactly true/false as presence
        # words (upstream NumericSearch, DS:245-290); the tristate
        # vocabulary is bool-only and raises on a numeric field, like
        # upstream's "Non-numeric value" error.
        self.assertEqual(self.s("rating:true"), {1, 2, 4})
        self.assertEqual(self.s("rating:false"), {3})
        self.assertRaises(ParseException, self.s, "rating:checked")
        self.assertRaises(ParseException, self.s, "rating:blank")


class TestTemplateLocation(unittest.TestCase):
    """template: is a clear parse error, never a silent empty match."""

    def setUp(self):
        self.s = lambda q: _engine().search(q)

    def test_template_raises_parse_exception(self):
        self.assertRaises(ParseException, self.s, "template:foo")
        self.assertRaises(ParseException, self.s, "template:'#authors#@#:t:xy'")
        # The error says why.
        with self.assertRaises(ParseException) as cm:
            self.s("template:foo")
        self.assertIn("template", str(cm.exception).lower())


class TestHonestyParity(unittest.TestCase):
    """The 1.18 spec §5 honesty pass: each formerly lenient behavior now
    matches upstream exactly (or raises where upstream raises)."""

    def setUp(self):
        self.s = lambda q: _engine().search(q)

    def test_date_presence_is_exact_true_false(self):
        books = {
            1: {
                "pubdate": "2020-01-01",
                "title": "Dated",
                "authors": [],
                "tags": [],
                "comments": "",
                "identifiers": {},
                "cover": False,
            },
            2: {
                "pubdate": None,
                "title": "Undated",
                "authors": [],
                "tags": [],
                "comments": "",
                "identifiers": {},
                "cover": False,
            },
        }

        class _DProvider:
            def all_ids(self):
                return set(books)

            def field(self, book_id, location):
                return books[book_id].get(location)

            def vl_expression(self, name):
                return None

            def saved_search(self, name):
                return None

            def custom_locations(self):
                return {}

        engine = SearchEngine(_DProvider())
        self.assertEqual(engine.search("pubdate:true"), {1})
        self.assertEqual(engine.search("pubdate:false"), {2})

    def test_date_vocabulary_no_longer_over_accepts(self):
        # Upstream raises "Date conversion error" for these; cquarry used to
        # match the tristate words against dateless books and strip ~/= as
        # match kinds.
        self.assertRaises(ParseException, self.s, "pubdate:blank")
        self.assertRaises(ParseException, self.s, "pubdate:empty")
        self.assertRaises(ParseException, self.s, "pubdate:~2020")
        self.assertRaises(ParseException, self.s, "pubdate:notadate")

    def test_text_presence_words_are_exact_true_false(self):
        # 'yes' is ordinary substring text now, not a presence test
        # (upstream DS:849-855 knows only true/false). No fixture title
        # contains 'yes'.
        self.assertEqual(self.s("title:yes"), set())
        # 'true' itself is still the presence test on a direct location
        # (upstream's branch runs there too): every fixture book has a title.
        self.assertEqual(self.s("title:true"), {1, 2, 3, 4})
        self.assertEqual(self.s("authors:true"), {1, 2, 3, 4})  # presence works


class TestComponentMatchingTextFields(unittest.TestCase):
    """Calibre's leading-dot modifiers work on plain text fields under =."""

    def provider(self):
        books = {
            1: {
                "title": "War of the Worlds",
                "publisher": "Tor.Com",
                "authors": ["C.J. Cherryh"],
                "tags": [],
                "formats": [],
                "languages": [],
            },
            2: {
                "title": "Tor.Com Originals",
                "publisher": "Other",
                "authors": ["Someone Else"],
                "tags": [],
                "formats": [],
                "languages": [],
            },
        }

        class _P:
            def all_ids(self):
                return set(books)

            def field(self, bid, loc):
                return books.get(bid, {}).get(loc)

            def vl_expression(self, name):
                return None

            def saved_search(self, name):
                return None

            def custom_locations(self):
                return {}

        return _P()

    def s(self, q):
        return SearchEngine(self.provider()).search(q)

    def test_subtree_dot_on_publisher(self):
        # .tor.com matches values starting with that subtree...
        self.assertEqual(self.s("publisher:=.Tor.Com"), {1})

    def test_component_match_on_author_dots(self):
        # ..<comp> matches a single dot-delimited component exactly; the
        # components of "Tor.Com" are "tor" and "com".
        self.assertEqual(self.s("publisher:=..Com"), {1})
        self.assertEqual(self.s("publisher:=..Org"), set())

    def test_plain_exact_still_works(self):
        self.assertEqual(self.s("publisher:=Other"), {2})


class TestSavedSearchInterpolation(unittest.TestCase):
    """search:"name" resolves through the provider with cycle detection."""

    def setUp(self):
        self.s = lambda q: _engine().search(q)

    def test_simple_resolution(self):
        self.assertEqual(self.s('search:"HF"'), {1, 2})

    def test_case_insensitive(self):
        self.assertEqual(self.s('search:"hf"'), {1, 2})

    def test_nested_resolution(self):
        # Nested -> HF plus author Herbert (book 3).
        self.assertEqual(self.s("search:Nested"), {1, 2, 3})

    def test_recursion_detected(self):
        with self.assertRaises(ParseException):
            self.s("search:SelfLoop")

    def test_unknown_saved_search_raises(self):
        with self.assertRaises(ParseException):
            self.s('search:"Nope"')

    def test_saved_search_composes_with_other_terms(self):
        self.assertEqual(self.s('search:"HF" and rating:5'), {1})


class TestEmptyLocationQuery(unittest.TestCase):
    """A location with an empty query (e.g. 'rating:') — upstream's
    NumericSearch returns an empty set instead of raising on the parse."""

    def s(self, q):
        return SearchEngine(_FakeProvider()).search(q)

    def test_numeric_empty_query_matches_nothing(self):
        self.assertEqual(self.s("rating:"), set())
        self.assertEqual(self.s("size:"), set())
        self.assertEqual(self.s("pages:"), set())
        self.assertEqual(self.s("series_index:"), set())
        self.assertEqual(self.s("id:"), set())

    def test_whitespace_query_matches_nothing(self):
        self.assertEqual(self.s("rating:  "), set())

    def test_prefixed_numeric_query_still_works(self):
        self.assertEqual(self.s("rating:>3"), {1, 2})
        self.assertEqual(self.s("rating:4"), {2})


class TestUserCategorySearch(unittest.TestCase):
    """Calibre's '@Name' user-category location (get_user_category_matches)."""

    def provider(self):
        class _UserCatProvider(_FakeProvider):
            def grouped_search_terms(self):
                return {"Fav": ["tags"]}

            def user_categories(self):
                return {
                    "Favorites": [
                        ["Fic.Fantasy.Epic", "tags", 0],
                        ["George R. R. Martin", "authors", 0],
                    ],
                    "Favorites.Sub": [["Fic.Fantasy", "tags", 0]],
                    "publisher": [["Bantam", "publisher", 0]],
                    "Fav": [["Tor", "publisher", 0]],
                }

        return _UserCatProvider()

    def s(self, q):
        return SearchEngine(self.provider()).search(q)

    def test_true_matches_members_across_locations(self):
        # Tag member (book 1) OR author member (book 1).
        self.assertEqual(self.s("@Favorites:true"), {1})

    def test_case_insensitive_name_and_query(self):
        self.assertEqual(self.s("@favorites:TRUE"), {1})

    def test_false_inverts(self):
        self.assertEqual(self.s("@Favorites:false"), {2, 3, 4})

    def test_leading_dot_includes_subcategories(self):
        self.assertEqual(self.s("@Favorites:true"), {1})
        self.assertEqual(self.s("@Favorites:.true"), {1, 2})

    def test_other_query_text_is_ignored_like_upstream(self):
        self.assertEqual(self.s("@Favorites:fantasy"), {1})

    def test_short_query_matches_nothing(self):
        self.assertEqual(self.s("@Favorites:a"), set())

    def test_unknown_category_matches_nothing(self):
        # Routed as a location (not an all: text search), so empty — parity
        # with Calibre, where unknown user categories match nothing.
        self.assertEqual(self.s("@Nope:true"), set())

    def test_bare_field_beats_same_named_category(self):
        # 'publisher' is both a real field and a user category: the bare form
        # searches the field; only the @-form reaches the category.
        self.assertEqual(self.s("publisher:Tor"), {2})
        self.assertEqual(self.s("@publisher:true"), {1})

    def test_group_beats_same_named_category(self):
        # Group 'Fav' (-> tags) wins over user category 'Fav' (-> publisher).
        self.assertEqual(self.s("@Fav:Fic.SciFi"), {3})
        self.assertEqual(self.s("Fav:Fic.SciFi"), {3})

    def test_provider_without_hook_degrades_to_nothing(self):
        # No user_categories() on the provider: '@Name' queries match nothing
        # instead of crashing (getattr fallback, mirroring groups).
        self.assertEqual(SearchEngine(_FakeProvider()).search("@Favorites:true"), set())


class TestDateOverflowGuard(unittest.TestCase):
    """A gigantic daysago count underflows date's supported range; the
    parser's error contract is ParseException, never a raw OverflowError
    (THE FINAL AUDIT L2.1)."""

    def setUp(self):
        self.s = lambda q: _engine().search(q)

    def test_gigantic_daysago_raises_parse_exception(self):
        self.assertRaises(ParseException, self.s, "pubdate:100000000000daysago")
        self.assertRaises(ParseException, self.s, "last_modified:99999999999_daysago")

    def test_large_but_valid_daysago_still_matches(self):
        # 30000 days is ~82 years back (1944): every fixture book follows.
        self.assertEqual(self.s("pubdate:>30000daysago"), {1, 2, 3, 4})


class TestDateVocabularyCalibre918(unittest.TestCase):
    """Calibre 9.18 (d318054731) added lastmonth/thisyear/lastyear and
    Nmonthsago/Nyearsago. `date` aliases `timestamp` (upstream's aliasing),
    and the fixture's timestamp rows are known constants, so every expected
    set is derived independently from those raw rows (never from the engine)
    and stays stable as the calendar advances."""

    def setUp(self):
        self.s = lambda q: _engine().search(q)
        self.by_year = {}
        self.by_month = {}
        for i, book in BOOKS.items():
            ts = book["timestamp"]
            self.by_year.setdefault(ts[:4], set()).add(i)
            self.by_month.setdefault(ts[:7], set()).add(i)

    def _prev_month(self, today):
        first = today.replace(day=1)
        return (first - timedelta(days=1)).replace(day=1)

    def test_thisyear_is_year_precision(self):
        year = str(date.today().year)
        expected = self.by_year.get(year, set())
        self.assertEqual(self.s("date:thisyear"), expected)
        self.assertEqual(self.s("date:_thisyear"), expected)
        self.assertEqual(self.s(f"date:{year}"), expected)
        # Year precision: nothing outside the year matches, either side.
        self.assertEqual(
            self.s("date:>thisyear"),
            {i for i, book in BOOKS.items() if book["timestamp"][:4] > year},
        )
        self.assertEqual(
            self.s("date:<thisyear"),
            {i for i, book in BOOKS.items() if book["timestamp"][:4] < year},
        )

    def test_lastmonth_is_previous_calendar_month(self):
        prev = self._prev_month(date.today())
        key = f"{prev.year}-{prev.month:02d}"
        expected = self.by_month.get(key, set())
        self.assertEqual(self.s("date:lastmonth"), expected)
        self.assertEqual(self.s("date:_lastmonth"), expected)
        self.assertEqual(self.s(f"date:{key}"), expected)
        # Month precision: the same month one year earlier does not match.
        earlier = f"{prev.year - 1}-{prev.month:02d}"
        self.assertEqual(self.s(f"date:{earlier}"), self.by_month.get(earlier, set()))

    def test_lastyear_is_previous_year(self):
        year = str(date.today().year - 1)
        expected = self.by_year.get(year, set())
        self.assertEqual(self.s("date:lastyear"), expected)
        self.assertEqual(self.s("date:_lastyear"), expected)
        self.assertEqual(self.s(f"date:{year}"), expected)

    def test_monthsago_is_month_precision_boundary(self):
        today = date.today()
        year, month = divmod(today.year * 12 + today.month - 1 - 3, 12)
        key = f"{year}-{month:02d}"
        self.assertEqual(self.s("date:3monthsago"), self.by_month.get(key, set()))
        # Relational: on-or-after the boundary keeps the boundary's month;
        # strictly before loses it.
        self.assertEqual(self.s("date:>=3monthsago"), self.by_month.get(key, set()))
        self.assertEqual(
            self.s("date:<3monthsago"),
            {i for i, book in BOOKS.items() if book["timestamp"][:7] < key},
        )

    def test_yearsago_is_year_precision_boundary(self):
        year = str(date.today().year - 2)
        self.assertEqual(self.s("date:2yearsago"), self.by_year.get(year, set()))
        self.assertEqual(
            self.s("date:<2yearsago"),
            {i for i, book in BOOKS.items() if book["timestamp"][:4] < year},
        )
        self.assertEqual(
            self.s("date:>2yearsago"),
            {i for i, book in BOOKS.items() if book["timestamp"][:4] > year},
        )

    def test_overflow_and_rejected_shapes(self):
        # Gigantic counts overflow date's range into ParseException, like
        # daysago.
        self.assertRaises(ParseException, self.s, "pubdate:100000000000monthsago")
        self.assertRaises(ParseException, self.s, "pubdate:1000000000000000yearsago")
        # The new words are plural-only upstream; a singular spelling is
        # not vocabulary (cquarry's singular 1dayago stays the recorded
        # §5.15 daysago edge).
        self.assertRaises(ParseException, self.s, "pubdate:1monthago")
        self.assertRaises(ParseException, self.s, "pubdate:1yearago")
        # Negative counts raise (the §5.15 deviation: cquarry's \d+
        # patterns reject where upstream's suffix search accepts).
        self.assertRaises(ParseException, self.s, "pubdate:-3monthsago")
        self.assertRaises(ParseException, self.s, "pubdate:-2yearsago")


class TestQuotedCustomColumnContains(unittest.TestCase):
    """The Hermitage live-finding pin (recorded 2026-09-15): quotes in
    Calibre grammar shield the token from the lexer; they NEVER imply
    exact matching. `#reading_status:"Read"` contains-matches every value
    holding the word ('Read', 'To Read', 'Reading' -- all 7,874 books in
    the live library, since every status contains 'read'); exact needs
    `#reading_status:=Read`. Upstream behaves the same way; recorded as
    deliberate semantics, not a bug."""

    @classmethod
    def setUpClass(cls):
        fd, cls.path = tempfile.mkstemp(suffix=".db", prefix="cq_quote_")
        os.close(fd)
        con = sqlite3.connect(cls.path)
        con.executescript(_SCHEMA)
        cur = con.cursor()
        cur.executemany(
            "INSERT INTO books (id,title,sort,author_sort,timestamp,pubdate,"
            "has_cover,last_modified,series_index,path,uuid)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    n,
                    f"Book {n}",
                    f"Book {n}",
                    "A",
                    f"2020-01-0{n}",
                    "2000-01-01",
                    0,
                    f"2020-01-0{n}",
                    1.0,
                    f"p{n}",
                    f"u{n}",
                )
                for n in (1, 2, 3)
            ],
        )
        cur.execute(
            "INSERT INTO custom_columns (id,label,name,datatype,is_multiple)"
            " VALUES (9,'reading_status','Reading Status','enumeration',0)"
        )
        # The live incident's value distribution: To Read >> Read > Reading.
        for val_id, text in ((1, "Read"), (2, "To Read"), (3, "Reading")):
            cur.execute(
                "INSERT INTO custom_column_1 (id,value) VALUES (?,?)",
                (val_id, text),
            )
        for book, val_id in ((1, 1), (2, 2), (3, 3)):
            cur.execute(
                "INSERT INTO books_custom_column_1_link (book,value) VALUES (?,?)",
                (book, val_id),
            )
        # Retarget the shared schema's #status probes: the quoted test uses
        # label 9 only, so fix the link table naming via a dedicated table.
        con.commit()
        con.close()
        # custom_column_1 is the shared schema's fixed table for label 9's
        # storage? No: the schema ties storage to the column NUMBER, so
        # column id 9 needs custom_column_9. Rebuild the three values there.
        con = sqlite3.connect(cls.path)
        cur = con.cursor()
        cur.execute("CREATE TABLE custom_column_9 (id INTEGER PRIMARY KEY, value TEXT)")
        cur.execute("CREATE TABLE books_custom_column_9_link (book INT, value INT)")
        for val_id, text in ((1, "Read"), (2, "To Read"), (3, "Reading")):
            cur.execute(
                "INSERT INTO custom_column_9 (id,value) VALUES (?,?)",
                (val_id, text),
            )
        for book, val_id in ((1, 1), (2, 2), (3, 3)):
            cur.execute(
                "INSERT INTO books_custom_column_9_link (book,value) VALUES (?,?)",
                (book, val_id),
            )
            cur.execute("DELETE FROM books_custom_column_1_link WHERE book=?", (book,))
        con.commit()
        con.close()

    @classmethod
    def tearDownClass(cls):
        os.unlink(cls.path)

    def setUp(self):
        self.db = CalibreDB(self.path)

    def tearDown(self):
        self.db.close()

    def test_quotes_do_not_imply_exact(self):
        self.assertEqual(self.db.search('#reading_status:"Read"'), {1, 2, 3})
        self.assertEqual(self.db.search("#reading_status:Read"), {1, 2, 3})

    def test_exact_prefix_is_the_exact_match(self):
        self.assertEqual(self.db.search("#reading_status:=Read"), {1})
        self.assertEqual(self.db.search('#reading_status:="Read"'), {1})

    def test_unread_word_matches_only_the_none_value_book(self):
        # 'To Read' is book 2's value; 'unread' matches nothing here, the
        # presence test stays word-based.
        self.assertEqual(self.db.search("#reading_status:unread"), set())


class TestCoverVocabulary(unittest.TestCase):
    """cover: is numeric upstream with true/false special-cased (the 1.26
    audit's D4); 1.18-1.25 ran it through the full boolean vocabulary."""

    def setUp(self):
        books = {
            1: {"cover": True},
            2: {"cover": False},
            3: {},
        }

        class _P:
            def all_ids(self):
                return set(books)

            def field(self, book_id, location):
                return books[book_id].get(location)

            def vl_expression(self, name):
                return None

            def saved_search(self, name):
                return None

            def custom_locations(self):
                return {}

        self.e = SearchEngine(_P())

    def test_true_false_special_cases(self):
        self.assertEqual(self.e.search("cover:true"), {1})
        self.assertEqual(self.e.search("cover:false"), {2, 3})

    def test_numeric_values_work(self):
        # cover:0 does NOT match book 3 (no cover key -> None): upstream's
        # numeric probe skips None, exactly like it skips a null cover.
        self.assertEqual(self.e.search("cover:1"), {1})
        self.assertEqual(self.e.search("cover:=0"), {2})
        self.assertEqual(self.e.search("cover:>0"), {1})
        self.assertEqual(self.e.search("cover:false"), {2, 3})

    def test_boolean_vocabulary_raises(self):
        with self.assertRaises(ParseException):
            self.e.search("cover:yes")
        with self.assertRaises(ParseException):
            self.e.search("cover:checked")


class TestQuotedOperatorAttach(unittest.TestCase):
    """A quoted word after a match-kind, relational, or count prefix binds
    to the location token (issue #30): `title:~"foo bar"` is one regex
    query, not an implicit AND against all:"foo bar". The operator
    survives the attach; upstream drops it and runs a plain contains
    (spec 5.10). A quoted word after a NON-operator suffix ("title:a:b\"c
    d\"") stays a separate token, like upstream."""

    def setUp(self):
        self.locations = _engine().locations

    def parse(self, expr):
        return _Parser(self.locations).parse(expr)

    def test_kind_prefixes_attach(self):
        self.assertEqual(self.parse('title:~"foo bar"'), ["token", "title", "~foo bar"])
        self.assertEqual(self.parse('title:^"foo bar"'), ["token", "title", "^foo bar"])
        # The \\ escape unescapes to one literal backslash.
        self.assertEqual(
            self.parse(r'title:\\"foo bar"'), ["token", "title", "\\foo bar"]
        )

    def test_exact_dot_forms_attach(self):
        self.assertEqual(self.parse('tags:=."Sci Fi"'), ["token", "tags", "=.Sci Fi"])
        self.assertEqual(self.parse('tags:=.."Sci Fi"'), ["token", "tags", "=..Sci Fi"])

    def test_relational_prefixes_attach(self):
        self.assertEqual(
            self.parse('pubdate:>"2020-01-01"'), ["token", "pubdate", ">2020-01-01"]
        )
        self.assertEqual(
            self.parse('pubdate:<="2020-01-01"'), ["token", "pubdate", "<=2020-01-01"]
        )
        self.assertEqual(
            self.parse('pubdate:<"2020-01-01"'), ["token", "pubdate", "<2020-01-01"]
        )
        self.assertEqual(self.parse('rating:!="4"'), ["token", "rating", "!=4"])

    def test_count_prefixes_attach(self):
        self.assertEqual(self.parse('tags:#>"2"'), ["token", "tags", "#>2"])
        self.assertEqual(self.parse('tags:#="1"'), ["token", "tags", "#=1"])
        self.assertEqual(self.parse('tags:#<="2"'), ["token", "tags", "#<=2"])
        self.assertEqual(self.parse('tags:#!="1"'), ["token", "tags", "#!=1"])

    def test_legacy_shapes_unchanged(self):
        self.assertEqual(self.parse('title:="foo bar"'), ["token", "title", "=foo bar"])
        self.assertEqual(
            self.parse('tags:"=Fic.Fantasy"'), ["token", "tags", "=Fic.Fantasy"]
        )

    def test_space_separated_still_implicit_and(self):
        self.assertEqual(
            self.parse('tags:=foo "bar"'),
            ["and", ["token", "tags", "=foo"], ["token", "all", "bar"]],
        )

    def test_non_operator_suffix_not_attached(self):
        # 'a:b' is a plain (non-operator) suffix: the quoted word after it
        # is a separate implicit AND term, exactly like upstream.
        self.assertEqual(
            self.parse('title:a:b"c d"'),
            ["and", ["token", "title", "a:b"], ["token", "all", "c d"]],
        )


class TestQuotedOperatorSearch(unittest.TestCase):
    """End to end: the attached operator drives the match kind."""

    def setUp(self):
        self.s = lambda q: _engine().search(q)

    def test_quoted_regex_matches(self):
        self.assertEqual(self.s('title:~"Game of"'), {1})

    def test_quoted_accent_matches(self):
        self.assertEqual(self.s('title:^"Game of Thrones"'), {1})

    def test_quoted_exact_dot_subtree(self):
        # '=.' subtree form: every tag under the Fic root.
        self.assertEqual(self.s('tags:=."Fic"'), {1, 2, 3})

    def test_quoted_relational_date(self):
        self.assertEqual(self.s('pubdate:>"1999-01-01"'), {2, 4})

    def test_quoted_relational_rating(self):
        # '!=' strips, float-compares; a None rating matches nothing.
        self.assertEqual(self.s('rating:!="4"'), {1, 4})


class TestEmptyStoredExpressions(unittest.TestCase):
    """Empty stored expressions follow upstream's own shapes (issue #30):
    a whitespace-only VL expression drops the blank restriction and
    matches everything; an EMPTY VL expression is 'no such virtual
    library' (upstream's falsy probe); an empty saved search fails the
    parse like upstream's evaluate_token -> _parse("")."""

    def provider(self):
        class _EmptyProvider(_FakeProvider):
            def vl_expression(self, name):
                if name.lower() == "blank":
                    return "   "
                if name.lower() == "hollow":
                    return ""
                return None

            def saved_search(self, name):
                return "" if name.lower() == "emptyss" else None

        return _EmptyProvider()

    def s(self, q):
        return SearchEngine(self.provider()).search(q)

    def test_whitespace_only_vl_matches_all(self):
        self.assertEqual(self.s("vl:Blank"), {1, 2, 3, 4})

    def test_empty_vl_is_unknown(self):
        with self.assertRaises(ParseException):
            self.s("vl:Hollow")

    def test_empty_saved_search_raises_parse_exception(self):
        with self.assertRaises(ParseException):
            self.s("search:EmptySS")

    def test_unknown_still_raises(self):
        with self.assertRaises(ParseException):
            self.s("vl:Nope")
        with self.assertRaises(ParseException):
            self.s("search:Nope")

    def test_whitespace_vl_composes(self):
        self.assertEqual(self.s("vl:Blank and rating:5"), {1})


class TestGroupedFalseScoped(unittest.TestCase):
    """GroupName:false subtracts from the candidates like every other
    matcher (issue #30). Result-neutral under the evaluator's algebra
    (upstream's all_book_ids subtraction reduces identically); pinned so
    the invariant stays honest."""

    def provider(self):
        class _GroupProvider(_FakeProvider):
            def grouped_search_terms(self):
                return {"Fav": ["tags"]}

        return _GroupProvider()

    def s(self, q):
        return SearchEngine(self.provider()).search(q)

    def test_false_subtracts_matches(self):
        # Every fixture book holds a tag, so nothing is absent.
        self.assertEqual(self.s("Fav:false"), set())

    def test_or_composition_stays_scoped(self):
        self.assertEqual(self.s("rating:5 or Fav:false"), {1})


class TestExactIntegerSearch(unittest.TestCase):
    """Integer locations compare as exact ints (issue #32): the float
    round-trip rounded adjacent SQLite ids to the same double, so one
    exact query matched both books. Float and rating semantics are
    unchanged."""

    BIG1 = 9007199254740992
    BIG2 = 9007199254740993

    def provider(self):
        big1, big2 = self.BIG1, self.BIG2
        back = {big1: 1, big2: 2}

        class _BigIdProvider(_FakeProvider):
            def all_ids(self):
                return {big1, big2}

            def field(self, b, loc):
                if loc == "id":
                    return b
                return BOOKS[back[b]].get(loc)

        return _BigIdProvider()

    def s(self, q):
        return SearchEngine(self.provider()).search(q)

    def test_adjacent_ids_distinguish(self):
        self.assertEqual(self.s(f"id:={self.BIG1}"), {self.BIG1})
        self.assertEqual(self.s(f"id:={self.BIG2}"), {self.BIG2})

    def test_bare_large_integer_matches_only_its_value(self):
        class BigNumbers(_FakeProvider):
            def all_ids(self):
                return {1, 2}

            def custom_locations(self):
                return {"#bignum": "int"}

            def field(self, book_id, location):
                if location == "#bignum":
                    return 9007199254740991 + book_id
                return super().field(book_id, location)

        engine = SearchEngine(BigNumbers())
        self.assertEqual(engine.search(str(self.BIG1)), {1})
        self.assertEqual(engine.search(str(self.BIG2)), {2})

    def test_huge_operand_compares_safely(self):
        # A 310-digit id can never exist in SQLite; the exact-int rule
        # compares it as a defined no-match instead of leaking
        # OverflowError.
        self.assertEqual(self.s("id:" + "9" * 310), set())

    def test_suffix_overflow_is_parse_exception(self):
        with self.assertRaises(ParseException):
            self.s("pages:" + "9" * 400 + "g")

    def test_float_semantics_unchanged(self):
        # On this provider book ids ARE the big ints; book 2 (rating 4)
        # surfaces as BIG2 and book 1 (rating 5) as BIG1.
        self.assertEqual(self.s("rating:4"), {self.BIG2})
        self.assertEqual(self.s("rating:>3"), {self.BIG1, self.BIG2})


class TestAbsoluteDateOverflow(unittest.TestCase):
    """An absolute date component past date's C-int range is a
    ParseException, like the relative forms (issue #33)."""

    def setUp(self):
        self.s = lambda q: _engine().search(q)

    def test_year_only_overflow(self):
        with self.assertRaises(ParseException):
            self.s("pubdate:9999999999")

    def test_full_date_overflow(self):
        with self.assertRaises(ParseException):
            self.s("pubdate:9999999999-01-01")

    def test_relative_control_unchanged(self):
        with self.assertRaises(ParseException):
            self.s("pubdate:9999999999daysago")

    def test_valid_dates_still_match(self):
        self.assertEqual(self.s("pubdate:1996"), {1})
        self.assertEqual(self.s("pubdate:2006-07"), {2})


class TestAllSweepExactPages(unittest.TestCase):
    """The bare-term numeric sweep compares int fields exactly (issue
    #32's class): '412' matches pages 412 without a float round-trip, an
    integral float spelling still matches, and a non-integral term
    matches no int field."""

    def provider(self):
        class _PagesProvider(_FakeProvider):
            def field(self, b, loc):
                if loc == "pages":
                    return {1: 412, 2: 413}.get(b)
                return BOOKS[b].get(loc)

        return _PagesProvider()

    def s(self, q):
        return SearchEngine(self.provider()).search(q)

    def test_bare_int_matches_pages_exactly(self):
        self.assertEqual(self.s("412"), {1})

    def test_integral_float_spelling_matches(self):
        self.assertEqual(self.s("413.0"), {2})

    def test_non_integral_matches_nothing(self):
        self.assertEqual(self.s("412.5"), set())


class TestAllSweepCustomColumns(unittest.TestCase):
    """Issue #34.4: the bare-term sweep reaches every searchable custom
    column (upstream DS:884-978) -- int/float/rating via the exact-equality
    probes, and int/float/rating/bool/datetime via the true/false presence
    sweep. The old text-only restriction skipped them entirely."""

    def provider(self):
        # Datatypes are the ENGINE's vocabulary (DT_INT/DT_FLOAT/DT_RATING/
        # DT_BOOL/DT_DATE -- the real provider maps Calibre's "datetime"
        # storage name to "date" on the way in; the review pass caught the
        # fixture's "datetime" label joining nothing). Books 2 and 3 are
        # the membership witnesses: each holds ONLY a bool/date custom
        # value (no title, no builtin fields), so `all:true` reaches them
        # solely through the new presence sweep -- the unfixed tree
        # answered {1}.
        class _CustomProvider(_FakeProvider):
            def custom_locations(self):
                return {
                    "#num": "int",
                    "#score": "float",
                    "#stars": "rating",
                    "#flag": "bool",
                    "#when": "date",
                }

            def field(self, book_id, location):
                custom = {
                    1: {
                        "#num": 412,
                        "#score": 4.5,
                        "#stars": 4,
                        "#flag": True,
                        "#when": "2020-01-01",
                    },
                    2: {"#flag": True},
                    3: {"#when": "2019-05-01"},
                }.get(book_id, {})
                if location in custom:
                    return custom[location]
                if book_id == 1:
                    if location == "title":
                        return "Alpha"
                    return BOOKS[1].get(location)
                # Books 2-4 hold no builtin fields at all: book 4 is the
                # blank control (unrealistic in a real library, exact for
                # a presence fixture).
                return None

            def all_ids(self):
                return {1, 2, 3, 4}

        return _CustomProvider()

    def s(self, q):
        return SearchEngine(self.provider()).search(q)

    def test_int_column_joins_the_numeric_sweep(self):
        self.assertEqual(self.s("412"), {1})

    def test_int_column_compares_exactly(self):
        # The #32 class: integral spellings match exactly, non-integral
        # never matches an int column.
        self.assertEqual(self.s("412.0"), {1})
        self.assertEqual(self.s("412.5"), set())

    def test_float_column_joins_the_numeric_sweep(self):
        self.assertEqual(self.s("4.5"), {1})

    def test_rating_column_joins_the_numeric_sweep(self):
        # Ratings arrive as stars; the stored-provider form compares like
        # the builtin rating's float branch (the stars-exact divergence
        # from upstream's floor is recorded at spec 5.20). Pre-1.29.9 the
        # custom column took no part and this matched nothing.
        self.assertEqual(self.s("4"), {1})

    def test_presence_sweep_covers_bool_and_datetime_columns(self):
        # The membership witnesses: books 2 and 3 hold ONLY a bool /
        # datetime custom value, so `all:true` reaches them solely through
        # the new presence sweep (pre-1.29.9 this answered {1} -- the
        # unfixed-tree red proof). Book 4 is the blank control.
        self.assertEqual(self.s("true"), {1, 2, 3})
        # false: missing at least one swept field, per the sequential loop;
        # the titleless book is absent everywhere.
        self.assertIn(4, self.s("false"))


class TestFoldAsciiParity(unittest.TestCase):
    """Issue #31: the ASCII fast path must be indistinguishable from the
    NFKD pass on every ASCII code point (lower() IS casefold() there)."""

    def test_ascii_fast_path_matches_nfkd(self):
        from cquarry.search import _fold

        for cp in range(128):
            s = chr(cp)
            fast = s.lower() if s.isascii() else s
            self.assertEqual(
                _fold(s),
                fast,
                f"chr({cp!r}) diverged: {_fold(s)!r} != {fast!r}",
            )

    def test_non_ascii_still_folds(self):
        from cquarry.search import _fold

        self.assertEqual(_fold("École"), "ecole")
        self.assertEqual(_fold("Straße"), "strasse")


class TestCompiledQuery(unittest.TestCase):
    """Issue #113: CompiledQuery upfront validation, introspection, and
    candidate-scoped evaluation."""

    def test_compile_introspection_and_frozen_fields(self):
        eng = _engine()
        q = eng.compile('author:Martin and rating:>=4 and vl:"Fantasy"')
        self.assertEqual(q.expression, 'author:Martin and rating:>=4 and vl:"Fantasy"')
        self.assertEqual(q.locations, frozenset({"authors", "rating", "vl", "tags"}))
        self.assertEqual(q.vl_refs, frozenset({"Fantasy"}))
        self.assertEqual(q.saved_search_refs, frozenset())
        self.assertFalse(q.uses_all)
        self.assertFalse(q.uses_lazy_fields)
        with self.assertRaises(AttributeError):
            q.expression = "other"  # type: ignore[misc]

    def test_compile_detects_all_and_lazy_fields(self):
        eng = _engine()
        q_all = eng.compile("Thrones")
        self.assertTrue(q_all.uses_all)
        self.assertTrue(q_all.uses_lazy_fields)
        self.assertEqual(q_all.locations, frozenset({"all"}))

        q_comments = eng.compile("comments:winter")
        self.assertFalse(q_comments.uses_all)
        self.assertTrue(q_comments.uses_lazy_fields)

        q_annot = eng.compile("annotations:quote")
        self.assertTrue(q_annot.uses_lazy_fields)

        q_saved = eng.compile('search:"Nested"')
        self.assertEqual(q_saved.saved_search_refs, frozenset({"Nested", "HF"}))
        self.assertIn("search", q_saved.locations)
        self.assertIn("tags", q_saved.locations)
        self.assertIn("authors", q_saved.locations)

    def test_compile_does_not_call_all_ids_or_field(self):
        class _GuardedProvider(_FakeProvider):
            def all_ids(self):
                raise AssertionError("compile() must not call all_ids()")

            def field(self, book_id, location):
                raise AssertionError("compile() must not call field()")

        eng = SearchEngine(_GuardedProvider())
        q = eng.compile("tags:Fic.Fantasy and rating:>=4 and not title:Dune")
        self.assertEqual(q.locations, frozenset({"tags", "rating", "title"}))

    def test_compile_validates_operands_regex_and_references_upfront(self):
        class _BoolProvider(_FakeProvider):
            def custom_locations(self):
                return {"#read": DT_BOOL}

        eng = SearchEngine(_BoolProvider())
        bad_queries = [
            "tags:(unclosed",
            'title:~"[unclosed"',
            'all:~"[unclosed"',
            'identifiers:~"[bad:val"',
            'identifiers:"isbn:~[bad"',
            "rating:notanumber",
            "tags:#>notanumber",
            "pubdate:notadate",
            "cover:yes",
            "#read:maybe",
            "template:{title}",
            'vl:"DoesNotExist"',
            'search:"DoesNotExist"',
            "tags:NonExistent and rating:bogus",
        ]
        for expr in bad_queries:
            with self.subTest(expr=expr), self.assertRaises(ParseException):
                eng.compile(expr)

    def test_compile_detects_vl_and_saved_search_cycles(self):
        class _CyclicProvider(_FakeProvider):
            def vl_expression(self, name):
                return {"a": 'vl:"B"', "b": 'vl:"A"'}.get(name.lower())

            def saved_search(self, name):
                return {"s1": 'search:"s2"', "s2": 'search:"s1"'}.get(name.lower())

        eng = SearchEngine(_CyclicProvider())
        with self.assertRaises(ParseException):
            eng.compile('vl:"A"')
        with self.assertRaises(ParseException):
            eng.compile('search:"s1"')

    def test_candidate_scoped_evaluation_matches_intersection(self):
        eng = _engine()
        subsets = [set(), {1}, {2, 3}, {1, 3, 4}, {1, 2, 999}]
        queries = [
            "",
            "tags:Fic.Fantasy",
            "not tags:Fic.Fantasy",
            "tags:Fic and not rating:>=5",
            'vl:"Fantasy" or title:Dune',
            'search:"Nested" and not title:Mistborn',
            "identifiers:isbn:false",
        ]
        for expr in queries:
            full = eng.search(expr)
            compiled = eng.compile(expr)
            self.assertEqual(compiled.evaluate(), full, expr)
            for subset in subsets:
                expected = full & subset
                self.assertEqual(
                    compiled.evaluate(candidates=subset),
                    expected,
                    f"{expr!r} on {subset!r}",
                )
                self.assertEqual(
                    eng.search(expr, candidates=subset),
                    expected,
                    f"search({expr!r}, candidates={subset!r})",
                )


class TestSafeRegexStoredBodies(unittest.TestCase):
    """Issue #235: the safe_regex screen covers regex inside expanded
    saved-search and virtual-library bodies, not only the typed
    expression. Without the flag nothing changes."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        from cquarry.write import WritableCalibreDB, create_library

        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_book("Safe", ["Author"], tags=["ok"])
            wdb.add_book("Trap", ["Author"], tags=["ok"])
            # (o|k)+ matches the tags, so the no-flag control returns
            # books; the same shape is what the screen rejects (#249's
            # alternation rule) and #235 extends to stored bodies.
            wdb.set_preference("saved_searches", {"BadName": 'tags:~"(o|k)+"'})
            wdb.set_preference("virtual_libraries", {"Evil": 'tags:~"(o|k)+"'})

    def _db(self):
        return CalibreDB(self.db_path)

    def test_saved_search_body_is_screened(self):
        with self._db() as db:
            engine = SearchEngine(db, safe_regex=True)
            with self.assertRaises(ParseException):
                engine.search('search:"BadName"')

    def test_vl_body_is_screened(self):
        with self._db() as db:
            engine = SearchEngine(db, safe_regex=True)
            with self.assertRaises(ParseException):
                engine.search("vl:Evil")

    def test_literal_looking_body_is_not_screened(self):
        # The screen is operand-scoped (2.19.2 review fix): a stored
        # body whose quoted literal merely LOOKS like a pattern
        # (title:"(a|b)+" as a CONTAINS term, no ~ anywhere) must
        # evaluate, agreeing with compile_search and with the same
        # literal typed directly.
        with self._db() as db:
            from cquarry.write import WritableCalibreDB

            with WritableCalibreDB(self.db_path) as wdb:
                wdb.set_preference("saved_searches", {"Lit": 'title:"(a|b)+"'})
            engine = SearchEngine(db, safe_regex=True)
            self.assertEqual(engine.search('search:"Lit"'), set())

    def test_screen_matches_the_compile_walk(self):
        with self._db() as db:
            engine = SearchEngine(db, safe_regex=True)
            with self.assertRaises(ParseException):
                engine.search('search:"BadName"')
            # Same refusal on the static path: compile must agree with
            # evaluate so a validated query never raises later.
            with self.assertRaises(ParseException):
                db.compile_search('search:"BadName"', safe_regex=True)

    def test_without_the_flag_references_still_evaluate(self):
        with self._db() as db:
            engine = SearchEngine(db)
            self.assertEqual(engine.search('search:"BadName"'), {1, 2})
            self.assertEqual(engine.search("vl:Evil"), {1, 2})


class TestHierarchyContainsCleanRule(unittest.TestCase):
    """Issue #245: plain contains applies the clean-hierarchy rule so
    ``tags:A`` agrees with ``tags:=.A``, ``tag_rollup_ids()``, and
    ``get_entity_book_ids()`` on opaque tags like ``A..B``."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        from cquarry.write import WritableCalibreDB, create_library

        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_book("Clean", ["Author"], tags=["A.B.C"])
            wdb.add_book("Opaque", ["Author"], tags=["A..B"])

    def test_contains_refuses_opaque_node(self):
        with CalibreDB(self.db_path) as db:
            engine = SearchEngine(db)
            self.assertEqual(engine.search("tags:A"), {1})
            self.assertEqual(engine.search("tags:=.A"), {1})
            self.assertEqual(db.get_entity_book_ids("tags", "A"), {1})

    def test_contains_matches_descendants_and_exact(self):
        with CalibreDB(self.db_path) as db:
            engine = SearchEngine(db)
            self.assertEqual(engine.search("tags:A.B"), {1})
            self.assertEqual(engine.search("tags:A.B.C"), {1})
            self.assertEqual(engine.search("tags:A..B"), {2})

    def test_contains_with_custom_separator(self):
        # The rule travels with the field's configured separator: under
        # " / " a clean child matches its root and an opaque tag stays
        # opaque, the same verdicts the rollup yields. The opaque value
        # arrives by raw SQL: the write path's whitespace normalization
        # would collapse the empty " / " level into a clean hierarchy.
        with CalibreDB(self.db_path) as db:
            from cquarry.write import WritableCalibreDB

            with WritableCalibreDB(self.db_path) as wdb:
                wdb.set_preference("categories_using_hierarchy", ["tags"])
                wdb.set_preference("categories_hierarchy_separators", {"tags": " / "})
                clean = wdb.add_book("Sep Clean", ["Author"], tags=["A / B"])
                opaque = wdb.add_book("Sep Opaque", ["Author"])
                root = wdb.add_book("Sep Root", ["Author"], tags=["A"])
                opaque_tag = wdb.conn.execute(
                    "INSERT INTO tags (name) VALUES (?)", ("A /  / B",)
                ).lastrowid
                wdb.conn.execute(
                    "INSERT INTO books_tags_link (book, tag) VALUES (?, ?)",
                    (opaque, opaque_tag),
                )
                wdb.conn.commit()
            db.refresh()
            engine = SearchEngine(db)
            self.assertEqual(engine.search("tags:A"), {root, clean})
            self.assertNotIn(opaque, engine.search("tags:A"))
            self.assertEqual(engine.search("tags:=.A"), {root, clean})
            self.assertEqual(db.get_entity_book_ids("tags", "A"), {root, clean})


class TestCompiledQueryCombinators(unittest.TestCase):
    """Issue #258: CompiledQuery composes at the AST level with &/|/~,
    no re-parsing, cross-engine composition refused, and the
    introspection metadata unions across operands."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        from cquarry.write import WritableCalibreDB, create_library

        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_book("Sci", ["Alice"], tags=["SF"])
            wdb.add_book("Rom", ["Bob"], tags=["Romance"])
            wdb.add_book("Both", ["Carol"], tags=["SF", "Romance"])

    def _engine(self, db):
        return SearchEngine(db)

    def test_and_or_invert_match_the_string_forms(self):
        with CalibreDB(self.db_path) as db:
            engine = self._engine(db)
            q1 = engine.compile("tags:SF")
            q2 = engine.compile("tags:Romance")
            self.assertEqual(sorted((q1 & q2).evaluate()), [3])
            self.assertEqual(sorted((q1 | q2).evaluate()), [1, 2, 3])
            self.assertEqual(sorted((~q1).evaluate()), [2])
            self.assertEqual(
                sorted((q1 & q2).evaluate()),
                sorted(engine.search("tags:SF and tags:Romance")),
            )
            self.assertEqual(
                sorted((q1 | q2).evaluate()),
                sorted(engine.search("tags:SF or tags:Romance")),
            )

    def test_metadata_unions_and_expressions(self):
        with CalibreDB(self.db_path) as db:
            engine = self._engine(db)
            combined = engine.compile("tags:SF") & engine.compile("title:Rom")
            self.assertEqual(combined.expression, "(tags:SF) and (title:Rom)")
            self.assertEqual(combined.locations, frozenset({"tags", "title"}))
            inverted = ~engine.compile("tags:SF")
            self.assertEqual(inverted.expression, "not (tags:SF)")

    def test_empty_query_identity_and_complement(self):
        with CalibreDB(self.db_path) as db:
            engine = self._engine(db)
            empty = engine.compile("")
            q1 = engine.compile("tags:SF")
            self.assertEqual(sorted((q1 & empty).evaluate()), sorted(q1.evaluate()))
            self.assertEqual(sorted((q1 | empty).evaluate()), [1, 2, 3])
            self.assertEqual(sorted((~empty).evaluate()), [])

    def test_double_inversion_is_an_involution(self):
        # Issue #258 review fix: ~~q == q for every operand, including
        # the unfiltered query whose complement is the EMPTY sentinel;
        # nesting the sentinel into a tree would mis-parse.
        with CalibreDB(self.db_path) as db:
            engine = self._engine(db)
            empty = engine.compile("")
            q1 = engine.compile("tags:SF")
            self.assertEqual(sorted((~~empty).evaluate()), [1, 2, 3])
            self.assertEqual((~~empty).expression, "")
            self.assertEqual(sorted((~~~empty).evaluate()), [])
            self.assertEqual(sorted((~~q1).evaluate()), sorted(q1.evaluate()))

    def test_cross_engine_composition_raises(self):
        with CalibreDB(self.db_path) as db:
            q1 = self._engine(db).compile("tags:SF")
            q2 = self._engine(db).compile("tags:Romance")
            with self.assertRaises(ValueError):
                _ = q1 & q2
            with self.assertRaises(ValueError):
                _ = q1 | q2

    def test_non_query_operand_returns_not_implemented(self):
        with CalibreDB(self.db_path) as db:
            q1 = self._engine(db).compile("tags:SF")
            self.assertIs(q1.__and__(object()), NotImplemented)
            self.assertIs(q1.__or__(object()), NotImplemented)


class TestVariableWidthRegexScreen(unittest.TestCase):
    """Issue #331: ``?`` and ``{m,n}`` inside an unbounded group backtrack
    exponentially just like a nested ``+``."""

    def test_variable_width_contents_are_refused(self):
        from cquarry.search import _regex_has_nested_unbounded_quantifier as nested

        for pattern in (
            "^(a?a?)+$",
            "^(a{1,2})+$",
            "(a{,2})*",
            "(a?)+",
            "((ab)?c)+",
            "((?:ab){0,3})+",
            "(a??)+",
            "(a+?)+",
            "(?x)( a ? )+",
        ):
            with self.subTest(pattern=pattern):
                self.assertTrue(nested(pattern))

    def test_fixed_width_and_sequential_forms_pass(self):
        from cquarry.search import _regex_has_nested_unbounded_quantifier as nested

        for pattern in (
            r"(\d{4})+",
            "(a{2,2})+",
            r"([0-9]{2}-)+",
            r"(\d{4}-\d{2})+",
            "(ab{2})+",
            "a+(bc)+",
            "a+?",
            "a?",
            "a{1,2}",
            "a?(bc)+",
            "(a?b)",
            "(?:ab)+",
            "(?=ab)+",
            "(?<!ab)c+",
            "(?P<name>ab)+",
            r"(\?a)+",
            "([?]a)+",
        ):
            with self.subTest(pattern=pattern):
                self.assertFalse(nested(pattern))

    def test_search_raises_through_the_public_path(self):
        from cquarry.write import create_library

        root = self.enterContext(tempfile.TemporaryDirectory())
        with CalibreDB(create_library(os.path.join(root, "lib"))) as db:
            for expression in ('title:~"^(a?a?)+$"', 'title:~"^(a{1,2})+$"'):
                with self.assertRaises(ParseException):
                    db.search(expression, safe_regex=True)
            self.assertEqual(db.search(r'title:~"(\\d{4})+"', safe_regex=True), set())


if __name__ == "__main__":
    unittest.main()
