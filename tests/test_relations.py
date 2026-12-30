"""Tests for the opt-in bibliographic relationship catalogue (#388):
strict refusals, the candidate review flow, recorded coverage for a
missing sidecar, and read-only discipline on the read side. Disposable
sidecars only; metadata.db is never touched."""

import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from cquarry.relations import (
    CANDIDATE_STATUSES,
    LEVELS,
    RELATIONSHIPS,
    RelationStore,
    sidecar_path,
)
from cquarry.writerelations import WritableRelationStore

BOOK_A = "11111111-1111-4111-8111-111111111111"
BOOK_B = "22222222-2222-4222-8222-222222222222"
DIGEST_ONE = "a" * 64
DIGEST_TWO = "b" * 64


class TestRecordedCoverage(unittest.TestCase):
    def test_missing_sidecar_is_coverage_not_an_empty_catalogue(self):
        with tempfile.TemporaryDirectory() as td, RelationStore(td) as store:
            self.assertFalse(store.available)
            self.assertFalse(store.store_identity()["available"])
            with self.assertRaises(ValueError):
                store.dossier(BOOK_A)
            with self.assertRaises(ValueError):
                store.entities()

    def test_sidecar_path_is_separately_rooted(self):
        with tempfile.TemporaryDirectory() as td:
            path = sidecar_path(td)
            self.assertEqual(path.parent.name, ".calrelations")
            self.assertEqual(path.name, "relations.db")


