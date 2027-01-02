"""Safe reading-evidence projections (issue #311)."""

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing

from cquarry.db import CalibreDB
from cquarry.observations import (
    AnnotationObservation,
    CapturedExcerpt,
    ObservationIdentity,
)
from cquarry.safe_export import (
    escape_markdown_literal,
    render_safe_markdown,
    render_safe_note_html,
)
from cquarry.write import WritableCalibreDB, create_library

_TRANSCLUSION_QUOTE = "see ![[Other Book]] and [click here](https://evil.example)"
_FENCE_QUOTE = "# Heading\n```py\ncode\n```"


def _witness(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _observation(note=None, excerpt=None):
    return AnnotationObservation(
        identity=ObservationIdentity(
            book_uuid="uuid-1",
            format="EPUB",
            representation_digest="a" * 64,
            user_type="local",
            user="viewer",
            native_id="a1",
        ),
        kind="highlight",
        locator=("epubcfi(/6/4!/4/2:0)",),
        style=None,
        note=note,
        excerpt=excerpt,
        created="2026-12-27T00:00:00+00:00",
        tombstone=False,
        unknown_fields=(),
    )


class TestMarkdownEscaping(unittest.TestCase):
    def test_line_start_constructs_lose_power(self):
        escaped = escape_markdown_literal("# Heading\n> quote\n- item\n| cell")
        for line in escaped.split("\n"):
            # A raw structural opener never survives at a line start;
            # `>` is entity-escaped, the others backslash-escaped.
            self.assertFalse(line.lstrip().startswith(("#", ">", "-", "|")))
        self.assertIn("\\#", escaped)
        self.assertIn("&gt; quote", escaped)
        self.assertIn("\\- item", escaped)
        self.assertIn("\\| cell", escaped)

    def test_fence_and_inline_code_stay_text(self):
        escaped = escape_markdown_literal(_FENCE_QUOTE)
        self.assertNotIn("```", escaped.replace("\\`", ""))

    def test_wikilink_and_transclusion_stay_text(self):
        escaped = escape_markdown_literal(_TRANSCLUSION_QUOTE)
        self.assertNotIn("![[", escaped)
        self.assertNotIn("](", escaped)
        # The characters survive escaped, so the rendered text is literal.
        self.assertIn("\\!\\[\\[Other Book\\]\\]", escaped)

    def test_html_and_entities_stay_text(self):
        escaped = escape_markdown_literal("<script>alert(1)</script> &amp; more")
        self.assertNotIn("<script>", escaped)
        self.assertIn("&lt;script&gt;", escaped)
        self.assertIn("&amp;amp;", escaped)

    def test_control_characters_become_visible(self):
        escaped = escape_markdown_literal("a\x00b\x1fc\x7f")
        self.assertNotIn("\x00", escaped)
        self.assertIn("\\x00", escaped)
        self.assertIn("\\x1f", escaped)
        self.assertIn("\\x7f", escaped)

    def test_control_escapes_have_one_backslash(self):
        self.assertEqual(escape_markdown_literal("\x00"), r"\x00")
        self.assertEqual(escape_markdown_literal("\u202e"), r"\u202e")
        self.assertEqual(escape_markdown_literal(r"\x00"), r"\\x00")

    def test_newlines_and_tabs_pass_through(self):
        escaped = escape_markdown_literal("a\tb\nc")
        self.assertEqual(escaped, "a\tb\nc")

    def test_ordered_list_markers_lose_power(self):
        escaped = escape_markdown_literal("1. buy milk\n2) other")
        self.assertNotIn("\n1. buy", "\n" + escaped)
        self.assertIn("1\\. buy milk", escaped)
        self.assertIn("2\\) other", escaped)

    def test_setext_underlines_lose_power(self):
        escaped = escape_markdown_literal("Title\n===")
        self.assertNotIn("\n===", "\n" + escaped)
        self.assertIn("\\===", escaped)


class TestSafeMarkdown(unittest.TestCase):
    def test_hostile_metadata_is_flattened_and_escaped(self):
        # kind and created come from stored rows: they must not carry
        # newlines, fences, or HTML into the journal (review, 2026-12-27).
        hostile = AnnotationObservation(
            identity=ObservationIdentity(
                book_uuid="uuid-1",
                format="EPUB",
                representation_digest="a" * 64,
                user_type="local",
                user="viewer",
                native_id="a1",
            ),
            kind="highlight\n\n<img src=x onerror=alert(1)>",
            locator=(),
            style=None,
            note=None,
            excerpt=None,
            created="x\n```fence",
            tombstone=False,
            unknown_fields=(),
        )
        rendered = render_safe_markdown([hostile])
        self.assertNotIn("<img", rendered)
        self.assertNotIn("```", rendered.replace("\\`", ""))
        self.assertNotIn("\n\n", rendered)
        self.assertIn("alert\\(1\\)", rendered)  # as escaped text, inert

    def test_quote_note_distinct_with_witnesses(self):
        excerpt = CapturedExcerpt(_TRANSCLUSION_QUOTE, _witness(_TRANSCLUSION_QUOTE))
        note = "#own heading\n[[wikilink]]"
        rendered = render_safe_markdown([_observation(note=note, excerpt=excerpt)])
        self.assertIn("\\!\\[\\[Other Book\\]\\]", rendered)
        self.assertNotIn("![[", rendered)
        # The note's leading heading marker is escaped; a mid-line # in a
        # note is inert already and stays verbatim.
        self.assertIn("\\#own heading", rendered)
        self.assertNotIn("[[wikilink]]", rendered)
        self.assertIn("\\[\\[wikilink\\]\\]", rendered)
        self.assertIn(f"witness: sha256-{_witness(_TRANSCLUSION_QUOTE)}", rendered)
        self.assertIn(f"note witness: sha256-{_witness(note)}", rendered)

    def test_legacy_export_stays_raw(self):
        # The parity surface is unchanged: a transclusion-looking excerpt
        # passes through verbatim there (issue #311: separate profiles).
        root = self.enterContext(tempfile.TemporaryDirectory())
        path = create_library(os.path.join(root, "lib"))
        source = os.path.join(root, "Alpha.epub")
        with open(source, "wb") as f:
            f.write(b"epub bytes")
        with WritableCalibreDB(path) as wdb:
            book = wdb.add_book("Alpha", ["A"], formats=[source])
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "INSERT INTO annotations (book, format, user_type, user,"
                " timestamp, annot_id, annot_type, annot_data)"
                " VALUES (?, 'EPUB', 'local', 'viewer', 1.0, 'a1', 'highlight', ?)",
                (
                    book,
                    json.dumps(
                        {
                            "type": "highlight",
                            "highlighted_text": _TRANSCLUSION_QUOTE,
                            "start_cfi": "epubcfi(/6/4:0)",
                        }
                    ),
                ),
            )
        with CalibreDB(path) as db:
            raw = db.export_annotations_markdown(book)
        self.assertIn(_TRANSCLUSION_QUOTE, raw)  # verbatim, deliberate parity
        self.assertNotIn("\\!\\[\\[", raw)

    def test_empty_set_renders_a_named_nothing(self):
        rendered = render_safe_markdown([], heading="Journal")
        self.assertIn("Journal", rendered)
        self.assertIn("(no observations)", rendered)


