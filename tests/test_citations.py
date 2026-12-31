"""Tests for the stable edition-bound citations (#392 foundation):
key stability across ids, sentinel and loss honesty, CSL-JSON shape,
and the BibTeX projection's escaping, including hydrated Calibre rows."""

import tempfile
import unittest
from datetime import UTC, date, datetime
from pathlib import Path

from cquarry.citations import (
    build_citation_record,
    citation_losses,
    records_for_books,
    to_bibtex,
    to_csl_json,
)
from cquarry.db import CalibreDB
from cquarry.opf import OPFContributor, parse_opf
from cquarry.write import WritableCalibreDB, create_library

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
        record = build_citation_record(_row(id=999999), edition_entity_id=ENTITY)
        different_row = build_citation_record(_row(id=7), edition_entity_id=ENTITY)
        self.assertEqual(record.key, "cit-abcdef12-01234567")
        self.assertEqual(record.key, different_row.key)

    def test_unbound_key_is_stable_and_distinct_from_bound(self):
        unbound = build_citation_record(_row()).key
        bound = build_citation_record(_row(), edition_entity_id=ENTITY).key
        self.assertEqual(unbound, "cit-abcdef12-unbound")
        self.assertNotEqual(unbound, bound)

    def test_two_editions_get_different_keys(self):
        a = build_citation_record(_row(uuid=UUID_ONE), edition_entity_id=ENTITY)
        b = build_citation_record(_row(uuid=UUID_TWO), edition_entity_id=ENTITY)
        self.assertNotEqual(a.key, b.key)

    def test_bulk_records_bind_by_uuid_and_keep_row_order(self):
        rows = [_row(uuid=UUID_TWO), _row(uuid=UUID_ONE)]
        records = records_for_books(iter(rows), entity_for_uuid={UUID_ONE: ENTITY})
        self.assertEqual(
            [(r.book_uuid, r.edition_entity_id, r.key) for r in records],
            [
                (UUID_TWO, None, "cit-ffff1111-unbound"),
                (UUID_ONE, ENTITY, "cit-abcdef12-01234567"),
            ],
        )

    def test_bulk_records_without_a_mapping_are_unbound(self):
        self.assertEqual(records_for_books([_row()]), [build_citation_record(_row())])

    def test_no_uuid_is_a_refusal_not_a_numeric_key(self):
        with self.assertRaises(ValueError):
            build_citation_record(_row(uuid=""))

    def test_invalid_identifiers_cannot_break_the_bibtex_key(self):
        for bad in ("bad,id", "a b", "a}b", "---"):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    build_citation_record(_row(uuid=bad))
                with self.assertRaises(ValueError):
                    build_citation_record(_row(), edition_entity_id=bad)


class TestPublicationDate(unittest.TestCase):
    def test_single_and_bulk_rows_keep_the_publication_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = create_library(Path(tmp) / "Library")
            with WritableCalibreDB(path) as writer:
                book_id = writer.add_book("A title", ["Jane Doe"])
                writer.set_pubdate(book_id, date(2020, 5, 12))
            with CalibreDB(path) as db:
                for row in (db.get_book(book_id), db.get_all_books()[0]):
                    self.assertIsInstance(row["pubdate"], str)
                    record = build_citation_record(row)
                    self.assertEqual(record.issued, date(2020, 5, 12))
                    self.assertEqual(
                        to_csl_json(record)["issued"]["date-parts"], [[2020, 5, 12]]
                    )
                    self.assertIn("year = {2020},", to_bibtex(record))

    def test_iso_dates_and_datetimes_normalize_to_calendar_dates(self):
        for value in (
            "2020-05-12",
            "2020-05-12T23:30:00-08:00",
            datetime(2020, 5, 12, 8, tzinfo=UTC),
        ):
            with self.subTest(value=value):
                record = build_citation_record(_row(pubdate=value))
                self.assertIs(type(record.issued), date)
                self.assertEqual(record.issued, date(2020, 5, 12))
                self.assertEqual(citation_losses(record), ())

    def test_undefined_dates_are_missing_and_invalid_dates_are_reported(self):
        for value in (
            "0100-01-01",
            "0101-01-01 00:00:00+00:00",
            date(101, 1, 1),
            datetime(101, 1, 1, tzinfo=UTC),
        ):
            with self.subTest(value=value):
                record = build_citation_record(_row(pubdate=value))
                self.assertIn("no publication date", citation_losses(record))
                self.assertNotIn("issued", to_csl_json(record))
                self.assertNotIn("year =", to_bibtex(record))
        malformed = build_citation_record(_row(pubdate="2020-02-31"))
        self.assertIsNone(malformed.issued)
        self.assertIn(
            "the pubdate was not a date value and was dropped",
            citation_losses(malformed),
        )


