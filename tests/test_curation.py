"""Batch curation dossiers and author precedents (issue #299)."""

import json
import os
import tempfile
import unittest
from unittest import mock

from cquarry import curation
from cquarry.curation import (
    author_precedents,
    curation_dossiers,
    find_similar_entities,
)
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

    def test_exclude_ids_accept_single_pass_iterables(self):
        excluded = self._add("a", "First", ["A"], ["Excluded"])
        retained = self._add("b", "Second", ["A"], ["Retained"])
        with CalibreDB(self.path) as db:
            ids = [excluded, excluded, 999999]
            expected = author_precedents(db, ["A"], exclude_ids=ids)
            (record,) = expected
            self.assertEqual(record.book_count, 1)
            self.assertEqual([t.tag for t in record.tags], ["Retained"])
            self.assertEqual([e.book_id for e in record.examples], [retained])
            for values in ((i for i in ids), iter(ids)):
                self.assertEqual(
                    author_precedents(db, ["A"], exclude_ids=values), expected
                )
            for invalid in (True, "1", 1.5):
                with self.subTest(invalid=invalid), self.assertRaises(TypeError):
                    author_precedents(
                        db, ["A"], exclude_ids=(i for i in [excluded, invalid])
                    )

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


class _Names:
    """Just enough of a database to compare a list of names."""

    def __init__(self, names, separators=None):
        self.rows = [
            {"id": number, "name": name, "count": 1}
            for number, name in enumerate(names, 1)
        ]
        self.separators = separators or {}

    def get_entities(self, kind):
        return list(self.rows)

    def get_hierarchy_separators(self):
        return self.separators


def _found(names, kind="publishers", separators=None, **kwargs):
    result = find_similar_entities(_Names(names, separators), kind, **kwargs)
    return [(p.first.name, p.second.name, p.reason) for p in result.pairs]


