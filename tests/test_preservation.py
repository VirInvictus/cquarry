"""Preservation-event receipts (issue #304)."""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cquarry.preservation import (
    EventObject,
    PreservationStore,
    check_plan,
    make_receipt,
    receipt_digest,
    supersedes,
    synthetic_vectors,
    to_premis_summary,
)

LIB = "library-uuid-1"
RECORD = "record-uuid-1"


def _receipt(**kwargs):
    base = {
        "library_uuid": LIB,
        "record_uuid": RECORD,
        "action": "repair",
        "outcome": "completed",
        "completed": "2026-12-27T00:00:00+00:00",
        "tool": {"name": "bindery", "version": "1"},
    }
    base.update(kwargs)
    return make_receipt(**base)


class TestReceiptConstruction(unittest.TestCase):
    def test_total_construction_refuses_the_forbidden(self):
        for kwargs in (
            {"action": "alchemy"},
            {"outcome": "vibes"},
            {"library_uuid": ""},
            {"record_uuid": None},
            {"completed": 12},
            {"objects": (EventObject(object_id="o", digest="zz", storage_ref="a/b"),)},
            {
                "objects": (
                    EventObject(
                        object_id="o",
                        digest="a" * 64,
                        storage_ref="/etc/passwd",
                    ),
                )
            },
            {
                "objects": (
                    EventObject(
                        object_id="o",
                        digest="a" * 64,
                        storage_ref="../../etc/passwd",
                    ),
                )
            },
            {"approval_plan_digest": "short"},
            {"recovery_ref": "   "},
            {"facts": {"api_key": "value"}},
            {"claims": {"password_hash": "value"}},
            {"facts": {"set": {1, 2}}},
        ):
            with self.assertRaises((ValueError, TypeError)):
                _receipt(**kwargs)

    def test_completed_requires_completion_timestamp(self):
        with self.assertRaises(ValueError):
            _receipt(completed=None)
        receipt = _receipt()
        self.assertEqual(receipt.outcome, "completed")

    def test_builder_rejects_invalid_utf8_and_nonmapping_sections(self):
        for fields in (
            {"facts": {"description": "\ud800"}},
            {"claims": {"\ud800": "description"}},
            {"objects": [EventObject(object_id="object\ud800")]},
            {"recovery_ref": "record\ud800"},
        ):
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ValueError, "UTF-8"),
            ):
                _receipt(**fields)
        for field in ("facts", "claims"):
            for value in ("bad", "ab", [], False):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(
                        ValueError, "facts and claims must be mappings"
                    ),
                ):
                    _receipt(**{field: value})

    def test_digest_is_deterministic_and_unicode_safe(self):
        receipt = _receipt(facts={"note": "café — ünïcode ☕"})
        self.assertEqual(receipt.digest(), receipt.digest())
        self.assertEqual(receipt.digest(), receipt_digest(receipt.to_payload()))
        payload = receipt.to_payload()
        payload["facts"] = {"note": "different"}
        self.assertNotEqual(receipt.digest(), receipt_digest(payload))
        relocated = _receipt(
            facts={"note": "café — ünïcode ☕"},
            idempotency_key=receipt.idempotency_key,
            event_id=receipt.event_id,
        )
        self.assertEqual(receipt.digest(), relocated.digest())

    def test_single_pass_evidence_is_preserved(self):
        objects = [EventObject(object_id="o1"), EventObject(object_id="o2")]
        invariants = [("first", "a", "b"), ("second", "c", "c")]
        identity = {"event_id": "event", "idempotency_key": "key"}
        expected = _receipt(objects=objects, invariants=invariants, **identity)
        actual = _receipt(
            objects=(obj for obj in objects),
            invariants=iter(invariants),
            **identity,
        )
        self.assertEqual(actual.objects, tuple(objects))
        self.assertEqual(actual.invariants, tuple(invariants))
        self.assertEqual(actual.digest(), expected.digest())

    def test_single_pass_evidence_still_validates_entries(self):
        for kwargs in (
            {"objects": iter([EventObject(object_id="o"), "not an object"])},
            {"invariants": iter([("first", "a", "b"), "abc"])},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                _receipt(**kwargs)

    def test_idempotency_key_is_minted_when_absent(self):
        receipt = _receipt(idempotency_key="given")
        self.assertEqual(receipt.idempotency_key, "given")
        self.assertNotEqual(_receipt().idempotency_key, "")

    def test_supersedes_appends_never_rewrites(self):
        original = _receipt()
        snapshot = original.to_payload()
        correction = supersedes(
            original,
            correction={"outcome_note": "observed mismatch"},
            outcome="held",
            completed=None,
        )
        self.assertEqual(correction.predecessors, (original.event_id,))
        self.assertEqual(
            correction.facts["correction"]["outcome_note"], "observed mismatch"
        )
        # The original's record is untouched by the correction.
        self.assertEqual(original.to_payload(), snapshot)
        self.assertIsNone(snapshot["superseded_by"])


class TestStore(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = os.path.join(self.root, "ledger", "preservation.jsonl")
        self.store = PreservationStore(self.path)

    def test_append_read_round_trip(self):
        receipt = _receipt()
        digest = self.store.append(receipt, library_uuid=LIB)
        self.assertEqual(digest, receipt.digest())
        coverage = self.store.read(library_uuid=LIB)
        self.assertEqual(coverage.torn_lines, ())
        self.assertEqual(coverage.duplicate_events, ())
        self.assertEqual(coverage.receipts[0]["event_id"], receipt.event_id)

    def test_refuses_duplicates_and_foreign_events(self):
        receipt = _receipt()
        self.store.append(receipt, library_uuid=LIB)
        with self.assertRaises(ValueError):
            self.store.append(receipt, library_uuid=LIB)
        foreign = _receipt(library_uuid="other-library")
        with self.assertRaises(ValueError):
            self.store.append(foreign, library_uuid=LIB)

    def test_missing_predecessor_refused(self):
        orphan = _receipt(predecessors=("nonexistent-event",))
        with self.assertRaises(ValueError):
            self.store.append(orphan, library_uuid=LIB)

    def test_unknown_schema_version_refused_on_write(self):
        receipt = _receipt()
        payload = receipt.to_payload()
        # A v2 receipt cannot be built by this writer; forge the payload
        # line past the builder and prove import refuses it.
        forged = {**payload, "schema_version": 2, "event_id": "f" * 32}
        with self.assertRaises(ValueError):
            self.store.import_events(json.dumps(forged), library_uuid=LIB)

    def test_duplicate_idempotency_key_refused(self):
        first = _receipt(idempotency_key="same")
        second = _receipt(idempotency_key="same", completed="2026-12-27T01:00:00+00:00")
        self.store.append(first, library_uuid=LIB)
        with self.assertRaises(ValueError):
            self.store.append(second, library_uuid=LIB)

    def test_partial_ledger_does_not_block_append_or_import(self):
        rows = [
            {"event_id": "missing", "library_uuid": LIB},
            {
                "event_id": "unhashable",
                "library_uuid": LIB,
                "idempotency_key": ["invalid"],
                "superseded_by": {"invalid": True},
            },
            {
                "event_id": "wrong-type",
                "library_uuid": LIB,
                "idempotency_key": 1,
                "superseded_by": 2,
            },
            {
                "event_id": "partial-correction",
                "library_uuid": LIB,
                "idempotency_key": "reserved-key",
                "superseded_by": "missing",
            },
        ]
        original = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
        path = Path(self.path)
        path.parent.mkdir()
        for method in ("append", "import"):
            with self.subTest(method=method):
                path.write_bytes(original)

                def write(receipt, method=method):
                    if method == "append":
                        return self.store.append(receipt, library_uuid=LIB)
                    return self.store.import_events(
                        json.dumps(receipt.to_payload()), library_uuid=LIB
                    )[0]

                valid = _receipt(predecessors=("missing",))
                self.assertEqual(write(valid), valid.digest())
                after = path.read_bytes()
                self.assertTrue(after.startswith(original))
                self.assertEqual(
                    self.store.read(library_uuid=LIB).receipts[-1],
                    valid.to_payload(),
                )
                self.assertFalse(self.store.verify(library_uuid=LIB).valid)
                for receipt, error in (
                    (_receipt(event_id="missing"), "duplicate event id"),
                    (
                        _receipt(idempotency_key="reserved-key"),
                        "duplicate idempotency key",
                    ),
                    (_receipt(superseded_by="missing"), "already superseded"),
                ):
                    with self.assertRaisesRegex(ValueError, error):
                        write(receipt)
                    self.assertEqual(path.read_bytes(), after)

                # A later staged conflict must still abort the entire import.
                conflict = _receipt(idempotency_key="reserved-key")
                blob = "\n".join(
                    json.dumps(receipt.to_payload())
                    for receipt in (_receipt(), conflict)
                )
                with self.assertRaisesRegex(ValueError, "duplicate idempotency key"):
                    self.store.import_events(blob, library_uuid=LIB)
                self.assertEqual(path.read_bytes(), after)

    def test_torn_line_is_reported_not_hidden(self):
        self.store.append(_receipt(), library_uuid=LIB)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write('{"event_id": "torn", "library_uu')
        self.store.append(_receipt(), library_uuid=LIB)
        coverage = self.store.read(library_uuid=LIB)
        self.assertEqual(len(coverage.torn_lines), 1)
        self.assertEqual(len(coverage.receipts), 2)  # both good lines read
        self.assertEqual(len(coverage.foreign_lines), 0)

    def test_chain_digest_detects_any_tampering(self):
        first = _receipt()
        second = _receipt()
        self.store.append(first, library_uuid=LIB)
        self.store.append(second, library_uuid=LIB)
        original_chain = self.store.chain_digest(library_uuid=LIB)
        lines = Path(self.path).read_text(encoding="utf-8").splitlines()
        payload = json.loads(lines[0])
        payload["facts"] = {"tampered": True}
        lines[0] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        Path(self.path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertNotEqual(self.store.chain_digest(library_uuid=LIB), original_chain)

    def test_export_import_round_trip_without_execution(self):
        first = _receipt()
        second = _receipt(action="restoration", outcome="failed")
        self.store.append(first, library_uuid=LIB)
        self.store.append(second, library_uuid=LIB)
        blob = self.store.export_events(library_uuid=LIB)
        other = PreservationStore(os.path.join(self.root, "other.jsonl"))
        digests = other.import_events(blob, library_uuid=LIB)
        self.assertEqual(len(digests), 2)
        self.assertEqual(
            other.read(library_uuid=LIB).receipts,
            self.store.read(library_uuid=LIB).receipts,
        )
        # Foreign events abort the whole import with nothing appended.
        blob = self.store.export_events(library_uuid=LIB)
        blob += json.dumps(
            {
                "schema_version": 1,
                "event_id": "a" * 32,
                "idempotency_key": "b" * 32,
                "library_uuid": "someone-else",
                "record_uuid": RECORD,
                "action": "fixity",
                "outcome": "completed",
            }
        )
        with self.assertRaises(ValueError):
            other.import_events(blob, library_uuid=LIB)
        self.assertEqual(len(other.read(library_uuid=LIB).receipts), 2)

    def test_export_import_preserves_unicode_line_separators(self):
        for separator in ("\u2028", "\u2029", "\u0085"):
            receipt = _receipt(facts={"title": f"one{separator}two"})
            self.store.append(receipt, library_uuid=LIB)

        blob = self.store.export_events(library_uuid=LIB)
        other = PreservationStore(os.path.join(self.root, "other.jsonl"))
        other.import_events(blob, library_uuid=LIB)
        self.assertEqual(other.export_events(library_uuid=LIB), blob)

    def test_records_and_source_bytes_untouched_on_read(self):
        receipt = _receipt()
        digest = self.store.append(receipt, library_uuid=LIB)
        before = Path(self.path).read_bytes()
        self.store.read(library_uuid=LIB)
        self.store.chain_digest(library_uuid=LIB)
        self.store.export_events(library_uuid=LIB)
        self.assertEqual(Path(self.path).read_bytes(), before)
        self.assertEqual(digest, receipt.digest())


class TestAcceptanceChain(unittest.TestCase):
    """The issue's acceptance chain: import, stamp, repair, replace,
    rejected repair, restoration -- with every refusal case."""

    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = PreservationStore(os.path.join(self.root, "ledger.jsonl"))
        self.plan = hashlib.sha256(b"approved plan").hexdigest()
        self.import_event = make_receipt(
            library_uuid=LIB,
            record_uuid=RECORD,
            action="import",
            outcome="completed",
            completed="2026-12-27T00:00:00+00:00",
            objects=(
                EventObject(
                    object_id=f"{RECORD}:EPUB",
                    digest="aa" * 32,
                    size=10,
                    storage_ref="A/Title (1)/book.epub",
                    provenance="legacy",
                ),
            ),
        )
        self.store.append(self.import_event, library_uuid=LIB)

    def _chain(self):
        return self.store.read(library_uuid=LIB).receipts

    def test_full_chain_with_predecessors(self):
        stamp = make_receipt(
            library_uuid=LIB,
            record_uuid=RECORD,
            action="stamp",
            outcome="completed",
            completed="2026-12-27T00:00:01+00:00",
            predecessors=(self.import_event.event_id,),
        )
        repair = make_receipt(
            library_uuid=LIB,
            record_uuid=RECORD,
            action="repair",
            outcome="completed",
            completed="2026-12-27T00:00:02+00:00",
            predecessors=(stamp.event_id,),
            approval_plan_digest=self.plan,
            objects=(
                EventObject(
                    object_id=f"{RECORD}:EPUB",
                    digest="bb" * 32,
                    size=11,
                    storage_ref="A/Title (1)/book.epub",
                    provenance="derived",
                ),
            ),
        )
        rejection = make_receipt(
            library_uuid=LIB,
            record_uuid=RECORD,
            action="rejection",
            outcome="failed",
            completed="2026-12-27T00:00:03+00:00",
            predecessors=(repair.event_id,),
            approval_plan_digest=self.plan,
            invariants=(("candidate_digest", "cc" * 32, "dd" * 32),),
        )
        restore = make_receipt(
            library_uuid=LIB,
            record_uuid=RECORD,
            action="restoration",
            outcome="completed",
            completed="2026-12-27T00:00:04+00:00",
            predecessors=(rejection.event_id,),
            facts={"restored_to": "aa" * 32},
        )
        for receipt in (stamp, repair, rejection, restore):
            self.store.append(receipt, library_uuid=LIB)
        self.assertEqual(len(self._chain()), 5)
        self.assertIsNone(check_plan(repair, self.plan))
        self.assertIn("different plan", check_plan(rejection, "0" * 64))
        self.assertIn("no approval plan", check_plan(stamp, self.plan))

    def test_stale_plan_detected(self):
        approved = _receipt(approval_plan_digest="1" * 64)
        self.assertIsNone(check_plan(approved, "1" * 64))
        self.assertIsNotNone(check_plan(approved, "2" * 64))

    def test_preparation_is_not_completion(self):
        prepared = _receipt(outcome="held", completed=None, claims={"prepared": True})
        self.store.append(prepared, library_uuid=LIB)
        records = [r for r in self._chain() if r["outcome"] == "held"]
        self.assertEqual(len(records), 1)
        self.assertIsNone(records[0]["completed"])
        self.assertTrue(records[0]["claims"]["prepared"])
        # and it is not a completion: the outcome field says held.

    def test_recovery_linkage_recorded(self):
        linked = _receipt(
            outcome="failed",
            recovery_ref="journal-tx-1",
            completed="2026-12-27T01:00:00+00:00",
        )
        self.store.append(linked, library_uuid=LIB)
        (record,) = [r for r in self._chain() if r["recovery_ref"]]
        self.assertEqual(record["recovery_ref"], "journal-tx-1")

    def test_superseding_correction_visible_without_rewrite(self):
        original = _receipt()
        self.store.append(original, library_uuid=LIB)
        before = self._chain()
        correction = supersedes(
            original,
            correction={"facts": "corrected"},
            outcome="held",
            completed=None,
        )
        self.store.append(correction, library_uuid=LIB)
        after = self._chain()
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual(after[0], before[0])  # original untouched
        self.assertEqual(after[-1]["predecessors"], [original.event_id])


class TestVectorsAndMapping(unittest.TestCase):
    def test_vectors_are_digest_stable(self):
        vectors = synthetic_vectors()
        self.assertEqual(len(vectors), 6)
        self.assertEqual(
            [vector["digest"] for vector in vectors],
            [
                "def772b4bcdf2cfcb7351dcd35ff22bc5d2224bd832cccfdcc1ed394ef607ab1",
                "eb24388bc9e6faf72c7a637c3e1f07705ba58ff9e53d0cecb6fc06341436bd66",
                "a780cdec82443b293d68e240f013f2ac97eff0dd69201f8b6238fc411119b982",
                "013a97153c2dabcb81c8aa0e525d123cc737e88289c243ecbb5d6fd8ab77796f",
                "09eabce9403aa33a446842cb00a95ff71dab62623c89e3c1f380095d2f5f5a2a",
                "97257f83d6eac1353e9236070105cc337c0dd9b6e80dc18e4440856ca5fd7f99",
            ],
        )
        for vector in vectors:
            self.assertEqual(vector["digest"], receipt_digest(vector["receipt"]))

    def test_premis_summary_maps_without_claiming_conformance(self):
        (vector,) = [
            v for v in synthetic_vectors() if v["receipt"]["action"] == "repair"
        ]
        summary = to_premis_summary(vector["receipt"])
        self.assertEqual(summary["premis"], "aligned, not conformant")
        self.assertEqual(summary["event"]["type"], "repair")
        self.assertEqual(
            summary["objects"][0]["characteristics"]["fixity"]["messageDigest"],
            "bb" * 32,
        )


class TestPreservationReviewRegressions(unittest.TestCase):
    """The 2026-12-27 preservation review's fixes, pinned."""

    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = PreservationStore(os.path.join(self.root, "ledger.jsonl"))

    def test_forged_import_line_faces_the_contract(self):
        forged = {
            "schema_version": 1,
            "event_id": "a" * 32,
            "idempotency_key": "b" * 32,
            "library_uuid": LIB,
            "record_uuid": RECORD,
            "action": "alchemy",
            "outcome": "completed",
            "completed": None,
            "objects": [
                {
                    "object_id": "o",
                    "algorithm": "sha256",
                    "digest": "zz",
                    "size": -5,
                    "storage_ref": "/etc/passwd",
                    "provenance": "weird",
                }
            ],
            "facts": {"password": "hunter2"},
            "approval_plan_digest": "short",
        }
        with self.assertRaises(ValueError):
            self.store.import_events(json.dumps(forged), library_uuid=LIB)
        self.assertEqual(self.store.read(library_uuid=LIB).receipts, ())

    def test_real_book_titles_pass_the_storage_ref(self):
        receipt = _receipt(
            objects=(
                EventObject(
                    object_id="o",
                    digest="a" * 64,
                    size=1,
                    storage_ref="Donna Tartt/The Secret History.epub",
                ),
            )
        )
        self.store.append(receipt, library_uuid=LIB)
        (record,) = self.store.read(library_uuid=LIB).receipts
        self.assertEqual(
            record["objects"][0]["storage_ref"], "Donna Tartt/The Secret History.epub"
        )

    def test_tool_serializability_checked_at_construction(self):
        with self.assertRaises(ValueError):
            _receipt(tool={"v": {1, 2}})

    def test_import_refusals_append_nothing(self):
        base = _receipt()
        self.store.append(base, library_uuid=LIB)
        blob = self.store.export_events(library_uuid=LIB)
        # a staged line that duplicates a store event, after a good line
        extra = json.dumps(
            {
                **base.to_payload(),
                "event_id": "c" * 32,
                "idempotency_key": "d" * 32,
            }
        )
        blob = blob + extra
        with self.assertRaises(ValueError):
            self.store.import_events(blob, library_uuid=LIB)
        self.assertEqual(len(self.store.read(library_uuid=LIB).receipts), 1)

    def test_supersedes_inherits_completion_and_merges_facts(self):
        original = _receipt()
        correction = supersedes(
            original, correction={"note": "fix"}, facts={"extra": 1}
        )
        self.assertEqual(correction.completed, original.completed)
        self.assertEqual(correction.facts["correction"]["note"], "fix")
        self.assertEqual(correction.facts["extra"], 1)
        self.assertEqual(correction.superseded_by, original.event_id)

    def test_double_correction_refused(self):
        original = _receipt()
        self.store.append(original, library_uuid=LIB)
        first = supersedes(
            original, correction={"n": 1}, outcome="held", completed=None
        )
        second = supersedes(
            original, correction={"n": 2}, outcome="held", completed=None
        )
        self.store.append(first, library_uuid=LIB)
        with self.assertRaises(ValueError):
            self.store.append(second, library_uuid=LIB)

    def test_chain_digest_scoped_to_the_library_and_safe_when_fresh(self):
        fresh = PreservationStore(os.path.join(self.root, "absent.jsonl"))
        self.assertEqual(
            fresh.chain_digest(library_uuid=LIB), hashlib.sha256(b"").hexdigest()
        )
        self.store.append(_receipt(), library_uuid=LIB)
        before = self.store.chain_digest(library_uuid=LIB)
        self.store.append(_receipt(library_uuid="other"), library_uuid="other")
        self.assertEqual(self.store.chain_digest(library_uuid=LIB), before)


class TestPreservationAuditRegressions(unittest.TestCase):
    """Issue #357: the atomic import, cross-platform containment, the
    validation gaps, and crash-proof reads, pinned."""

    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = PreservationStore(os.path.join(self.root, "ledger.jsonl"))

    def _blob(self, *receipts):
        return "\n".join(json.dumps(r.to_payload()) for r in receipts) + "\n"

    def _pinned(self, n, **kwargs):
        return _receipt(
            event_id=hashlib.sha256(f"{n}".encode()).hexdigest(),
            idempotency_key=hashlib.sha256(f"k{n}".encode()).hexdigest(),
            **kwargs,
        )

    def test_an_out_of_order_import_persists_nothing(self):
        e1 = self._pinned(1)
        e3 = self._pinned(3)
        e2 = self._pinned(2, predecessors=(e3.event_id,))
        with self.assertRaises(ValueError):
            self.store.import_events(self._blob(e1, e2, e3), library_uuid=LIB)
        self.assertEqual(self.store.read(library_uuid=LIB).receipts, ())
        # The ordered form imports whole.
        e2 = self._pinned(2, predecessors=(e1.event_id,))
        e3 = self._pinned(3, predecessors=(e2.event_id,))
        digests = self.store.import_events(self._blob(e1, e2, e3), library_uuid=LIB)
        self.assertEqual(len(digests), 3)

    def test_a_double_supersede_refuses_atomically(self):
        base = self._pinned(1)
        self.store.append(base, library_uuid=LIB)
        s1 = self._pinned(2, superseded_by=base.event_id)
        s2 = self._pinned(3, superseded_by=base.event_id)
        with self.assertRaises(ValueError):
            self.store.import_events(self._blob(s1, s2), library_uuid=LIB)
        (only,) = self.store.read(library_uuid=LIB).receipts
        self.assertEqual(only["event_id"], base.event_id)

    def test_a_supersede_must_name_a_prior_event_and_not_itself(self):
        with self.assertRaises(ValueError):
            self.store.append(_receipt(superseded_by="ghost"), library_uuid=LIB)
        receipt = _receipt()
        with self.assertRaises(ValueError):
            self.store.append(
                _receipt(superseded_by=receipt.event_id), library_uuid=LIB
            )
        self.assertEqual(self.store.read(library_uuid=LIB).receipts, ())

    def test_credential_keys_are_screened_at_depth(self):
        with self.assertRaises(ValueError):
            _receipt(facts={"nested": {"api_token": "x"}})
        with self.assertRaises(ValueError):
            _receipt(claims={"wrap": [{"client_secret": "x"}]})
        with self.assertRaises(ValueError):
            _receipt(facts={1: "not a string key"})

    def test_storage_refs_reject_cross_platform_traversal(self):
        for bad in (
            "..\\..\\etc\\passwd",
            "C:\\Windows\\win.ini",
            "\\\\server\\share",
            "a\x00b",
            "",
            ".",
        ):
            with self.assertRaises(ValueError, msg=bad):
                _receipt(objects=(EventObject(object_id="o", storage_ref=bad, size=1),))

    def test_malformed_receipts_are_rejections_not_crashes(self):
        with self.assertRaises(ValueError):
            _receipt(objects=("not a receipt",))
        # Missing action/outcome is a rejection on the interchange path,
        # not a KeyError (#357).
        forged = {
            "schema_version": 1,
            "event_id": "a" * 32,
            "idempotency_key": "b" * 32,
            "library_uuid": LIB,
            "record_uuid": RECORD,
            "outcome": "completed",
            "completed": "2026-12-27T00:00:00+00:00",
        }
        with self.assertRaises(ValueError):
            self.store.import_events(json.dumps(forged), library_uuid=LIB)
        forged["action"] = "repair"
        del forged["outcome"]
        with self.assertRaises(ValueError):
            self.store.import_events(json.dumps(forged), library_uuid=LIB)
        # A boolean schema_version is not the integer 1 (#357).
        forged["schema_version"] = True
        forged["outcome"] = "completed"
        with self.assertRaises(ValueError):
            self.store.import_events(json.dumps(forged), library_uuid=LIB)
        for bad in (5, ["a"] * 64):
            with self.assertRaises(ValueError):
                _receipt(
                    objects=(EventObject(object_id="o", digest=bad),),
                    outcome="held",
                    completed=None,
                )
        # An interchange object without an object_id is a rejection, not
        # a silently empty identifier (#357).
        forged["objects"] = [{"digest": "a" * 64, "size": 1}]
        with self.assertRaises(ValueError):
            self.store.import_events(json.dumps(forged), library_uuid=LIB)
        for bad_completed in ("", "not-a-date"):
            with self.assertRaises(ValueError):
                _receipt(completed=bad_completed)
        with self.assertRaises(ValueError):
            _receipt(invariants=["abc"])
        with self.assertRaises(ValueError):
            _receipt(superseded_by=["unhashable"])

    def test_reads_survive_hostile_lines(self):
        hostile = (
            b'{"event_id": "ok-line", "library_uuid": "library-uuid-1"}\n'
            b'{"event_id": ["unhashable"], "library_uuid": "library-uuid-1"}\n'
            b'{"event_id": "nan-line", "size": NaN}\n'
            b'{"a": "\xc3'  # torn UTF-8 in the final line
        )
        with open(self.store.path, "wb") as f:
            f.write(hostile)
        coverage = self.store.read(library_uuid=LIB)
        self.assertEqual(coverage.torn_lines, (2, 3, 4))
        (receipt,) = coverage.receipts
        self.assertEqual(receipt["event_id"], "ok-line")
        # The digest chain still rolls over the readable receipts.
        self.assertIsNotNone(self.store.chain_digest(library_uuid=LIB))
        self.assertEqual(
            self.store.export_events(library_uuid=LIB),
            json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n",
        )

    def test_premis_summary_guards_partial_objects(self):
        summary = to_premis_summary({"tool": None, "objects": [{"size": 5}]})
        self.assertEqual(summary["agent"], {"identifier": "unknown"})
        (obj,) = summary["objects"]
        self.assertIsNone(obj["identifier"])
        self.assertEqual(obj["characteristics"], {"size": 5})
        self.assertNotIn("fixity", obj["characteristics"])


class TestImportEventsSinglePass(unittest.TestCase):
    """Bulk import is O(M+N) (#365): one read, one buffered append, one
    fsync, however many receipts the blob carries."""

    def _blob(self, count: int, library_uuid: str) -> str:
        import json

        lines = []
        for n in range(count):
            receipt = make_receipt(
                library_uuid=library_uuid,
                record_uuid=f"record-{n}",
                action="observation",
                outcome="completed",
                completed="2026-12-27T00:00:00+00:00",
                facts={"n": n},
            )
            lines.append(json.dumps(receipt.to_payload()))
        return "\n".join(lines) + "\n"

    def test_import_reads_the_ledger_once(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            store = PreservationStore(os.path.join(td, "ledger.jsonl"))
            library_uuid = "lib-uuid"
            blob = self._blob(5, library_uuid)
            reads = 0
            original_read = PreservationStore.read

            def counting_read(store_self, **kwargs):
                nonlocal reads
                reads += 1
                return original_read(store_self, **kwargs)

            with mock.patch.object(PreservationStore, "read", counting_read):
                digests = store.import_events(blob, library_uuid=library_uuid)
            self.assertEqual(len(digests), 5)
            self.assertEqual(reads, 1)

    def test_import_appends_with_one_fsync(self):
        import json
        import os as os_mod
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            path = os_mod.path.join(td, "ledger.jsonl")
            store = PreservationStore(path)
            blob = self._blob(4, "lib-uuid")
            fsyncs = 0
            real_fsync = os_mod.fsync

            def counting_fsync(fd):
                nonlocal fsyncs
                fsyncs += 1
                return real_fsync(fd)

            with mock.patch.object(os_mod, "fsync", counting_fsync):
                store.import_events(blob, library_uuid="lib-uuid")
            self.assertEqual(fsyncs, 1)
            with open(path, "rb") as stream:
                lines = [ln for ln in stream.read().decode().splitlines() if ln]
            self.assertEqual(len(lines), 4)
            payloads = [json.loads(ln) for ln in lines]
            self.assertEqual([p["facts"]["n"] for p in payloads], [0, 1, 2, 3])

    def test_import_of_nothing_touches_no_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "ledger.jsonl")
            store = PreservationStore(path)
            self.assertEqual(store.import_events("", library_uuid="lib"), ())
            self.assertFalse(os.path.exists(path))


class TestLedgerVerification(unittest.TestCase):
    """#364 Option A: verify() collects every defect in one pass with
    stable codes, and optional fixity consults the live library
    read-only."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.path = os.path.join(self.root, "ledger.jsonl")
        self.store = PreservationStore(self.path)

    def _append_raw(self, raw: str) -> None:
        with open(self.path, "a", encoding="utf-8") as stream:
            stream.write(raw + "\n")

    def _append(self, receipt, **override):
        payload = receipt.to_payload()
        payload.update(override)
        self._append_raw(json.dumps(payload))

    def test_unencodable_receipt_is_a_schema_defect_and_not_hashed(self):
        good = _receipt(event_id="good", idempotency_key="good")
        self._append(good)
        expected = self.store.chain_digest(library_uuid=LIB)
        self._append(
            _receipt(event_id="bad", idempotency_key="bad"),
            facts={"description": "\ud800"},
        )
        self.assertEqual(self.store.read(library_uuid=LIB).torn_lines, (2,))
        self.assertEqual(self.store.chain_digest(library_uuid=LIB), expected)
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        self.assertEqual(
            [finding.code for finding in result.findings], ["LEDGER-SCHEMA"]
        )
        self.assertEqual(result.chain_digest, expected)

    def test_clean_ledger_verifies_with_matching_chain_digest(self):
        first = _receipt(event_id="e1", idempotency_key="k1")
        second = _receipt(event_id="e2", idempotency_key="k2", predecessors=["e1"])
        self._append(first)
        self._append(second)
        result = self.store.verify(library_uuid=LIB)
        self.assertTrue(result.valid)
        self.assertEqual(result.receipt_count, 2)
        self.assertEqual(result.chain_digest, self.store.chain_digest(library_uuid=LIB))
        self.assertFalse(result.fixity_checked)
        self.assertEqual([f.code for f in result.findings], [])

    def test_every_defect_is_collected_in_one_pass(self):
        self._append_raw("{not json\n")
        good = _receipt(event_id="e1", idempotency_key="k1")
        self._append(good)
        self._append(good, event_id="e1", idempotency_key="k1")  # duplicate id
        self._append(_receipt(event_id="e3", idempotency_key="k1"))  # key reuse
        self._append(
            _receipt(event_id="e4", idempotency_key="k4", predecessors=["ghost"])
        )
        self._append(
            _receipt(event_id="e5", idempotency_key="k5", superseded_by="ghost")
        )
        self._append_raw('{"schema_version": 1}\n')
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        codes = [f.code for f in result.findings]
        self.assertIn("LEDGER-TORN", codes)
        self.assertIn("LEDGER-DUPLICATE-EVENT", codes)
        self.assertIn("LEDGER-IDEMPOTENCY-REUSE", codes)
        self.assertIn("LEDGER-MISSING-PREDECESSOR", codes)
        self.assertIn("LEDGER-SUPERSEDE-DANGLING", codes)
        self.assertIn("LEDGER-SCHEMA", codes)
        self.assertEqual(
            len([f for f in result.findings if f.code == "LEDGER-SCHEMA"]), 1
        )

    def test_foreign_lines_are_informational_only(self):
        self._append(_receipt(event_id="e1", idempotency_key="k1"))
        self._append(
            _receipt(event_id="f1", idempotency_key="kf1", library_uuid="other")
        )
        result = self.store.verify(library_uuid=LIB)
        self.assertTrue(result.valid)
        self.assertEqual(result.receipt_count, 1)
        self.assertEqual([f.code for f in result.findings], ["LEDGER-FOREIGN"])

    def test_predecessor_cycle_is_reported_once(self):
        self._append(_receipt(event_id="e1", idempotency_key="k1", predecessors=["e2"]))
        self._append(_receipt(event_id="e2", idempotency_key="k2", predecessors=["e1"]))
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        cycles = [f for f in result.findings if f.code == "LEDGER-PREDECESSOR-CYCLE"]
        self.assertEqual(len(cycles), 1)

    def test_supersede_self_is_refused_as_a_finding(self):
        self._append(_receipt(event_id="e1", idempotency_key="k1", superseded_by="e1"))
        result = self.store.verify(library_uuid=LIB)
        codes = [f.code for f in result.findings]
        self.assertIn("LEDGER-SUPERSEDE-SELF", codes)
        self.assertFalse(result.valid)

    def test_fixity_reads_each_file_once_per_verification(self):
        class _FakeDB:
            db_path = os.path.join(self.root, "metadata.db")

        stored = Path(self.root, "book.epub")
        # Two DISTINCT active objects sharing one file: both are checked
        # (in receipt order, so the mismatch names its own event) and
        # the digest cache reads the file once per verification (#388).
        for event, obj_id, data in (
            ("e1", "fmt-EPUB-1", b"old"),
            ("e2", "fmt-EPUB-2", b"new"),
        ):
            obj = EventObject(
                object_id=obj_id,
                digest=hashlib.sha256(data).hexdigest(),
                storage_ref=stored.name,
                provenance="verified",
                size=len(data),
            )
            self._append(_receipt(event_id=event, idempotency_key=event, objects=[obj]))
        for data, mismatch in ((b"old", "e2"), (b"new", "e1")):
            stored.write_bytes(data)
            with patch("builtins.open", wraps=open) as opened:
                result = self.store.verify(library_uuid=LIB, db=_FakeDB())
            self.assertEqual(
                [f.event_id for f in result.findings if f.code == "FIXITY-MISMATCH"],
                [mismatch],
            )
            self.assertEqual(result.fixity_objects_skipped, 0)
            reads = [c for c in opened.call_args_list if c.args[0] == str(stored)]
            self.assertEqual(len(reads), 1)

    def test_fixity_checks_only_the_active_representation(self):
        # #389: a format replacement chain (same object_id with a later
        # verified receipt) and a superseded receipt are history; live
        # fixity consults the active receipt alone instead of failing
        # permanently on every library that ever replaced a format.
        class _FakeDB:
            db_path = os.path.join(self.root, "metadata.db")

        stored = Path(self.root, "book.epub")
        receipts = []
        for event, data in (("e1", b"old"), ("e2", b"new")):
            obj = EventObject(
                object_id="fmt-EPUB",
                digest=hashlib.sha256(data).hexdigest(),
                storage_ref=stored.name,
                provenance="verified",
                size=len(data),
            )
            receipts.append(
                _receipt(event_id=event, idempotency_key=event, objects=[obj])
            )
            self._append(receipts[-1])
        stored.write_bytes(b"new")
        result = self.store.verify(library_uuid=LIB, db=_FakeDB())
        self.assertEqual(
            [f.code for f in result.findings if f.code.startswith("FIXITY-")], []
        )
        self.assertEqual(result.fixity_objects_skipped, 1)
        self.assertTrue(result.valid)
        # A superseding correction moves the active representation to
        # itself: the superseded event's objects are skipped too.
        self._append(
            supersedes(
                receipts[1],
                correction={"reason": "the replacement receipt, corrected"},
                event_id="e3",
                idempotency_key="e3",
                objects=[
                    EventObject(
                        object_id="fmt-EPUB",
                        digest=hashlib.sha256(b"repaired").hexdigest(),
                        storage_ref=stored.name,
                        provenance="verified",
                        size=8,
                    )
                ],
            )
        )
        stored.write_bytes(b"repaired")
        result = self.store.verify(library_uuid=LIB, db=_FakeDB())
        self.assertEqual(
            [f.code for f in result.findings if f.code.startswith("FIXITY-")], []
        )
        self.assertEqual(result.fixity_objects_skipped, 2)
        self.assertTrue(result.valid)

    def test_unverifiable_or_superseded_receipts_do_not_hide_active_fixity(self):
        class Catalogue:
            db_path = os.path.join(self.root, "metadata.db")

        stored = Path(self.root, "book.epub")
        obj = EventObject(
            object_id="EPUB",
            digest=hashlib.sha256(b"good").hexdigest(),
            storage_ref=stored.name,
        )
        stored.write_bytes(b"changed")
        self._append(_receipt(event_id="first", idempotency_key="first", objects=[obj]))
        self._append(
            _receipt(
                event_id="missing-location",
                idempotency_key="missing-location",
                objects=[EventObject(object_id="EPUB", digest=obj.digest)],
            )
        )
        self._append(
            _receipt(
                event_id="missing-digest",
                idempotency_key="missing-digest",
                objects=[EventObject(object_id="EPUB", storage_ref=stored.name)],
            )
        )
        later = _receipt(event_id="later", idempotency_key="later", objects=[obj])
        self._append(later)
        self._append(
            supersedes(
                later, correction={}, event_id="replace", idempotency_key="replace"
            )
        )
        result = self.store.verify(library_uuid=LIB, db=Catalogue())
        self.assertFalse(result.valid)
        self.assertEqual(
            [(f.code, f.event_id) for f in result.findings],
            [("FIXITY-MISMATCH", "first")],
        )

    def test_stat_fixity_reports_filesystem_errors(self):
        class Catalogue:
            db_path = os.path.join(self.root, "metadata.db")

        stored = Path(self.root, "book.epub")
        stored.write_bytes(b"book")
        obj = EventObject(
            object_id="EPUB",
            digest=hashlib.sha256(b"book").hexdigest(),
            storage_ref=stored.name,
            size=4,
        )
        self._append(_receipt(objects=[obj]))
        real_lstat = os.lstat
        for error, expected in (
            (PermissionError("access failure"), "FIXITY-UNREADABLE"),
            (FileNotFoundError("vanished"), "FIXITY-MISSING"),
        ):

            def fail_at_payload(path, *args, failure=error, **kwargs):
                if os.fspath(path) == str(stored):
                    raise failure
                return real_lstat(path, *args, **kwargs)

            with (
                self.subTest(expected=expected),
                patch("cquarry.preservation.os.lstat", side_effect=fail_at_payload),
                patch("cquarry.preservation._contained_path", return_value=str(stored)),
            ):
                result = self.store.verify(
                    library_uuid=LIB, db=Catalogue(), fixity_mode="stat"
                )
                self.assertFalse(result.valid)
                self.assertEqual([f.code for f in result.findings], [expected])

    def test_stat_fixity_never_reads_payload_bytes(self):
        # #393 Option A: stat mode verifies containment, presence, and
        # the recorded byte size via lstat alone -- a size drift and a
        # missing file are found, no payload byte is ever read, and the
        # returned mode says so, so a structural pass is never mistaken
        # for cryptographic fixity.
        class _FakeDB:
            db_path = os.path.join(self.root, "metadata.db")

        stored = Path(self.root, "book.epub")
        obj = EventObject(
            object_id="fmt-EPUB",
            digest=hashlib.sha256(b"payload").hexdigest(),
            storage_ref=stored.name,
            provenance="verified",
            size=7,
        )
        self._append(_receipt(event_id="e1", idempotency_key="e1", objects=[obj]))
        stored.write_bytes(b"drifted")  # 7 bytes: same size, different bytes
        with patch("builtins.open", wraps=open) as opened:
            result = self.store.verify(
                library_uuid=LIB, db=_FakeDB(), fixity_mode="stat"
            )
        self.assertEqual(result.fixity_mode, "stat")
        self.assertTrue(result.fixity_checked)
        self.assertEqual(
            [f.code for f in result.findings if f.code.startswith("FIXITY-")], []
        )
        reads = [c for c in opened.call_args_list if c.args[0] == str(stored)]
        self.assertEqual(reads, [])
        stored.write_bytes(b"drifted!")
        result = self.store.verify(library_uuid=LIB, db=_FakeDB(), fixity_mode="stat")
        self.assertEqual(
            [f.code for f in result.findings if f.code.startswith("FIXITY-")],
            ["FIXITY-SIZE-MISMATCH"],
        )
        self.assertFalse(result.valid)
        # a missing file is still found in stat mode
        stored.unlink()
        result = self.store.verify(library_uuid=LIB, db=_FakeDB(), fixity_mode="stat")
        self.assertEqual(
            [f.code for f in result.findings if f.code.startswith("FIXITY-")],
            ["FIXITY-MISSING"],
        )
        # full mode still hashes: the same-size drift IS a mismatch there
        stored.write_bytes(b"drifted")
        result = self.store.verify(library_uuid=LIB, db=_FakeDB())
        self.assertEqual(
            [f.code for f in result.findings if f.code.startswith("FIXITY-")],
            ["FIXITY-MISMATCH"],
        )
        self.assertEqual(result.fixity_mode, "full")
        with self.assertRaises(ValueError):
            self.store.verify(library_uuid=LIB, db=_FakeDB(), fixity_mode="fast")

    def test_fixity_reports_missing_and_matching_bytes(self):
        from cquarry.preservation import EventObject

        stored = os.path.join(self.root, "book.epub")
        digest = hashlib.sha256(b"cover to bytes").hexdigest()
        with open(stored, "wb") as handle:
            handle.write(b"cover to bytes")
        relpath = os.path.relpath(stored, self.root)
        receipt = _receipt(
            event_id="e1",
            idempotency_key="k1",
            objects=[
                EventObject(
                    object_id="fmt-EPUB-record-uuid-1",
                    digest=digest,
                    size=14,
                    storage_ref=relpath,
                    provenance="verified",
                )
            ],
        )
        self._append(receipt)
        # No db: no fixity claim.
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.fixity_checked)

        # With a db whose library root holds the bytes: no fixity finding.
        class _FakeDB:
            db_path = os.path.join(self.root, "metadata.db")

        result = self.store.verify(library_uuid=LIB, db=_FakeDB())
        self.assertTrue(result.fixity_checked)
        self.assertNotIn("FIXITY-MISMATCH", [f.code for f in result.findings])
        self.assertNotIn("FIXITY-MISSING", [f.code for f in result.findings])
        # Now mutate the bytes: a mismatch finding, ledger untouched.
        with open(stored, "ab") as handle:
            handle.write(b"tampered")
        result = self.store.verify(library_uuid=LIB, db=_FakeDB())
        self.assertIn("FIXITY-MISMATCH", [f.code for f in result.findings])
        self.assertEqual(result.receipt_count, 1)

    def test_to_dict_round_trip(self):
        self._append(_receipt(event_id="e1", idempotency_key="k1"))
        payload = self.store.verify(library_uuid=LIB).to_dict()
        self.assertEqual(payload["valid"], True)
        self.assertEqual(payload["receipt_count"], 1)
        self.assertIsInstance(payload["findings"], list)

    # -- #379: the six verify() defects -----------------------------------

    def test_multi_predecessor_cycle_is_found(self):
        # B -> (A, C), C -> B: the cycle hides behind B's second edge;
        # the old preds[0]-only walk settled B on A and saw nothing.
        self._append(_receipt(event_id="e1", idempotency_key="k1"))
        self._append(
            _receipt(event_id="e2", idempotency_key="k2", predecessors=["e1", "e3"])
        )
        self._append(_receipt(event_id="e3", idempotency_key="k3", predecessors=["e2"]))
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        self.assertIn("LEDGER-PREDECESSOR-CYCLE", [f.code for f in result.findings])

    def test_self_loop_through_a_second_edge_is_found(self):
        self._append(_receipt(event_id="e1", idempotency_key="k1"))
        self._append(
            _receipt(event_id="e2", idempotency_key="k2", predecessors=["e1", "e2"])
        )
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        self.assertIn("LEDGER-PREDECESSOR-CYCLE", [f.code for f in result.findings])

    def test_clean_multi_edge_chains_stay_valid(self):
        # diamond: C -> (A, B), B -> A -- acyclic, must not false-positive
        self._append(_receipt(event_id="e1", idempotency_key="k1"))
        self._append(_receipt(event_id="e2", idempotency_key="k2", predecessors=["e1"]))
        self._append(
            _receipt(event_id="e3", idempotency_key="k3", predecessors=["e1", "e2"])
        )
        result = self.store.verify(library_uuid=LIB)
        self.assertTrue(result.valid, [f.code for f in result.findings])

    def test_forward_predecessor_reference_is_a_finding(self):
        # line 1 names line 2: append() refuses it, so must verify()
        self._append(_receipt(event_id="e1", idempotency_key="k1", predecessors=["e2"]))
        self._append(_receipt(event_id="e2", idempotency_key="k2"))
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        self.assertIn("LEDGER-FORWARD-REF", [f.code for f in result.findings])

    def test_double_supersede_is_a_finding(self):
        self._append(_receipt(event_id="e1", idempotency_key="k1"))
        self._append(_receipt(event_id="e2", idempotency_key="k2", superseded_by="e1"))
        self._append(_receipt(event_id="e3", idempotency_key="k3", superseded_by="e1"))
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        self.assertIn("LEDGER-SUPERSEDE-DUPLICATE", [f.code for f in result.findings])

    def test_forward_supersede_reference_is_a_finding(self):
        self._append(_receipt(event_id="e1", idempotency_key="k1", superseded_by="e2"))
        self._append(_receipt(event_id="e2", idempotency_key="k2"))
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        self.assertIn("LEDGER-FORWARD-REF", [f.code for f in result.findings])

    def test_fixity_refuses_symlink_escapes(self):
        from cquarry.preservation import EventObject

        secret = os.path.join(self.root, "outside.txt")
        with open(secret, "wb") as handle:
            handle.write(b"EXTERNAL")
        escape = os.path.join(self.root, "library", "escape.epub")
        os.makedirs(os.path.dirname(escape))
        os.symlink(secret, escape)
        digest = hashlib.sha256(b"EXTERNAL").hexdigest()
        receipt = _receipt(
            event_id="e1",
            idempotency_key="k1",
            objects=[
                EventObject(
                    object_id="fmt-EPUB-record-uuid-1",
                    digest=digest,
                    size=8,
                    storage_ref="escape.epub",
                    provenance="verified",
                )
            ],
        )
        self._append(receipt)

        class _FakeDB:
            db_path = os.path.join(self.root, "library", "metadata.db")

        Path(_FakeDB.db_path).parent.mkdir(parents=True, exist_ok=True)
        Path(_FakeDB.db_path).write_bytes(b"x")
        result = self.store.verify(library_uuid=LIB, db=_FakeDB())
        self.assertFalse(result.valid)
        self.assertIn("FIXITY-UNSAFE-REF", [f.code for f in result.findings])

    def test_fixity_reports_unreadable_bytes_not_a_crash(self):
        from cquarry.preservation import EventObject

        stored = os.path.join(self.root, "book.epub")
        digest = hashlib.sha256(b"locked bytes").hexdigest()
        with open(stored, "wb") as handle:
            handle.write(b"locked bytes")
        relpath = os.path.relpath(stored, self.root)
        receipt = _receipt(
            event_id="e1",
            idempotency_key="k1",
            objects=[
                EventObject(
                    object_id="fmt-EPUB-record-uuid-1",
                    digest=digest,
                    size=12,
                    storage_ref=relpath,
                    provenance="verified",
                )
            ],
        )
        self._append(receipt)

        class _FakeDB:
            db_path = os.path.join(self.root, "metadata.db")

        Path(_FakeDB.db_path).write_bytes(b"x")
        os.chmod(stored, 0o000)
        try:
            if os.geteuid() == 0:
                self.skipTest("root reads anything; the unreadable state is untestable")
            result = self.store.verify(library_uuid=LIB, db=_FakeDB())
            self.assertFalse(result.valid)
            self.assertIn("FIXITY-UNREADABLE", [f.code for f in result.findings])
        finally:
            os.chmod(stored, 0o644)

    def test_null_invariants_is_a_schema_finding(self):
        self._append(_receipt(event_id="e1", idempotency_key="k1"), invariants=None)
        result = self.store.verify(library_uuid=LIB)
        self.assertFalse(result.valid)
        self.assertIn("LEDGER-SCHEMA", [f.code for f in result.findings])

    def test_whitespace_storage_ref_is_refused_at_construction(self):
        with self.assertRaises(ValueError):
            _receipt(
                event_id="e1",
                idempotency_key="k1",
                objects=[
                    EventObject(
                        object_id="o",
                        digest="a" * 64,
                        storage_ref="   ",
                        provenance="verified",
                    )
                ],
            )


if __name__ == "__main__":
    unittest.main()
