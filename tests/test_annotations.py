"""Tests for cquarry.annotations: EPUB CFI sort keys and ChapterGroup export (issue #35)."""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from cquarry.annotations import (
    NO_CFI_SORT_KEY,
    ChapterGroup,
    ParsedCFI,
    annotation_sort_key,
    annotations_to_markdown,
    bookmark_sort_key,
    build_cfi_range,
    cfi_sort_key,
    collapse_cfi,
    format_annotation_timestamp,
    highlight_sort_key,
    parse_cfi,
    render_bookmark_as_text,
    render_highlight_as_text,
    sort_annotations,
)
from cquarry.db import CalibreDB


class TestStrictCFI(unittest.TestCase):
    def test_preserves_assertions_escapes_indirections_and_side_bias(self):
        path = "/6/4[ch^]ap^,1]!/2/6!/4/1:5[ab^^c,de^(f^);vnd.key=a^=b,c;s=b]"
        point = f"epubcfi({path})"
        self.assertEqual(parse_cfi(point), ParsedCFI(path))
        self.assertEqual(str(parse_cfi(point)), point)
        self.assertEqual(collapse_cfi(point, to_end=True), point)
        for suffix in ("~3.25", "@0:100", "~0@10:20[map]", "!~4", "/2[;s=a]"):
            with self.subTest(suffix=suffix):
                point = f"epubcfi(/6/4{suffix})"
                self.assertEqual(str(parse_cfi(point)), point)

    def test_builds_and_collapses_a_shared_text_step(self):
        start = "epubcfi(/6/4[ch^,1]!/4/1:2[,word])"
        end = "epubcfi(/6/4[ch^,1]!/4/1:11[tail;vnd.key=x])"
        expected = ParsedCFI("/6/4[ch^,1]!/4/1", ":2[,word]", ":11[tail;vnd.key=x]")
        result = build_cfi_range(start, end)
        self.assertEqual(parse_cfi(result), expected)
        self.assertEqual(result, str(expected))
        self.assertEqual(collapse_cfi(result), start)
        self.assertEqual(collapse_cfi(result, to_end=True), end)

    def test_factors_complete_steps_and_accepts_an_empty_start(self):
        start = "epubcfi(/6/4!/4/2)"
        end = "epubcfi(/6/4!/4/2/1:0)"
        result = build_cfi_range(start, end)
        self.assertEqual(result, "epubcfi(/6/4!/4/2,,/1:0)")
        self.assertEqual(collapse_cfi(result), start)
        self.assertEqual(collapse_cfi(result, to_end=True), end)
        alternate = "epubcfi(/6/4!/8/1:0)"
        self.assertEqual(
            build_cfi_range(start, alternate), "epubcfi(/6/4,!/4/2,!/8/1:0)"
        )
        self.assertEqual(build_cfi_range(start, start), "epubcfi(/6/4!/4,/2,/2)")

    def test_orders_numbers_and_ignores_assertions(self):
        for raw in (
            "epubcfi(/6/4,/2[z]~9.9@90:99,/2[a]~10@10:0)",
            "epubcfi(/6/4,/2@99:1,/2@1:2)",
        ):
            self.assertEqual(str(parse_cfi(raw)), raw)
        with self.assertRaisesRegex(ValueError, "precedes"):
            parse_cfi("epubcfi(/6/4,/2@1:2,/2@99:1)")
        with self.assertRaisesRegex(ValueError, "precedes"):
            build_cfi_range("epubcfi(/6/12!/4)", "epubcfi(/6/4!/4)")

    def test_rejects_malformed_or_incompatible_fragments(self):
        malformed = (
            "/6/4",
            "epubcfi()",
            "epubcfi(/)",
            "epubcfi(/06/4)",
            "epubcfi(/6/4)junk",
            "epubcfi(/6/4)epubcfi(/6/8)",
            "epubcfi(/6/4:1/2)",
            "epubcfi(/6/4!)",
            "epubcfi(/6/4!!/2)",
            "epubcfi(/6/4[bad)",
            "epubcfi(/6/4[])",
            "epubcfi(/6/4[bad^-escape])",
            "epubcfi(/6/4[bad^])",
            "epubcfi(/6/4[bad\ud800])",
            "epubcfi(/6/4[before,])",
            "epubcfi(/6/4[;key=x,])",
            "epubcfi(/6/4[;s=z])",
            "epubcfi(/6/4[;s=a;s=b])",
            "epubcfi(/6/4~1.10)",
            "epubcfi(/6/4@101:20)",
            "epubcfi(/6/4@1:20[;s=b])",
            "epubcfi(/6/4,/2)",
            "epubcfi(/6/4,/2,)",
            "epubcfi(/6/4,/2,/4,/6)",
            "epubcfi(/6/4!,/2,/4)",
            "epubcfi(/6/4:5,:1,:3)",
            "epubcfi(/6/4,/2[;s=a],/4)",
        )
        for raw in malformed:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_cfi(raw)
        with self.assertRaises(TypeError):
            parse_cfi(b"epubcfi(/6/4)")
        for start, end in (
            ("epubcfi(/6/2)", "epubcfi(/8/2)"),
            ("epubcfi(/6,/2,/4)", "epubcfi(/6/4)"),
            ("epubcfi(/6/2[;s=b])", "epubcfi(/6/4)"),
        ):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                build_cfi_range(start, end)