class TestSentinelsAndLosses(unittest.TestCase):
    def test_empty_title_is_absent_from_both_exports(self):
        record = build_citation_record(_row(title=""))
        self.assertNotIn("title", to_csl_json(record))
        self.assertNotIn("title =", to_bibtex(record))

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

    def test_unusable_series_index_is_logged_and_omitted_from_both_exports(self):
        for value in (True, False, float("nan"), float("inf"), float("-inf"), "NaN"):
            with self.subTest(value=value):
                record = build_citation_record(_row(series_index=value))
                self.assertIsNone(record.series_index)
                self.assertTrue(
                    any("series" in loss for loss in citation_losses(record))
                )
                self.assertNotIn("collection-number", to_csl_json(record))
                self.assertNotIn("number =", to_bibtex(record))


class TestCslJson(unittest.TestCase):
    def test_a_bare_name_is_one_author_and_bytes_are_rejected(self):
        out = to_csl_json(build_citation_record(_row(authors="Jane Doe")))
        self.assertEqual(out["author"], [{"literal": "Jane Doe"}])
        with self.assertRaises(TypeError):
            build_citation_record(_row(authors=b"Jane Doe"))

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
    def test_and_is_a_separator_only_between_names(self):
        record = build_citation_record(
            _row(authors=["Smith and Jones, Alice", "Anderson, A\tAND\nB", "Doe, Jo"])
        )
        self.assertIn(
            "author = {{Smith and Jones}, Alice and Anderson, {A AND B} and Doe, Jo},",
            to_bibtex(record),
        )

    def test_series_number_matches_csl_without_rounding(self):
        for value, expected in ((123456.7, "123456.7"), (1000000.0, "1000000")):
            with self.subTest(value=value):
                record = build_citation_record(_row(series_index=value))
                self.assertEqual(to_csl_json(record)["collection-number"], expected)
                self.assertIn(f"number = {{{expected}}},", to_bibtex(record))

    def test_escape_input_once_and_keep_csl_values_literal(self):
        record = build_citation_record(
            _row(
                title=r"a\b{c}~^",
                authors=["AT&T Labs", "O'Reilly {Press}"],
                identifiers={"doi": "10.1/a_b#c", "isbn": "a&b%"},
            )
        )
        text = to_bibtex(record)
        self.assertIn(
            r"title = {a{\textbackslash}b\{c\}{\textasciitilde}{\textasciicircum}},",
            text,
        )
        self.assertIn(r"author = {{AT\&T Labs} and {O'Reilly \{Press\}}},", text)
        self.assertIn(r"doi = {10.1/a\_b\#c},", text)
        self.assertIn(r"isbn = {a\&b\%},", text)
        self.assertEqual(to_csl_json(record)["DOI"], "10.1/a_b#c")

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


def _contributor(name, role=None, effective_role=None):
    return OPFContributor(
        name=name,
        element="dc:contributor",
        namespace=None,
        locator="metadata.opf",
        role=role,
        effective_role=effective_role,
        role_defaulted=effective_role is None,
        file_as=None,
        element_id=None,
        attributes=(),
        issues=(),
    )