class TestSimilarEntities(unittest.TestCase):
    def test_real_library_rows(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        path = create_library(os.path.join(root, "lib"))
        with WritableCalibreDB(path) as wdb:
            one = wdb.add_book("One", ["Le Guin, Ursula K."], tags=["Sci-Fi"])
            two = wdb.add_book("Two", ["Ursula K Le Guin"], tags=["SciFi"])
            three = wdb.add_book("Three", ["Ursula K Le Guin"])
            wdb.set_publisher(one, "Tor")
            wdb.set_publisher(two, "Tor Books")
            wdb.set_series(two, "Discworld", 1)
            wdb.set_series(three, "Discwrold", 1)
        with CalibreDB(path) as db:
            stored = {row["name"] for row in db.get_entities("authors")}
            self.assertIn("Le Guin| Ursula K.", stored)
            before = db.conn.total_changes
            for kind, names, reason in (
                ("authors", ("Le Guin, Ursula K.", "Ursula K Le Guin"), "same-words"),
                ("tags", ("Sci-Fi", "SciFi"), "same-letters"),
                ("publishers", ("Tor", "Tor Books"), "contained"),
                ("series", ("Discworld", "Discwrold"), "spelling"),
            ):
                with self.subTest(kind=kind):
                    (pair,) = find_similar_entities(db, kind).pairs
                    self.assertEqual((pair.first.name, pair.second.name), names)
                    self.assertEqual(pair.reason, reason)
            (pair,) = find_similar_entities(db, "authors").pairs
            self.assertEqual((pair.first.book_count, pair.second.book_count), (1, 2))
            self.assertEqual(db.conn.total_changes, before)

    def test_letter_order_matters(self):
        # quick_ratio() alone scores this pair 1.0.
        self.assertEqual(_found(["silent", "listen"]), [])

    def test_symbols_and_numbers_tell_names_apart(self):
        self.assertEqual(_found(["C", "C++", "C#"], "tags"), [])
        self.assertEqual(_found(["Fallout Part 3", "Fallout Part 4"], "series"), [])
        self.assertEqual(_found(["...", "!!!"]), [])
        for kind, *names in (
            ("tags", "C Programming", "C++ Programming", "C# Programming"),
            ("tags", "Rating.★★★", "Rating.★★★★★"),
            ("tags", "Price.!", "Price.!!"),
            ("tags", "Rating ★★★", "Rating ★★★★"),
            ("series", "Fallout 1.5", "Fallout 15"),
        ):
            with self.subTest(names=names):
                self.assertEqual(_found(names, kind), [])
        self.assertEqual(
            _found(["Chapter 03", "Chapter 3"], "series"),
            [("Chapter 03", "Chapter 3", "spelling")],
        )

    def test_vowel_signs_are_letters(self):
        self.assertEqual(_found(["กิน", "กัน"]), [])
        self.assertEqual(_found(["कला", "काला"]), [])

    def test_tags_compare_within_their_hierarchy(self):
        names = [
            "Fiction.Fantasy",
            "Fiction.Fantasy.Urban",
            "Fiction.Fantasy.Rural",
            "Fiction.Mystery.Detective",
            "Fiction.Mystery.Detectives",
        ]
        close = ("Fiction.Mystery.Detective", "Fiction.Mystery.Detectives", "spelling")
        self.assertEqual(_found(names, "tags"), [close])
        slashed = [name.replace(".", "/") for name in names]
        self.assertEqual(
            _found(slashed, "tags", {"tags": "/"}),
            [(close[0].replace(".", "/"), close[1].replace(".", "/"), "spelling")],
        )

    def test_tag_parents_match_in_any_case(self):
        names = ["programming languages", "Programming Languages.C"]
        self.assertEqual(_found(names, "tags"), [])
        # Compared as whole names, the shared parent would hide the difference.
        names = ["Programming Languages.Ada", "programming languages.Awk"]
        self.assertEqual(_found(names, "tags"), [])

    def test_contained_names(self):
        self.assertEqual(
            _found(["Dark", "The Dark Tower", "Dark Horse"], "series"),
            [("Dark", "Dark Horse", "contained")],
        )
        self.assertEqual(
            _found(["Karl Popper", "Karl Raimund Popper"], "authors"),
            [("Karl Popper", "Karl Raimund Popper", "contained")],
        )
        self.assertEqual(
            _found(["Fallout New Vegas", "Fallout New Vegas 2"], "series"),
            [("Fallout New Vegas", "Fallout New Vegas 2", "contained")],
        )
        self.assertEqual(_found(["Fantasy", "Fantasy Humor"], "tags"), [])

    def test_order_and_limit_keep_the_total(self):
        names = ["Tor", "Tor Books", "Orbit Press", "Orbit Pres", "Ace-Books"]
        names += ["AceBooks", "Books, Ace"]
        everything = find_similar_entities(_Names(names), "publishers")
        reasons = [pair.reason for pair in everything.pairs]
        order = ["same-words", "same-letters", "spelling", "contained"]
        self.assertEqual(reasons, sorted(reasons, key=order.index))
        self.assertEqual(set(reasons), set(order))
        self.assertEqual(everything, find_similar_entities(_Names(names), "publishers"))
        short = find_similar_entities(_Names(names), "publishers", max_candidates=1)
        self.assertEqual(short.pairs, everything.pairs[:1])
        self.assertEqual(short.pair_count, everything.pair_count)
        self.assertEqual(json.loads(json.dumps(short.to_dict()))["entity_count"], 7)

    def test_threshold_and_validation(self):
        names = ["Warner Books", "Mariner Books"]
        self.assertEqual(len(_found(names)), 1)
        self.assertEqual(_found(names, threshold=0.95), [])
        for bad in (True, "0.9", 0.4, 1.01, float("nan"), None):
            with self.subTest(threshold=bad), self.assertRaises(ValueError):
                _found(names, threshold=bad)
        for bad in (-1, 1.5, True):
            with self.subTest(limit=bad), self.assertRaises(ValueError):
                _found(names, max_candidates=bad)
        for kind in ("languages", "ratings", "Authors", None):
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(ValueError, "Available: authors"),
            ):
                _found(names, kind)

    def test_tags_are_analysed_at_most_twice_each(self):
        names = [f"History {number}" for number in range(60)]
        names += [f"Fiction.Fantasy {number}" for number in range(20)]
        build = curation._Name.__init__
        with mock.patch.object(
            curation._Name, "__init__", autospec=True, side_effect=build
        ) as built:
            _found([*names, "Fiction.Epic Fantasy", "Fiction.Epic Fantasie"], "tags")
        self.assertLessEqual(built.call_count, 2 * (len(names) + 2))

    def test_comparisons_grow_with_names_not_pairs(self):
        # Every fragment is common here, the worst case for the lookup.
        syllables = ["ba", "ke", "di", "fo", "gu", "la", "me", "ni", "po", "ru"]
        names = [
            "".join(syllables[int(digit)] for digit in f"{number * 7919 % 100000:05d}")
            + " Press Books"
            for number in range(400)
        ]
        with (
            mock.patch.object(curation, "_LOOKUPS_PER_NAME", 20),
            mock.patch.object(
                curation, "_compare_names", return_value=None
            ) as compared,
        ):
            _found(names, "tags")
        self.assertGreater(compared.call_count, 0)
        self.assertLessEqual(compared.call_count, 20 * len(names))


if __name__ == "__main__":
    unittest.main()