class TestCFISortKey(unittest.TestCase):
    def test_range_cfi_keeps_the_parent_steps(self):
        key = cfi_sort_key("epubcfi(/6/20!,/4/2,/4/4)", only_path=False)
        self.assertEqual(key[0], (6, 20, 4, 2))
        self.assertGreater(key, cfi_sort_key("epubcfi(/6/2!/4/2)", only_path=False))
        self.assertEqual(
            cfi_sort_key("epubcfi(/6/20[ch^-1]!,/4/2:5,/4/4:6)", only_path=False),
            ((6, 20, 4, 2), (0.0, (0.0, 0.0), 5)),
        )

    def test_strict_ranges_sort_at_their_start(self):
        cases = (
            ("/6/4/2:5", "/6/4/2:10", "/6/4/2,:5,:10"),
            (
                "/6/4[ch^,1]!/2:5[before,after]",
                "/6/4[ch^,1]!/2:10[after,tail]",
                "/6/4[ch^,1]!/2,:5[before,after],:10[after,tail]",
            ),
            ("/6/4/2~1.5", "/6/4/2~2.5", "/6/4/2,~1.5,~2.5"),
            ("/6/4/2@90:10", "/6/4/2@10:80", "/6/4/2,@90:10,@10:80"),
            (
                "/6/4/2~1.5@90:10",
                "/6/4/2~2.5@10:80",
                "/6/4/2,~1.5@90:10,~2.5@10:80",
            ),
            ("/6/4", "/6/4/2:10", "/6/4,,/2:10"),
            ("/6/4!/2:5", "/6/4!/4:10", "/6/4,!/2:5,!/4:10"),
        )
        for start, end, expected_range in cases:
            with self.subTest(start=start, end=end):
                point = f"epubcfi({start})"
                range_cfi = build_cfi_range(point, f"epubcfi({end})")
                self.assertEqual(range_cfi, f"epubcfi({expected_range})")
                expected_key = cfi_sort_key(point, only_path=False)
                self.assertNotEqual(expected_key[0], ())
                self.assertEqual(cfi_sort_key(range_cfi, only_path=False), expected_key)
                highlight = {"type": "highlight", "start_cfi": range_cfi}
                bookmark = {"type": "bookmark", "pos_type": "epubcfi", "pos": range_cfi}
                self.assertEqual(highlight_sort_key(highlight), expected_key)
                self.assertEqual(bookmark_sort_key(bookmark), expected_key)
                before = {"type": "highlight", "start_cfi": "epubcfi(/2)"}
                after = {"type": "highlight", "start_cfi": "epubcfi(/8)"}
                missing = {"type": "highlight"}
                self.assertEqual(
                    sort_annotations([missing, after, highlight, bookmark, before]),
                    [before, highlight, bookmark, after, missing],
                )

    def test_invalid_strict_ranges_still_sort_last(self):
        for range_cfi in (
            "epubcfi(/6/4/2,:5,garbage)",
            "epubcfi(/6/4/2,:5,)",
            "epubcfi(/6/4/2,:10,:5)",
            "epubcfi(/6/4,!,!/4)",
        ):
            with self.subTest(range_cfi=range_cfi):
                self.assertEqual(
                    cfi_sort_key(range_cfi, only_path=False),
                    ((), (0.0, (0.0, 0.0), 0)),
                )
                self.assertEqual(
                    highlight_sort_key({"start_cfi": range_cfi}), NO_CFI_SORT_KEY
                )
                self.assertEqual(
                    bookmark_sort_key({"pos_type": "epubcfi", "pos": range_cfi}),
                    NO_CFI_SORT_KEY,
                )

    def test_highlight_render_handles_bad_spine_and_full_cfi(self):
        lines = []
        render_highlight_as_text(
            {"start_cfi": "!/4", "spine_index": "bad"},
            lines,
            as_markdown=True,
            link_prefix="calibre:",
        )
        self.assertNotIn("calibre:", "\n".join(lines))
        lines = []
        render_highlight_as_text(
            {"start_cfi": "epubcfi(/6/4!/4/2)", "spine_index": "bad"},
            lines,
            as_markdown=True,
            link_prefix="calibre:",
        )
        self.assertEqual("\n".join(lines).count("epubcfi"), 1)

    def test_basic_path_ordering(self):
        k1 = cfi_sort_key("/2/4/1:5")
        k2 = cfi_sort_key("/2/4/1:12")
        k3 = cfi_sort_key("/2/10/1:0")
        k4 = cfi_sort_key("/4/2/1:0")
        self.assertLess(k1, k2)
        self.assertLess(k2, k3)
        self.assertLess(k3, k4)

    def test_epubcfi_wrapper_and_indirection(self):
        a = cfi_sort_key("epubcfi(/6/4!/4/2/1:0)", only_path=False)
        b = cfi_sort_key("epubcfi(/6/4!/4/2/1:42)", only_path=False)
        c = cfi_sort_key("epubcfi(/6/6!/4/2/1:0)", only_path=False)
        self.assertEqual(a, ((6, 4, 4, 2, 1), (0.0, (0.0, 0.0), 0)))
        self.assertLess(a, b)
        self.assertLess(b, c)

    def test_id_assertions_and_escapes(self):
        k = cfi_sort_key("/4[chap^-1]/2[sec^,2]/1:9[before,after;s=a]")
        self.assertEqual(k, ((4, 2, 1), (0.0, (0.0, 0.0), 9)))

    def test_spatial_offset_reverses_y_before_x(self):
        # Upstream reverses (x, y) to (y, x) so vertical reading position wins.
        top_right = cfi_sort_key("/4/2@90:10")
        bottom_left = cfi_sort_key("/4/2@10:80")
        self.assertEqual(top_right[1][1], (10.0, 90.0))
        self.assertLess(top_right, bottom_left)

    def test_temporal_and_spatiotemporal_offsets(self):
        t1 = cfi_sort_key("/4/2~1.5")
        t2 = cfi_sort_key("/4/2~2.5@10:20")
        self.assertEqual(t1[1][0], 1.5)
        self.assertEqual(t2[1], (2.5, (20.0, 10.0), 0))
        self.assertLess(t1, t2)

    def test_malformed_cfi_degrades_quietly(self):
        self.assertEqual(cfi_sort_key(""), ((), (0.0, (0.0, 0.0), 0)))
        self.assertEqual(cfi_sort_key("not-a-cfi"), ((), (0.0, (0.0, 0.0), 0)))
        self.assertEqual(
            cfi_sort_key("epubcfi(/6/4", only_path=False),
            ((), (0.0, (0.0, 0.0), 0)),
        )

    def test_highlight_and_bookmark_sort_keys(self):
        hl_late = {"type": "highlight", "spine_index": 5, "start_cfi": "/4/2/1:0"}
        hl_early = {"type": "highlight", "spine_index": 2, "start_cfi": "/4/8/1:10"}
        hl_no_cfi = {"type": "highlight"}
        self.assertLess(highlight_sort_key(hl_early), highlight_sort_key(hl_late))
        self.assertLess(highlight_sort_key(hl_late), highlight_sort_key(hl_no_cfi))
        self.assertEqual(highlight_sort_key(hl_no_cfi), NO_CFI_SORT_KEY)

        bm1 = {
            "type": "bookmark",
            "pos_type": "epubcfi",
            "pos": "epubcfi(/6/2!/4/2/1:0)",
        }
        bm2 = {
            "type": "bookmark",
            "pos_type": "epubcfi",
            "pos": "epubcfi(/6/8!/4/2/1:0)",
        }
        bm_other = {"type": "bookmark", "pos_type": "frac", "pos": 0.5}
        self.assertLess(bookmark_sort_key(bm1), bookmark_sort_key(bm2))
        self.assertEqual(bookmark_sort_key(bm_other), NO_CFI_SORT_KEY)

        ordered = sort_annotations([hl_no_cfi, hl_late, hl_early])
        self.assertEqual(ordered, [hl_early, hl_late, hl_no_cfi])

    def test_annotation_sort_key_accepts_db_row_shape(self):
        row = {
            "annot_type": "highlight",
            "annot_data": {"spine_index": 3, "start_cfi": "/4/2/1:7"},
        }
        self.assertEqual(annotation_sort_key(row), ((3, 4, 2, 1), (0.0, (0.0, 0.0), 7)))


