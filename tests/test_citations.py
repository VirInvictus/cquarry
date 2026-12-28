"""Tests for the stable edition-bound citations (#392 foundation):
key stability across ids, sentinel and loss honesty, CSL-JSON shape,
and the BibTeX projection's escaping. Pure module tests: no database."""

import unittest
from datetime import date

from cquarry.citations import (
    build_citation_record,
    citation_losses,
    to_bibtex,
    to_csl_json,
)

UUID_ONE = "abcdef12-3456-4789-8abc-def012345678"
UUID_TWO = "ffff1111-2222-4333-8444-555566667777"
ENTITY = "01234567-89ab-4c12-8def-123456789abc"


def _row(**overrides):
    row = {
        "uuid": UUID_ONE,
        "title": "A Title: With Punctuation",
        "authors": ["Wyndham, John"],
        "publisher": "Penguin",
        "pubdate": date(1951, 6, 1),
        "identifiers": {"isbn": "9780141038018"},
        "languages": ["eng"],
        "series": "Classics",
        "series_index": 3.0,
    }
    row.update(overrides)
    return row


class TestKeys(unittest.TestCase):
    def test_key_is_uuid_plus_entity_never_numeric(self):
        record = build_citation_record(_row(), edition_entity_id=ENTITY)
        self.assertEqual(record.key, "cit-abcdef12-01234567")
        self.assertNotIn("1", record.key[:4])

    def test_unbound_key_is_stable_and_distinct_from_bound(self):
        unbound = build_citation_record(_row()).key
        bound = build_citation_record(_row(), edition_entity_id=ENTITY).key
        self.assertEqual(unbound, "cit-abcdef12-unbound")
        self.assertNotEqual(unbound, bound)

    def test_two_editions_get_different_keys(self):
        a = build_citation_record(_row(uuid=UUID_ONE), edition_entity_id=ENTITY)
        b = build_citation_record(_row(uuid=UUID_TWO), edition_entity_id=ENTITY)
        self.assertNotEqual(a.key, b.key)

    def test_no_uuid_is_a_refusal_not_a_numeric_key(self):
        with self.assertRaises(ValueError):
            build_citation_record(_row(uuid=""))


class TestSentinelsAndLosses(unittest.TestCase):
    def test_unknown_sentinel_publisher_is_missing_not_cited(self):
        record = build_citation_record(_row(publisher="Unknown"))
        self.assertIsNone(record.publisher)
        self.assertTrue(
            any(
                "Unknown" in loss and "publisher" in loss
                for loss in citation_losses(record)
            )
        )

    def test_unknown_sentinel_author_is_missing_not_cited(self):
        record = build_citation_record(_row(authors=["Unknown"]))
        self.assertEqual(record.authors, ())
        self.assertTrue(any("author" in loss for loss in citation_losses(record)))

    def test_missing_date_is_a_loss_and_never_fabricated(self):
        record = build_citation_record(_row(pubdate=None))
        self.assertIsNone(record.issued)
        self.assertTrue(any("date" in loss for loss in citation_losses(record)))

    def test_missing_language_and_no_authors_are_losses(self):
        record = build_citation_record(_row(authors=[], languages=[], publisher=None))
        losses = " ".join(citation_losses(record))
        self.assertIn("language", losses)
        self.assertIn("title alone", losses)


class TestCslJson(unittest.TestCase):
    def test_absent_facts_are_absent_keys(self):
        out = to_csl_json(build_citation_record(_row(publisher=None, pubdate=None)))
        self.assertNotIn("publisher", out)
        self.assertNotIn("issued", out)

    def test_full_record_shape(self):
        out = to_csl_json(build_citation_record(_row(), edition_entity_id=ENTITY))
        self.assertEqual(out["type"], "book")
        self.assertEqual(out["author"], [{"family": "Wyndham", "given": "John"}])
        self.assertEqual(out["issued"]["date-parts"], [[1951, 6, 1]])
        self.assertEqual(out["ISBN"], "9780141038018")
        self.assertEqual(out["collection-title"], "Classics")
        self.assertEqual(out["collection-number"], "3")

    def test_inverted_and_corporate_names(self):
        out = to_csl_json(
            build_citation_record(_row(authors=["Wyndham, John", "Penguin Books"]))
        )
        self.assertEqual(
            out["author"],
            [
                {"family": "Wyndham", "given": "John"},
                {"literal": "Penguin Books"},
            ],
        )


class TestBibtex(unittest.TestCase):
    def test_projection_wraps_values_and_escapes(self):
        record = build_citation_record(
            _row(title="T & T: 100% #1 _stuff_", series_index=3.5)
        )
        text = to_bibtex(record)
        self.assertTrue(text.startswith("@book{cit-abcdef12-unbound,"))
        self.assertIn("title = {T \\& T: 100\\% \\#1 \\_stuff\\_},", text)
        self.assertIn("year = {1951},", text)
        self.assertIn("number = {3.5},", text)
        self.assertTrue(text.endswith("}"))

    def test_role_aware_names(self):
        text = to_bibtex(
            build_citation_record(_row(authors=["Wyndham, John", "Penguin Books"]))
        )
        self.assertIn("author = {Wyndham, John and {Penguin Books}},", text)

    def test_doi_rides_when_present_only(self):
        self.assertNotIn("doi", to_bibtex(build_citation_record(_row())))
        text = to_bibtex(build_citation_record(_row(identifiers={"doi": "10.1/x"})))
        self.assertIn("doi = {10.1/x},", text)


if __name__ == "__main__":
    unittest.main()
