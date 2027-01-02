"""Canonical annotation observations (issue #310)."""

import hashlib
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from unittest import mock

from cquarry.db import CalibreDB
from cquarry.observations import (
    compare_observations,
    observe_annotations,
    to_web_annotation,
)
from cquarry.write import WritableCalibreDB, create_library

_HL_A = (
    '{"type": "highlight", "highlighted_text": "quoted words",'
    ' "notes": "first note", "style": {"kind": "color", "which": "yellow"},'
    ' "start_cfi": "epubcfi(/6/4!/4/2:0)", "end_cfi": "epubcfi(/6/4!/4/2:100)"}'
)
_HL_B = (
    '{"type": "highlight", "highlighted_text": "quoted words",'
    ' "notes": "second note", "start_cfi": "epubcfi(/6/8!/4/2:0)",'
    ' "end_cfi": "epubcfi(/6/8!/4/2:100)"}'
)
_MARK = '{"type": "bookmark", "title": "Mark", "pos": "epubcfi(/4/2:12)"}'
_REMOVED = (
    '{"type": "highlight", "removed": true, "highlighted_text": "gone",'
    ' "start_cfi": "epubcfi(/6/4!/4/2:0)"}'
)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


class TestObservations(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(self.root, "lib"))
        self.book = self._book("Alpha", b"epub-bytes-alpha")
        self.uuid = self._uuid(self.book)

    def _book(self, title, data, fmt="EPUB"):
        source = os.path.join(self.root, f"{title}.{fmt.lower()}")
        with open(source, "wb") as f:
            f.write(data)
        with WritableCalibreDB(self.path) as wdb:
            return wdb.add_book(title, ["A"], formats=[source])

    def _uuid(self, book):
        with CalibreDB(self.path) as db:
            return db.get_book(book)["uuid"]

    def _insert(self, sql, rows):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany(sql, rows)

    def _run(self, sql, params=()):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(sql, params)

    def _annot(self, rows):
        self._insert(
            "INSERT INTO annotations (book, format, user_type, user, timestamp,"
            " annot_id, annot_type, annot_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    def _observe(self, **kwargs):
        with CalibreDB(self.path) as db:
            return observe_annotations(db, **kwargs)

    def _key(self, observation):
        return observation.identity.key

    def test_duplicate_quote_stays_two_observations(self):
        # Same highlighted words in different chapters: the text does not
        # merge them, the native ids keep them apart (#310).
        self._annot(
            [
                (self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A),
                (self.book, "EPUB", "local", "viewer", 2.0, "a2", "highlight", _HL_B),
            ]
        )
        observed = self._observe()
        self.assertEqual(len(observed.observations), 2)
        self.assertEqual(
            {o.identity.native_id for o in observed.observations}, {"a1", "a2"}
        )

    def test_same_annot_id_different_users_stay_separate(self):
        self._annot(
            [
                (self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A),
                (self.book, "EPUB", "web", "tablet", 2.0, "a1", "highlight", _HL_B),
            ]
        )
        observed = self._observe(include_text=True)
        self.assertEqual(len(observed.observations), 2)
        keys = {self._key(o) for o in observed.observations}
        self.assertEqual(len(keys), 2)
        scopes = {
            (o.identity.user_type, o.identity.user) for o in observed.observations
        }
        self.assertEqual(scopes, {("local", "viewer"), ("web", "tablet")})

    def test_changed_note_and_style_are_named(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        before = self._observe(include_text=True)
        self._run(
            "UPDATE annotations SET annot_data = ? WHERE annot_id = 'a1'",
            (
                _HL_A.replace('"first note"', '"edited note"').replace(
                    '"yellow"', '"pink"'
                ),
            ),
        )
        after = self._observe(include_text=True)
        diff = compare_observations(before, after)
        self.assertEqual(len(diff.changed), 1)
        self.assertIn("note", diff.changed[0].kinds)
        self.assertIn("style", diff.changed[0].kinds)

    def test_tombstone_is_removal_on_complete_snapshots(self):
        self._annot(
            [
                (self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A),
                (self.book, "EPUB", "local", "viewer", 2.0, "a2", "highlight", _HL_B),
            ]
        )
        before = self._observe()
        self._run("DELETE FROM annotations WHERE annot_id = 'a2'")
        after_full = self._observe()
        diff = compare_observations(before, after_full)
        self.assertEqual(len(diff.removed), 1)
        self.assertEqual(diff.removed[0].identity.native_id, "a2")
        self.assertEqual(diff.removed_partial, ())

    def test_absence_on_a_partial_snapshot_is_not_deletion(self):
        self._annot(
            [
                (self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A),
                (self.book, "EPUB", "local", "viewer", 2.0, "a2", "highlight", _HL_B),
            ]
        )
        before = self._observe()
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP TABLE annotations")
        after = self._observe()
        self.assertFalse(after.complete)
        diff = compare_observations(before, after)
        self.assertEqual(len(diff.removed_partial), 2)
        self.assertEqual(diff.removed, ())

    def test_tombstoned_row_observed_as_tombstone(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "dead", "highlight", _REMOVED)]
        )
        observed = self._observe()
        (record,) = observed.observations
        self.assertTrue(record.tombstone)
        self.assertFalse(record.identity.native_id == "")

    def test_unknown_time_recorded_as_known(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    "not-a-time",
                    "a1",
                    "highlight",
                    _HL_A,
                )
            ]
        )
        observed = self._observe()
        (record,) = observed.observations
        self.assertEqual(record.created, "not-a-time")

    def test_wrong_edition_changes_the_digest_not_the_identity(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        before = self._observe()
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(self.book, "EPUB")
        with open(stored, "wb") as f:
            f.write(b"epub-bytes-alpha-second-edition")
        after = self._observe()
        diff = compare_observations(before, after)
        self.assertEqual(diff.changed, ())
        self.assertEqual(len(diff.digest_changed), 1)
        _key, old_digest, new_digest = diff.digest_changed[0]
        self.assertNotEqual(old_digest, new_digest)
        self.assertIsNotNone(new_digest)

    def test_malformed_payload_preserved_as_unknown_field(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "raw",
                    "highlight",
                    "not-json",
                )
            ]
        )
        observed = self._observe()
        (record,) = observed.observations
        self.assertEqual(record.kind, "highlight")
        # Privacy default: presence and size, never the raw text (#310).
        # The size is the JSON-serialized form's length.
        self.assertEqual(record.unknown_fields, (("annot_data", "<opaque: 10 chars>"),))
        full = self._observe(include_text=True)
        (record,) = full.observations
        # The text mode carries the JSON-serialized value.
        self.assertEqual(record.unknown_fields, (("annot_data", '"not-json"'),))

    def test_unknown_book_ids_raise(self):
        with self.assertRaises(ValueError):
            self._observe(book_ids=[424242])

    def test_unknown_fields_carry_opaque_values(self):
        payload = (
            '{"type": "highlight", "highlighted_text": "words",'
            ' "vendor_color": "#123456", "start_cfi": "epubcfi(/6/4:0)"}'
        )
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", payload)]
        )
        observed = self._observe()
        (record,) = observed.observations
        self.assertEqual(
            record.unknown_fields, (("vendor_color", "<opaque: 9 chars>"),)
        )

    def test_privacy_default_excludes_text(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        default = self._observe()
        (record,) = default.observations
        self.assertIsNone(record.excerpt)
        self.assertIsNone(record.note)  # note text is payload too
        self.assertEqual(record.locator[0], "epubcfi(/6/4!/4/2:0)")
        full = self._observe(include_text=True)
        (record,) = full.observations
        self.assertEqual(record.excerpt.text, "quoted words")
        self.assertEqual(
            record.excerpt.witness_digest,
            hashlib.sha256(b"quoted words").hexdigest(),
        )
        self.assertEqual(record.note, "first note")

    def test_complete_and_coverage(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        self.assertTrue(self._observe().complete)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP TABLE annotations")
        observed = self._observe()
        self.assertFalse(observed.complete)
        self.assertEqual(observed.coverage[0].status, "table_missing")
        self.assertEqual(observed.observations, ())

    def test_to_web_annotation_maps_only_proven_semantics(self):
        self._annot(
            [
                (self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A),
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    2.0,
                    "zap",
                    "vendor-thing",
                    '{"vendor_kind": "custom"}',
                ),
            ]
        )
        observed = self._observe(include_text=True)
        by_id = {o.identity.native_id: o for o in observed.observations}
        anno = to_web_annotation(by_id["a1"])
        self.assertEqual(anno["type"], "Annotation")
        self.assertEqual(anno["motivation"], "highlighting")
        self.assertEqual(anno["body"]["value"], "quoted words")
        self.assertIn("cfi", anno["target"]["sourceLocator"])
        self.assertNotIn("selector", anno["target"])
        zap = to_web_annotation(by_id["zap"])
        self.assertNotIn("motivation", zap)

    def test_corrupt_epoch_recorded_not_crashing(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1e308,
                    "a1",
                    "highlight",
                    _HL_A,
                )
            ]
        )
        observed = self._observe()
        (record,) = observed.observations
        self.assertIn("e+308", record.created)

    def test_truncated_excerpt_witnesses_the_stored_text(self):
        long_text = "x" * 25000
        payload = (
            '{"type": "highlight", "highlighted_text": "' + long_text + '",'
            ' "start_cfi": "epubcfi(/6/4:0)"}'
        )
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", payload)]
        )
        observed = self._observe(include_text=True)
        (record,) = observed.observations
        self.assertEqual(record.excerpt.text, "x" * 20000)
        self.assertEqual(
            record.excerpt.witness_digest, hashlib.sha256(b"x" * 20000).hexdigest()
        )
        self.assertEqual(observed.text_truncated, 1)

    def test_excerpt_change_is_named_between_text_snapshots(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        before = self._observe(include_text=True)
        self._run(
            "UPDATE annotations SET annot_data = ? WHERE annot_id = 'a1'",
            (_HL_A.replace("quoted words", "rewritten words"),),
        )
        after = self._observe(include_text=True)
        diff = compare_observations(before, after)
        self.assertEqual(len(diff.changed), 1)
        self.assertIn("excerpt", diff.changed[0].kinds)

    def test_digest_changes_carry_their_identity(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        before = self._observe()
        with CalibreDB(self.path) as db:
            stored = db.get_format_path(self.book, "EPUB")
        with open(stored, "wb") as f:
            f.write(b"a different edition")
        after = self._observe()
        diff = compare_observations(before, after)
        ((key, _old, new_digest),) = diff.digest_changed
        # The reporting key carries the kind since #362: the same native
        # id on two annotation kinds must never collide.
        self.assertEqual(key, (*after.observations[0].identity.key, "highlight"))
        self.assertIsNotNone(new_digest)

    def test_digest_is_deterministic_for_the_same_records(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        observed = self._observe()
        other = replace(self._observe(), observed_at=observed.observed_at)
        self.assertEqual(observed.digest(), other.digest())


class TestObservations362Regressions(TestObservations):
    """Issue #362: identity keys, scope semantics, bounded records."""

    def test_the_same_native_id_across_kinds_does_not_collide(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "same-id",
                    "highlight",
                    (
                        '{"type": "highlight", "highlighted_text": "q",'
                        ' "start_cfi": "/4/2", "end_cfi": "/4/4"}'
                    ),
                ),
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    2.0,
                    "same-id",
                    "bookmark",
                    '{"type": "bookmark", "pos": "/4/6"}',
                ),
            ]
        )
        observed = self._observe(include_text=True)
        self.assertEqual(len(observed.observations), 2)
        before = observed
        # Editing the highlight's note changes exactly that record.
        self._run(
            "UPDATE annotations SET annot_data = ? WHERE annot_type = 'bookmark'",
            ('{"type": "bookmark", "pos": "/4/6", "notes": "new note"}',),
        )
        after = self._observe(include_text=True)
        diff = compare_observations(before, after)
        self.assertEqual(len(diff.changed), 1)
        change = diff.changed[0]
        self.assertEqual(change.kinds, ("note",))
        self.assertEqual(change.key[-1], "bookmark")  # the bookmark's key, not a merge

    def test_deleting_one_kind_is_a_removal_not_a_fabricated_change(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "same-id",
                    "highlight",
                    '{"type": "highlight", "start_cfi": "/4/2"}',
                ),
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    2.0,
                    "same-id",
                    "bookmark",
                    '{"type": "bookmark", "pos": "/4/6"}',
                ),
            ]
        )
        before = self._observe()
        self._run("DELETE FROM annotations WHERE annot_type = 'bookmark'")
        after = self._observe()
        diff = compare_observations(before, after)
        self.assertEqual(diff.changed, ())
        self.assertEqual(len(diff.removed), 1)
        self.assertEqual(diff.removed[0].kind, "bookmark")

    def test_cross_scope_compare_never_reports_deletions(self):
        other = self._book("Beta", b"epub-bytes-beta")
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "a1",
                    "bookmark",
                    '{"type": "bookmark", "pos": "/4/2"}',
                ),
                (
                    other,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "b2-id",
                    "bookmark",
                    '{"type": "bookmark", "pos": "/4/2"}',
                ),
            ]
        )
        before = self._observe()
        after = self._observe(book_ids=[self.book])
        diff = compare_observations(before, after)
        self.assertEqual(diff.removed, ())
        self.assertEqual(len(diff.removed_partial), 1)
        self.assertEqual(diff.removed_partial[0].identity.native_id, "b2-id")

    def test_bool_and_string_book_ids_are_refused(self):
        for bad in ([True], ["1"], [1.0]):
            with self.assertRaises(TypeError, msg=bad):
                self._observe(book_ids=bad)

    def test_partial_schema_reports_unreadable_never_complete(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "a1",
                    "bookmark",
                    '{"type": "bookmark", "pos": "/4/2"}',
                )
            ]
        )
        self._run("DROP TABLE annotations")
        self._run(
            "CREATE TABLE annotations (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT)"
        )
        self._run(
            "INSERT INTO annotations (id, book, format) VALUES (1, ?, 'EPUB')",
            (self.book,),
        )
        observed = self._observe()
        self.assertEqual(observed.coverage[0].status, "unreadable")
        self.assertFalse(observed.complete)

    def test_oversized_notes_are_bounded_and_counted(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "a1",
                    "bookmark",
                    '{"type": "bookmark", "pos": "/4/2", "notes": "'
                    + "n" * 30000
                    + '"}',
                )
            ]
        )
        observed = self._observe(include_text=True)
        self.assertEqual(len(observed.observations[0].note), 20000)
        self.assertEqual(observed.text_truncated, 1)
        self.assertFalse(observed.complete)

    def test_excerpt_presence_changes(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        full = self._observe(include_text=True)
        metadata = self._observe()
        self._run(
            "UPDATE annotations SET annot_data = ? WHERE annot_id = 'a1'",
            (_HL_A.replace('"highlighted_text": "quoted words",', ""),),
        )
        missing = self._observe(include_text=True)
        for before, after in ((full, missing), (missing, full)):
            (change,) = compare_observations(before, after).changed
            self.assertEqual(change.kinds, ("excerpt",))
        (change,) = compare_observations(metadata, full).changed
        self.assertEqual(change.kinds, ("capture_scope",))

    def test_capture_scope_difference_is_not_a_note_edit(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "a1",
                    "bookmark",
                    '{"type": "bookmark", "pos": "/4/2", "notes": "authored"}',
                )
            ]
        )
        before = self._observe()  # metadata-only
        after = self._observe(include_text=True)
        diff = compare_observations(before, after)
        self.assertEqual(len(diff.changed), 1)
        self.assertEqual(diff.changed[0].kinds, ("capture_scope",))


