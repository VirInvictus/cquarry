"""Reading-state snapshots bound to format bytes (issue #301)."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing

from cquarry.db import CalibreDB
from cquarry.reading_state import (
    diff_reading_state,
    format_replacement_impact,
    snapshot_digest,
    snapshot_reading_state,
)
from cquarry.write import WritableCalibreDB, create_library

_HL = (
    '{"type": "highlight", "highlighted_text": "quoted words",'
    ' "start_cfi": "epubcfi(/6/4!/4/2:0)", "end_cfi": "epubcfi(/6/4!/4/2:100)",'
    ' "spine_index": 2, "spine_name": "chapter1"}'
)
_HL_B = (
    '{"type": "highlight", "highlighted_text": "second quote",'
    ' "start_cfi": "epubcfi(/6/4!/4/2:0)", "end_cfi": "epubcfi(/6/4!/4/2:200)",'
    ' "spine_index": 2, "spine_name": "chapter1"}'
)
_MARK = '{"type": "bookmark", "title": "Mark", "pos": "epubcfi(/4/2:65536)"}'
_REMOVED = (
    '{"type": "highlight", "removed": true, "highlighted_text": "gone",'
    ' "start_cfi": "epubcfi(/6/8!/4/2:0)", "end_cfi": "epubcfi(/6/8!/4/2:5)"}'
)


class TestReadingState(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(self.root, "lib"))
        self.book = self._book("Alpha", b"epub-bytes-alpha")
        self.other = self._book("Beta", b"epub-bytes-beta")

    def _book(self, title, data, fmt="EPUB"):
        source = os.path.join(self.root, f"{title}.{fmt.lower()}")
        with open(source, "wb") as f:
            f.write(data)
        with WritableCalibreDB(self.path) as wdb:
            return wdb.add_book(title, ["A"], formats=[source])

    def _insert(self, sql, rows):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany(sql, rows)

    def _run(self, sql, params=()):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(sql, params)

    def _annotations(self, *annot_ids, fmt="EPUB", book=None):
        kinds = {"mark": "bookmark"}
        rows = [
            (
                book or self.book,
                fmt,
                "local",
                "viewer",
                1.0,
                annot_id,
                kinds.get(annot_id, "highlight"),
                {"a1": _HL, "a2": _HL_B, "mark": _MARK, "dead": _REMOVED}[annot_id],
            )
            for annot_id in annot_ids
        ]
        self._insert(
            "INSERT INTO annotations (book, format, user_type, user, timestamp,"
            " annot_id, annot_type, annot_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    def _last_read(self, *pairs, fmt="EPUB", book=None):
        rows = [
            (book or self.book, fmt, user, device, "epubcfi(/6/4:20)", 100.0, 0.5)
            for user, device in pairs
        ]
        self._insert(
            "INSERT INTO last_read_positions (book, format, user, device, cfi,"
            " epoch, pos_frac) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    def _snapshot(self, book=None, fmt="EPUB", **kwargs):
        with CalibreDB(self.path) as db:
            return snapshot_reading_state(db, book or self.book, fmt, **kwargs)

    def test_empty_summary_has_no_payload(self):
        snap = self._snapshot()
        self.assertEqual(snap.book_uuid, self._snapshot().book_uuid)
        self.assertNotEqual(snap.book_uuid, "")
        self.assertIsNone(snap.anchors)
        self.assertIsNone(snap.annotations_payload)
        self.assertEqual(snap.annotations_split, (0, 0))
        self.assertEqual(
            snap.counts,
            {
                "annotations": 0,
                "annotations_live": 0,
                "annotations_tombstoned": 0,
                "bookmarks": 0,
                "highlights": 0,
                "last_read": 0,
                "book_storage": 0,
                "annotations_dirty": 0,
            },
        )
        self.assertEqual(snap.format_state, "verified")
        self.assertTrue(snap.format_digest)

    def test_highlight_range_anchors(self):
        self._annotations("a1")
        snap = self._snapshot(include_payload=True)
        (anchor,) = snap.anchors
        self.assertEqual(anchor.kind, "highlight")
        self.assertEqual(
            anchor.cfis, ("epubcfi(/6/4!/4/2:0)", "epubcfi(/6/4!/4/2:100)")
        )
        self.assertEqual(anchor.identity, "a1")
        self.assertTrue(anchor.live)
        self.assertEqual(snap.counts["highlights"], 1)
        self.assertEqual(snap.annotations_split, (1, 0))

    def test_utf16_offsets_carried_opaquely(self):
        self._annotations("mark")
        snap = self._snapshot(include_payload=True)
        (anchor,) = snap.anchors
        self.assertEqual(anchor.kind, "bookmark")
        self.assertEqual(anchor.cfis, ("epubcfi(/4/2:65536)",))
        self.assertEqual(snap.counts["bookmarks"], 1)

    def test_repeated_anchors_stay_distinct(self):
        self._annotations("a1", "a2")
        snap = self._snapshot(include_payload=True)
        self.assertEqual(len(snap.anchors), 2)
        self.assertEqual([a.identity for a in snap.anchors], ["a1", "a2"])
        self.assertEqual(snap.counts["highlights"], 2)

    def test_mixed_devices_last_read(self):
        self._last_read(("alice", "kobo"), ("brandon", "kindle"))
        snap = self._snapshot(include_payload=True)
        self.assertEqual(snap.counts["last_read"], 2)
        identities = {anchor.identity for anchor in snap.anchors}
        self.assertEqual(identities, {"alice/kobo", "brandon/kindle"})
        self.assertTrue(all(anchor.kind == "last_read" for anchor in snap.anchors))

    def test_tombstone_recorded_not_live(self):
        self._annotations("a1", "dead")
        snap = self._snapshot(include_payload=True)
        self.assertEqual(snap.annotations_split, (1, 1))
        self.assertEqual(snap.counts["annotations_tombstoned"], 1)
        live = [anchor for anchor in snap.anchors if anchor.live]
        self.assertEqual(len(live), 1)

    def test_digest_distinguishes_summary_and_payload(self):
        self._annotations("a1")
        summary = self._snapshot()
        payload = self._snapshot(include_payload=True)
        self.assertNotEqual(snapshot_digest(summary), snapshot_digest(payload))
        self.assertEqual(snapshot_digest(summary), snapshot_digest(self._snapshot()))
        self.assertEqual(
            snapshot_digest(payload),
            snapshot_digest(self._snapshot(include_payload=True)),
        )

    def _replace_bytes(self, data=b"epub-bytes-replaced"):
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(self.book, "EPUB")
        with open(stored, "wb") as f:
            f.write(data)

    def test_diff_unchanged_when_bytes_identical(self):
        self._annotations("a1")
        old = self._snapshot(include_payload=True)
        new = self._snapshot(include_payload=True)
        diff = diff_reading_state(old, new, {})
        self.assertEqual(diff.verdict, "unchanged")
        self.assertEqual(diff.mapped, 0)

    def test_diff_applicable_when_every_live_anchor_mapped(self):
        self._annotations("a1")
        old = self._snapshot(include_payload=True)
        self._replace_bytes()
        new = self._snapshot(include_payload=True)
        new = diff_reading_state(
            old, new, {cfi: cfi for anchor in old.anchors for cfi in anchor.cfis}
        )
        self.assertEqual(new.verdict, "applicable")

    def test_diff_hold_on_unassessed_and_unmappable(self):
        self._annotations("a1", "mark")
        old = self._snapshot(include_payload=True)
        self._replace_bytes()
        new = self._snapshot(include_payload=True)
        start = "epubcfi(/6/4!/4/2:0)"
        end = "epubcfi(/6/4!/4/2:100)"
        diff = diff_reading_state(old, new, {start: start, end: end})
        self.assertEqual(diff.verdict, "hold_required")
        self.assertEqual(diff.unassessed, 1)  # the bookmark pos
        self.assertEqual(diff.mapped, 2)
        diff = diff_reading_state(old, new, {start: None, end: end})
        self.assertEqual(diff.unmappable, 1)
        self.assertIn("unmappable", diff.holds[0])

    def test_last_read_counts_as_live_position(self):
        self._last_read(("alice", "kobo"))
        old = self._snapshot(include_payload=True)
        self._replace_bytes()
        new = self._snapshot(include_payload=True)
        diff = diff_reading_state(old, new, {})
        self.assertEqual(diff.verdict, "hold_required")
        self.assertEqual(diff.unassessed, 1)

    def test_diff_reports_orphans(self):
        self._annotations("a1")
        old = self._snapshot(include_payload=True)
        self._annotations("a2")
        self._replace_bytes()
        new = self._snapshot(include_payload=True)
        start = "epubcfi(/6/4!/4/2:0)"
        diff = diff_reading_state(
            old, new, {start: start, "epubcfi(/6/4!/4/2:100)": start}
        )
        self.assertEqual(diff.verdict, "applicable")
        self.assertEqual(diff.orphans, 2)  # the two unmapped end anchors

    def test_diff_requires_payloads(self):
        summary = self._snapshot()
        payload = self._snapshot(include_payload=True)
        with self.assertRaises(ValueError):
            diff_reading_state(summary, payload, {})
        with self.assertRaises(ValueError):
            diff_reading_state(payload, summary, {})

    def test_diff_rejects_mismatched_scope(self):
        old = self._snapshot(include_payload=True)
        other = self._snapshot(self.other, include_payload=True)
        with self.assertRaises(ValueError):
            diff_reading_state(old, other, {})

    def test_missing_table_is_not_an_empty_answer(self):
        self._run("DROP TABLE annotations")
        snap = self._snapshot(include_payload=True)
        (annotations, last_read, _storage, _dirtied) = snap.sources
        self.assertEqual(annotations.status, "table_missing")
        self.assertEqual(annotations.count, 0)
        self.assertEqual(last_read.status, "available")
        self.assertIsNotNone(snap.anchors)
        self.assertEqual(snap.anchors, ())

    def test_broken_table_is_unreadable_not_empty(self):
        self._run("DROP TABLE annotations")
        self._run("CREATE TABLE annotations (x)")
        snap = self._snapshot()
        (annotations, _lr, _st, _dt) = snap.sources
        self.assertEqual(annotations.status, "unreadable")
        self.assertIn("OperationalError", annotations.detail)

    def test_summary_counts_include_kinds(self):
        # A caller using the privacy-safe default must not read "no
        # highlights" out of a mode gap (review finding, 2026-12-27).
        self._annotations("a1", "mark", "dead")
        snap = self._snapshot()
        self.assertEqual(snap.counts["highlights"], 2)  # a1 live + dead tombstone
        self.assertEqual(snap.counts["bookmarks"], 1)
        self.assertEqual(snap.counts["annotations_live"], 2)
        self.assertEqual(snap.counts["annotations_tombstoned"], 1)
        self.assertEqual(snap.counts, self._snapshot(include_payload=True).counts)

    def test_broken_table_makes_impact_unknown(self):
        self._annotations("a1")
        self._run("DROP TABLE annotations")
        self._run("CREATE TABLE annotations (x)")
        impact = self._impact(self.book)
        self.assertEqual(impact.impact, "unknown")
        (annotations, _lr, _st, _dt) = impact.sources
        self.assertEqual(annotations.status, "unreadable")

    def test_missing_dirtied_table_is_recorded(self):
        self._run("DROP TABLE annotations_dirtied")
        snap = self._snapshot()
        names = {source.source: source for source in snap.sources}
        self.assertEqual(names["annotations_dirtied"].status, "table_missing")
        self.assertFalse(snap.annotations_dirty)

    def test_book_storage_and_dirty_flag(self):
        self._insert(
            "INSERT INTO book_storage (book, format, user_type, user, timestamp,"
            " data) VALUES (?, 'EPUB', 'local', 'viewer', 1.0, '{}')",
            [(self.book,)],
        )
        self._insert(
            "INSERT INTO annotations_dirtied (book) VALUES (?)", [(self.book,)]
        )
        snap = self._snapshot()
        self.assertEqual(snap.counts["book_storage"], 1)
        self.assertEqual(snap.counts["annotations_dirty"], 1)
        self.assertTrue(snap.annotations_dirty)

    def test_unknown_book_and_format_raise_with_names(self):
        with self.assertRaises(ValueError):
            self._snapshot(99999)
        with self.assertRaises(ValueError) as caught:
            self._snapshot(fmt="PDF")
        self.assertIn("EPUB", str(caught.exception))

    def test_absent_format_file_records_state(self):
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(self.book, "EPUB")
        os.unlink(stored)
        snap = self._snapshot()
        self.assertIsNone(snap.format_digest)
        self.assertEqual(snap.format_state, "absent")

    def test_replacement_impact_levels(self):
        impact = self._impact(self.book)
        self.assertEqual(impact.impact, "none")
        self.assertEqual(self._impact(self.other).impact, "none")
        self._annotations("dead")
        self.assertEqual(self._impact(self.book).impact, "recorded_state")
        self._annotations("a1")
        impact = self._impact(self.book)
        self.assertEqual(impact.impact, "live_positions")
        self.assertEqual(impact.counts["highlights"], 2)

    def test_impact_sees_last_read(self):
        self._last_read(("alice", "kobo"))
        self.assertEqual(self._impact(self.book).impact, "live_positions")

    def _impact(self, book):
        with CalibreDB(self.path) as db:
            return format_replacement_impact(db, book, "EPUB")

    def test_stale_bytes_detected_across_snapshot(self):
        self._annotations("a1")
        old = self._snapshot(include_payload=True)
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(self.book, "EPUB")
        with open(stored, "wb") as f:
            f.write(b"epub-bytes-alpha-replaced")
        new = self._snapshot(include_payload=True)
        self.assertNotEqual(old.format_digest, new.format_digest)
        mapping = {cfi: cfi for anchor in old.anchors for cfi in anchor.cfis}
        diff = diff_reading_state(old, new, mapping)
        self.assertEqual(diff.verdict, "applicable")


class TestReadingState360Regressions(TestReadingState):
    """Issue #360: the snapshot and diff hardening."""

    def test_snapshot_invalid_unicode(self):
        from dataclasses import replace

        snapshot = self._snapshot(include_payload=True)
        for field in ("annotations_payload", "last_read_payload"):
            with self.subTest(field=field):
                invalid = replace(snapshot, **{field: ({"text": "\ud800"},)})
                with self.assertRaises(ValueError) as caught:
                    snapshot_digest(invalid)
                self.assertNotIsInstance(caught.exception, UnicodeEncodeError)

    def test_a_linked_format_reports_unreadable_not_a_crash(self):
        stored = None
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(self.book, "EPUB")
        real = os.path.join(self.root, "real.epub")
        with open(real, "wb") as f:
            f.write(b"epub-bytes-alpha")
        os.unlink(stored)
        os.symlink(real, stored)
        snap = self._snapshot()
        self.assertEqual(snap.format_state, "unreadable")
        self.assertIsNone(snap.format_digest)
        self.assertIsNone(self._impact(self.book).format_digest)

    def test_a_bool_book_id_is_refused(self):
        with self.assertRaises(TypeError):
            self._snapshot(book=True)

    def test_lowercase_format_rows_are_counted(self):
        # On a NOCASE-less custom table, a lowercase row must count in
        # the SQL probes the way the row reader counts it (#360).
        self._insert(
            "INSERT INTO annotations (id, book, format, user_type, user,"
            " timestamp, annot_id, annot_type, annot_data)"
            " VALUES (?, ?, ?, 'local', 'viewer', 1.0, ?, 'bookmark', ?)",
            [(1, self.book, "epub", "a1", '{"pos": "epubcfi(/4/2)"}')],
        )
        snap = self._snapshot()
        self.assertEqual(snap.sources[0].status, "available")
        self.assertEqual(snap.sources[0].count, 1)
        self.assertEqual(snap.counts["annotations"], 1)

    def test_a_count_the_reader_cannot_see_reports_unreadable(self):
        # A partial schema: the count probe answers but the row reader
        # degrades to nothing, so "available" would report presence the
        # snapshot never observed (#360).
        self._annotations("a1")
        self._run("DROP TABLE annotations")
        self._run(
            "CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT)"  # no annot_id / annot_data columns
        )
        self._run(
            "INSERT INTO annotations (id, book, format) VALUES (1, ?, 'EPUB')",
            (self.book,),
        )
        snap = self._snapshot()
        self.assertEqual(snap.sources[0].status, "unreadable")
        self.assertEqual(self._impact(self.book).impact, "unknown")

    def test_diff_holds_on_unreadable_sources_even_with_equal_digests(self):
        import dataclasses
        from dataclasses import replace

        self._annotations("a1")
        old = self._snapshot(include_payload=True)
        # The new side can no longer read the annotations table at all:
        # coverage regressed, so the diff holds instead of grading
        # against a partial picture (#360).
        self._run("DROP TABLE annotations")
        new = self._snapshot(include_payload=True)
        self.assertEqual(new.sources[0].status, "table_missing")
        mapping = {cfi: cfi for anchor in old.anchors for cfi in anchor.cfis}
        diff = diff_reading_state(old, new, mapping)
        self.assertEqual(diff.verdict, "hold_required")
        self.assertTrue(any("coverage regressed" in h for h in diff.holds), diff.holds)
        # A directly unreadable source holds the same way.
        blanked = replace(
            new,
            sources=(
                dataclasses.replace(new.sources[0], status="unreadable", count=0),
                *new.sources[1:],
            ),
        )
        diff = diff_reading_state(old, blanked, mapping)
        self.assertEqual(diff.verdict, "hold_required")
        self.assertTrue(any("unreadable source" in h for h in diff.holds))

    def test_diff_refuses_empty_uuid_snapshots(self):
        from dataclasses import replace

        self._annotations("a1")
        old = self._snapshot(include_payload=True)
        blank = replace(old, book_uuid="")
        with self.assertRaises(ValueError):
            diff_reading_state(blank, old, {})

    def test_diff_refuses_malformed_mapping_values(self):
        from dataclasses import replace

        self._annotations("a1")
        old = self._snapshot(include_payload=True)
        new = replace(old)  # same digests: the fast path must validate too
        for bad in (123, "", True):
            with self.assertRaises(ValueError):
                diff_reading_state(old, new, {"epubcfi(/4/2)": bad})


if __name__ == "__main__":
    unittest.main()
