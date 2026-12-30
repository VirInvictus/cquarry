"""Expected-series coverage from a supplied list (issue #309)."""

import json
import os
import tempfile
import unittest
from datetime import UTC, date, datetime

from cquarry.db import CalibreDB
from cquarry.expected_series import (
    Confirmation,
    ExpectedEntry,
    ExpectedSeries,
    compare_expected_series,
)
from cquarry.write import WritableCalibreDB, create_library

ISBN = ("9780306406157", "9781861972712")


def _entry(key, title, **kwargs):
    return ExpectedEntry(
        key, title, **{"position": key, "release": "released"} | kwargs
    )


class TestExpectedSeries(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(root, "lib"))

    def _add(self, title, index=None, series="Saga", author="A. Writer", isbn=None):
        with WritableCalibreDB(self.path) as wdb:
            book = wdb.add_book(title, [author])
            if index is not None:
                wdb.set_series(book, series, index)
            if isbn:
                wdb.set_identifier(book, "isbn", isbn)
            return book

    def _compare(self, entries, *, exhaustive=True, checked=date(2026, 1, 1), **kwargs):
        expected = ExpectedSeries(
            "Saga",
            "publisher list",
            checked,
            tuple(entries),
            authors=("A. Writer",),
            exhaustive=exhaustive,
        )
        with CalibreDB(self.path) as db:
            return compare_expected_series(db, expected, **kwargs)

    def test_checked_calendar_day(self):
        entries = (_entry("1", "First"),)
        day = date(2026, 1, 1)
        stamp = datetime(2026, 1, 1, 23, 59, tzinfo=UTC)
        expected = ExpectedSeries("Saga", "publisher", stamp, entries)
        self.assertEqual(expected.checked, day)
        self.assertEqual(
            self._compare(entries, checked=stamp, as_of=day, max_age_days=1),
            self._compare(entries, checked=day, as_of=day, max_age_days=1),
        )

    def test_checked_invalid_type(self):
        with self.assertRaises(TypeError):
            self._compare([_entry("1", "First")], checked="2026-01-01")

    def test_missing_ends_are_absent_and_numbers_are_not_proof(self):
        self._add("Second", 2)
        self._add("Third", 7)
        report = self._compare(
            [
                _entry(str(n), t)
                for n, t in enumerate(("First", "Second", "Third", "Fourth"), 1)
            ]
        )
        self.assertEqual(
            [e.holding for e in report.entries],
            ["absent", "other_edition", "other_edition", "absent"],
        )
        self.assertEqual(
            [e.matches[0].numbering for e in report.entries[1:3]],
            ["matches", "differs"],
        )
        self.assertEqual(
            (report.wanted, report.covered, report.complete), (4, 2, False)
        )
        self.assertEqual(report.blockers, ())

    def test_shared_identifier_is_held(self):
        self._add("Second", 2, isbn=ISBN[0])
        report = self._compare(
            [
                _entry("2", "Second", identifiers=(("isbn", "0306406152"),)),
                _entry("3", "Second Edition", identifiers=(("isbn", ISBN[1]),)),
            ]
        )
        self.assertEqual([e.holding for e in report.entries], ["held", "absent"])

    def test_optional_unreleased_and_excluded_leave_the_total(self):
        self._add("First", 1)
        report = self._compare(
            [
                _entry("1", "First"),
                _entry("1.5", "Novella", order="optional"),
                _entry("x", "Crossover", position="Side", order="branch"),
                _entry("2", "Unwanted", excluded="abridged"),
                _entry("3", "Last", release="announced"),
                _entry("4", "Never", release="cancelled"),
            ]
        )
        self.assertEqual((report.wanted, report.covered, report.complete), (1, 1, True))

    def test_weak_lists_never_claim_completeness(self):
        self._add("First", 1)
        one = [_entry("1", "First")]
        self.assertIsNone(self._compare(one, exhaustive=False).complete)
        self.assertIsNone(self._compare(one, checked=None).complete)
        old = self._compare(one, as_of=date(2026, 12, 1), max_age_days=30)
        self.assertIsNone(old.complete)
        self.assertTrue(
            self._compare(one, as_of=date(2026, 1, 9), max_age_days=30).complete
        )
        unknown = self._compare([*one, _entry("2", "Next", release="unknown")])
        self.assertIsNone(unknown.complete)
        self.assertIn("unknown release", unknown.blockers[0])
        with self.assertRaises(ValueError):
            self._compare(one, as_of=date(2026, 1, 1))

    def test_unclear_matches_stay_ambiguous(self):
        placed = self._add("Retitled", 2)
        self._add("First", 1, author="Someone Else")
        report = self._compare([_entry("1", "First"), _entry("2", "Second")])
        self.assertEqual(
            [e.holding for e in report.entries], ["ambiguous", "ambiguous"]
        )
        self.assertEqual(report.entries[1].matches[0].book.book_id, placed)
        self.assertEqual(report.entries[1].matches[0].evidence, ("series-position",))
        self.assertIsNone(report.complete)

    def test_misnumbered_book_does_not_hide_a_missing_one(self):
        self._add("Third", 2)
        report = self._compare([_entry("2", "Second"), _entry("3", "Third")])
        self.assertEqual(
            [e.holding for e in report.entries], ["absent", "other_edition"]
        )
        self.assertFalse(report.complete)

    def test_one_book_matching_two_entries_settles_neither(self):
        self._add("Twin", 1)
        report = self._compare([_entry("1", "Twin"), _entry("2", "Twin")])
        self.assertEqual({e.holding for e in report.entries}, {"ambiguous"})
        self.assertIn("matches-several-entries", report.entries[0].matches[0].evidence)

    def test_confirmations_cover_omnibus_and_equivalents(self):
        omnibus = self._add("Collected Saga", 9)
        renamed = self._add("Export Title")
        entries = [_entry("1", "First"), _entry("2", "Second"), _entry("3", "Third")]
        report = self._compare(
            entries,
            confirmations=[
                Confirmation("1", omnibus, "contains"),
                Confirmation("2", omnibus, "contains"),
                Confirmation("3", renamed),
            ],
        )
        self.assertEqual(
            [e.holding for e in report.entries], ["contained", "contained", "confirmed"]
        )
        self.assertTrue(report.complete)
        for bad in (Confirmation("9", omnibus), Confirmation("1", 999)):
            with self.assertRaises(ValueError):
                self._compare(entries, confirmations=[bad])

    def test_same_series_name_by_another_author_is_not_unexpected(self):
        self._add("Elsewhere", 1, author="Someone Else")
        extra = self._add("Bonus", 8)
        report = self._compare([_entry("1", "First")])
        self.assertEqual(report.entries[0].holding, "absent")
        self.assertEqual([b.book_id for b in report.unexpected], [extra])

    def test_round_trip_and_json(self):
        self._add("First", 1, isbn=ISBN[0])
        expected = ExpectedSeries(
            "Saga",
            "list",
            date(2026, 1, 1),
            (_entry("1", "First", identifiers=(("isbn", ISBN[0]),)),),
            authors=("A. Writer",),
        )
        payload = json.loads(json.dumps(expected.to_dict()))
        self.assertEqual(ExpectedSeries.from_dict(payload), expected)
        with CalibreDB(self.path) as db:
            report = compare_expected_series(db, expected)
        data = json.loads(json.dumps(report.to_dict()))
        self.assertEqual(
            data["entries"][0]["matches"][0]["book"]["identifiers"], {"isbn": ISBN[0]}
        )

    def test_malformed_lists_are_refused(self):
        good = ExpectedSeries("S", "src", None, (_entry("1", "T"),)).to_dict()
        for change in (
            {"schema_version": 2},
            {"entries": []},
            {"entries": [{"key": "1"}]},
            {"entries": [{"key": "1", "title": "T", "order": "main"}]},
            {"entries": [{"key": "1", "title": "T"}, {"key": "1", "title": "U"}]},
            {"entries": [{"key": "1", "title": "T", "nope": 1}]},
            {"authors": "A. Writer"},
            {"checked": "soon"},
            {"source": " "},
        ):
            with self.subTest(change), self.assertRaises(ValueError):
                ExpectedSeries.from_dict(good | change)