class TestObservations385Regressions(TestObservations):
    """Issue #385: generator scopes, recorded capture shape, and honest
    diff classification."""

    def test_generator_book_ids_answer_the_same_scope_as_a_list(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        from_list = self._observe(book_ids=[self.book])
        from_generator = self._observe(book_ids=(b for b in [self.book]))
        # A generator exhausted itself in the validation loop and
        # silently answered scope=() with no observations (#385).
        self.assertEqual(from_generator.scope, from_list.scope)
        self.assertEqual(len(from_generator.observations), len(from_list.observations))

    def test_user_filtered_after_set_is_removed_partial_not_removed(self):
        self._annot(
            [
                (self.book, "EPUB", "local", "alice", 1.0, "a1", "highlight", _HL_A),
                (self.book, "EPUB", "local", "bob", 1.0, "b1", "highlight", _HL_B),
            ]
        )
        before = self._observe(include_text=True)
        after = self._observe(user="alice", include_text=True)
        diff = compare_observations(before, after)
        # Both sets are complete over their own capture; bob's row is
        # absent because of the filter, not deleted (#385).
        self.assertTrue(after.complete)
        self.assertEqual(len(diff.removed), 0)
        self.assertEqual(len(diff.removed_partial), 1)
        self.assertEqual(diff.removed_partial[0].identity.native_id, "b1")

    def test_cleared_last_note_between_text_snapshots_reports_note(self):
        self._annot(
            [(self.book, "EPUB", "local", "viewer", 1.0, "a1", "highlight", _HL_A)]
        )
        before = self._observe(include_text=True)
        cleared = (
            '{"type": "highlight", "highlighted_text": "quoted words", '
            '"style": {"kind": "color", "which": "yellow"}, '
            '"start_cfi": "epubcfi(/6/4!/4/2:0)", '
            '"end_cfi": "epubcfi(/6/4!/4/2:100)"}'
        )
        self._run(
            "UPDATE annotations SET annot_data = ? WHERE annot_id = 'a1'",
            (cleared,),
        )
        after = self._observe(include_text=True)
        diff = compare_observations(before, after)
        self.assertEqual(len(diff.changed), 1)
        self.assertEqual(diff.changed[0].kinds, ("note",))

    def test_empty_type_string_counts_truncation(self):
        long_text = "x" * 25000
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "a1",
                    "highlight",
                    f'{{"type": "", "highlighted_text": "{long_text}"}}',
                )
            ]
        )
        observed = self._observe(include_text=True)
        # The empty "" type used to dodge the truncation count while
        # _observation still captured and cut the text (#385).
        self.assertEqual(observed.text_truncated, 1)
        self.assertFalse(observed.complete)
        self.assertEqual(len(observed.observations[0].excerpt.text), 20000)

    def test_capture_shape_is_recorded_on_the_set(self):
        plain = self._observe()
        filtered = self._observe(user="alice", user_type="local")
        with_text = self._observe(include_text=True)
        self.assertFalse(plain.include_text)
        self.assertTrue(with_text.include_text)
        self.assertIsNone(plain.user)
        self.assertEqual(filtered.user, "alice")
        self.assertEqual(filtered.user_type, "local")
        recorded = with_text.to_dict()
        self.assertEqual(recorded["include_text"], True)
        self.assertEqual(recorded["user_type"], None)
        self.assertEqual(recorded["user"], None)
        # The recorded shape rides the digest: two sets differing only in
        # capture mode do not share a digest.
        self.assertNotEqual(plain.digest(), with_text.digest())