class TestSafeNoteHtml(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(self.root, "lib"))
        source = os.path.join(self.root, "Alpha.epub")
        with open(source, "wb") as f:
            f.write(b"epub bytes")
        with WritableCalibreDB(self.path) as wdb:
            self.book = wdb.add_book("Alpha", ["A"], formats=[source])
        notes_dir = os.path.join(os.path.dirname(self.path), ".calnotes")
        res_dir = os.path.join(notes_dir, "resources", "ab")
        os.makedirs(res_dir)
        self.small_png = os.path.join(res_dir, "xxh64-abcdef12")
        with open(self.small_png, "wb") as f:
            f.write(b"\x89PNG" + b"\x00" * 32)
        with open(self.small_png + ".metadata", "w", encoding="utf-8") as f:
            json.dump({"name": "portrait.png"}, f)
        # A second resource under its own digest-prefix directory, for
        # the oversize and budget tests.
        fe_dir = os.path.join(
            os.path.dirname(self.path), ".calnotes", "resources", "fe"
        )
        os.makedirs(fe_dir)
        self.big_png = os.path.join(fe_dir, "xxh64-fedcba98")
        with open(self.big_png, "wb") as f:
            f.write(b"\x00" * 64)
        with open(self.big_png + ".metadata", "w", encoding="utf-8") as f:
            json.dump({"name": "diagram.png"}, f)
        with closing(sqlite3.connect(os.path.join(notes_dir, "notes.db"))) as nc, nc:
            nc.executescript(
                """
                CREATE TABLE notes (
                    id INTEGER PRIMARY KEY, item INTEGER, colname TEXT,
                    doc TEXT, searchable_text TEXT, ctime REAL, mtime REAL
                );
                CREATE TABLE resources (hash TEXT PRIMARY KEY, name TEXT);
                CREATE TABLE notes_resources_link (note INTEGER, resource TEXT);
                """
            )

    def _note_doc(self, doc):
        with (
            closing(
                sqlite3.connect(
                    os.path.join(os.path.dirname(self.path), ".calnotes", "notes.db")
                )
            ) as nc,
            nc,
        ):
            nc.execute("DELETE FROM notes")
            nc.execute(
                "INSERT INTO notes (item, colname, doc, searchable_text, ctime,"
                " mtime) VALUES (1, 'authors', ?, '', 1.0, 1.0)",
                (doc,),
            )

    def _render(self, **kwargs):
        with CalibreDB(self.path) as db:
            return render_safe_note_html(db, "authors", 1, **kwargs)

    def test_closing_dropped_ancestor_resumes_at_the_next_paragraph(self):
        from cquarry.safe_export import _SafeNoteParser

        with CalibreDB(self.path) as db:
            parser = _SafeNoteParser(db, 32, 64)
            parser.handle_starttag("template", [])
            parser.handle_starttag("object", [])
            parser.handle_endtag("template")
            parser.handle_starttag("p", [])
            parser.handle_data("Following note")
            parser.handle_endtag("p")
        self.assertEqual("".join(parser.out), "<p>Following note</p>")

    def test_self_closing_tag_inside_dropped_content_has_no_second_finding(self):
        self._note_doc("<template><embed/></template><p>Following note</p>")
        export = self._render()
        self.assertEqual(export.html.count("<p>Following note</p>"), 1)
        self.assertEqual(
            sum(item.kind == "active_content_dropped" for item in export.coverage), 1
        )

    def test_padded_remote_source_and_data_total_budget_are_classified(self):
        self._note_doc(
            '<p><img src=" https://example.invalid/cover.png ">'
            '<img src="data:image/png;base64,AAAA"></p>'
        )
        result = self._render(max_attachment_bytes=64, max_total_attachment_bytes=8)
        self.assertEqual(result.html, "<p></p>")
        self.assertEqual(result.inline_bytes, 0)
        self.assertEqual(
            [entry.kind for entry in result.coverage],
            ["remote_resource_dropped", "total_budget_exceeded"],
        )

    def test_note_absent_returns_none(self):
        self.assertIsNone(self._render())

    def test_inert_by_construction(self):
        self._note_doc(
            '<p onclick="alert(1)">bio <script>alert(2)</script>'
            '<img src="https://tracker.example/x.png" onerror="p()">'
            '<a href="https://evil.example">a link</a>'
            "<style>x{}</style><iframe src=//x></iframe></p>"
        )
        export = self._render()
        self.assertEqual(export.inline_bytes, 0)
        kinds = {c.kind for c in export.coverage}
        self.assertIn("attribute_dropped", kinds)
        self.assertIn("active_content_dropped", kinds)
        self.assertIn("remote_resource_dropped", kinds)
        self.assertNotIn("onclick", export.html)
        self.assertNotIn("<script", export.html)
        self.assertNotIn("alert(2)", export.html)
        self.assertNotIn("https://evil.example", export.html)
        self.assertIn("a link", export.html)  # link text survives, target does not
        self.assertIn("bio", export.html)

    def test_calres_attachment_inlines_within_bounds(self):
        self._note_doc('<p>Café bio <img src="calres://xxh64/abcdef12"></p>')
        export = self._render()
        self.assertIn("data:image/png;base64,", export.html)
        # Charged in emitted data-URI units since #353 (22-char scheme
        # prefix + the 48-char base64 of the 36-byte fixture image).
        self.assertEqual(export.inline_bytes, 70)
        self.assertIn("Café bio", export.html)

    def test_oversize_and_missing_and_malformed_named(self):
        self._note_doc(
            '<img src="calres://xxh64/fedcba98">'
            '<img src="calres://xxh64/00000000">'
            '<img src="calres://bad/../../etc/passwd">'
        )
        export = self._render(max_attachment_bytes=16)
        kinds = {c.kind for c in export.coverage}
        self.assertIn("attachment_oversize", kinds)
        self.assertIn("attachment_missing", kinds)
        self.assertIn("attachment_malformed", kinds)
        self.assertEqual(export.inline_bytes, 0)
        self.assertEqual(export.html.count("img"), 0)

    def test_total_budget_stops_inlining(self):
        self._note_doc(
            '<img src="calres://xxh64/abcdef12"><img src="calres://xxh64/fedcba98">'
        )
        export = self._render(max_total_attachment_bytes=40)
        self.assertLessEqual(export.inline_bytes, 40)
        self.assertIn("total_budget_exceeded", {c.kind for c in export.coverage})

    def test_void_embed_does_not_eat_the_rest(self):
        self._note_doc("<p>before</p><embed src=//x.example><p>after</p>tail")
        export = self._render()
        self.assertIn("before", export.html)
        self.assertIn("after", export.html)
        self.assertIn("tail", export.html)
        self.assertIn("active_content_dropped", {c.kind for c in export.coverage})

    def test_duplicate_attachment_charged_per_emission(self):
        self._note_doc(
            '<p>x <img src="calres://xxh64/abcdef12"> '
            '<img src="calres://xxh64/abcdef12?placement=12345678-1234-1234-1234-'
            '123456789abc"></p>'
        )
        export = self._render()
        # Two references emit the data URI twice: the budget bounds the
        # rendered output, so each emission costs the emitted URI's
        # length (70 chars for the 36-byte fixture image) (#353; the old
        # per-resource charge let 20 references emit 26x the cap).
        self.assertEqual(export.inline_bytes, 140)
        self.assertEqual(export.html.count("data:image/png"), 2)

    def test_a_bad_placement_does_not_poison_a_valid_one(self):
        self._note_doc(
            '<p><img src="calres://xxh64/abcdef12?placement=nope">'
            '<img src="calres://xxh64/abcdef12?placement=12345678-1234-1234-1234-'
            '123456789abc"></p>'
        )
        export = self._render()
        kinds = {c.kind for c in export.coverage}
        self.assertIn("attachment_malformed", kinds)
        # The valid placement on the same resource still inlines (#353).
        self.assertEqual(export.html.count("data:image/png"), 1)

    def test_data_uri_passes_through_within_budget(self):
        payload = "data:image/png;base64," + "A" * 40
        self._note_doc(f'<p>y <img src="{payload}"></p>')
        export = self._render()
        self.assertEqual(export.inline_bytes, len(payload))
        self.assertIn(payload, export.html)
        big = "data:image/png;base64," + "B" * 4000
        self._note_doc(f'<p>z <img src="{big}"></p>')
        export = self._render(max_attachment_bytes=64)
        self.assertEqual(export.inline_bytes, 0)
        self.assertIn("attachment_oversize", {c.kind for c in export.coverage})

    def test_unknown_tag_flattened_to_text(self):
        self._note_doc("<p>before <marquee>scrolling</marquee> after</p>")
        export = self._render()
        self.assertNotIn("<marquee>", export.html)
        self.assertIn("scrolling", export.html)
        self.assertIn("unknown_tag_flattened", {c.kind for c in export.coverage})

    def test_parity_exporter_unchanged(self):
        # export_note_html keeps its documented behavior: inline data URIs
        # and raise on malformed hashes (issue #311: separate profiles).
        self._note_doc('<p>Café <img src="calres://xxh64/abcdef12"></p>')
        with CalibreDB(self.path) as db:
            rendered = db.export_note_html("authors", 1)
        self.assertIn("data:image/png;base64,", rendered)
        self._note_doc('<p>bad <img src="calres://bad/../../etc/passwd"></p>')
        with CalibreDB(self.path) as db, self.assertRaises(ValueError):
            db.export_note_html("authors", 1)