class TestContributors420(unittest.TestCase):
    """Issue #420: OPF contributor roles, edition, citation-key, and
    standard BibTeX month macros on the edition-bound surface."""

    def _record(self, **kwargs):
        return build_citation_record(
            _row(),
            contributors=kwargs.pop("contributors", None),
            edition=kwargs.pop("edition", None),
            **kwargs,
        )

    def test_roles_map_into_typed_fields_and_csl(self):
        record = self._record(
            contributors=[
                _contributor("Miyaxè, Amélie", role="aut", effective_role="TRL"),
                _contributor("Editor, Ed", role="EdT"),
                _contributor("Draws, Dee", effective_role="ILL"),
                _contributor("Voiced, Val", effective_role="nRt"),
            ],
            edition="2nd revised",
        )
        self.assertEqual([n.family for n in record.translators], ["Miyaxè"])
        self.assertEqual([n.family for n in record.editors], ["Editor"])
        self.assertEqual([n.family for n in record.illustrators], ["Draws"])
        self.assertEqual([n.family for n in record.narrators], ["Voiced"])
        self.assertEqual(record.edition, "2nd revised")
        csl = to_csl_json(record)
        self.assertEqual(csl["translator"][0]["family"], "Miyaxè")
        self.assertEqual(
            csl["editor"][0]["literal"]
            if csl["editor"][0].get("literal")
            else csl["editor"][0]["family"],
            "Editor",
        )
        self.assertEqual(csl["illustrator"][0]["family"], "Draws")
        self.assertEqual(csl["narrator"][0]["family"], "Voiced")
        self.assertEqual(csl["edition"], "2nd revised")
        self.assertEqual(csl["citation-key"], record.key)

    def test_absent_roles_stay_absent_keys(self):
        csl = to_csl_json(self._record())
        for absent in ("translator", "editor", "illustrator", "narrator", "edition"):
            self.assertNotIn(absent, csl)

    def test_sentinel_names_and_unmapped_roles_drop_with_losses(self):
        record = self._record(
            contributors=[
                _contributor("Unknown", effective_role="trl"),
                _contributor("Someone", effective_role="bkr"),
                _contributor("   ", effective_role="edt"),
            ]
        )
        self.assertEqual(record.translators, ())
        self.assertEqual(record.editors, ())
        losses = citation_losses(record)
        self.assertTrue(any("sentinel" in line for line in losses))
        self.assertTrue(any("no citation slot" in line for line in losses))
        self.assertTrue(any("empty editor name" in line for line in losses))

    def test_contributors_type_check(self):
        with self.assertRaises(TypeError):
            self._record(contributors=["Not A Contributor"])

    def test_author_contributors_do_not_duplicate_catalogue_authors(self):
        opf = """<package xmlns="http://www.idpf.org/2007/opf">
            <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
                <dc:creator opf:role="aut" xmlns:opf="http://www.idpf.org/2007/opf">John Wyndham</dc:creator>
            </metadata>
        </package>"""
        contributors = parse_opf(opf, include_contributors=True)["contributors"]
        self.assertTrue(contributors)
        record = self._record(contributors=contributors)
        self.assertEqual(record.authors, self._record().authors)
        self.assertFalse(
            any("no citation slot" in loss for loss in citation_losses(record))
        )

    def test_non_numeric_series_index_is_reported_as_a_loss(self):
        for value in ("unknown", "", [], True):
            with self.subTest(value=value):
                record = build_citation_record(_row(series_index=value))
                self.assertIsNone(record.series_index)
                self.assertTrue(
                    any("series index" in loss for loss in citation_losses(record))
                )

    def test_binary_author_members_and_nontext_editions_are_refused(self):
        with self.assertRaisesRegex(TypeError, "authors"):
            build_citation_record(_row(authors=[b"John Wyndham"]))
        for edition in (b"2nd", True):
            with (
                self.subTest(edition=edition),
                self.assertRaisesRegex(TypeError, "edition"),
            ):
                self._record(edition=edition)

    def test_sentinel_edition_exports_as_missing(self):
        record = self._record(edition="Unknown")
        self.assertIsNone(record.edition)
        self.assertTrue(
            any(
                "edition exports as missing" in line for line in citation_losses(record)
            )
        )
        self.assertNotIn("edition", to_csl_json(record))

    def test_bibtex_carries_roles_edition_and_month_macros(self):
        text = to_bibtex(
            self._record(
                contributors=[
                    _contributor("Translator, Tia", effective_role="trl"),
                    _contributor("Editor, Ed", effective_role="edt"),
                    _contributor("Draws, Dee", effective_role="ill"),
                ],
                edition="2nd",
            )
        )
        self.assertIn("  editor = {Editor, Ed},", text)
        self.assertIn("  translator = {Translator, Tia},", text)
        self.assertIn("  edition = {2nd},", text)
        # June renders as the standard unenclosed macro
        self.assertIn("  month = jun,", text)
        self.assertNotIn("month = {6}", text)
        # illustrators ride the CSL-JSON projection only
        self.assertNotIn("illustrator", text)


if __name__ == "__main__":
    unittest.main()
