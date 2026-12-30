"""cquarry.writenotes tests (issue #157).

Two tiers. The plan / snapshot / verify stdlib tier always runs, against a
synthetic notes.db whose plain schema (no FTS triggers) lets the fake
dispatchers mutate it with stdlib sqlite -- the fake dispatcher stands in
for the calibre-debug runner exactly where the real one would act. The
live-seam tier drives the REAL calibre-debug against a scratch library
seeded through Calibre itself (so the FTS triggers stay consistent) and
skips wherever calibre-debug is absent -- CI runs the stdlib tier only.

No test in this file ever touches a real library."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB, create_library
from cquarry.writenotes import (
    ApplyResult,
    CalibreUnavailable,
    GcResources,
    NotesDispatchError,
    NotesPlanError,
    NotesSnapshotError,
    NotesVerifyError,
    NotesWritePlan,
    NotesWriter,
    RenameColname,
    RepointNote,
    SetNote,
)


class _NotesFixture(unittest.TestCase):
    """Synthetic library: authors + tags + one normalized text custom
    column, a plain notes table (stdlib-writable), and a resources/ dir
    holding one referenced and one unreferenced file."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT,
                sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT,
                name TEXT, datatype TEXT, is_multiple BOOL NOT NULL DEFAULT 0,
                normalized BOOL NOT NULL DEFAULT 0, display TEXT DEFAULT '{}');
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT);
            INSERT INTO authors (id, name, sort) VALUES
                (1, 'Alpha Author', 'Author, Alpha'),
                (2, 'Beta Author', 'Author, Beta');
            INSERT INTO tags (id, name) VALUES (1, 'Probe'), (2, 'Other');
            INSERT INTO custom_columns VALUES
                (1, 'genre', 'Genre', 'text', 0, 1, '{}');
            """
        )
        conn.commit()
        conn.close()
        os.makedirs(os.path.join(self.temp_dir, ".calnotes", "resources", "ab"))
        self.notes_path = os.path.join(self.temp_dir, ".calnotes", "notes.db")
        nconn = sqlite3.connect(self.notes_path)
        nconn.executescript(
            """
            CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT,
                item INTEGER NOT NULL, colname TEXT NOT NULL COLLATE NOCASE,
                doc TEXT NOT NULL DEFAULT '',
                searchable_text TEXT NOT NULL DEFAULT '',
                ctime REAL DEFAULT 0, mtime REAL DEFAULT 0,
                UNIQUE(item, colname));
            CREATE TABLE resources (hash TEXT PRIMARY KEY NOT NULL,
                name TEXT NOT NULL);
            CREATE TABLE notes_resources_link (id INTEGER PRIMARY KEY,
                note INTEGER, resource TEXT);
            INSERT INTO resources VALUES
                ('xxh64:deadbeef', 'ref.png'),
                ('xxh64:cafebabe', 'junk.png');
            INSERT INTO notes_resources_link (note, resource) VALUES
                (1, 'xxh64:deadbeef');
            """
        )
        # Row 4 stores a decomposed (NFD) accent for the NFC test.
        nconn.execute(
            "INSERT INTO notes (item, colname, doc, searchable_text) VALUES "
            "(1, 'authors', '<p>alpha</p>', 'alpha'),"
            "(2, 'Authors', '<p>drift</p>', 'drift'),"
            "(3, 'tags', '<p>orphan</p>', 'orphan'),"
            "(1, 'tags', ?, 'nfd')",
            ("caf\u0065\u0301",),
        )
        nconn.commit()
        nconn.close()
        referenced = os.path.join(
            self.temp_dir, ".calnotes", "resources", "de", "xxh64-deadbeef"
        )
        os.makedirs(os.path.dirname(referenced))
        with open(referenced, "wb") as handle:
            handle.write(b"ref")
        unreferenced = os.path.join(
            self.temp_dir, ".calnotes", "resources", "ca", "xxh64-cafebabe"
        )
        os.makedirs(os.path.dirname(unreferenced))
        with open(unreferenced, "wb") as handle:
            handle.write(b"junk")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _reader(self) -> CalibreDB:
        return CalibreDB(self.db_path)

    def _writer(self, reader: CalibreDB) -> NotesWriter:
        # calibre_debug= keeps a truthy sentinel so the stdlib tier never
        # resolves the real binary; fake dispatchers replace _dispatch.
        return NotesWriter(reader, calibre_debug="cq-sentinel-calibre-debug")

    def _note_rows(self) -> list[tuple]:
        conn = sqlite3.connect(self.notes_path)
        try:
            return conn.execute(
                "SELECT item, colname, doc FROM notes ORDER BY id"
            ).fetchall()
        finally:
            conn.close()


class TestPlanNotes(_NotesFixture):
    def test_sqlite_failures_propagate_from_plan_queries(self):
        for query in ("notes", "resources"):
            for message in ("database is locked", "disk I/O error"):
                with (
                    self.subTest(query=query, message=message),
                    self._reader() as reader,
                ):
                    bad = Mock()
                    bad.execute.side_effect = sqlite3.OperationalError(message)
                    if query == "notes":
                        connections = [bad]
                    else:
                        connections = [Mock(), Mock(), bad]
                    if query == "resources":
                        connections[0].execute.return_value.fetchall.return_value = []
                    with (
                        patch(
                            "cquarry.writenotes._connect_notes_ro",
                            side_effect=connections,
                        ),
                        self.assertRaisesRegex(sqlite3.OperationalError, message),
                    ):
                        self._writer(reader).plan_notes(
                            gc_resources=query == "resources"
                        )
                    bad.close.assert_called_once()

    def test_sidecar_without_notes_tables_yields_empty_plan(self):
        with contextlib.closing(sqlite3.connect(self.notes_path)) as conn, conn:
            conn.executescript("DROP TABLE notes; DROP TABLE resources;")
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(gc_resources=True)
        self.assertEqual(plan.ops, ())

    def test_planner_refuses_linked_notes_paths(self):
        with self._reader() as reader:
            notes = Path(self.notes_path)
            for linked in (notes.parent, notes):
                with (
                    self.subTest(linked=linked),
                    patch.object(
                        Path,
                        "is_symlink",
                        autospec=True,
                        side_effect=lambda path, expected=linked: path == expected,
                    ),
                    patch("cquarry.writenotes.sqlite3.connect") as connect,
                    self.assertRaises(NotesSnapshotError),
                ):
                    self._writer(reader).plan_notes()
                connect.assert_not_called()

    def test_padded_names_are_used_in_drift_orphan_and_nfc_plans(self):
        with contextlib.closing(sqlite3.connect(self.notes_path)) as conn, conn:
            conn.execute(
                "UPDATE notes SET colname = ' authors ', doc = ? WHERE item = 2",
                ("cafe\u0301",),
            )
            conn.execute("UPDATE notes SET colname = ' tags ' WHERE item = 3")
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(
                normalize_colnames=True, nfc_normalize_docs=True
            )
        self.assertEqual(
            plan.drifted_colnames,
            (
                {"stored": " authors ", "canon": "authors", "items": 1},
                {"stored": " tags ", "canon": "tags", "items": 1},
            ),
        )
        self.assertEqual(plan.orphaned_notes, ({"colname": " tags ", "item": 3},))
        self.assertIn(SetNote("authors", 2, "caf\u00e9", True), plan.ops)

    def test_duplicate_repoint_sources_are_refused(self):
        directive = {"colname": "tags", "from_item": 3, "to_item": 1}
        with (
            self._reader() as reader,
            self.assertRaisesRegex(NotesPlanError, "Duplicate repoint source"),
        ):
            self._writer(reader).plan_notes(repoints=[directive, dict(directive)])

    def test_canon_set_and_drift_report(self):
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes()
        self.assertEqual(
            plan.drifted_colnames,
            ({"stored": "Authors", "canon": "authors", "items": 1},),
        )
        self.assertEqual(plan.ops, ())
        self.assertEqual(plan.orphaned_notes, ({"colname": "tags", "item": 3},))

    def test_normalize_emits_rename_with_affected_items(self):
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(normalize_colnames=True)
        self.assertEqual(len(plan.ops), 1)
        op = plan.ops[0]
        self.assertEqual((op.old, op.new, op.item_ids), ("Authors", "authors", (2,)))

    def test_directive_on_unknown_colname_lists_supported(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            with self.assertRaises(NotesPlanError) as caught:
                writer.plan_notes(
                    set_notes=[{"colname": "author", "item": 1, "doc": "<p>x</p>"}]
                )
        self.assertIn("supported colnames", str(caught.exception))
        self.assertIn("'authors'", str(caught.exception))

    def test_directive_on_missing_entity_lists_live(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            with self.assertRaises(NotesPlanError) as caught:
                writer.plan_notes(
                    set_notes=[{"colname": "authors", "item": 99, "doc": "<p>x</p>"}]
                )
        self.assertIn("live entities", str(caught.exception))
        self.assertIn("[1, 2]", str(caught.exception))

    def test_directive_type_validation(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            for directive in (
                {"colname": "authors", "item": "1", "doc": "<p>x</p>"},
                {"colname": "authors", "item": 1, "doc": None},
            ):
                with (
                    self.subTest(directive=directive),
                    self.assertRaises(NotesPlanError),
                ):
                    writer.plan_notes(set_notes=[directive])
            with self.assertRaises(NotesPlanError):
                writer.plan_notes(
                    repoints=[{"colname": "tags", "from_item": "3", "to_item": 2}]
                )

    def test_delete_directive_allows_orphan_item(self):
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(
                set_notes=[{"colname": "tags", "item": 3, "doc": ""}]
            )
        op = plan.ops[0]
        self.assertIsInstance(op, SetNote)
        self.assertEqual(
            (op.colname, op.item, op.doc, op.existed_before), ("tags", 3, "", True)
        )

    def test_repoint_validations(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            with self.assertRaises(NotesPlanError):  # source not an orphan
                writer.plan_notes(
                    repoints=[{"colname": "authors", "from_item": 1, "to_item": 2}]
                )
            with self.assertRaises(NotesPlanError):  # target not live
                writer.plan_notes(
                    repoints=[{"colname": "tags", "from_item": 3, "to_item": 99}]
                )
            with self.assertRaises(NotesPlanError):  # same item
                writer.plan_notes(
                    repoints=[{"colname": "tags", "from_item": 3, "to_item": 3}]
                )
            with self.assertRaises(NotesPlanError):  # no note on the source
                writer.plan_notes(
                    repoints=[{"colname": "tags", "from_item": 99, "to_item": 1}]
                )

    def test_repoint_resolves_target_display_value(self):
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(
                repoints=[{"colname": "tags", "from_item": 3, "to_item": 2}]
            )
        op = plan.ops[0]
        self.assertIsInstance(op, RepointNote)
        self.assertEqual(op.item_value, "Other")
        self.assertEqual(op.source_doc, "<p>orphan</p>")

    def test_nfc_rewrite_and_directive_override(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(nfc_normalize_docs=True)
            nfc_ops = [op for op in plan.ops if isinstance(op, SetNote)]
            self.assertEqual(len(nfc_ops), 1)
            self.assertEqual(nfc_ops[0].item, 1)
            self.assertEqual(nfc_ops[0].colname, "tags")
            self.assertEqual(nfc_ops[0].doc, "caf\u00e9")
            explicit = writer.plan_notes(
                nfc_normalize_docs=True,
                set_notes=[{"colname": "tags", "item": 1, "doc": "<p>fresh</p>"}],
            )
        set_ops = [op for op in explicit.ops if isinstance(op, SetNote)]
        self.assertEqual(len(set_ops), 1)
        self.assertEqual(set_ops[0].doc, "<p>fresh</p>")

    def test_nfc_rewrites_target_canon_and_skip_orphans(self):
        # The drifted 'Authors' row gets a non-NFC doc, and the orphan
        # tags note (item 3) gets one too: the NFC ops must target the
        # canon spelling (renames run first at dispatch and Calibre's
        # field tables raise KeyError on drifted spellings) and skip
        # the orphan (the entity-id lookup inside Calibre would raise).
        conn = sqlite3.connect(self.notes_path)
        try:
            conn.execute(
                "UPDATE notes SET doc = ? WHERE colname = 'Authors' COLLATE BINARY",
                ("caf\u0065\u0301 drift",),
            )
            conn.execute(
                "UPDATE notes SET doc = ? WHERE item = 3 AND colname = 'tags'",
                ("caf\u0065\u0301 orphan",),
            )
            conn.commit()
        finally:
            conn.close()
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(nfc_normalize_docs=True)
        nfc_ops = [op for op in plan.ops if isinstance(op, SetNote)]
        self.assertEqual(
            [(op.colname, op.item) for op in nfc_ops], [("authors", 2), ("tags", 1)]
        )
        self.assertTrue(all(op.doc == "caf\u00e9" + op.doc[4:] for op in nfc_ops))

    def test_multi_drift_renames_verify_against_nocase_writes(self):
        # Two drift spellings of one canon: rename_field's UPDATE
        # compares NOCASE, so the first rename rewrites BOTH spellings.
        # The verifier reads post-all-ops state, so each op's check must
        # hold there -- old spelling absent (binary) and the canon
        # spelling a superset of the plan-time expectation.
        mconn = sqlite3.connect(self.db_path)
        try:
            mconn.execute(
                "INSERT INTO authors (id, name, sort) VALUES "
                "(3, 'Gamma Author', 'Author, Gamma')"
            )
            mconn.commit()
        finally:
            mconn.close()
        conn = sqlite3.connect(self.notes_path)
        try:
            # NOCASE uniqueness forbids two spellings on one item; the
            # second drifted spelling lives on its own entity.
            conn.execute(
                "INSERT INTO notes (item, colname, doc, searchable_text) VALUES "
                "(3, 'AUTHORS', '<p>shouty</p>', 'shouty')"
            )
            conn.commit()
        finally:
            conn.close()
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(normalize_colnames=True)
        self.assertEqual(len(plan.ops), 2)
        # by_colname iterates sorted() (case-sensitive: uppercase first).
        self.assertEqual(
            [(op.old, op.new) for op in plan.ops],
            [("AUTHORS", "authors"), ("Authors", "authors")],
        )

    def test_library_path_with_uri_metacharacters_plans_cleanly(self):
        # '?' and '#' in the library path break hand-built file: URIs;
        # the planner and verifier go through helpers.db_uri_ro.
        fancy = os.path.join(self.temp_dir, "Books #2?drafts")
        os.makedirs(fancy)
        shutil.move(self.temp_dir + "/metadata.db", fancy + "/metadata.db")
        shutil.move(self.temp_dir + "/.calnotes", fancy + "/.calnotes")
        self.db_path = os.path.join(fancy, "metadata.db")
        self.notes_path = os.path.join(fancy, ".calnotes", "notes.db")
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(normalize_colnames=True)
        self.assertEqual(len(plan.ops), 1)

    def test_gc_detection_lists_only_unreferenced(self):
        # Calibre's GC scope: resources-table rows no note links. The
        # linked hash stays; the unlinked row is the op's target.
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(gc_resources=True)
        gc_ops = [op for op in plan.ops if isinstance(op, GcResources)]
        self.assertEqual(len(gc_ops), 1)
        self.assertEqual(gc_ops[0].unreferenced, ("xxh64:cafebabe",))

    def test_gc_on_missing_sidecar_is_an_honest_noop(self):
        shutil.rmtree(os.path.join(self.temp_dir, ".calnotes"))
        with self._reader() as reader:
            plan = self._writer(reader).plan_notes(gc_resources=True)
        self.assertEqual(plan.ops, ())

    def test_dry_run_previews_without_touching_anything(self):
        before = self._note_rows()
        notes_mtime = os.path.getmtime(self.notes_path)
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(
                normalize_colnames=True,
                nfc_normalize_docs=True,
                repoints=[{"colname": "tags", "from_item": 3, "to_item": 2}],
                gc_resources=True,
            )
            rows = writer.dry_run(plan)
        self.assertEqual(
            [row["kind"] for row in rows],
            [
                "rename_colname",
                "set_note",
                "repoint_note",
                "gc_resources",
            ],
        )
        self.assertEqual(rows[1]["effect"], "update")
        self.assertEqual(self._note_rows(), before)
        self.assertEqual(os.path.getmtime(self.notes_path), notes_mtime)
        self.assertFalse(
            os.path.exists(os.path.join(self.temp_dir, ".calnotes-snapshots"))
        )


class TestApplyStdlib(_NotesFixture):
    def _fake_dispatcher(self):
        """Build a dispatcher that applies the plan's effects with stdlib
        sqlite (the fixture has no FTS triggers) and answers runner-shaped
        result rows."""

        def dispatch(plan: NotesWritePlan):
            rows = []
            conn = sqlite3.connect(self.notes_path)
            try:
                for index, op in enumerate(plan.ops):
                    try:
                        detail = self._fake_apply_op(conn, op)
                        rows.append(
                            {
                                "index": index,
                                "kind": _kind(op),
                                "status": "ok",
                                **detail,
                            }
                        )
                    except Exception as exc:  # deliberate failure point
                        conn.rollback()
                        rows.append(
                            {
                                "index": index,
                                "kind": _kind(op),
                                "status": "error",
                                "error": str(exc),
                            }
                        )
                        raise NotesDispatchError(f"fake failure at op {index}") from exc
                conn.commit()
            finally:
                conn.close()
            return rows

        return dispatch

    def _fake_apply_op(self, conn: sqlite3.Connection, op) -> dict:
        if isinstance(op, RenameColname):
            conn.execute(
                "UPDATE notes SET colname = ? WHERE colname = ?", (op.new, op.old)
            )
            return {}
        if isinstance(op, SetNote):
            if op.doc == "":
                conn.execute(
                    "DELETE FROM notes WHERE colname = ? AND item = ?",
                    (op.colname, op.item),
                )
                return {"deleted": True}
            conn.execute(
                "INSERT INTO notes (item, colname, doc, searchable_text) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(item, colname) DO UPDATE SET doc = excluded.doc",
                (op.item, op.colname, op.doc, "fake"),
            )
            return {}
        if isinstance(op, RepointNote):
            occupied = conn.execute(
                "SELECT 1 FROM notes WHERE colname = ? AND item = ? LIMIT 1",
                (op.colname, op.to_item),
            ).fetchone()
            if occupied is not None:
                conn.execute(
                    "DELETE FROM notes WHERE colname = ? AND item = ?",
                    (op.colname, op.from_item),
                )
                return {"status": "retired_source"}
            conn.execute(
                "UPDATE notes SET item = ? WHERE colname = ? AND item = ?",
                (op.to_item, op.colname, op.from_item),
            )
            return {"status": "renamed"}
        if isinstance(op, GcResources):
            for resource_hash in op.unreferenced:
                conn.execute("DELETE FROM resources WHERE hash = ?", (resource_hash,))
                path = self._resource_file(resource_hash)
                if os.path.isfile(path):
                    os.unlink(path)
            return {}
        raise AssertionError(f"fake dispatcher got unknown op {op!r}")

    def _resource_file(self, resource_hash: str) -> str:
        algorithm, _, digest = resource_hash.partition(":")
        return os.path.join(
            self.temp_dir,
            ".calnotes",
            "resources",
            digest[:2],
            f"{algorithm}-{digest}",
        )

    def test_multi_drift_renames_verify_against_nocase_writes(self):
        # Two drift spellings of one canon: rename_field's UPDATE
        # compares NOCASE, so the first rename rewrites BOTH spellings.
        # The verifier reads post-all-ops state, so each op's check must
        # hold there -- old spelling absent (binary) and the canon
        # spelling a superset of the plan-time expectation.
        mconn = sqlite3.connect(self.db_path)
        try:
            mconn.execute(
                "INSERT INTO authors (id, name, sort) VALUES "
                "(3, 'Gamma Author', 'Author, Gamma')"
            )
            mconn.commit()
        finally:
            mconn.close()
        conn = sqlite3.connect(self.notes_path)
        try:
            # NOCASE uniqueness forbids two spellings on one item; the
            # second drifted spelling lives on its own entity.
            conn.execute(
                "INSERT INTO notes (item, colname, doc, searchable_text) VALUES "
                "(3, 'AUTHORS', '<p>shouty</p>', 'shouty')"
            )
            conn.commit()
        finally:
            conn.close()
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(normalize_colnames=True)
        self.assertEqual(len(plan.ops), 2)
        writer._dispatch = self._fake_dispatcher()
        result = writer.apply(plan)
        self.assertEqual(len(result.results), 2)
        spellings = {colname for _, colname, _ in self._note_rows()}
        self.assertNotIn("Authors", spellings)
        self.assertNotIn("AUTHORS", spellings)
        self.assertIn(("authors", 3), {(c.lower(), i) for i, c, _ in self._note_rows()})

    def test_rename_with_same_plan_set_note_verifies_as_superset(self):
        # A same-plan directive CREATING a row under the renamed colname
        # legitimately grows the canon row set after the rename; the
        # post-all-ops superset check must pass it (the old equality
        # check flagged correct writes and recommended restore()).
        mconn = sqlite3.connect(self.db_path)
        try:
            mconn.execute(
                "INSERT INTO authors (id, name, sort) VALUES "
                "(3, 'Gamma Author', 'Author, Gamma')"
            )
            mconn.commit()
        finally:
            mconn.close()
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(
                normalize_colnames=True,
                set_notes=[{"colname": "authors", "item": 3, "doc": "<p>new</p>"}],
            )
            writer._dispatch = self._fake_dispatcher()
            result = writer.apply(plan)
        self.assertEqual(result.results[0]["status"], "ok")
        self.assertIn(("authors", 3), {(c.lower(), i) for i, c, _ in self._note_rows()})

    def test_empty_plan_is_an_honest_noop(self):
        with self._reader() as reader:
            result = self._writer(reader).apply(NotesWritePlan(ops=()))
        self.assertEqual(result, ApplyResult(snapshot_dir=None, results=()))
        self.assertFalse(
            os.path.exists(os.path.join(self.temp_dir, ".calnotes-snapshots"))
        )

    def test_apply_without_calibre_fails_closed_before_snapshot(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            writer._calibre_debug = None
            plan = writer.plan_notes(normalize_colnames=True)
            with self.assertRaises(CalibreUnavailable):
                writer.apply(plan)
        self.assertFalse(
            os.path.exists(os.path.join(self.temp_dir, ".calnotes-snapshots"))
        )
        self.assertEqual(len(self._note_rows()), 4)

    def test_apply_success_verifies_readback(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(
                normalize_colnames=True,
                set_notes=[{"colname": "authors", "item": 1, "doc": "<p>v2</p>"}],
                repoints=[{"colname": "tags", "from_item": 3, "to_item": 2}],
                gc_resources=True,
            )
            writer._dispatch = self._fake_dispatcher()
            result = writer.apply(plan)
        self.assertTrue(os.path.isdir(result.snapshot_dir))
        # The repoint op's row carries the branch it took, like the runner.
        self.assertEqual(
            [row["status"] for row in result.results], ["ok", "ok", "renamed", "ok"]
        )
        rows = {(colname, item): doc for item, colname, doc in self._note_rows()}
        self.assertNotIn(("Authors", 2), rows)
        self.assertEqual(rows[("authors", 2)], "<p>drift</p>")
        self.assertEqual(rows[("authors", 1)], "<p>v2</p>")
        self.assertNotIn(("tags", 3), rows)  # moved onto the free target
        self.assertEqual(rows[("tags", 2)], "<p>orphan</p>")
        # The GC'd row's file goes with it (content-addressed path).
        self.assertFalse(
            os.path.isfile(
                os.path.join(
                    self.temp_dir, ".calnotes", "resources", "ca", "xxh64-cafebabe"
                )
            )
        )

    def test_dispatch_failure_restores_the_snapshot(self):
        original = self._note_rows()
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(
                normalize_colnames=True,
                set_notes=[{"colname": "authors", "item": 1, "doc": "<p>v2</p>"}],
            )

            def failing_dispatch(plan):
                conn = sqlite3.connect(self.notes_path)
                try:
                    # Apply the first op like the runner would, then die
                    # before the second: the snapshot must undo it.
                    conn.execute(
                        "UPDATE notes SET colname = 'authors' WHERE colname = 'Authors'"
                    )
                    conn.commit()
                finally:
                    conn.close()
                raise NotesDispatchError("calibre-debug runner exited 3")

            writer._dispatch = failing_dispatch
            with self.assertRaises(NotesDispatchError):
                writer.apply(plan)
        self.assertEqual(self._note_rows(), original)
        # The snapshot survives for manual inspection.
        snapshots = os.path.join(self.temp_dir, ".calnotes-snapshots")
        self.assertTrue(os.path.isdir(snapshots))
        self.assertTrue(os.listdir(snapshots))

    def test_subprocess_errors_restore_the_snapshot(self):
        original = self._note_rows()
        cases = (
            (PermissionError("cannot start"), "cannot start"),
            (OSError("runner unavailable"), "runner unavailable"),
            (subprocess.CompletedProcess([], 0, b"\xff", b""), "UTF-8"),
        )
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(normalize_colnames=True)

            for failure, message in cases:
                with self.subTest(message=message):

                    def fail(*args, failure=failure, **kwargs):
                        with sqlite3.connect(self.notes_path) as conn:
                            conn.execute("DELETE FROM notes")
                        conn.close()
                        if isinstance(failure, OSError):
                            raise failure
                        if kwargs.get("text"):
                            failure.stdout.decode("utf-8")
                        return failure

                    with (
                        patch("cquarry.writenotes.subprocess.run", side_effect=fail),
                        self.assertRaisesRegex(NotesDispatchError, message),
                    ):
                        writer.apply(plan)
                    self.assertEqual(self._note_rows(), original)

    def test_successful_apply_allows_non_utf8_diagnostics(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(normalize_colnames=True)
            dispatcher = self._fake_dispatcher()

            def run(*args, **kwargs):
                lines = "\n".join(json.dumps(row) for row in dispatcher(plan))
                return subprocess.CompletedProcess(
                    [], 0, lines.encode(), b"warning: \xff"
                )

            with patch("cquarry.writenotes.subprocess.run", side_effect=run):
                result = writer.apply(plan)
            self.assertEqual(result.results[0]["status"], "ok")
            self.assertIn((2, "authors", "<p>drift</p>"), self._note_rows())

    def test_dispatch_error_keeps_runner_error_and_stderr_warning(self):
        completed = subprocess.CompletedProcess(
            [],
            3,
            b'{"index":0,"status":"error","error":"Could not save the note"}\n',
            b"An unrelated Calibre warning\n",
        )

        def run(*args, **kwargs):
            if kwargs.get("text"):
                return subprocess.CompletedProcess(
                    [], 3, completed.stdout.decode(), completed.stderr.decode()
                )
            return completed

        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(normalize_colnames=True)
            with (
                patch("cquarry.writenotes.subprocess.run", side_effect=run),
                self.assertRaises(NotesDispatchError) as caught,
            ):
                writer.apply(plan)
        self.assertIn("Could not save the note", str(caught.exception))
        self.assertIn("An unrelated Calibre warning", str(caught.exception))

    def test_same_second_snapshots_and_restores_keep_distinct_paths(self):
        fixed = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
        with patch("cquarry.writenotes.datetime") as clock, self._reader() as reader:
            clock.now.return_value = fixed
            first = self._writer(reader)
            second = self._writer(reader)
            first._dispatch = second._dispatch = self._fake_dispatcher()
            plan = first.plan_notes(
                set_notes=[{"colname": "authors", "item": 1, "doc": "<p>v2</p>"}]
            )
            first_snapshot = first.apply(plan).snapshot_dir
            second_snapshot = second.apply(plan).snapshot_dir
            self.assertNotEqual(first_snapshot, second_snapshot)
            self.assertTrue(Path(first_snapshot, "notes.db").is_file())
            self.assertTrue(Path(second_snapshot, "notes.db").is_file())

            prior_aside = Path(self.temp_dir, ".calnotes.pre-restore-20261222T120000Z")
            prior_aside.mkdir()
            (prior_aside / "previous.txt").write_text("keep this", encoding="utf-8")
            first.restore(first_snapshot)
            second.restore(second_snapshot)
            self.assertEqual(
                (prior_aside / "previous.txt").read_text(encoding="utf-8"), "keep this"
            )
            self.assertEqual(
                list(Path(self.temp_dir).glob(".calnotes.pre-restore-*")),
                [
                    prior_aside,
                ],
            )

    def test_snapshot_and_restore_refuse_links_in_or_at_the_root_of_trees(self):
        calnotes = Path(self.notes_path).parent
        original = self._note_rows()
        with self._reader() as reader:
            writer = self._writer(reader)
            snapshot = Path(writer._make_snapshot())
            for tree in (calnotes, snapshot):
                with self.subTest(tree=tree):
                    # A harmless alias within the disposable sidecar still
                    # cannot be represented as a link in a notes backup.
                    link = tree / "alias"
                    link.symlink_to("notes.db")
                    with self.assertRaisesRegex(NotesSnapshotError, "Linked path"):
                        if tree == calnotes:
                            writer._make_snapshot()
                        else:
                            writer.restore(snapshot)
                    link.unlink()

            linked_snapshot = Path(self.temp_dir, "linked-snapshot")
            linked_snapshot.symlink_to(snapshot, target_is_directory=True)
            with self.assertRaisesRegex(NotesSnapshotError, "Linked path"):
                writer.restore(linked_snapshot)
            writer._snapshot_dir = linked_snapshot
            with self.assertRaisesRegex(NotesSnapshotError, "Linked path"):
                writer._make_snapshot()
            writer._snapshot_dir = snapshot.parent
            saved = calnotes.with_name("ordinary-sidecar")
            calnotes.rename(saved)
            calnotes.symlink_to(saved, target_is_directory=True)
            with self.assertRaisesRegex(NotesSnapshotError, "Linked path"):
                writer._make_snapshot()
            with self.assertRaisesRegex(NotesSnapshotError, "Linked path"):
                writer.restore(snapshot)
            calnotes.unlink()
            saved.rename(calnotes)
        self.assertEqual(self._note_rows(), original)

    def test_gc_refuses_a_malformed_resource_before_dispatch(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = NotesWritePlan(ops=(GcResources(unreferenced=("not-a-hash",)),))
            with (
                patch.object(writer, "_dispatch") as dispatch,
                self.assertRaisesRegex(NotesPlanError, "Invalid Calibre note resource"),
            ):
                writer.apply(plan)
            dispatch.assert_not_called()
            self.assertFalse(os.path.exists(writer._snapshot_dir))

    def test_runner_reports_a_malformed_plan(self):
        from cquarry import _writenotes_runner as runner

        path = os.path.join(self.temp_dir, "plan.json")
        for payload in (
            {"version": 1, "ops": "none", "library_path": "x"},
            [],
            {"version": 2},
        ):
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            stderr = io.StringIO()
            with (
                self.subTest(payload=payload),
                patch.object(sys, "argv", ["runner", "--plan", path]),
                contextlib.redirect_stderr(stderr),
                self.assertRaises(SystemExit) as caught,
            ):
                runner.main()
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("Bad plan: ", stderr.getvalue())

    def test_failed_restore_install_puts_the_previous_sidecar_back(self):
        original = self._note_rows()
        rename = Path.rename

        def fail_install(source, target):
            if source.name == "replacement":
                raise OSError("cannot install staged sidecar")
            return rename(source, target)

        with self._reader() as reader:
            writer = self._writer(reader)
            snapshot = writer._make_snapshot()
            with (
                patch.object(Path, "rename", fail_install),
                self.assertRaisesRegex(NotesSnapshotError, "cannot install"),
            ):
                writer.restore(snapshot)
        self.assertEqual(self._note_rows(), original)
        self.assertEqual(list(Path(self.temp_dir).glob(".calnotes.pre-restore-*")), [])

    def test_verify_mismatch_keeps_snapshot_and_reports(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(normalize_colnames=True)
            # The dispatcher lies: success rows, no effects.
            writer._dispatch = lambda plan: [
                {"index": 0, "kind": "rename_colname", "status": "ok"}
            ]
            with self.assertRaises(NotesVerifyError) as caught:
                writer.apply(plan)
        self.assertIn("snapshot is retained", str(caught.exception))
        self.assertIn("old spelling still present", str(caught.exception))
        self.assertEqual(len(self._note_rows()), 4)  # untouched, honestly

    def test_manual_restore_recovers_a_kept_snapshot(self):
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(normalize_colnames=True)
            writer._dispatch = lambda plan: [
                {"index": 0, "kind": "rename_colname", "status": "ok"}
            ]
            with self.assertRaises(NotesVerifyError):
                writer.apply(plan)
            # The caller saw the mismatch and restores by hand.
            snapshot = os.listdir(os.path.join(self.temp_dir, ".calnotes-snapshots"))[0]
            conn = sqlite3.connect(self.notes_path)
            conn.execute("DELETE FROM notes")
            conn.commit()
            conn.close()
            writer.restore(os.path.join(self.temp_dir, ".calnotes-snapshots", snapshot))
        self.assertEqual(len(self._note_rows()), 4)

    def test_orphan_deletes_mark_the_payload_and_live_deletes_do_not(self):
        # Issue #206: the planner knows which empty-doc deletes target a
        # stored orphan; the flag rides the payload so the runner takes
        # the direct retirement path instead of Calibre's entity
        # resolution (which exits 3 on an orphan).
        with self._reader() as reader:
            writer = self._writer(reader)
            plan = writer.plan_notes(
                set_notes=[
                    {"colname": "tags", "item": 3, "doc": ""},
                    {"colname": "authors", "item": 1, "doc": ""},
                ]
            )
        by_colname = {op.colname: op for op in plan.ops if isinstance(op, SetNote)}
        self.assertTrue(by_colname["tags"].orphan)
        self.assertFalse(by_colname["authors"].orphan)
        payload = plan.to_payload(self.temp_dir)
        flags = {
            op["colname"]: op.get("orphan")
            for op in payload["ops"]
            if op["kind"] == "set_note"
        }
        self.assertTrue(flags["tags"])
        self.assertFalse(flags["authors"])

    def test_restore_refuses_backup_roots_and_incomplete_snapshots(self):
        # Issue #205: restore() used to accept any directory. Passing the
        # backup ROOT (which holds snapshot directories, not notes.db)
        # renamed the live sidecar aside, "restored" a directory that
        # cannot answer a note, and returned success. The validation must
        # fire BEFORE the live tree is displaced.
        with self._reader() as reader:
            writer = self._writer(reader)
            writer._make_snapshot()
            backup_root = os.path.join(self.temp_dir, ".calnotes-snapshots")
            self.assertTrue(os.path.isdir(backup_root))
            with self.assertRaises(NotesSnapshotError):
                writer.restore(backup_root)
            empty = os.path.join(self.temp_dir, "empty-snapshot")
            os.makedirs(empty)
            with self.assertRaises(NotesSnapshotError):
                writer.restore(empty)
        self.assertEqual(len(self._note_rows()), 4)
        self.assertTrue(os.path.isfile(self.notes_path))
        # The live sidecar never moved aside.
        self.assertEqual(
            [name for name in os.listdir(self.temp_dir) if ".pre-restore-" in name],
            [],
        )


def _kind(op) -> str:
    if isinstance(op, RenameColname):
        return "rename_colname"
    if isinstance(op, SetNote):
        return "set_note"
    if isinstance(op, RepointNote):
        return "repoint_note"
    return "gc_resources"


@unittest.skipUnless(
    shutil.which("calibre-debug"), "live-seam tier needs calibre-debug on PATH"
)
class TestWritenotesLiveSeam(unittest.TestCase):
    """The real dispatch path: scratch library, notes seeded through
    Calibre itself, plans applied through calibre-debug and verified by
    the same stdlib read-back the engine uses. Runs only where Calibre
    is installed (each runner invocation costs a Calibre startup)."""

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.mkdtemp(prefix="cq-writenotes-live-")
        cls.lib = os.path.join(cls.temp_dir, "lib")
        cls.db_path = os.path.join(cls.lib, "metadata.db")
        os.makedirs(cls.lib)
        for filename, title, authors, tags in (
            ("one.txt", "One", "Alpha One", "ProbeTag"),
            ("two.txt", "Two", "Beta Two", "OtherTag"),
        ):
            path = os.path.join(cls.temp_dir, filename)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(f"{title} content\n")
            subprocess.run(
                [
                    shutil.which("calibredb"),
                    "--with-library",
                    cls.lib,
                    "add",
                    "--title",
                    title,
                    "--authors",
                    authors,
                    "--tags",
                    tags,
                    path,
                ],
                check=True,
                capture_output=True,
                timeout=600,
            )
        cls.reader = CalibreDB(cls.db_path)
        cls.writer = NotesWriter(cls.reader)
        conn = cls.reader.conn
        cls.alpha_id = conn.execute(
            "SELECT id FROM authors WHERE name = 'Alpha One'"
        ).fetchone()[0]
        cls.beta_id = conn.execute(
            "SELECT id FROM authors WHERE name = 'Beta Two'"
        ).fetchone()[0]
        cls.tag1_id = conn.execute(
            "SELECT id FROM tags WHERE name = 'ProbeTag'"
        ).fetchone()[0]
        cls.tag2_id = conn.execute(
            "SELECT id FROM tags WHERE name = 'OtherTag'"
        ).fetchone()[0]
        seed = cls.writer.plan_notes(
            set_notes=[
                {
                    "colname": "authors",
                    "item": cls.alpha_id,
                    "doc": "<p>alpha seeded</p>",
                },
                {
                    "colname": "authors",
                    "item": cls.beta_id,
                    "doc": "<p>beta seeded</p>",
                },
                {
                    "colname": "tags",
                    "item": cls.tag1_id,
                    "doc": "<p>tag seeded</p>",
                },
            ]
        )
        cls.writer.apply(seed)
        notes = cls.reader.get_entity_notes()
        assert len(notes) == 3, f"seed failed: {notes}"

        # Attach one resource to each author note through Calibre itself
        # (add_notes_resource is outside the four v1 ops): the doc-rewrite
        # and repoint tests below exercise the paths that can silently
        # destroy attachments or fail on the retire tuple shape.
        seeder = os.path.join(cls.temp_dir, "seed_resources.py")
        with open(seeder, "w", encoding="utf-8") as handle:
            handle.write(
                "import os\n"
                "from calibre.library import db\n"
                f"lib = {cls.lib!r}\n"
                "cache = db(lib).new_api\n"
                f"alpha, beta = {cls.alpha_id}, {cls.beta_id}\n"
                "for item, name in ((alpha, 'alpha.png'), (beta, 'beta.png')):\n"
                "    rhash = cache.add_notes_resource(b'png-bytes-' + str(item).encode(), name)\n"
                "    doc = cache.notes_for('authors', item)\n"
                "    cache.set_notes_for('authors', item, doc, resource_hashes=[rhash])\n"
                "    print(rhash)\n"
            )
        done = subprocess.run(
            [shutil.which("calibre-debug"), "-e", seeder],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,  # the return code is asserted below
        )
        assert done.returncode == 0, f"resource seed failed: {done.stderr[-400:]}"
        hashes = [line.strip() for line in done.stdout.splitlines() if ":" in line]
        assert len(hashes) == 2, f"resource seed printed {done.stdout!r}"
        cls.resource_hashes = hashes

    @classmethod
    def tearDownClass(cls):
        cls.reader.close()
        shutil.rmtree(cls.temp_dir, ignore_errors=True)

    def _live_notes(self) -> list[tuple]:
        path = os.path.join(self.lib, ".calnotes", "notes.db")
        conn = sqlite3.connect(path)
        try:
            return conn.execute(
                "SELECT item, colname, doc FROM notes ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

    def _orphan_entity(self, table: str, link_table: str, link_col: str, item_id: int):
        """Remove an entity row and its book link with stdlib sqlite.
        Calibre is not running; the next dispatch opens fresh state.
        This is what turns a seeded note into the orphan the repoint op
        consumes."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(f"DELETE FROM {link_table} WHERE {link_col} = ?", (item_id,))
            conn.execute(f"DELETE FROM {table} WHERE id = ?", (item_id,))
            conn.commit()
        finally:
            conn.close()

    def test_rename_roundtrip_through_real_fts(self):
        # Two applies: per-op verification reads post-dispatch state, so
        # a single roundtrip plan would measure op1's expectation
        # against op2's legitimate restore. Each direction gets its own
        # snapshot, dispatch, and read-back.
        there = NotesWritePlan(
            ops=(RenameColname("authors", "Authors", (self.alpha_id, self.beta_id)),)
        )
        self.writer.apply(there)
        self.assertEqual(
            {colname for _, colname, _ in self._live_notes() if colname != "tags"},
            {"Authors"},
        )
        back = NotesWritePlan(
            ops=(RenameColname("Authors", "authors", (self.alpha_id, self.beta_id)),)
        )
        self.writer.apply(back)
        self.assertEqual(
            sorted((colname, item) for item, colname, _ in self._live_notes()),
            sorted(
                [
                    ("authors", self.alpha_id),
                    ("authors", self.beta_id),
                    ("tags", self.tag1_id),
                ]
            ),
        )

    def _assert_resource_linked(self, colname: str, item_id: int, resource_hash: str):
        """The note's link row survives and the content-addressed file
        is on disk (Calibre deletes the file the moment the link is
        dropped, so this is the sensitive canary)."""
        algorithm, _, digest = resource_hash.partition(":")
        path = os.path.join(
            self.lib, ".calnotes", "resources", digest[:2], f"{algorithm}-{digest}"
        )
        conn = sqlite3.connect(os.path.join(self.lib, ".calnotes", "notes.db"))
        try:
            link = conn.execute(
                "SELECT 1 FROM notes_resources_link l "
                "JOIN notes n ON n.id = l.note "
                "WHERE n.colname = ? AND n.item = ? AND l.resource = ?",
                (colname, item_id, resource_hash),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(
            link, f"{resource_hash} unlinked from {colname}[{item_id}]"
        )
        self.assertTrue(os.path.isfile(path), f"{resource_hash} file missing")

    def test_set_update_delete_and_both_repoint_branches(self):
        # 1. update through the real searchable-text derivation
        update = self.writer.plan_notes(
            set_notes=[
                {
                    "colname": "authors",
                    "item": self.alpha_id,
                    "doc": "<p>alpha v2</p>",
                }
            ]
        )
        self.writer.apply(update)
        conn = sqlite3.connect(os.path.join(self.lib, ".calnotes", "notes.db"))
        try:
            row = conn.execute(
                "SELECT doc, searchable_text FROM notes WHERE colname='authors' "
                "AND item = ?",
                (self.alpha_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "<p>alpha v2</p>")
        self.assertIn("Alpha One", row[1])
        self.assertIn("alpha v2", row[1])
        # The rewrite must NOT drop the note's attachments: with the
        # runner default, Calibre treats absent resource_hashes as
        # "removed" (link row dropped, resource file hard-deleted).
        alpha_hash = self.resource_hashes[0]
        self._assert_resource_linked("authors", self.alpha_id, alpha_hash)

        # 2. orphan the beta author and tag1, then repoint both: the
        # authors branch hits the occupied target (retire) and the tags
        # branch hits a free target (rename).
        self._orphan_entity("authors", "books_authors_link", "author", self.beta_id)
        self._orphan_entity("tags", "books_tags_link", "tag", self.tag1_id)
        repoints = self.writer.plan_notes(
            repoints=[
                {
                    "colname": "authors",
                    "from_item": self.beta_id,
                    "to_item": self.alpha_id,
                },
                {"colname": "tags", "from_item": self.tag1_id, "to_item": self.tag2_id},
            ]
        )
        result = self.writer.apply(repoints)
        # The runner overwrites "ok" with the branch each repoint took.
        statuses = sorted(row["status"] for row in result.results)
        self.assertEqual(statuses, ["renamed", "retired_source"])
        rows = {(colname, item): doc for item, colname, doc in self._live_notes()}
        # Occupied branch: beta's note retired, alpha's doc untouched.
        self.assertNotIn(("authors", self.beta_id), rows)
        self.assertEqual(rows[("authors", self.alpha_id)], "<p>alpha v2</p>")
        # Free branch: tag1's note moved (doc follows) onto tag2.
        self.assertNotIn(("tags", self.tag1_id), rows)
        self.assertEqual(rows[("tags", self.tag2_id)], "<p>tag seeded</p>")

        # 3. empty-doc delete retires alpha's note through the public path
        delete = self.writer.plan_notes(
            set_notes=[{"colname": "authors", "item": self.alpha_id, "doc": ""}]
        )
        self.writer.apply(delete)
        rows = {(colname, item) for item, colname, _ in self._live_notes()}
        self.assertNotIn(("authors", self.alpha_id), rows)

    def test_orphan_delete_directive_retires_without_the_resolving_path(self):
        # Issue #206: an empty-doc delete for a stored orphan used to be
        # dispatched through Calibre's entity-resolving delete, which
        # exits 3 on the orphan's missing display value and got
        # compensated back. The orphan flag routes it through the direct
        # retirement path instead. The sacrifice entity is created HERE
        # so the class's shared seeded notes and live entities stay
        # intact for the other tests in alphabetical order.
        fodder = os.path.join(self.temp_dir, "fodder.txt")
        with open(fodder, "w", encoding="utf-8") as handle:
            handle.write("fodder content\n")
        subprocess.run(
            [
                shutil.which("calibredb"),
                "--with-library",
                self.lib,
                "add",
                "--title",
                "Fodder",
                "--authors",
                "Fodder Author",
                "--tags",
                "SacrificeTag",
                fodder,
            ],
            check=True,
            capture_output=True,
            timeout=600,
        )
        conn = sqlite3.connect(self.db_path)
        try:
            tag_id = conn.execute(
                "SELECT id FROM tags WHERE name = 'SacrificeTag'"
            ).fetchone()[0]
        finally:
            conn.close()
        seed = self.writer.plan_notes(
            set_notes=[{"colname": "tags", "item": tag_id, "doc": "<p>doomed</p>"}]
        )
        self.writer.apply(seed)
        self._orphan_entity("tags", "books_tags_link", "tag", tag_id)
        plan = self.writer.plan_notes(
            set_notes=[{"colname": "tags", "item": tag_id, "doc": ""}]
        )
        orphan_op = next(
            op for op in plan.ops if isinstance(op, SetNote) and op.doc == ""
        )
        self.assertTrue(orphan_op.orphan)
        self.writer.apply(plan)  # real dispatch; must not raise
        rows = {(colname, item) for item, colname, _ in self._live_notes()}
        # The orphan's note is gone; adjacent notes are untouched.
        self.assertNotIn(("tags", tag_id), rows)
        self.assertIn(("authors", self.beta_id), rows)

    def test_gc_removes_unreferenced_resource(self):
        # Calibre's GC scope: an unlinked resources-TABLE row. The file
        # goes too (a table row's file lives at the content address).
        resource_hash = "xxh64:cafebabe1234"
        junk = os.path.join(
            self.lib, ".calnotes", "resources", "ca", "xxh64-cafebabe1234"
        )
        os.makedirs(os.path.dirname(junk), exist_ok=True)
        with open(junk, "wb") as handle:
            handle.write(b"junk")
        conn = sqlite3.connect(os.path.join(self.lib, ".calnotes", "notes.db"))
        try:
            conn.execute(
                "INSERT INTO resources (hash, name) VALUES (?, 'junk.png')",
                (resource_hash,),
            )
            conn.commit()
        finally:
            conn.close()
        plan = self.writer.plan_notes(gc_resources=True)
        self.writer.apply(plan)
        self.assertFalse(os.path.isfile(junk))
        conn = sqlite3.connect(os.path.join(self.lib, ".calnotes", "notes.db"))
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT 1 FROM resources WHERE hash = ?", (resource_hash,)
                ).fetchone(),
                None,
            )
        finally:
            conn.close()

    def test_hand_built_plan_failure_restores(self):
        before = self._live_notes()
        plan = NotesWritePlan(
            ops=(
                SetNote("authors", 99999, "<p>x</p>", False),
                SetNote("tags", self.tag2_id, "<p>never applied</p>", False),
            )
        )
        with self.assertRaises(NotesDispatchError) as caught:
            self.writer.apply(plan)
        self.assertIn("99999", str(caught.exception))
        self.assertEqual(self._live_notes(), before)