class TestSafeExport353Regressions(TestSafeNoteHtml):
    """Issue #353: the containment, budget, and validation gaps."""

    def _resource(self, digest_dir, digest, payload, name):
        res_dir = os.path.join(
            os.path.dirname(self.path), ".calnotes", "resources", digest_dir
        )
        os.makedirs(res_dir, exist_ok=True)
        path = os.path.join(res_dir, f"xxh64-{digest}")
        with open(path, "wb") as f:
            f.write(payload)
        with open(path + ".metadata", "w", encoding="utf-8") as f:
            json.dump({"name": name}, f)

    def test_a_stray_end_tag_cannot_close_dropped_content(self):
        self._note_doc(
            "<template></embed><p>leaked</p></template>"
            "<object></embed><em>also leaked</em></object><p>tail</p>"
        )
        export = self._render()
        self.assertNotIn("<p>leaked</p>", export.html)
        self.assertNotIn("<em>also leaked</em>", export.html)
        self.assertIn("tail", export.html)

    def test_non_image_resources_do_not_inline(self):
        self._resource("c0", "c0ffee01", b"<svg onload=alert(1)>", "logo.svg")
        self._resource("c1", "c1ffee01", b"<h1>doc</h1>", "page.html")
        self._note_doc(
            '<p><img src="calres://xxh64/c0ffee01">'
            '<img src="calres://xxh64/c1ffee01"></p>'
        )
        export = self._render()
        self.assertEqual(export.inline_bytes, 0)
        self.assertEqual(export.html.count("<img"), 0)
        self.assertIn("attachment_not_image", {c.kind for c in export.coverage})

    def test_an_author_html_data_uri_does_not_inline(self):
        self._note_doc('<p><img src="data:text/html;base64,PGgxPmhpPC9oMT4="></p>')
        export = self._render()
        self.assertEqual(export.inline_bytes, 0)
        self.assertNotIn("<img", export.html)
        self.assertIn("attachment_not_image", {c.kind for c in export.coverage})

    def test_budgets_and_item_ids_are_validated(self):
        self._note_doc("<p>note</p>")
        with self.assertRaises(ValueError):
            self._render(max_attachment_bytes=-2)
        with self.assertRaises(ValueError):
            self._render(max_total_attachment_bytes=0)
        with CalibreDB(self.path) as db, self.assertRaises(TypeError):
            render_safe_note_html(db, "authors", True)

    def test_numeric_attributes_must_be_ascii_integers(self):
        self._note_doc(
            '<ol start="---5"><td colspan="²">x</td>'
            '<ol start="3"><td colspan="2">ok</td></ol>'
            '<ol start="-1"><td>neg</td></ol></ol>'
        )
        export = self._render()
        self.assertNotIn('start="---5"', export.html)
        self.assertNotIn('colspan="²"', export.html)
        self.assertIn('start="3"', export.html)
        self.assertIn('colspan="2"', export.html)
        self.assertIn('start="-1"', export.html)
        self.assertIn("attribute_dropped", {c.kind for c in export.coverage})

    def test_an_img_without_a_usable_src_is_dropped(self):
        self._note_doc('<p><img alt="only"><img alt="bad" src="calres://no/such"></p>')
        export = self._render()
        self.assertNotIn("<img", export.html)

    def test_total_budget_bounds_emitted_bytes(self):
        self._note_doc("<p>" + '<img src="calres://xxh64/abcdef12">' * 8 + "</p>")
        export = self._render(max_total_attachment_bytes=200)
        # Eight references of the 70-char image URI: two emissions fit
        # (140), the third would pass the budget (#353; the old
        # charge-once semantics emitted all eight for free).
        self.assertEqual(export.inline_bytes, 140)
        self.assertIn("total_budget_exceeded", {c.kind for c in export.coverage})
        self.assertEqual(export.html.count("data:image/png"), 2)