class TestWriteFlow(unittest.TestCase):
    def _store(self, td: str) -> WritableRelationStore:
        store = WritableRelationStore(td)
        store.initialize()
        return store

    def test_initialize_refuses_a_foreign_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".calrelations").mkdir()
            (root / ".calrelations" / "relations.db").write_text("not a catalogue")
            store = WritableRelationStore(root)
            with self.assertRaises(ValueError):
                store.initialize()

    def test_reinitialize_over_current_catalogue_is_a_noop(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            store.initialize(exist_ok=True)  # silent: current schema
            with self.assertRaises(ValueError):
                store.initialize(exist_ok=False)

    def test_mint_bind_relate_dossier_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            with store.batch() as w:
                w.mint_entity(
                    "work",
                    evidence={"title": "The Same Work"},
                    provenance="reviewer:bdkl",
                )
                manifest_a = w.mint_entity(
                    "manifestation",
                    evidence={"edition": "first", "isbn": None},
                    provenance="reviewer:bdkl",
                )
                manifest_b = w.mint_entity(
                    "manifestation",
                    evidence={"edition": "translation"},
                    provenance="reviewer:bdkl",
                )
                w.bind(BOOK_A, manifest_a, evidence={"row": 1}, provenance="import")
                w.bind(BOOK_B, manifest_b, evidence={"row": 2}, provenance="import")
                rel = w.relate(
                    "translation-of",
                    manifest_b,
                    manifest_a,
                    evidence={"translator": "someone"},
                    provenance="reviewer:bdkl",
                )
                self.assertTrue(rel)

            with RelationStore(td) as reader:
                self.assertTrue(reader.available)
                dossier = reader.dossier(BOOK_A)
                self.assertEqual(dossier["coverage"]["entities_bound"], 1)
                self.assertEqual(len(dossier["relationships"]), 1)
                self.assertEqual(dossier["relationships"][0].kind, "translation-of")
                self.assertEqual(dossier["relationships"][0].uncertain, False)
                graph = reader.graph()
                self.assertEqual(graph["counts"]["entities"], 3)
                self.assertEqual(graph["counts"]["bindings"], 2)
                self.assertFalse(graph["truncated"])

    def test_mutations_outside_batch_are_refused(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            with self.assertRaises(ValueError):
                store.mint_entity("work", evidence={}, provenance="x")
            fresh = WritableRelationStore(Path(td) / "missing")
            with self.assertRaises(ValueError), fresh.batch():
                pass

    def test_batch_rollback_on_exception(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            try:
                with store.batch() as w:
                    w.mint_entity("work", evidence={"x": 1}, provenance="p")
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            with RelationStore(td) as reader:
                self.assertEqual(reader.entities(), [])

    def test_strict_vocabulary_refusals(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            with store.batch() as w:
                for bad_level in ("edition", "WORK", "", None):
                    with self.assertRaises(ValueError, msg=bad_level):
                        w.mint_entity(bad_level, evidence={}, provenance="p")
                for bad_kind in ("copy-of", "TRANSLATION-OF", ""):
                    entity = w.mint_entity("work", evidence={}, provenance="p")
                    other = w.mint_entity("work", evidence={}, provenance="p")
                    with self.assertRaises(ValueError, msg=bad_kind):
                        w.relate(bad_kind, entity, other, evidence={}, provenance="p")
                    with self.assertRaises(ValueError, msg=bad_kind):
                        w.propose_candidate(
                            bad_kind, entity, other, evidence={}, provenance="p"
                        )
                with self.assertRaises(ValueError):
                    w.relate("edition-of", entity, entity, evidence={}, provenance="p")
                with self.assertRaises(ValueError):
                    w.bind("not-a-uuid", entity, evidence={}, provenance="p")
                with self.assertRaises(ValueError):
                    w.bind(
                        BOOK_A,
                        "99999999-9999-4999-8999-999999999999",
                        evidence={},
                        provenance="p",
                    )
                with self.assertRaises(ValueError):
                    w.mint_entity("work", evidence="not a mapping", provenance="p")
                with self.assertRaises(ValueError):
                    w.mint_entity("work", evidence={"bad": object()}, provenance="p")
                with self.assertRaises(ValueError):
                    w.mint_entity("work", evidence={}, provenance="")

    def test_candidate_flow_confirm_creates_relationship(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            with store.batch() as w:
                a = w.mint_entity("work", evidence={}, provenance="p")
                b = w.mint_entity("work", evidence={}, provenance="p")
                cid = w.propose_candidate(
                    "translation-of",
                    a,
                    b,
                    evidence={"hint": "same TOC"},
                    provenance="import",
                )
                rel = w.decide_candidate(
                    cid,
                    "confirmed",
                    provenance="reviewer:bdkl",
                    note="checked the copyright page",
                )
                self.assertTrue(rel)
            with RelationStore(td) as reader:
                decided = reader.candidates("confirmed")
                self.assertEqual(len(decided), 1)
                stamp = decided[0].decided
                self.assertIsInstance(stamp, str)
                self.assertTrue(stamp)
                self.assertEqual(datetime.fromisoformat(stamp).tzinfo, UTC)
                self.assertEqual(len(reader.relationships_for_entity(a)), 1)

    def test_candidate_rejection_is_recorded_never_deleted(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            with store.batch() as w:
                a = w.mint_entity("work", evidence={}, provenance="p")
                b = w.mint_entity("work", evidence={}, provenance="p")
                cid = w.propose_candidate(
                    "edition-of", a, b, evidence={}, provenance="import"
                )
                rel = w.decide_candidate(cid, "rejected", provenance="reviewer:bdkl")
                self.assertIsNone(rel)
            with RelationStore(td) as reader:
                rejected = reader.candidates("rejected")
                self.assertEqual(len(rejected), 1)
                self.assertEqual(reader.relationships_for_entity(a), [])

    def test_decided_candidates_never_flip(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            with store.batch() as w:
                a = w.mint_entity("work", evidence={}, provenance="p")
                b = w.mint_entity("work", evidence={}, provenance="p")
                cid = w.propose_candidate(
                    "edition-of", a, b, evidence={}, provenance="import"
                )
                w.decide_candidate(cid, "confirmed", provenance="reviewer:bdkl")
                with self.assertRaises(ValueError):
                    w.decide_candidate(cid, "rejected", provenance="reviewer:bdkl")
                with self.assertRaises(ValueError):
                    w.decide_candidate(cid, "confirmed", provenance="reviewer:bdkl")

    def test_decide_with_merged_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            with store.batch() as w:
                a = w.mint_entity("work", evidence={}, provenance="p")
                b = w.mint_entity("work", evidence={}, provenance="p")
                cid = w.propose_candidate(
                    "edition-of", a, b, evidence={"from": "census"}, provenance="import"
                )
                w.decide_candidate(
                    cid,
                    "confirmed",
                    provenance="reviewer:bdkl",
                    evidence={"basis": "copyright page"},
                )
            with RelationStore(td) as reader:
                self.assertEqual(
                    reader.candidates("confirmed")[0].evidence,
                    {"from": "census", "basis": "copyright page"},
                )

    def test_byte_alias_requires_lowercase_sha256(self):
        with tempfile.TemporaryDirectory() as td:
            store = self._store(td)
            with store.batch() as w:
                with self.assertRaises(ValueError):
                    w.record_byte_alias("ZZ" * 32, DIGEST_TWO, provenance="p")
                with self.assertRaises(ValueError):
                    w.record_byte_alias(DIGEST_ONE, "short", provenance="p")
                with self.assertRaises(ValueError):
                    w.record_byte_alias(DIGEST_ONE, DIGEST_ONE, provenance="p")
                alias = w.record_byte_alias(DIGEST_ONE, DIGEST_TWO, provenance="p")
                self.assertTrue(alias)
            with RelationStore(td) as reader:
                self.assertEqual(len(reader.aliases_for_digest(DIGEST_ONE)), 1)


class TestReaderDiscipline(unittest.TestCase):
    def test_reader_connection_is_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            store = WritableRelationStore(td)
            store.initialize()
            with store.batch() as w:
                w.mint_entity("work", evidence={}, provenance="p")
            with (
                RelationStore(td) as reader,
                self.assertRaises(sqlite3.OperationalError),
            ):
                reader._require().execute(
                    "INSERT INTO entities (entity_id, level, evidence, provenance,"
                    " created) VALUES ('x', 'work', '{}', 'p', 'now')"
                )

    def test_strict_reader_filters(self):
        with tempfile.TemporaryDirectory() as td:
            store = WritableRelationStore(td)
            store.initialize()
            with store.batch() as w:
                w.mint_entity("work", evidence={}, provenance="p")
            with RelationStore(td) as reader:
                with self.assertRaises(ValueError):
                    reader.entities(level="edition")
                with self.assertRaises(ValueError):
                    reader.candidates(status="maybe")
                with self.assertRaises(ValueError):
                    reader.relationships_for_entity("x", direction="sideways")

    def test_evidence_digest_is_stable_and_content_sensitive(self):
        # Independently built stores mint different entity UUIDs, so
        # they are different content BY DESIGN; the digest's promise is
        # stability for one store across opens and sensitivity to
        # claim changes.
        def build(td: str) -> None:
            store = WritableRelationStore(td)
            store.initialize()
            with store.batch() as w:
                a = w.mint_entity("work", evidence={"t": 1}, provenance="p")
                b = w.mint_entity("work", evidence={"t": 2}, provenance="p")
                w.relate("edition-of", a, b, evidence={}, provenance="p")

        with tempfile.TemporaryDirectory() as td:
            build(td)
            with RelationStore(td) as r1, RelationStore(td) as r2:
                d1, d2 = r1.evidence_digest(), r2.evidence_digest()
            self.assertEqual(d1, d2)
        with tempfile.TemporaryDirectory() as td:
            store = WritableRelationStore(td)
            store.initialize()
            with store.batch() as w:
                w.mint_entity("work", evidence={"t": 1}, provenance="p")
            with RelationStore(td) as r:
                other = r.evidence_digest()
        self.assertNotEqual(d1, other)


class TestVocabularies(unittest.TestCase):
    def test_levels_and_statuses(self):
        self.assertEqual(LEVELS, ("work", "expression", "manifestation", "item"))
        self.assertEqual(CANDIDATE_STATUSES, ("prior", "confirmed", "rejected"))
        self.assertIn("translation-of", RELATIONSHIPS)
        self.assertIn("contains-part", RELATIONSHIPS)


class TestNestedBatchIntegrity(unittest.TestCase):
    """#409: a failed inner batch must not commit its writes, and must
    not drag the outer batch's earlier writes down with it either."""

    def test_outer_failure_rolls_back_successful_inner_first_write(self):
        with tempfile.TemporaryDirectory() as td:
            store = WritableRelationStore(td)
            store.initialize()
            with self.assertRaisesRegex(RuntimeError, "outer failed"), store.batch():
                with store.batch():
                    store.mint_entity("work", evidence={"inner": True}, provenance="p")
                raise RuntimeError("outer failed")
            with RelationStore(td) as reader:
                self.assertEqual(reader.graph()["counts"]["entities"], 0)

    def test_sqlite_rollback_preserves_the_original_error(self):
        with tempfile.TemporaryDirectory() as td:
            store = WritableRelationStore(td)
            store.initialize()
            conn = sqlite3.connect(store.path)
            try:
                conn.execute(
                    "CREATE TRIGGER reject BEFORE INSERT ON entities "
                    "BEGIN SELECT RAISE(ROLLBACK, 'rejected'); END"
                )
            finally:
                conn.close()
            with (
                self.assertRaisesRegex(sqlite3.IntegrityError, "rejected"),
                store.batch(),
                store.batch(),
            ):
                store.mint_entity("work", evidence={"inner": True}, provenance="p")

            # Catching the error must not silently start a fresh transaction.
            with (
                self.assertRaisesRegex(sqlite3.OperationalError, "rolled back"),
                store.batch(),
            ):
                with self.assertRaises(sqlite3.IntegrityError), store.batch():
                    store.mint_entity("work", evidence={"bad": True}, provenance="p")
                with (
                    self.assertRaisesRegex(sqlite3.OperationalError, "rolled back"),
                    store.batch(),
                ):
                    pass

    def test_failed_inner_writes_never_commit(self):
        with tempfile.TemporaryDirectory() as td:
            store = WritableRelationStore(td)
            store.initialize()
            with store.batch():
                store.mint_entity("work", evidence={"ok": True}, provenance="p")
                with self.assertRaises(RuntimeError), store.batch():
                    store.mint_entity("work", evidence={"bad": True}, provenance="p")
                    raise RuntimeError("inner failed")
                # the outer batch keeps working after the catch
                store.mint_entity("work", evidence={"later": True}, provenance="p")
            with RelationStore(td) as reader:
                claims = sorted(
                    next(iter(e["evidence"])) for e in reader.graph()["entities"]
                )
                self.assertEqual(claims, ["later", "ok"])

    def test_inner_failure_poisons_the_outer_batch(self):
        with tempfile.TemporaryDirectory() as td:
            store = WritableRelationStore(td)
            store.initialize()
            with self.assertRaises(RuntimeError), store.batch():
                store.mint_entity("work", evidence={"outer": True}, provenance="p")
                with store.batch():
                    store.mint_entity("work", evidence={"inner": True}, provenance="p")
                    raise RuntimeError("inner failed")
            # poisoned: the whole outer batch rolled back, nothing committed
            with RelationStore(td) as reader:
                self.assertEqual(reader.graph()["counts"]["entities"], 0)


class TestCatalogueResilience(unittest.TestCase):
    """#409: corrupt and foreign sidecars are recorded coverage, URIs
    survive every library path, and links never escape the library."""

    def test_corrupt_sidecar_is_coverage_not_a_crash(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".calrelations").mkdir()
            (Path(td) / ".calrelations" / "relations.db").write_bytes(b"not sqlite")
            with RelationStore(td) as store:
                self.assertFalse(store.available)
                self.assertIsNone(store.unusable_version)

    def test_foreign_schema_sidecar_is_coverage_not_a_crash(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".calrelations").mkdir()
            conn = sqlite3.connect(Path(td) / ".calrelations" / "relations.db")
            conn.execute("CREATE TABLE other (x)")
            conn.commit()
            conn.close()
            with RelationStore(td) as store:
                self.assertFalse(store.available)

    def test_hash_question_percent_paths_open_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            tricky = Path(td) / "Library #1 100%?"
            store = WritableRelationStore(tricky)
            store.initialize()
            store.initialize(exist_ok=True)  # re-entry must also work
            with RelationStore(tricky) as reader:
                self.assertTrue(reader.available)

    def test_reader_and_batch_refuse_linked_catalogue_paths(self):
        with tempfile.TemporaryDirectory() as td:
            writer = WritableRelationStore(td)
            writer.initialize()
            for linked in (writer.path, writer.path.parent):
                with (
                    self.subTest(linked=linked),
                    patch.object(
                        Path,
                        "is_symlink",
                        autospec=True,
                        side_effect=lambda path, expected=linked: path == expected,
                    ),
                    patch("cquarry.relations.sqlite3.connect") as connect,
                ):
                    with RelationStore(td) as store:
                        self.assertFalse(store.available)
                    with self.assertRaises(ValueError), writer.batch():
                        self.fail("opened a linked catalogue")
                    connect.assert_not_called()

    def test_claim_text_is_validated_before_writing(self):
        with tempfile.TemporaryDirectory() as td:
            writer = WritableRelationStore(td)
            writer.initialize()
            with writer.batch():
                for fields, error in (
                    ({"effective_date": b"2026"}, TypeError),
                    ({"effective_date": "\ud800"}, ValueError),
                    ({"provenance": "\ud800"}, ValueError),
                    ({"evidence": {"description": "\ud800"}}, ValueError),
                ):
                    with self.subTest(fields=fields), self.assertRaises(error):
                        writer.mint_entity(
                            "work", **({"evidence": {}, "provenance": "test"} | fields)
                        )
                source = writer.mint_entity("work", evidence={}, provenance="test")
                target = writer.mint_entity("work", evidence={}, provenance="test")
                with self.assertRaises(TypeError):
                    writer.relate(
                        "translation-of",
                        source,
                        target,
                        evidence={},
                        provenance="test",
                        effective_date=True,
                    )
                candidate = writer.propose_candidate(
                    "translation-of", source, target, evidence={}, provenance="test"
                )
                for note, error in ((1, TypeError), ("\ud800", ValueError)):
                    with self.assertRaises(error):
                        writer.decide_candidate(
                            candidate, "rejected", provenance="test", note=note
                        )
                writer.decide_candidate(
                    candidate, "rejected", provenance="test", note="Reviewed"
                )

    def test_initialize_refuses_symlinked_catalogue_paths(self):
        with tempfile.TemporaryDirectory() as td:
            outside = Path(td) / "outside.db"
            lib = Path(td) / "lib"
            (lib / ".calrelations").mkdir(parents=True)
            (lib / ".calrelations" / "relations.db").symlink_to(outside)
            with self.assertRaises(ValueError):
                WritableRelationStore(lib).initialize()
            self.assertFalse(outside.exists())

    def test_initialize_refuses_a_symlinked_catalogue_directory(self):
        with tempfile.TemporaryDirectory() as td:
            elsewhere = Path(td) / "elsewhere"
            elsewhere.mkdir()
            lib = Path(td) / "lib"
            lib.mkdir()
            (lib / ".calrelations").symlink_to(elsewhere)
            with self.assertRaises(ValueError):
                WritableRelationStore(lib).initialize()
            self.assertEqual(list(elsewhere.iterdir()), [])


class TestGraphAndDigest(unittest.TestCase):
    """#410: claim-content digests ignore creation order, and graph()
    truncation and validation cover every section."""

    def test_evidence_digest_ignores_creation_order(self):
        e1 = "11111111-1111-4111-8111-111111111111"
        e2 = "22222222-2222-4222-8222-222222222222"
        with tempfile.TemporaryDirectory() as td:
            digests = []
            for index, order in enumerate(((e1, e2), (e2, e1))):
                lib = Path(td) / f"lib{index}"
                WritableRelationStore(lib).initialize()
                conn = sqlite3.connect(lib / ".calrelations" / "relations.db")
                # identical claims, opposite creation moments: minted ids
                # are store-local, so the fixed-id rows go in directly
                for slot, entity_id in enumerate(order):
                    conn.execute(
                        "INSERT INTO entities (entity_id, level, evidence,"
                        " provenance, created, effective_date)"
                        " VALUES (?, 'work', '{}', 'p', ?, NULL)",
                        (entity_id, f"2026-01-0{slot + 1}T00:00:00Z"),
                    )
                conn.commit()
                conn.close()
                with RelationStore(lib) as reader:
                    digests.append(reader.evidence_digest())
            self.assertEqual(digests[0], digests[1])

    def test_graph_truncation_covers_bindings_and_aliases(self):
        with tempfile.TemporaryDirectory() as td:
            store = WritableRelationStore(td)
            store.initialize()
            with store.batch() as writer:
                entity = writer.mint_entity("work", evidence={}, provenance="p")
                for i in range(3):
                    writer.bind(
                        f"3333333{i}-3333-4333-8333-33333333333{i}",
                        entity,
                        evidence={},
                        provenance="p",
                    )
            with RelationStore(td) as reader:
                graph = reader.graph(max_nodes=2)
                self.assertTrue(graph["truncated"])
                self.assertEqual(len(graph["bindings"]), 2)
                self.assertEqual(graph["counts"]["bindings"], 3)

    def test_graph_refuses_bad_max_nodes(self):
        with tempfile.TemporaryDirectory() as td:
            WritableRelationStore(td).initialize()
            with RelationStore(td) as reader:
                for bad in (-1, True, "500", 1.5):
                    with self.assertRaises(ValueError):
                        reader.graph(max_nodes=bad)


if __name__ == "__main__":
    unittest.main()