class TestVerifyOpPlanAwareness(unittest.TestCase):
    """Issue #242: read-back verification reads POST-ALL-OPS state, so
    same-plan deletes/repoints legitimately remove items a rename moved,
    an image-only note derives an empty searchable_text, and bools or
    contradictory directives are refused at plan time."""

    def _memory_writer(self, rows):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE notes (item INTEGER, colname TEXT, doc TEXT,"
            " searchable_text TEXT)"
        )
        conn.execute("CREATE TABLE notes_searchable (id INTEGER PRIMARY KEY)")
        for item, colname, doc, searchable in rows:
            conn.execute(
                "INSERT INTO notes VALUES (?, ?, ?, ?)",
                (item, colname, doc, searchable),
            )
        writer = NotesWriter.__new__(NotesWriter)
        writer._db_path = ":memory:"
        return writer, conn

    def test_rename_expectation_subtracts_later_removals(self):
        from cquarry.writenotes import RenameColname, SetNote

        writer, conn = self._memory_writer(
            [(1, "authors", "<p>A</p>", "A"), (99, "authors", "<p>O</p>", "O")]
        )
        rename = RenameColname("Authors", "authors", [1, 99], [])
        delete = SetNote("authors", 99, "", True)
        ops = [rename, delete]
        # The delete ran after the rename, so item 99's absence is the
        # expected post-plan state; the old spelling must still be gone.
        self.assertEqual(writer._verify_op(rename, {"status": "ok"}, conn, ops, 0), [])

    def test_delete_then_repoint_landing_is_expected(self):
        from cquarry.writenotes import RepointNote, SetNote

        writer, conn = self._memory_writer([])
        delete = SetNote("authors", 7, "", False)
        repoint = RepointNote("authors", 9, 7, "Zed", "<p>Orphan</p>")
        ops = [delete, repoint]
        # Set ran first and the repoint lands on the same item: the row
        # exists afterward and that is the repoint branch's truth to
        # check, not a delete failure.
        self.assertEqual(writer._verify_op(delete, {"status": "ok"}, conn, ops, 0), [])

    def test_image_only_note_passes_and_text_note_still_fails(self):
        from cquarry.writenotes import SetNote

        doc = '<p><img src="calres://sha256/abc"/></p>'
        writer, conn = self._memory_writer([(1, "authors", doc, "")])
        op = SetNote("authors", 1, doc, True)
        self.assertEqual(writer._verify_op(op, {"status": "ok"}, conn, [op]), [])
        writer, conn = self._memory_writer([(1, "authors", "<p>Real</p>", "")])
        op = SetNote("authors", 1, "<p>Real</p>", True)
        self.assertEqual(
            writer._verify_op(op, {"status": "ok"}, conn, [op]),
            [
                "set_note authors[1]: searchable_text is empty (FTS derivation did not run)"
            ],
        )

    def test_legacy_set_note_verifies_without_searchable_column(self):
        from cquarry.writenotes import SetNote

        writer, conn = self._memory_writer([(1, "authors", "<p>Legacy</p>", "")])
        self.addCleanup(conn.close)
        conn.execute("ALTER TABLE notes DROP COLUMN searchable_text")
        op = SetNote("authors", 1, "<p>Legacy</p>", True)
        self.assertEqual(writer._verify_op(op, {"status": "ok"}, conn, [op]), [])

    def test_verify_ignores_boolean_runner_indices(self):
        from types import SimpleNamespace

        from cquarry.writenotes import SetNote

        writer, conn = self._memory_writer([(1, "authors", "<p>Legacy</p>", "Legacy")])
        plan = SimpleNamespace(ops=(SetNote("authors", 1, "<p>Legacy</p>", True),))
        with patch("cquarry.writenotes._connect_notes_ro", return_value=conn):
            mismatches = writer._verify(plan, [{"index": False, "status": "ok"}])
        self.assertEqual(len(mismatches), 1)
        self.assertIn("no success result", mismatches[0])

    def test_bool_ids_refused_at_plan_time(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        with WritableCalibreDB(os.path.join(lib, "metadata.db")) as wdb:
            book = wdb.add_book("B1", ["Alice"])
        with CalibreDB(os.path.join(lib, "metadata.db")) as db:
            writer = NotesWriter(db)
            with self.assertRaises(NotesPlanError):
                writer.plan_notes(
                    set_notes=[{"colname": "authors", "item": True, "doc": "<p>x</p>"}]
                )
            with self.assertRaises(NotesPlanError):
                writer.plan_notes(
                    repoints=[
                        {
                            "colname": "authors",
                            "from_item": True,
                            "to_item": book,
                        }
                    ]
                )


if __name__ == "__main__":
    unittest.main()