class TestMarkdown353Regressions(unittest.TestCase):
    """Issue #353: GFM structure and invisible characters lose their
    powers in escaped runs."""

    def test_gfm_constructs_render_literally(self):
        text = "~~~\ncode\n~~~\n___\n__bold__ ~~strike~~ | a | b |\n|---|:---:|"
        escaped = escape_markdown_literal(text)
        self.assertNotIn("~~~", escaped)
        self.assertNotIn("___", escaped)
        self.assertNotIn("__bold__", escaped)
        self.assertNotIn("~~strike~~", escaped)
        self.assertNotIn("| a |", escaped)
        self.assertNotIn(":---:", escaped)

    def test_invisible_directionality_renders_visible(self):
        text = "safe\u202ered\u206elink\u202c and\u2028sep"
        escaped = escape_markdown_literal(text)
        self.assertNotIn("\u202e", escaped)
        self.assertIn("\\u202e", escaped)
        self.assertIn("\\u2028", escaped)


class TestMarkdown380Regressions(unittest.TestCase):
    def test_inline_asterisk_emphasis_loses_power(self):
        # #380: `hello *italic* and **bold**` rendered as active Markdown
        for text in ("hello *italic* tail", "**bold** start", "a * b * c"):
            escaped = escape_markdown_literal(text)
            self.assertNotIn("*", escaped.replace("\\*", ""), text)

    def test_line_start_asterisk_stays_escaped(self):
        escaped = escape_markdown_literal("* bullet")
        self.assertIn("\\* bullet", escaped)

    def test_pruned_line_start_entries_still_safe(self):
        # | > ` * are inline-escaped (or entity-escaped) before the
        # line-start pass; pruning them from _LINE_START must not leave
        # the RAW construct at a line start (the escaped form is the
        # point).
        for text in ("| table |", "> quote", "` code", "* bullet"):
            escaped = escape_markdown_literal(text)
            self.assertFalse(escaped.startswith(text[0]), (text, escaped))


