"""Tests for the 2.17.2 audit pins the reviewer flagged: the safe_regex
screen's accept/reject table (#169), the identifier-node expression rule
(#192), and the canonical language bucketing (#193)."""

import os
import sqlite3
import tempfile
import unittest

from cquarry.db import CalibreDB
from cquarry.search import (
    ParseException,
    _regex_has_nested_unbounded_quantifier,
)

_SCHEMA = """
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
    author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
    series_index REAL, path TEXT, has_cover INTEGER, uuid TEXT);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT);
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT,
    uncompressed_size INT, name TEXT);
CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INT, type TEXT, val TEXT);
CREATE TABLE comments (id INTEGER PRIMARY KEY, book INT, text TEXT);
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
"""


class TestSafeRegexScreen(unittest.TestCase):
    def test_scanner_accepts_safe_patterns(self):
        for pattern in (
            "a+",
            ".*",
            # (a|b)+ moved to the reject table with issue #249: any
            # top-level alternation inside an unbounded quantifier is
            # flagged conservatively (the reparse-overlap vector), even
            # disjoint literals; the safe rephrase is a class, [ab]+.
            "(?:abc)+",
            "a+(bc)+",
            "(?x:a [bc]+) de",
            "[a*]+",  # quantifier chars inside a class
            r"([^]a+])+",  # ] in first position is a literal member (#249)
            r"a\*",  # escaped star
            "(a{2}){3}",  # bounded quantifiers only
            "(?:x(?#note*x))+",  # a quantifier char inside a comment is inert
        ):
            self.assertFalse(_regex_has_nested_unbounded_quantifier(pattern), pattern)

    def test_scanner_rejects_catastrophic_shapes(self):
        for pattern in (
            "(a+)+",
            "(a|b)+",  # issue #249: unbounded group with top-level |
            "(a*)*",
            "(a+)*$",
            "(?:a+)+",  # non-capturing group marker handled
            "(?P<n>a+)+",  # named group marker handled
            "(a+b)+",  # multi-char body with its own quantifier
            "(x+(a+)?)+",  # nested optional unbounded
            "((a+)+)",  # doubly nested
        ):
            self.assertTrue(_regex_has_nested_unbounded_quantifier(pattern), pattern)

    def test_flag_refuses_and_default_keeps_parity(self):
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        p = os.path.join(d, "metadata.db")
        c = sqlite3.connect(p)
        c.executescript(_SCHEMA)
        c.execute("INSERT INTO books (id, title, sort) VALUES (1, 'aaab', 'aaab')")
        c.commit()
        c.close()
        with CalibreDB(p) as db:
            # The catastrophic pattern raises under the flag...
            with self.assertRaises(ParseException):
                db.search('title:~"^(a+)+$"', safe_regex=True)
            with self.assertRaises(ParseException):
                db.compile_search('title:~"^(a+)+$"', safe_regex=True)
            # ...is untouched without it (parity with upstream)...
            self.assertIsNotNone(db.search('title:~"^(a+)+$"'))
            # ...and an ordinary safe pattern still searches under it
            # (unquoted: a quoted token keeps its quotes in the regex,
            # and an unquoted | is the grammar's OR operator).
            self.assertEqual(db.search("~a+b", safe_regex=True), {1})


class TestCategoriesNodeContract(unittest.TestCase):
    def _db(self):
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d, True)
        p = os.path.join(d, "metadata.db")
        c = sqlite3.connect(p)
        c.executescript(_SCHEMA)
        c.executemany(
            "INSERT INTO books (id, title, sort) VALUES (?,?,?)",
            [(1, "One", "One"), (2, "Two", "Two")],
        )
        c.commit()
        c.close()
        db = CalibreDB(p)
        self.addCleanup(db.close)
        return db, p

    def test_unexpressible_identifier_key_gets_empty_expression(self):
        # Issue #192: whitespace and quote keys are ordinary data the
        # grammar has no form for; the node carries an EMPTY expression
        # instead of one that answers empty or raises.
        db, p = self._db()
        conn = sqlite3.connect(p)
        conn.executemany(
            "INSERT INTO identifiers (book, type, val) VALUES (?,?,?)",
            [(1, "my id", "v1"), (1, 'we"ird', "v2"), (2, "isbn", "9780000000000")],
        )
        conn.commit()
        conn.close()
        nodes = {n["name"]: n for n in db.get_categories()["identifiers"]}
        self.assertEqual(nodes["isbn"]["search_expression"], "identifiers:=isbn:true")
        self.assertEqual(nodes["my id"]["search_expression"], "")
        self.assertEqual(nodes['we"ird']["search_expression"], "")
        # The isbn expression still reproduces its node.
        self.assertEqual(sorted(db.search(nodes["isbn"]["search_expression"])), [2])

    def test_language_nodes_bucket_by_canonical_code(self):
        # Issue #193: a non-canonical stored code joins its canonical node
        # so name, id_set, and expression all describe the same books.
        db, p = self._db()
        conn = sqlite3.connect(p)
        conn.executemany(
            "INSERT INTO languages (id, lang_code) VALUES (?,?)",
            [(1, "eng"), (2, "en"), (3, "English")],
        )
        conn.executemany(
            "INSERT INTO books_languages_link (book, lang_code) VALUES (?,?)",
            [(1, 1), (2, 2)],
        )
        conn.commit()
        conn.close()
        nodes = db.get_categories()["languages"]
        self.assertEqual([n["name"] for n in nodes], ["eng"])
        self.assertEqual(sorted(nodes[0]["id_set"]), [1, 2])
        # The expression reproduces the node (the issue's discriminating
        # assertion): before the fix the "en" node answered [1] against
        # id_set [2].
        self.assertEqual(sorted(db.search(nodes[0]["search_expression"])), [1, 2])


def _stranded_tests(source: str) -> list[tuple[int, str]]:
    import ast

    seen_main = False
    stranded = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.If) and ast.unparse(node.test) in (
            "__name__ == '__main__'",
            "'__main__' == __name__",
        ):
            seen_main = True
        elif seen_main and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                stranded.append((node.lineno, node.name))
        elif (
            seen_main
            and isinstance(node, ast.ClassDef)
            and (
                any(
                    isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and member.name.startswith("test_")
                    for member in node.body
                )
                or any(ast.unparse(base).endswith("TestCase") for base in node.bases)
            )
        ):
            stranded.append((node.lineno, node.name))
    return stranded


class TestNoStrandedTestClasses(unittest.TestCase):
    def test_no_test_class_below_a_main_block(self):
        from pathlib import Path

        offenders = [
            f"{path.name}:{line} ({name})"
            for path in sorted(Path(__file__).parent.glob("test_*.py"))
            for line, name in _stranded_tests(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])

    def test_guard_detects_suffixed_classes_and_test_functions(self):
        source = """if __name__ == '__main__':
    unittest.main()
class SomeTests:
    def test_example(self):
        pass
def test_example():
    pass
def helper():
    pass
"""
        self.assertEqual(
            _stranded_tests(source), [(3, "SomeTests"), (6, "test_example")]
        )


if __name__ == "__main__":
    unittest.main()