class TestExpectedSeries363Regressions(unittest.TestCase):
    """Issue #363: validation and the author-matching rules."""

    def _series(self, **overrides):
        import datetime as _dt

        from cquarry.expected_series import ExpectedEntry, ExpectedSeries

        fields = {
            "name": "The Cycle",
            "source": "publisher",
            "checked": _dt.date(2026, 1, 1),
            "entries": (ExpectedEntry(key="k1", title="One", position="1"),),
        }
        fields.update(overrides)
        return ExpectedSeries(**fields)

    def test_bool_schema_version_and_blank_keys_are_refused(self):
        from cquarry.expected_series import ExpectedEntry, ExpectedSeries

        payload = self._series().to_dict()
        payload["schema_version"] = True
        with self.assertRaises(ValueError):
            ExpectedSeries.from_dict(payload)
        with self.assertRaises(ValueError):
            self._series(entries=(ExpectedEntry(key="   ", title="X", position="1"),))

    def test_blank_confirmation_keys_and_bad_ages_are_refused(self):
        import tempfile

        from cquarry.db import CalibreDB
        from cquarry.expected_series import Confirmation, compare_expected_series
        from cquarry.write import WritableCalibreDB, create_library

        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, True)
        path = create_library(root + "/lib")
        with WritableCalibreDB(path) as wdb:
            wdb.add_book("One", ["A"], series="The Cycle", series_index=1.0)
        with CalibreDB(path) as db:
            for bad_age in (True, 0, -5):
                with self.assertRaises(ValueError):
                    compare_expected_series(
                        db,
                        self._series(),
                        confirmations=(),
                        as_of=__import__("datetime").date(2026, 1, 1),
                        max_age_days=bad_age,
                    )
            with self.assertRaises(ValueError):
                compare_expected_series(
                    db, self._series(), confirmations=(Confirmation("  ", 1),)
                )

    def test_piped_expected_authors_match_and_unknown_does_not(self):
        import tempfile

        from cquarry.db import CalibreDB
        from cquarry.expected_series import ExpectedEntry, compare_expected_series
        from cquarry.write import WritableCalibreDB, create_library

        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, True)
        path = create_library(root + "/lib")
        with WritableCalibreDB(path) as wdb:
            wdb.add_book("One", ["Leckie, Ann"], series="The Cycle", series_index=1.0)
            wdb.add_book("Two", ["Unknown"], series="The Cycle", series_index=2.0)
        series = self._series(
            entries=(ExpectedEntry(key="k1", title="One", position="1"),),
            authors=("Ann Leckie",),
        )
        with CalibreDB(path) as db:
            coverage = compare_expected_series(db, series, confirmations=())
        self.assertEqual(coverage.unexpected, ())  # neither book is unexpected