class TestNoteHtml380Regressions(TestSafeNoteHtml):
    def test_svg_data_uri_is_not_inlined(self):
        svg = "data:image/svg+xml;base64,PHN2ZyBvbmxvYWQ9YWxlcnQoMSk+PC9zdmc+"
        self._note_doc(f'<p><img src="{svg}"></p>')
        export = self._render()
        self.assertEqual(export.inline_bytes, 0)
        self.assertNotIn("svg", export.html)
        kinds = {c.kind for c in export.coverage}
        self.assertIn("attachment_not_image", kinds)

    def test_uppercase_data_scheme_still_parks_the_payload(self):
        payload = "DATA:image/png;base64,AAAA"
        self._note_doc(f'<p><img src="{payload}"></p>')
        export = self._render()
        # The uppercase scheme must take the data: path (parsed
        # case-insensitively), not fall through to the calres lookup.
        self.assertNotIn("attachment_malformed", [c.kind for c in export.coverage])

    def test_duplicate_src_is_first_wins_and_charged_once(self):
        first = "data:image/png;base64,AAAA"
        second = "data:image/png;base64,BBBB"
        self._note_doc(f'<p><img src="{first}" src="{second}"></p>')
        export = self._render()
        self.assertEqual(export.html.count("src="), 1)
        self.assertNotIn("BBBB", export.html)
        self.assertEqual(export.inline_bytes, len(first))

    def test_remote_then_data_src_takes_the_data_branch(self):
        data = "data:image/png;base64,AAAA"
        self._note_doc(f'<p><img src="https://evil.example/x" src="{data}"></p>')
        export = self._render()
        # First attribute wins per HTML5: the remote src drops, the
        # duplicate is dropped as a duplicate, and no data inline runs.
        self.assertEqual(export.inline_bytes, 0)


class TestMarkdown582Regressions(unittest.TestCase):
    def test_surrogate_note_raises_contract_value_error(self):
        obs = _observation(note="bad \ud800 note")
        with self.assertRaises(ValueError) as caught:
            render_safe_markdown([obs])
        self.assertIn("UTF-8", str(caught.exception))
        self.assertNotIsInstance(caught.exception, UnicodeEncodeError)


if __name__ == "__main__":
    unittest.main()