class TestObservations413Regressions(TestObservations):
    """Issue #413: a lone surrogate in stored annot_data surfaces as the
    contract error, never a raw UnicodeEncodeError."""

    _SURROGATE = (
        '{"type": "highlight", "highlighted_text": "bad \\ud800 text",'
        ' "notes": "", "style": {"kind": "color", "which": "yellow"},'
        ' "start_cfi": "epubcfi(/6/4!/4/2:0)", "end_cfi": "epubcfi(/6/4!/4/2:100)"}'
    )
    _SURROGATE_NOTE = (
        '{"type": "highlight", "highlighted_text": "clean words",'
        ' "notes": "bad \\ud800 note", "style": {"kind": "color", "which": "yellow"},'
        ' "start_cfi": "epubcfi(/6/4!/4/2:0)", "end_cfi": "epubcfi(/6/4!/4/2:100)"}'
    )
    _SURROGATE_LOCATOR = '{"type": "bookmark", "pos": "epubcfi(/6/4!/4/2:\\ud800)"}'

    def test_surrogate_text_raises_the_contract_error_not_the_codec(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "a1",
                    "highlight",
                    self._SURROGATE,
                )
            ]
        )
        with self.assertRaises(ValueError) as caught:
            self._observe(include_text=True)
        self.assertIn("UTF-8", str(caught.exception))
        self.assertNotIsInstance(caught.exception, UnicodeEncodeError)

    def test_surrogate_note_raises_the_contract_error_not_the_codec(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "a1",
                    "highlight",
                    self._SURROGATE_NOTE,
                )
            ]
        )
        with self.assertRaises(ValueError) as caught:
            self._observe(include_text=True)
        self.assertIn("UTF-8", str(caught.exception))
        self.assertNotIsInstance(caught.exception, UnicodeEncodeError)

    def test_surrogate_digest_raises_the_contract_error(self):
        self._annot(
            [
                (
                    self.book,
                    "EPUB",
                    "local",
                    "viewer",
                    1.0,
                    "a1",
                    "bookmark",
                    self._SURROGATE_LOCATOR,
                )
            ]
        )
        observed = self._observe()
        with self.assertRaises(ValueError):
            observed.digest()