class TestChapterGroupAndExport(unittest.TestCase):
    def test_timestamp_formatting_utc_and_invalid_passthrough(self):
        self.assertEqual(
            format_annotation_timestamp("2026-05-01T14:30:00+00:00"),
            "2026-05-01 14:30",
        )
        self.assertEqual(
            format_annotation_timestamp("2026-05-01T16:30:00+02:00"),
            "2026-05-01 14:30",
        )
        self.assertEqual(format_annotation_timestamp("not-a-date"), "not-a-date")

    def test_render_highlight_markdown_and_plain(self):
        hl = {
            "type": "highlight",
            "highlighted_text": "Fear is the mind-killer.",
            "timestamp": "2026-05-01T14:30:00Z",
            "notes": "Key quote",
            "spine_index": 2,
            "start_cfi": "/4/2/1:0",
        }
        md_lines: list[str] = []
        render_highlight_as_text(
            hl,
            md_lines,
            as_markdown=True,
            link_prefix="calibre://view-book/lib/1/EPUB?open_at=",
        )
        md = "\n".join(md_lines)
        self.assertIn("Fear is the mind-killer.", md)
        self.assertIn("*[2026-05-01 14:30](calibre://view-book/lib/1/EPUB?open_at=", md)
        self.assertIn("epubcfi%28/6/4/2/1%3A0%29", md)
        self.assertIn("Key quote", md)
        self.assertIn("-" * 20, md)

        plain_lines: list[str] = []
        render_highlight_as_text(hl, plain_lines, as_markdown=False)
        self.assertIn("───", "\n".join(plain_lines))

    def test_render_bookmark_markdown_with_link(self):
        bm = {
            "type": "bookmark",
            "title": "Chapter 2 start",
            "timestamp": "2026-05-02T09:15:00Z",
            "pos_type": "epubcfi",
            "pos": "epubcfi(/6/4!/4/2/1:0)",
        }
        lines: list[str] = []
        render_bookmark_as_text(
            bm, lines, as_markdown=True, link_prefix="calibre://view?at="
        )
        text = "\n".join(lines)
        self.assertIn("Chapter 2 start", text)
        self.assertIn("[2026-05-02 09:15](calibre://view?at=", text)
        self.assertIn("%29)", text)

    def test_chapter_group_hierarchy_and_db_export(self):
        tmp = tempfile.mkdtemp()
        try:
            db_path = os.path.join(tmp, "metadata.db")
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                    author_sort TEXT, timestamp TEXT, pubdate TEXT, series_index REAL,
                    has_cover INTEGER DEFAULT 0, last_modified TEXT, path TEXT);
                CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INTEGER,
                    format TEXT, user_type TEXT, user TEXT, timestamp REAL,
                    annot_id TEXT, annot_type TEXT, annot_data TEXT, searchable_text TEXT);
                INSERT INTO books (id, title) VALUES (1, 'Dune');
                """
            )
            annots = [
                (
                    1,
                    "EPUB",
                    "local",
                    "viewer",
                    100.0,
                    "h-late",
                    "highlight",
                    json.dumps(
                        {
                            "type": "highlight",
                            "highlighted_text": "Second passage",
                            "timestamp": "2026-05-01T10:00:00Z",
                            "spine_index": 3,
                            "start_cfi": "/4/2/1:0",
                            "toc_family_titles": ["Part I", "Chapter 2"],
                        }
                    ),
                ),
                (
                    1,
                    "EPUB",
                    "local",
                    "viewer",
                    200.0,
                    "h-early",
                    "highlight",
                    json.dumps(
                        {
                            "type": "highlight",
                            "highlighted_text": "First passage",
                            "notes": "Opening note",
                            "timestamp": "2026-05-02T10:00:00Z",
                            "spine_index": 1,
                            "start_cfi": "/4/2/1:0",
                            "toc_family_titles": ["Part I", "Chapter 1"],
                        }
                    ),
                ),
                (
                    1,
                    "EPUB",
                    "local",
                    "viewer",
                    300.0,
                    "h-removed",
                    "highlight",
                    json.dumps({"removed": True, "highlighted_text": "Ghost"}),
                ),
            ]
            conn.executemany(
                "INSERT INTO annotations (book, format, user_type, user, timestamp, "
                "annot_id, annot_type, annot_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                annots,
            )
            conn.commit()
            conn.close()

            with CalibreDB(db_path) as db:
                # Default order is timestamp: h-late (100.0) before h-early (200.0).
                ts_rows = db.get_annotations(1)
                self.assertEqual(
                    [r["annot_id"] for r in ts_rows[:2]], ["h-late", "h-early"]
                )
                # Reading order (sort_by_cfi=True): spine 1 precedes spine 3.
                cfi_rows = db.get_annotations(1, sort_by_cfi=True)
                self.assertEqual(
                    [r["annot_id"] for r in cfi_rows[:2]], ["h-early", "h-late"]
                )
                md = db.export_annotations_markdown(1)
                self.assertIn("# Part I", md)
                self.assertIn("## Chapter 1", md)
                self.assertIn("## Chapter 2", md)
                self.assertLess(md.index("First passage"), md.index("Second passage"))
                self.assertIn("Opening note", md)
                self.assertNotIn("Ghost", md)
                # ChapterGroup direct usage + plain text export
                cg = ChapterGroup()
                cg.add_annot({"highlighted_text": "No chapter", "timestamp": ""})
                out_lines: list[str] = []
                cg.render_as_text(out_lines, as_markdown=False)
                self.assertIn("# Unknown chapter", out_lines)
                plain = annotations_to_markdown(cfi_rows, as_markdown=False)
                self.assertIn("───", plain)
        finally:
            shutil.rmtree(tmp)


class TestMalformedAnnotationOrder(unittest.TestCase):
    """Issue #332: unusable positions sort last, never before chapter 0."""

    def test_invalid_positions_sort_after_valid_ones(self):
        from cquarry.annotations import (
            NO_CFI_SORT_KEY,
            annotation_sort_key,
            sort_annotations,
        )

        def highlight(spine, cfi="/4/2"):
            return {"type": "highlight", "spine_index": spine, "start_cfi": cfi}

        def bookmark(pos):
            return {"type": "bookmark", "pos_type": "epubcfi", "pos": pos}

        good = [highlight(0), highlight(1), highlight("3"), bookmark("epubcfi(/8/4)")]
        bad = [
            highlight(-1),
            highlight("bad"),
            highlight(True),
            highlight(1, "epubcfi(not-valid)"),
            bookmark("epubcfi(not-valid)"),
            bookmark("nonsense"),
        ]
        for annot in bad:
            with self.subTest(annot=annot):
                self.assertEqual(annotation_sort_key(annot), NO_CFI_SORT_KEY)
        self.assertEqual(sort_annotations(bad + good[::-1]), good + bad)


if __name__ == "__main__":
    unittest.main()
