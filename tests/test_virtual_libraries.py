"""Strict virtual-library changes and read-only membership evidence."""

import json
import tempfile
import unittest
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.virtual_libraries import (
    StaleVirtualLibraryPlan,
    VirtualLibraryDefinitions,
    VirtualLibraryError,
    VirtualLibraryLayout,
    analyze_membership,
    export_definitions,
    inspect_definitions,
)
from cquarry.write import WritableCalibreDB, create_library


class TestVirtualLibraries(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        create_library(self.temp.name)
        self.path = Path(self.temp.name) / "metadata.db"
        with WritableCalibreDB(self.path) as writer:
            self.a = writer.add_book("Alpha", ["Author"], tags=["History", "Shared"])
            self.b = writer.add_book("Beta", ["Other"], tags=["History"])
            self.c = writer.add_book("Gamma", ["Author"], tags=["Shared"])
            self.d = writer.add_book("Outside", ["Other"])
            writer.virtual_library_add("Báse Library", "tags:History")
            writer.virtual_library_add("Focus", 'vl:"Báse Library" and tags:Shared')
            writer.virtual_library_add("Shared", "tags:Shared")
            writer.virtual_library_add("Empty", "id:999")
            writer.saved_search_add("From focus", 'vl:"Focus"')
            writer.saved_search_add("Literal", 'title:"vl:Báse Library"')

    def test_read_view_inherits_instance_leash(self):
        from cquarry.virtual_libraries import _read_view

        with CalibreDB(self.path) as db:
            db.SNAPSHOT_LEASH = 0.125
            with _read_view(db) as view:
                self.assertEqual(view.SNAPSHOT_LEASH, 0.125)
                self.assertIs(view.conn, db.conn)
            self.assertFalse(db.conn.in_transaction)

    def test_rollup_unpipes_primary_author(self):
        with WritableCalibreDB(self.path) as writer, writer.conn:
            writer.conn.executemany(
                "UPDATE authors SET name = ? WHERE name = ?",
                [("Herbert| Frank", "Author"), ("Herbert, Frank", "Other")],
            )
        with CalibreDB(self.path) as db:
            result = analyze_membership(db, ["Báse Library"], include_rollups=True)
            self.assertEqual(result.wings[0].rollup.authors, (("Herbert, Frank", 2),))

    def test_graph_and_lexical_rename(self):
        with WritableCalibreDB(self.path) as writer:
            writer.saved_search_add(
                "Extra",
                '(VL:"Báse Library" or vl:"""Báse Library""") and title:"literal vl:Báse Library"',
            )
            writer.saved_search_add("Broken", "vl:Missing")
            plan = writer.plan_virtual_library_changes(
                rename={"BÁSE LIBRARY": 'New "é" (2)'}
            )
            self.assertEqual(
                {delta.name for delta in plan.membership}, {'New "é" (2)', "Focus"}
            )
            self.assertTrue(
                all(delta.before == delta.after for delta in plan.membership)
            )
            self.assertTrue(writer.apply_virtual_library_plan(plan))
        with CalibreDB(self.path) as db:
            statuses = {s.reference.name: s for s in inspect_definitions(db)}
            self.assertEqual(statuses["From focus"].transitive[0].name, "Focus")
            self.assertIn(
                "From focus", {r.name for r in statuses['New "é" (2)'].dependents}
            )
            self.assertEqual(statuses["Broken"].missing[0].name, "Missing")
            self.assertIn(
                'title:"literal vl:Báse Library"', db.get_saved_searches()["Extra"]
            )
            self.assertTrue(db.get_saved_searches()["Extra"].startswith('(VL:"New'))
            self.assertEqual(
                db.get_saved_searches()["Literal"], 'title:"vl:Báse Library"'
            )
            self.assertEqual(db.resolve_saved_search("From focus"), {self.a})

    def test_referenced_delete_refused_and_multi_delete_atomic(self):
        with WritableCalibreDB(self.path) as writer:
            with self.assertRaisesRegex(VirtualLibraryError, "Báse Library"):
                writer.plan_virtual_library_changes(delete=("Báse Library", "Empty"))
            with self.assertRaisesRegex(VirtualLibraryError, "From focus"):
                writer.plan_virtual_library_changes(delete=("Báse Library", "Focus"))
            writer.saved_search_delete("From focus")
            plan = writer.plan_virtual_library_changes(delete=("Báse Library", "Focus"))
            self.assertTrue(writer.apply_virtual_library_plan(plan))
        with CalibreDB(self.path) as db:
            self.assertEqual(set(db.get_virtual_libraries()), {"Shared", "Empty"})

    def test_grouped_operand_is_a_dependency_and_requires_explicit_resolution(self):
        with WritableCalibreDB(self.path) as writer:
            writer.set_preference("grouped_search_terms", {"mixed": ["vl", "title"]})
            writer.saved_search_add("Grouped", 'mixed:"Báse Library"')
            with self.assertRaisesRegex(VirtualLibraryError, "grouped search"):
                writer.plan_virtual_library_changes(rename={"Báse Library": "Updated"})
        with CalibreDB(self.path) as db:
            graph = {item.reference.name: item for item in inspect_definitions(db)}
            self.assertEqual(graph["Grouped"].direct[0].name, "Báse Library")

    def test_roundtrip_and_legacy_layout(self):
        with WritableCalibreDB(self.path) as writer:
            with writer._write_tx():
                writer._write_pref_json(
                    "virt_libs_order", ["Báse Library", "Unknown tab"]
                )
                writer._write_pref_json(
                    "virt_libs_hidden", ["Báse Library", "Unknown tab"]
                )
                writer._write_pref_json("virtual_lib_on_startup", "Báse Library")
                writer._write_pref_json("unrelated", {"custom": True})
            plan = writer.plan_virtual_library_changes(
                rename={"Báse Library": "bÁSE library"}
            )
            writer.apply_virtual_library_plan(plan)
            self.assertEqual(
                writer._read_pref_raw("virt_libs_order")[1],
                ["bÁSE library", "Unknown tab"],
            )
            self.assertEqual(
                writer._read_pref_raw("virt_libs_hidden")[1],
                ["bÁSE library", "Unknown tab"],
            )
            self.assertEqual(
                writer._read_pref_raw("virtual_lib_on_startup")[1], "bÁSE library"
            )
            self.assertEqual(writer._read_pref_raw("unrelated")[1], {"custom": True})
        with CalibreDB(self.path) as db:
            portable = export_definitions(db, include_layout=True)
            self.assertEqual(
                VirtualLibraryDefinitions.from_dict(
                    json.loads(json.dumps(portable.to_dict()))
                ),
                portable,
            )
            self.assertEqual(portable.layout.hidden, ("bÁSE library",))
            self.assertEqual(portable.layout.startup, "bÁSE library")
        with WritableCalibreDB(self.path) as writer:
            plan = writer.plan_virtual_library_changes(
                layout=VirtualLibraryLayout(order=("Shared",), hidden=(), startup="")
            )
            self.assertTrue(writer.apply_virtual_library_plan(plan))
            self.assertEqual(
                writer._read_pref_raw("virt_libs_order")[1],
                ["Shared", "bÁSE library", "Unknown tab"],
            )
            self.assertEqual(
                writer._read_pref_raw("virt_libs_hidden")[1], ["Unknown tab"]
            )
            self.assertEqual(writer._read_pref_raw("virtual_lib_on_startup")[1], "")

    def test_import_policy_schema_validation_and_cycles(self):
        with WritableCalibreDB(self.path) as writer:
            conflict = VirtualLibraryDefinitions((("shared", "tags:History"),))
            with self.assertRaisesRegex(VirtualLibraryError, "Conflicting"):
                writer.plan_virtual_library_changes(conflict)
            self.assertFalse(
                writer.apply_virtual_library_plan(
                    writer.plan_virtual_library_changes(conflict, conflict="keep")
                )
            )
            self.assertTrue(
                writer.apply_virtual_library_plan(
                    writer.plan_virtual_library_changes(conflict, conflict="overwrite")
                )
            )
            cycle = VirtualLibraryDefinitions((("One", "vl:Two"), ("Two", "vl:One")))
            with self.assertRaisesRegex(VirtualLibraryError, "Recursive"):
                writer.plan_virtual_library_changes(cycle)
            with self.assertRaisesRegex(VirtualLibraryError, "Duplicate"):
                VirtualLibraryDefinitions((("One", "id:1"), ("one", "id:2")))
            with self.assertRaisesRegex(VirtualLibraryError, "Unsupported"):
                VirtualLibraryDefinitions.from_dict(
                    {"schema_version": 2, "definitions": []}
                )
            with self.assertRaisesRegex(VirtualLibraryError, "From focus"):
                writer.plan_virtual_library_changes(
                    conflict, mode="replace", conflict="overwrite"
                )
            writer.saved_search_delete("From focus")
            plan = writer.plan_virtual_library_changes(
                conflict, mode="replace", conflict="overwrite"
            )
            writer.apply_virtual_library_plan(plan)
        with CalibreDB(self.path) as db:
            self.assertEqual(db.get_virtual_libraries(), {"Shared": "tags:History"})

    def test_stale_membership_and_transaction_rollback(self):
        with WritableCalibreDB(self.path) as writer:
            plan = writer.plan_virtual_library_changes(rename={"Focus": "New"})
            writer.add_tag(self.b, "Shared")
            with self.assertRaises(StaleVirtualLibraryPlan):
                writer.apply_virtual_library_plan(plan)
            with writer.batch():
                writer.conn.execute("DELETE FROM metadata_dirtied")
            plan = writer.plan_virtual_library_changes(rename={"Focus": "New"})
            with writer.dry_run() as (preview, diff):
                self.assertTrue(preview.apply_virtual_library_plan(plan))
            self.assertEqual(
                set(diff.preferences), {"virtual_libraries", "saved_searches"}
            )
            self.assertFalse(diff.books or diff.file_ops)
            with self.assertRaisesRegex(RuntimeError, "unwind"), writer.batch():
                writer.apply_virtual_library_plan(plan)
                raise RuntimeError("unwind")
            with CalibreDB(self.path) as db:
                self.assertEqual(db.resolve_vl("Focus"), {self.a, self.b})
                self.assertFalse(db.get_dirtied_books())
            self.assertTrue(writer.apply_virtual_library_plan(plan))
            with self.assertRaises(StaleVirtualLibraryPlan):
                writer.apply_virtual_library_plan(plan)

    def test_partition_invalid_empty_bounds_and_rollups(self):
        with CalibreDB(self.path) as db:
            result = analyze_membership(
                db,
                ["shared", "Báse Library", "Empty"],
                max_pairs=3,
                include_rollups=True,
            )
            self.assertEqual(result.histogram, ((0, 1), (1, 2), (2, 1), (3, 0)))
            self.assertEqual(result.unassigned_ids, (self.d,))
            self.assertEqual(result.coverage, 0.75)
            self.assertEqual(result.wings[0].exclusive_ids, (self.c,))
            self.assertEqual(
                result.wings[0].rollup.tags, (("History", 1), ("Shared", 2))
            )
            self.assertEqual(result.wings[2].count, 0)
            self.assertEqual(result.pairs[0].intersection, (self.a,))
            self.assertEqual(result.pairs[0].symmetric_difference, (self.b, self.c))
            self.assertAlmostEqual(result.pairs[0].jaccard, 1 / 3)
            partial = analyze_membership(
                db, ["Shared", "Missing"], candidates=[self.a, self.b]
            )
            self.assertEqual(partial.covered_ids, (self.a,))
            self.assertFalse(partial.complete)
            self.assertIsNone(partial.unassigned_ids)
            self.assertIsNone(partial.wings[1].count)
            self.assertIn("Unknown", partial.wings[1].error)
            with self.assertRaisesRegex(VirtualLibraryError, "pairs"):
                analyze_membership(db, ["shared", "Báse Library", "Empty"], max_pairs=1)
            many = [f"Definition {i}" for i in range(70)]
            with self.assertRaisesRegex(VirtualLibraryError, "64"):
                analyze_membership(db, many)


class TestCombinedPlansAndScopes(unittest.TestCase):
    """Issue #319."""

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(root)
        with WritableCalibreDB(self.path) as writer:
            self.book = writer.add_book("Test Book", ["Alice"])
            writer.virtual_library_add("Empty1", "tags:nope1")
            writer.virtual_library_add("Empty2", "tags:nope2")
            writer.virtual_library_add("Alpha", "title:Test")
            writer.apply_virtual_library_plan(
                writer.plan_virtual_library_changes(
                    layout=VirtualLibraryLayout(
                        order=("Alpha", "Empty1"), hidden=("Alpha",), startup="Alpha"
                    )
                )
            )

    def _changes(self, plan):
        return {c.key: json.loads(c.after_json) for c in plan.preferences}

    def test_rename_and_import_of_the_old_name_stay_separate(self):
        with WritableCalibreDB(self.path) as writer:
            plan = writer.plan_virtual_library_changes(
                VirtualLibraryDefinitions((("Alpha", "tags:nope"),)),
                rename={"Alpha": "Beta"},
            )
            rows = {m.name: m for m in plan.membership}
            self.assertEqual(rows["Beta"].previous_name, "Alpha")
            self.assertEqual(rows["Beta"].before, {self.book})
            self.assertIsNone(rows["Alpha"].previous_name)
            self.assertEqual(rows["Alpha"].before, frozenset())
            changes = self._changes(plan)
            self.assertEqual(changes["virt_libs_hidden"], ["Beta"])
            self.assertEqual(changes["virtual_lib_on_startup"], "Beta")
            self.assertTrue(writer.apply_virtual_library_plan(plan))
        with CalibreDB(self.path) as db:
            self.assertEqual(db.get_virtual_libraries()["Alpha"], "tags:nope")
            self.assertEqual(db.get_virtual_libraries()["Beta"], "title:Test")

    def test_delete_and_import_of_one_name_keeps_its_layout(self):
        for name in ("Alpha", "ALPHA"):
            with self.subTest(name=name), WritableCalibreDB(self.path) as writer:
                plan = writer.plan_virtual_library_changes(
                    VirtualLibraryDefinitions(((name, "tags:nope1"),)),
                    delete=["Alpha"],
                )
                rows = {m.name: m for m in plan.membership}
                self.assertIsNone(rows[name].previous_name)
                self.assertEqual(rows[name].before, frozenset())
                changes = self._changes(plan)
                if name == "Alpha":
                    self.assertEqual(changes.keys(), {"virtual_libraries"})
                else:
                    self.assertEqual(changes["virt_libs_hidden"], ["ALPHA"])
                    self.assertEqual(changes["virtual_lib_on_startup"], "ALPHA")

    def test_replace_mode_drops_a_renamed_library_without_dangling_layout(self):
        with WritableCalibreDB(self.path) as writer:
            plan = writer.plan_virtual_library_changes(
                VirtualLibraryDefinitions((("Alpha", "tags:nope1"),)),
                rename={"Alpha": "Beta"},
                mode="replace",
            )
            changes = self._changes(plan)
            self.assertEqual(changes["virtual_libraries"], {"Alpha": "tags:nope1"})
            self.assertNotIn("virtual_lib_on_startup", changes)
            self.assertNotIn("virt_libs_hidden", changes)

    def test_empty_wing_rollups_keep_one_shape(self):
        with CalibreDB(self.path) as db:
            alone = analyze_membership(db, ["Empty1", "Empty2"], include_rollups=True)
            mixed = analyze_membership(db, ["Empty1", "Alpha"], include_rollups=True)
        self.assertEqual(alone.wings[0].rollup, mixed.wings[0].rollup)
        self.assertEqual(dict(alone.wings[0].rollup.integrity)["untagged"], ())

    def test_candidates_must_be_integers(self):
        with CalibreDB(self.path) as db:
            for bad in (True, 1.0, "1"):
                with self.subTest(bad=bad), self.assertRaises(VirtualLibraryError):
                    analyze_membership(db, ["Alpha"], candidates=[bad])
            result = analyze_membership(db, ["Alpha"], candidates=iter([self.book, 99]))
            self.assertEqual(result.universe, (self.book,))
            self.assertEqual(
                analyze_membership(db, ["Alpha"], candidates=[]).universe, ()
            )


class TestShadowedGroupedTerms386(unittest.TestCase):
    """Issue #386: a real field shadows same-named grouped_search_terms
    in the search engine, and the dependency graph must report the same
    routing instead of a fabricated vl: edge."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        create_library(self.temp.name)
        self.path = Path(self.temp.name) / "metadata.db"
        with WritableCalibreDB(self.path) as writer:
            self.book = writer.add_book("Archive Title", ["Author"], tags=["KeepMe"])
            writer.set_preference("grouped_search_terms", {"title": ["vl"]})
            writer.virtual_library_add("Archive", "tags:KeepMe")
            writer.virtual_library_add("UseTitle", "title:Archive")

    def test_shadowed_group_adds_no_dependency_edge(self):
        with CalibreDB(self.path) as db:
            statuses = {s.reference.name: s for s in inspect_definitions(db)}
            self.assertEqual(statuses["UseTitle"].direct, ())
            # The engine itself answers through the real title field, so
            # the graph's claim and the engine's routing agree.
            self.assertEqual(db.search("title:Archive"), {self.book})

    def test_unshadowed_group_still_reports_the_edge(self):
        with WritableCalibreDB(self.path) as writer:
            writer.virtual_library_add("UseMixed", 'mixed:"Archive"')
            writer.set_preference("grouped_search_terms", {"mixed": ["vl", "title"]})
        with CalibreDB(self.path) as db:
            statuses = {s.reference.name: s for s in inspect_definitions(db)}
            self.assertEqual(statuses["UseMixed"].direct[0].name, "Archive")
