"""Crash-durable write recovery (issue #303).

Unit coverage for the journal lifecycle, plus the process-level fault
matrix the issue demands: children die at every durable checkpoint with
``os._exit`` (process death, not a catchable exception) and a fresh
process after them must converge to before or after, or hold explicitly.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cquarry._write_recovery import (
    JOURNAL_DIR,
    RecoveryJournal,
    RecoveryOp,
    RecoveryPendingError,
    scan_journals,
)
from cquarry.db import CalibreDB
from cquarry.recovery import interrupted_transactions
from cquarry.write import WritableCalibreDB, create_library

_CHILD = """
import os, sys
sys.path.insert(0, {src!r})
os.environ["PYTHONPATH"] = {src!r}
from cquarry.write import WritableCalibreDB

path = {db!r}
with WritableCalibreDB(path) as wdb:
    with wdb.batch():
{work}
"""


def _child(src, db, work, crash_at):
    env = dict(os.environ)
    env["PYTHONPATH"] = src
    env["CQUARRY_TEST_CRASH_AFTER"] = crash_at
    script = _CHILD.format(src=src, db=db, work=work)
    return subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        timeout=120,
        check=False,  # exit 97 IS the expected crash signal
    )


class TestRecoveryBase(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
        self.path = create_library(os.path.join(self.root, "lib"))
        old = Path(self.root) / "old.epub"
        old.write_bytes(b"ORIGINAL-BYTES")
        self.replacement = Path(self.root) / "new.epub"
        self.replacement.write_bytes(b"REPLACEMENT-BYTES")
        with WritableCalibreDB(self.path) as wdb:
            self.book = wdb.add_book("Alpha", ["A"], formats=[str(old)])
        with CalibreDB(self.path) as db:
            self.old_digest = db.format_hash(self.book, "EPUB")
        self.target = self._format_path()

    def _format_path(self):
        with CalibreDB(self.path) as db:
            return Path(db.get_format_path(self.book, "EPUB"))

    def _digest(self, path):
        import hashlib

        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def _journals(self):
        return scan_journals(self.path)

    def _swap(self, crash_at, **kwargs):
        replacement = str(self.replacement)
        work = f"        wdb.replace_format_file({self.book}, 'EPUB', {replacement!r})"
        return _child(self.src, self.path, work, crash_at, **kwargs)

    def _recover(self):
        with WritableCalibreDB(self.path) as wdb:
            return wdb.recover_interrupted()


class TestFormatSwapCrashMatrix(TestRecoveryBase):
    def test_intent_crash_converges_before(self):
        result = self._swap("journal_intent")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertEqual(self._digest(self.target), self.old_digest)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._digest(self.target), self.old_digest)
        self.assertEqual(self._journals(), [])

    def test_backup_noted_crash_converges_before(self):
        result = self._swap("journal_noted")
        self.assertEqual(result.returncode, 97)
        # The backup temp dir died with the process's ExitStack cleanup?
        # No: the cleanup never ran, the temp dir survives on disk.
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._digest(self.target), self.old_digest)
        self.assertEqual(self._journals(), [])

    def test_installed_crash_converges_before(self):
        result = self._swap("journal_installed")
        self.assertEqual(result.returncode, 97)
        self.assertEqual(self._digest(self.target), self._digest(self.replacement))
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._digest(self.target), self.old_digest)
        self.assertEqual(self._journals(), [])

    def test_pre_commit_crash_converges_before(self):
        result = self._swap("pre_commit")
        self.assertEqual(result.returncode, 97)
        self.assertEqual(self._digest(self.target), self._digest(self.replacement))
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._digest(self.target), self.old_digest)
        with CalibreDB(self.path) as db:
            row = db.get_book(self.book)
        self.assertEqual(row["formats"], ["EPUB"])  # rows rolled back

    def test_post_commit_crash_converges_after(self):
        result = self._swap("post_commit")
        self.assertEqual(result.returncode, 97)
        self.assertEqual(self._digest(self.target), self._digest(self.replacement))
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        # The committed after-state stands.
        self.assertEqual(self._digest(self.target), self._digest(self.replacement))
        with CalibreDB(self.path) as db:
            self.assertEqual(
                db.format_hash(self.book, "EPUB"), self._digest(self.replacement)
            )
        self.assertEqual(self._journals(), [])

    def test_recovery_is_idempotent(self):
        self._swap("journal_installed")
        self._recover()
        self._recover()
        self.assertEqual(self._journals(), [])
        self.assertEqual(self._digest(self.target), self.old_digest)

    def test_external_edit_holds(self):
        self._swap("journal_installed")
        self.target.write_bytes(b"TAMPERED-AFTER-THE-FACT")
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("neither recorded digest", report[0].reasons[0])
        # Held journals stay until a person decides; the bytes are untouched.
        self.assertEqual(
            self._digest(self.target), self._digest_of(b"TAMPERED-AFTER-THE-FACT")
        )
        self.assertNotEqual(self._journals(), [])

    def _digest_of(self, data):
        import hashlib

        return hashlib.sha256(data).hexdigest()

    def test_unresolved_journal_blocks_the_book(self):
        self._swap("journal_installed")
        with (
            self.assertRaises(RecoveryPendingError),
            WritableCalibreDB(self.path) as wdb,
            wdb.batch(),
        ):
            wdb.replace_format_file(self.book, "EPUB", str(self.replacement))
        # A different book is not blocked.
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            wdb.set_tags(self.book, ["x"])  # any non-journaled write passes
        self._recover()
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            wdb.replace_format_file(self.book, "EPUB", str(self.replacement))

    def test_read_side_sees_the_interrupted_plan(self):
        self._swap("journal_installed")
        with CalibreDB(self.path) as db:
            records = interrupted_transactions(db)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["verdict"], "converged_before")
        self.assertEqual(records[0]["ops"][0]["kind"], "format_swap")


class TestPathRepairCrashMatrix(TestRecoveryBase):
    """update_path repairs a drifted layout; drift is created with raw
    SQL (rows moved, directory moved the other way) so the child's
    repair has real work and a real pre-transaction state."""

    def _drift(self):
        with CalibreDB(self.path) as db:
            rel = db.get_book(self.book)["path"]
        root = Path(self.path).parent
        drifted = root / "A" / "Wrong Name (1)"
        os.rename(root / rel, drifted)
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "UPDATE books SET path = ? WHERE id = ?",
                ("A/Wrong Name (1)", self.book),
            )
        return rel  # the canonical rel the repair will restore

    def _repair_child(self, crash_at):
        work = f"        wdb.update_path({self.book})"
        self._drift()
        return _child(self.src, self.path, work, crash_at)

    def test_move_crash_pre_commit_restores_the_pre_transaction_state(self):
        canonical = self._drift()
        drifted = Path(self.path).parent / "A" / "Wrong Name (1)"
        result = _child(
            self.src,
            self.path,
            f"        wdb.update_path({self.book})",
            "pre_commit",
        )
        self.assertEqual(result.returncode, 97)
        # The repair moved the dir back to the canonical spot, then the
        # process died before the commit: rows still say the drifted path.
        self.assertTrue((Path(self.path).parent / canonical).is_dir())
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        # Converged-before: exactly the drifted-but-whole pre-tx state.
        self.assertTrue(drifted.is_dir())
        self.assertFalse((Path(self.path).parent / canonical).is_dir())
        with CalibreDB(self.path) as db:
            self.assertEqual(db.get_book(self.book)["path"], "A/Wrong Name (1)")
        self.assertEqual(self._journals(), [])
        # The drift is re-fixable by a normal repair.
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            self.assertTrue(wdb.update_path(self.book))
        self.assertTrue((Path(self.path).parent / canonical).is_dir())

    def test_intent_crash_leaves_the_layout(self):
        canonical = self._drift()
        result = _child(
            self.src,
            self.path,
            f"        wdb.update_path({self.book})",
            "journal_intent",
        )
        self.assertEqual(result.returncode, 97)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        # Nothing destructive ran: the pre-transaction layout stands.
        self.assertTrue((Path(self.path).parent / "A" / "Wrong Name (1)").is_dir())
        self.assertFalse((Path(self.path).parent / canonical).is_dir())
        self.assertEqual(self._journals(), [])


class TestJournalLifecycle(TestRecoveryBase):
    def test_complete_reaps_staging_and_record(self):
        os.makedirs(os.path.join(os.path.dirname(self.path), JOURNAL_DIR))
        backup = Path(self.target).parent / "backup.bin"
        backup.write_bytes(b"old")
        journal = RecoveryJournal.create(
            self.path,
            "uuid-x",
            [
                RecoveryOp(
                    kind="format_swap",
                    book_id=self.book,
                    fmt="EPUB",
                    target_rel=os.path.relpath(self.target, os.path.dirname(self.path)),
                    old_sha256="0" * 64,
                    new_sha256="1" * 64,
                )
            ],
        )
        journal.note_backup(0, os.path.relpath(backup, os.path.dirname(self.path)))
        self.assertEqual(len(self._journals()), 1)
        journal.complete()
        self.assertEqual(self._journals(), [])
        self.assertFalse(backup.exists())

    def test_corrupt_journal_is_reported_never_deleted(self):
        root = os.path.join(os.path.dirname(self.path), JOURNAL_DIR)
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "broken.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertTrue(os.path.exists(os.path.join(root, "broken.json")))
        with (
            self.assertRaises(RecoveryPendingError),
            WritableCalibreDB(self.path) as wdb,
            wdb.batch(),
        ):
            wdb.replace_format_file(self.book, "EPUB", str(self.replacement))

    def test_foreign_journal_is_held_not_touched(self):
        root = os.path.join(os.path.dirname(self.path), JOURNAL_DIR)
        os.makedirs(root, exist_ok=True)
        payload = {
            "schema_version": 1,
            "tx_id": "foreign",
            "library_uuid": "another-library",
            "created": "x",
            "ops": [
                {
                    "kind": "format_swap",
                    "book_id": self.book,
                    "fmt": "EPUB",
                    "target_rel": os.path.relpath(
                        self.target, os.path.dirname(self.path)
                    ),
                    "old_sha256": "0" * 64,
                    "new_sha256": "1" * 64,
                    "stage": "installed",
                }
            ],
            "status": "in_flight",
        }
        with open(os.path.join(root, "foreign.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f)
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertTrue(report[0].foreign)
        self.assertTrue(os.path.exists(os.path.join(root, "foreign.json")))

    def test_journal_write_failure_aborts_before_destruction(self):
        # Disk full at the journal write: the operation never starts.
        from unittest.mock import patch

        def full(self):
            raise OSError(errno_ENOSPC())

        def errno_ENOSPC():
            import errno

            return errno.ENOSPC

        with (
            WritableCalibreDB(self.path) as wdb,
            patch.object(RecoveryJournal, "_write", full),
            self.assertRaises(OSError),
            wdb.batch(),
        ):
            wdb.replace_format_file(self.book, "EPUB", str(self.replacement))
        self.assertEqual(self._digest(self.target), self.old_digest)
        self.assertEqual(self._journals(), [])

    def test_normal_operation_leaves_no_journal(self):
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            wdb.replace_format_file(self.book, "EPUB", str(self.replacement))
        self.assertEqual(self._journals(), [])
        self.assertEqual(self._digest(self.target), self._digest(self.replacement))


class TestRecoveryReviewRegressions(TestRecoveryBase):
    """The 2026-12-27 write-path review's fixes, pinned."""

    def test_journal_failure_after_install_still_restores(self):
        from unittest.mock import patch

        def broken_note(self, index):
            raise OSError("disk full at the worst moment")

        with (
            WritableCalibreDB(self.path) as wdb,
            patch.object(RecoveryJournal, "note_installed", broken_note),
            self.assertRaises(OSError),
            wdb.batch(),
        ):
            wdb.replace_format_file(self.book, "EPUB", str(self.replacement))
        # The undo entry was registered before the failing note, so the
        # old bytes are back and no journal survived.
        self.assertEqual(self._digest(self.target), self.old_digest)
        self.assertEqual(self._journals(), [])

    def test_commit_window_classified_by_the_row_witness(self):
        # A crash between conn.commit() and note_committed: the journal
        # has no committed marker, but the data row already carries the
        # new size. Recovery must keep the committed work.
        self._swap("post_commit")
        journals = self._journals()
        self.assertEqual(len(journals), 1)
        _path, journal = journals[0]
        # Rewind the record to the window: installed, marker absent.
        journal.payload.pop("committed", None)
        journal._write()
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["converged_after"])
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._digest(self.target), self._digest(self.replacement))

    def test_rolled_back_rows_in_the_window_converge_before(self):
        self._swap("journal_installed")
        _path, journal = self._journals()[0]
        journal.payload.pop("committed", None)
        journal._write()
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["converged_before"])
        self._recover()
        self.assertEqual(self._digest(self.target), self.old_digest)

    def test_malformed_journal_holds_not_tracebacks(self):
        root = os.path.join(os.path.dirname(self.path), JOURNAL_DIR)
        os.makedirs(root, exist_ok=True)
        payload = {
            "schema_version": 1,
            "tx_id": "poisoned",
            "library_uuid": None,
            "created": "x",
            "ops": [{"kind": "format_swap", "book_id": 1, "bogus_field": 1}],
            "status": "in_flight",
        }
        with open(os.path.join(root, "poisoned.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f)
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        with CalibreDB(self.path) as db:
            records = interrupted_transactions(db)
        self.assertEqual(records[0]["verdict"], "held")

    def test_traversal_record_is_rejected(self):
        root = os.path.join(os.path.dirname(self.path), JOURNAL_DIR)
        os.makedirs(root, exist_ok=True)
        payload = {
            "schema_version": 1,
            "tx_id": "traverse",
            "library_uuid": None,
            "created": "x",
            "ops": [
                {
                    "kind": "format_swap",
                    "book_id": 1,
                    "fmt": "EPUB",
                    "target_rel": "../../etc/passwd",
                    "old_sha256": "0" * 64,
                    "new_sha256": "1" * 64,
                }
            ],
            "status": "in_flight",
        }
        with open(os.path.join(root, "traverse.json"), "w", encoding="utf-8") as f:
            json.dump(payload, f)
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("escapes", report[0].reasons[0])

    def test_acknowledge_held_unblocks(self):
        self._swap("journal_installed")
        self.target.write_bytes(b"TAMPERED")
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
            self.assertEqual([r.verdict for r in report], ["held"])
            self.assertTrue(wdb.acknowledge_held(report[0].tx_id))
            self.assertFalse(wdb.acknowledge_held(report[0].tx_id))
        self.assertEqual(self._journals(), [])
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            wdb.replace_format_file(self.book, "EPUB", str(self.replacement))
        # The acknowledged bytes stay on disk as the human left them.
        acknowledged = list(
            Path(os.path.dirname(self.path), JOURNAL_DIR).glob("*.acknowledged")
        )
        self.assertEqual(len(acknowledged), 1)


if __name__ == "__main__":
    unittest.main()