class TestExpectedSeries386Regressions(TestExpectedSeries363Regressions):
    """Issue #386: the remaining validation gaps."""

    def test_string_exhaustive_is_refused_everywhere(self):
        from cquarry.expected_series import ExpectedSeries

        payload = self._series(exhaustive=True).to_dict()
        payload["exhaustive"] = "false"
        # "false" is a truthy string and flipped the completeness answer
        # it named (#386).
        with self.assertRaises(ValueError):
            ExpectedSeries.from_dict(payload)
        # Direct construction refuses with TypeError; from_dict wraps it
        # as its malformed-payload ValueError.
        with self.assertRaises(TypeError):
            self._series(exhaustive="true")

    def test_bool_confirmation_book_id_is_refused(self):
        from cquarry.expected_series import Confirmation

        with self.assertRaises(TypeError):
            Confirmation(key="k1", book_id=True)
        with self.assertRaises(TypeError):
            Confirmation(key="k1", book_id="1")

    def test_datetime_as_of_is_normalized(self):
        import datetime as _dt
        import tempfile

        from cquarry.db import CalibreDB
        from cquarry.expected_series import compare_expected_series
        from cquarry.write import WritableCalibreDB, create_library

        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, True)
        path = create_library(root + "/lib")
        with WritableCalibreDB(path) as wdb:
            wdb.add_book("One", ["A"], series="The Cycle", series_index=1.0)
        series = self._series(exhaustive=True)
        with CalibreDB(path) as db:
            by_date = compare_expected_series(
                db, series, as_of=_dt.date(2026, 1, 2), max_age_days=30
            )
            # datetime minus date used to crash the freshness gate (#386).
            by_datetime = compare_expected_series(
                db,
                series,
                as_of=_dt.datetime(2026, 1, 2, 9, 30, tzinfo=_dt.UTC),
                max_age_days=30,
            )
            with self.assertRaises(TypeError):
                compare_expected_series(db, series, as_of="2026-01-02", max_age_days=30)
        self.assertEqual(by_date.complete, by_datetime.complete)


if __name__ == "__main__":
    unittest.main()
