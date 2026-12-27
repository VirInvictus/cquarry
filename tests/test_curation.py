"""Batch curation dossiers and author precedents (issue #299)."""

import json
import os
import tempfile
import unittest

from cquarry.curation import author_precedents, curation_dossiers
from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB, create_library


class TestCuration(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(root, "lib"))
        self.ids = {}

    def _add(self, key, title, authors, tags=(), series=None, index=None, ids=()):
        with WritableCalibreDB(self.path) as wdb:
            book = wdb.add_book(title, authors)
            if tags:
                wdb.set_tags(book, list(tags))
            if series:
                wdb.set_series(book, series, index)
            for kind, value in dict(ids).items():
                wdb.set_identifier(book, kind, value)
        self.ids[key] = book
        return book

    def _dossiers(self, **kwargs):
        with CalibreDB(self.path) as db:
            return curation_dossiers(db, **kwargs)

    def test_precedents_keep_coauthors_apart_and_cite_books(self):
        self._add("new", "Arrival", ["Lee, Ann", "Bo Reed"])
        a = self._add("a", "First", ["Lee, Ann"], ["Fiction", "Space"])
        b = self._add("b", "Second", ["Lee, Ann"], ["Fiction"])
        c = self._add("c", "Manual", ["Bo Reed"], ["Reference"])
        (dossier,) = self._dossiers(book_ids=[self.ids["new"]])
        ann, bo = dossier.precedents
        self.assertEqual(
            (ann.author, ann.match, ann.book_count), ("Lee, Ann", "exact", 2)
        )
        self.assertEqual(
            [(t.tag, t.count) for t in ann.tags], [("Fiction", 2), ("Space", 1)]
        )
        self.assertEqual([e.book_id for e in ann.examples], [a, b])
        self.assertEqual([t.tag for t in bo.tags], ["Reference"])
        self.assertEqual([e.book_id for e in bo.examples], [c])
        self.assertEqual(dossier.candidates, ())

    def test_folded_author_is_a_separate_record(self):
        self._add("a", "Uno", ["García"], ["One"])
        self._add("b", "Dos", ["Garcia"], ["Two"])
        with CalibreDB(self.path) as db:
            exact, folded = author_precedents(db, ["garcia"])
            self.assertEqual((exact.author, exact.match), ("Garcia", "exact"))
            self.assertEqual((folded.author, folded.match), ("García", "folded"))
            self.assertNotEqual(exact.author_id, folded.author_id)
            self.assertEqual(author_precedents(db, ["Nobody", "Unknown", ""]), ())
            with self.assertRaises(TypeError):
                author_precedents(db, "Garcia")

    def test_limits_keep_the_totals(self):
        for n in range(4):
            self._add(n, f"Book {n}", ["A"], [f"T{n}", "Shared"])
        with CalibreDB(self.path) as db:
            (record,) = author_precedents(db, ["A"], max_tags=1, max_examples=2)
            self.assertEqual((record.book_count, record.tag_count), (4, 5))
            self.assertEqual([t.tag for t in record.tags], ["Shared"])
            self.assertEqual(len(record.examples), 2)
            (record,) = author_precedents(db, ["A"], exclude_ids=[self.ids[0]])
            self.assertEqual(record.book_count, 3)

    def test_fractional_series_placement_and_conflicts(self):
        for key, index in (
            ("one", 1),
            ("half", 1.5),
            ("two", 2),
            ("twin", 1.5),
            ("five", 5),
        ):
            self._add(key, key, ["A"], series="Saga", index=index)
        (dossier,) = self._dossiers(book_ids=[self.ids["half"]])
        place = dossier.series
        self.assertEqual(
            (place.series, place.index, place.book_count), ("Saga", 1.5, 5)
        )
        self.assertEqual([b.title for b in place.before], ["one"])
        self.assertEqual([b.title for b in place.after], ["two", "five"])
        self.assertEqual([b.title for b in place.conflicts], ["twin"])
        (dossier,) = self._dossiers(
            book_ids=[self.ids["five"]], max_neighbours=1, max_candidates=0
        )
        self.assertEqual([b.title for b in dossier.series.before], ["two"])

    def test_candidates_state_how_they_match(self):
        isbn10, isbn13 = "0306406152", "9780306406157"
        new = self._add(
            "new", "The Orchard", ["A. Writer"], ids={"isbn": isbn10, "ddc": "813"}
        )
        exact = self._add("exact", "Orchard", ["A. Writer"], ids={"isbn": isbn13})
        work = self._add(
            "work", "The Orchard", ["A. Writer"], ids={"isbn": "9781861972712"}
        )
        namesake = self._add("namesake", "The Orchard", ["Someone Else"])
        subtitle = self._add("subtitle", "The Orchard: Letters", ["A. Writer"])
        stray = self._add("stray", "Unrelated", ["Third"], ids={"isbn": isbn13})
        self._add("class", "Other", ["Fourth"], ids={"ddc": "813"})
        (dossier,) = self._dossiers(book_ids=[new])
        found = {c.book.book_id: (c.match, c.evidence) for c in dossier.candidates}
        self.assertEqual(
            found,
            {
                exact: ("exact", (f"isbn:{isbn10}", "title", "author:A. Writer")),
                work: ("work", ("title", "author:A. Writer")),
                namesake: ("ambiguous", ("title",)),
                subtitle: ("ambiguous", ("title-before-colon", "author:A. Writer")),
                stray: ("ambiguous", (f"isbn:{isbn10}",)),
            },
        )
        self.assertEqual([c.match for c in dossier.candidates][:2], ["exact", "work"])
        (dossier,) = self._dossiers(book_ids=[new], max_candidates=1)
        self.assertEqual((dossier.candidate_count, len(dossier.candidates)), (5, 1))

    def test_placeholder_values_are_not_evidence(self):
        self._add("a", "Alpha", ["Unknown"], ids={"isbn": "123"})
        self._add("b", "Beta", ["Unknown"], ids={"isbn": "123"})
        for dossier in self._dossiers(query="title:a"):
            self.assertEqual((dossier.precedents, dossier.candidates), ((), ()))

    def test_selection_is_explicit_and_bounded(self):
        a = self._add("a", "Alpha", ["A"], ["Keep"])
        b = self._add("b", "Beta", ["A"])
        self.assertEqual(
            [d.book.book_id for d in self._dossiers(book_ids=[b, a, b])], [a, b]
        )
        self.assertEqual(
            [d.book.book_id for d in self._dossiers(query="tags:Keep")], [a]
        )
        self.assertEqual(self._dossiers(book_ids=[]), ())
        for kwargs in (
            {},
            {"book_ids": [a], "query": "x"},
            {"book_ids": [999]},
            {"book_ids": [a, b], "max_books": 1},
            {"book_ids": [a], "max_tags": -1},
        ):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                self._dossiers(**kwargs)
        with self.assertRaises(TypeError):
            self._dossiers(book_ids=[True])

    def test_records_are_json_safe(self):
        a = self._add("a", "Alpha", ["A"], ["T"], "S", 1, {"isbn": "9780306406157"})
        self._add("b", "Alpha", ["A"], ["T"], "S", 1, {"isbn": "9780306406157"})
        (dossier,) = self._dossiers(book_ids=[a])
        payload = json.loads(json.dumps(dossier.to_dict()))
        self.assertEqual(
            payload["candidates"][0]["book"]["identifiers"], {"isbn": "9780306406157"}
        )
        self.assertEqual(
            payload["series"]["conflicts"][0]["identifiers"], {"isbn": "9780306406157"}
        )
        self.assertEqual(payload["precedents"][0]["tags"], [{"tag": "T", "count": 1}])

    def test_query_count_does_not_grow_with_the_batch(self):
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            ids = [wdb.add_book(f"Book {n}", [f"Author {n % 7}"]) for n in range(120)]
        counts = []
        for batch in (ids[:1], ids):
            with CalibreDB(self.path) as db:
                statements = []
                db.conn.set_trace_callback(statements.append)
                self.assertEqual(len(curation_dossiers(db, book_ids=batch)), len(batch))
                db.conn.set_trace_callback(None)
                counts.append(len(statements))
        self.assertEqual(counts[0], counts[1])


class TestCuration363Regressions(unittest.TestCase):
    """Issue #363: input validation and Unicode-exact matching."""

    def test_exclude_ids_are_validated(self):
        import tempfile

        from cquarry.db import CalibreDB
        from cquarry.write import create_library

        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, True)
        path = create_library(root + "/lib")
        with CalibreDB(path) as db:
            for bad in ([True], "abc"):
                with self.assertRaises(TypeError):
                    author_precedents(db, ["Someone"], exclude_ids=bad)

    def test_nfc_query_matches_an_nfd_stored_name_exactly(self):
        import tempfile
        import unicodedata

        from cquarry.db import CalibreDB
        from cquarry.write import WritableCalibreDB, create_library

        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, True)
        path = create_library(root + "/lib")
        nfd = unicodedata.normalize("NFD", "Caf\u00e9 Author")
        with WritableCalibreDB(path) as wdb:
            wdb.add_book("T", [nfd], tags=["Tagged"])
        with CalibreDB(path) as db:
            precedents = author_precedents(
                db, [unicodedata.normalize("NFC", "Caf\u00e9 Author")]
            )
        self.assertEqual(len(precedents), 1)
        self.assertEqual(precedents[0].match, "exact")


if __name__ == "__main__":
    unittest.main()
