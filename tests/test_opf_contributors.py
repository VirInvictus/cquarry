"""Contributor evidence alongside the legacy OPF author projection."""

import tempfile
import unittest
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.opf import (
    DC,
    OPF,
    OPFContributor,
    contributor_authors,
    metadata_to_opf,
    parse_opf,
)
from cquarry.write import WritableCalibreDB, create_library

SOURCE = """<package xmlns="http://www.idpf.org/2007/opf">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"
          xmlns:opf="http://www.idpf.org/2007/opf">
  <dc:title>Sample</dc:title>
  <dc:creator opf:file-as="Name, Ada" id="first">Ada Name</dc:creator>
  <dc:creator opf:role="trl">Ada Name</dc:creator>
  <dc:contributor role="edt" id="editor">Editorial Person</dc:contributor>
  <dc:contributor opf:role="ill">Illustrating Person</dc:contributor>
  <contributor xmlns="" role="https://example.invalid/roles/other">Other Person</contributor>
  <dc:contributor>Unspecified Person</dc:contributor>
</metadata>
</package>"""


class TestOPFContributors(unittest.TestCase):
    def test_invalid_xml_encodings_raise_value_error(self):
        with self.assertRaisesRegex(ValueError, "Invalid OPF:.*unknown encoding"):
            parse_opf(b'<?xml version="1.0" encoding="nonexistent"?><package/>')
        with self.assertRaisesRegex(ValueError, "Invalid OPF:"):
            parse_opf(b"<package><metadata>")

    def test_supported_xml_encodings(self):
        for encoding in ("utf-8", "iso-8859-1", "utf-16"):
            with self.subTest(encoding=encoding):
                xml = (
                    f'<?xml version="1.0" encoding="{encoding}"?>'
                    "<package><metadata><title>Café</title></metadata></package>"
                )
                self.assertEqual(parse_opf(xml.encode(encoding))["title"], "Café")

    def test_order_role_and_legacy_projection(self):
        old = parse_opf(SOURCE)
        current = parse_opf(SOURCE, include_contributors=True)
        evidence = current.pop("contributors")
        self.assertEqual(current, old)
        self.assertEqual(old["authors"], ["Ada Name"])
        self.assertEqual(
            [row.effective_role for row in evidence],
            ["aut", "trl", "edt", "ill", "https://example.invalid/roles/other", None],
        )
        self.assertTrue(evidence[0].role_defaulted)
        self.assertIsNone(evidence[0].role)
        self.assertEqual(evidence[0].file_as, "Name, Ada")
        self.assertEqual(evidence[0].element_id, "first")
        self.assertEqual(evidence[0].locator, "metadata/*[2]")
        self.assertEqual(evidence[0].name, evidence[1].name)
        self.assertEqual(
            contributor_authors(evidence, select=(2, 0, 1)),
            ("Editorial Person", "Ada Name"),
        )

    def test_opt_in_render_and_explicit_apply(self):
        evidence = parse_opf(SOURCE, include_contributors=True)["contributors"]
        book = {"title": "Sample", "authors": ["Ada Name"]}
        self.assertNotIn("Editorial Person", metadata_to_opf(book))
        exported = metadata_to_opf(book, contributors=evidence)
        recaptured = parse_opf(exported, include_contributors=True)
        self.assertEqual(recaptured["authors"], ["Ada Name"])
        for first, second in zip(evidence, recaptured["contributors"], strict=True):
            self.assertEqual(
                (first.name, first.attributes, first.namespace),
                (second.name, second.attributes, second.namespace),
            )
        with tempfile.TemporaryDirectory() as tmp:
            create_library(tmp)
            path = Path(tmp) / "metadata.db"
            with WritableCalibreDB(path) as writer:
                book_id = writer.add_book("Sample", ["Ada Name"])
                with self.assertRaises(ValueError):
                    writer.apply_opf_contributors(
                        book_id, evidence, author_indices=(25,)
                    )
                with writer.dry_run() as (preview, plan):
                    preview.apply_opf_contributors(
                        book_id, evidence, author_indices=(2, 0)
                    )
                self.assertIn("authors", plan.books[book_id])
                writer.apply_opf_contributors(book_id, evidence, author_indices=(2, 0))
            with CalibreDB(path) as db:
                self.assertEqual(
                    db.get_book(book_id)["authors"], ["Editorial Person", "Ada Name"]
                )

    def test_invalid_evidence_exposed_and_refused_for_render_or_apply(self):
        bad = SOURCE.replace(
            "</metadata>",
            """
          <dc:creator role=" " opf:role="edt"></dc:creator>
          <other:contributor xmlns:other="https://example.invalid">Foreign</other:contributor>
        </metadata>""",
        )
        evidence = parse_opf(bad, include_contributors=True)["contributors"]
        self.assertEqual(
            evidence[-2].issues,
            ("empty-name", "conflicting-role-attributes", "invalid-role"),
        )
        self.assertEqual(evidence[-1].issues, ("foreign-namespace",))
        with self.assertRaisesRegex(ValueError, "Invalid contributor evidence"):
            contributor_authors(evidence, select=(7,))
        with self.assertRaisesRegex(ValueError, "Cannot render invalid"):
            metadata_to_opf({"title": "Sample"}, contributors=evidence)


class TestConstructedContributors(unittest.TestCase):
    """Issue #320: a hand-built row renders whole or is refused."""

    def _row(self, name="Jane", element="contributor", attributes=(), **fields):
        values = {"role": None, "file_as": None, "element_id": None} | fields
        return OPFContributor(
            name,
            element,
            DC,
            "metadata/*[1]",
            values["role"],
            values["role"],
            False,
            values["file_as"],
            values["element_id"],
            tuple(attributes),
            (),
        )

    def _render(self, row):
        xml = metadata_to_opf({"title": "T"}, contributors=[row])
        (parsed,) = parse_opf(xml, include_contributors=True)["contributors"]
        return parsed

    def test_structured_fields_render_when_attributes_are_empty(self):
        parsed = self._render(
            self._row(role="edt", file_as="Editor, Jane", element_id="c1")
        )
        self.assertEqual(
            (parsed.role, parsed.file_as, parsed.element_id, parsed.issues),
            ("edt", "Editor, Jane", "c1", ()),
        )

    def test_invalid_rows_are_refused(self):
        cases = {
            "blank name": self._row("   "),
            "control name": self._row("\x00\x01"),
            "spaced role": self._row(attributes=[("role", "bad role")]),
            "blank role": self._row(attributes=[("opf:role", " ")]),
            "blank structured role": self._row(role=""),
            "conflicting roles": self._row(
                attributes=[("role", "aut"), ("opf:role", "edt")]
            ),
            "repeated key": self._row(
                attributes=[("opf:role", "aut"), (f"{{{OPF}}}role", "edt")]
            ),
            "role disagrees": self._row(role="edt", attributes=[("opf:role", "aut")]),
            "role not in attributes": self._row(role="edt", attributes=[("id", "a")]),
            "file-as disagrees": self._row(file_as="A", attributes=[("file-as", "B")]),
            "id disagrees": self._row(element_id="a", attributes=[("xml:id", "b")]),
        }
        for label, row in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                metadata_to_opf({"title": "T"}, contributors=[row])
        with self.assertRaises(ValueError):
            contributor_authors([self._row("\x00")], select=[0])

    def test_agreeing_fields_keep_the_given_spelling(self):
        parsed = self._render(
            self._row(
                role="edt", element_id="a", attributes=[("role", "edt"), ("id", "a")]
            )
        )
        self.assertEqual(parsed.attributes, (("id", "a"), ("role", "edt")))