class TestObservationReads(unittest.TestCase):
    """Issue #592: a scoped read touches only the selected books."""

    _book = TestObservations._book
    _uuid = TestObservations._uuid
    _insert = TestObservations._insert
    _annot = TestObservations._annot
    _observe = TestObservations._observe

    def setUp(self):
        TestObservations.setUp(self)
        self._annot([(self.book, "EPUB", "local", "v", 1.0, "a", "highlight", _HL_A)])

    def _facts(self, found):
        return found.scope, found.coverage, found.observations

    def test_a_cold_scope_reads_only_its_books(self):
        for number in range(12):
            self._book(f"Filler {number}", b"filler %d" % number)
        with CalibreDB(self.path) as db:
            queries = []
            db.conn.set_trace_callback(queries.append)
            cold = observe_annotations(db, book_ids=[self.book])
            db.conn.set_trace_callback(None)
            self.assertIsNone(db._books_cache)
            self.assertIsNone(db._format_rows_cache)
            db.get_all_books()
            with mock.patch.object(db, "format_hash", side_effect=AssertionError):
                warm = observe_annotations(db, book_ids=[self.book])
        self.assertEqual(self._facts(cold), self._facts(warm))
        self.assertEqual(
            cold.observations[0].identity.representation_digest,
            _sha(b"epub-bytes-alpha"),
        )
        self.assertFalse([q for q in queries if q.endswith("FROM books b")])
        with self.assertRaisesRegex(ValueError, "no book with id 99"):
            self._observe(book_ids=[99, self.book])

    def test_a_whole_library_reads_its_formats_in_bulk(self):
        second = self._book("Beta", b"epub-bytes-beta")
        self._annot([(second, "epub", "local", "v", 1.0, "b", "highlight", _HL_B)])
        gone = self._book("Gone", b"gone")
        self._annot([(gone, "EPUB", "local", "v", 1.0, "c", "highlight", _HL_B)])
        with CalibreDB(self.path) as db:
            os.unlink(db.get_format_path(gone, "EPUB"))
            with mock.patch.object(db, "format_hash", side_effect=AssertionError):
                found = observe_annotations(db)
        self.assertEqual(
            {
                o.identity.native_id: o.identity.representation_digest
                for o in found.observations
            },
            {"a": _sha(b"epub-bytes-alpha"), "b": _sha(b"epub-bytes-beta"), "c": None},
        )


if __name__ == "__main__":
    unittest.main()
