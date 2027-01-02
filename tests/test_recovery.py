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
from unittest import mock

from cquarry import _write_paths, _write_recovery
from cquarry._write_recovery import (
    JOURNAL_DIR,
    RecoveryJournal,
    RecoveryOp,
    RecoveryPendingError,
    load_journal,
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

_CHILD_NOBATCH = """
import os, sys
sys.path.insert(0, {src!r})
os.environ["PYTHONPATH"] = {src!r}
from cquarry.write import WritableCalibreDB

path = {db!r}
with WritableCalibreDB(path) as wdb:
{work}
"""


def _child_nobatch(src, db, work, crash_at):
    env = dict(os.environ)
    env["PYTHONPATH"] = src
    env["CQUARRY_TEST_CRASH_AFTER"] = crash_at
    script = _CHILD_NOBATCH.format(src=src, db=db, work=work)
    return subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )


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

    def _digest_of(self, data):
        import hashlib

        return hashlib.sha256(data).hexdigest()

    def _swap(self, crash_at, **kwargs):
        replacement = str(self.replacement)
        work = f"        wdb.replace_format_file({self.book}, 'EPUB', {replacement!r})"
        return _child(self.src, self.path, work, crash_at, **kwargs)

    def _recover(self):
        with WritableCalibreDB(self.path) as wdb:
            return wdb.recover_interrupted()

    def _forge(self, name, payload):
        root = os.path.join(os.path.dirname(self.path), JOURNAL_DIR)
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, name)
        with open(path, "w") as f:
            json.dump(payload, f)
        return path

    def _swap_op(self, target, stage, old_bytes, new_bytes, book=None):
        import hashlib

        return {
            "kind": "format_swap",
            "book_id": self.book if book is None else book,
            "fmt": "EPUB",
            "target_rel": os.path.relpath(target, os.path.dirname(self.path)),
            "old_sha256": hashlib.sha256(old_bytes).hexdigest(),
            "new_sha256": hashlib.sha256(new_bytes).hexdigest(),
            "new_size": len(new_bytes),
            "stage": stage,
        }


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
        # The staging journal of setUp's add_book already created the
        # journal root (and completed its own record away).
        os.makedirs(
            os.path.join(os.path.dirname(self.path), JOURNAL_DIR), exist_ok=True
        )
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


_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


class TestQueueCrashMatrix(TestRecoveryBase):
    """Phase 2 (v3.5.0): the post-commit queue journals. Every deferred
    queue op dies at its durable checkpoints and a fresh process must
    converge to before (reap) or after (replay the uninstalled work),
    or hold explicitly."""

    def _cover(self, crash_at):
        png = repr(_PNG)
        work = f"        wdb.set_cover({self.book}, {png})"
        return _child(self.src, self.path, work, crash_at)

    def test_cover_intent_crash_holds(self):
        # Covers have no safe row witness, so even a pure intent crash
        # (nothing ran, rows rolled back) holds for a person instead of
        # being reaped on a guess.
        result = self._cover("journal_intent")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertFalse((Path(self.target).parent / "cover.jpg").exists())
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertFalse((Path(self.target).parent / "cover.jpg").exists())
        with WritableCalibreDB(self.path) as wdb:
            for entry in wdb.recovery_status():
                self.assertTrue(wdb.acknowledge_held(entry.tx_id))
        self.assertEqual(self._journals(), [])

    def test_cover_post_commit_crash_replays_the_write(self):
        result = self._cover("post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertFalse((Path(self.target).parent / "cover.jpg").exists())
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        # The committed after-state is the truth: recovery placed the
        # staged bytes and the catalogued flag stands.
        self.assertEqual(
            self._digest(Path(self.target).parent / "cover.jpg"),
            self._digest_of(_PNG),
        )
        with CalibreDB(self.path) as db:
            self.assertEqual(db.get_book(self.book)["has_cover"], 1)
        self.assertEqual(self._journals(), [])

    def test_cover_mid_queue_crash_replays(self):
        result = self._cover("queue_cover_0")
        self.assertEqual(result.returncode, 97, result.stderr)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(
            self._digest(Path(self.target).parent / "cover.jpg"),
            self._digest_of(_PNG),
        )
        self.assertEqual(self._journals(), [])

    def test_cover_window_without_a_marker_holds(self):
        # A cover op has no safe row witness for the commit window: an
        # earlier setter in the same batch moves the stamp the lone-verb
        # witness read, and replaying from a misread deletes a cover the
        # rolled-back catalog still owns. The window holds for a person
        # instead (issue #303 review).
        self._cover("post_commit")
        _path, journal = self._journals()[0]
        journal.payload.pop("committed", None)
        journal._write()
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("no row witness", report[0].reasons[0])
        # Nothing was touched; the explicit escape unblocks the book.
        self.assertFalse((Path(self.target).parent / "cover.jpg").exists())
        with WritableCalibreDB(self.path) as wdb:
            self.assertTrue(wdb.acknowledge_held(report[0].tx_id))
            wdb.set_cover(self.book, _PNG)
        self.assertEqual(
            self._digest(Path(self.target).parent / "cover.jpg"),
            self._digest_of(_PNG),
        )

    def test_pre_commit_cover_journal_never_replays(self):
        # The review's data-loss shape, pinned structurally: a
        # marker-absent cover journal has no safe row witness (earlier
        # batch verbs can move any stamp a lone verb would read), so it
        # always holds -- recovery never replays a cover removal or a
        # placement for rows it cannot prove committed.
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            wdb.set_cover(self.book, _PNG)
        cover = Path(self.target).parent / "cover.jpg"
        result = self._cover("journal_intent")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertTrue(cover.is_file())
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertTrue(cover.is_file())
        with CalibreDB(self.path) as db:
            self.assertEqual(db.get_book(self.book)["has_cover"], 1)
        # The records remain until acknowledged; retire them so the
        # suite's other fixtures in this class stay clean.
        with WritableCalibreDB(self.path) as wdb:
            for entry in wdb.recovery_status():
                self.assertTrue(wdb.acknowledge_held(entry.tx_id))
        self.assertEqual(self._journals(), [])


class TestRelayoutCrashMatrix(TestRecoveryBase):
    """update_title's queued relayout: the already-serializable tuple
    gains its journal, and a crash mid-move resumes the stem renames."""

    def _title(self, crash_at):
        work = f"        wdb.update_title({self.book}, 'Renamed Title')"
        return _child(self.src, self.path, work, crash_at)

    def _new_dir(self):
        with CalibreDB(self.path) as db:
            rel = db.get_book(self.book)["path"]
        return Path(self.path).parent / rel

    def test_intent_crash_converges_before(self):
        before = self._new_dir()
        result = self._title("journal_intent")
        self.assertEqual(result.returncode, 97, result.stderr)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertTrue(before.is_dir())
        self.assertEqual(self._journals(), [])

    def test_post_commit_crash_replays_the_move(self):
        result = self._title("post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        with CalibreDB(self.path) as db:
            rel = db.get_book(self.book)["path"]
        new_dir = Path(self.path).parent / rel
        self.assertFalse(new_dir.exists())  # the move never ran
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertTrue(new_dir.is_dir())
        self.assertEqual(
            [p.name for p in new_dir.iterdir() if not p.name.startswith(".")],
            ["Renamed Title - A.epub"],
        )
        self.assertEqual(self._journals(), [])

    def test_mid_move_crash_resumes_the_renames(self):
        # Crash between the directory move and the stem renames: the
        # fresh process finds the new directory with the OLD stem and
        # the resume replay finishes the recorded renames.
        result = self._title("relayout_moved")
        self.assertEqual(result.returncode, 97, result.stderr)
        with CalibreDB(self.path) as db:
            rel = db.get_book(self.book)["path"]
        new_dir = Path(self.path).parent / rel
        self.assertTrue(new_dir.is_dir())
        self.assertIn("Alpha - A.epub", [p.name for p in new_dir.iterdir()])
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(
            [p.name for p in new_dir.iterdir() if not p.name.startswith(".")],
            ["Renamed Title - A.epub"],
        )
        self.assertEqual(self._journals(), [])


class TestFormatQueueCrashMatrix(TestRecoveryBase):
    """Trash moves, original saves, untracked creation: the row witnesses
    classify the commit window, and replay finishes the file work."""

    def _trash_removal(self, crash_at):
        work = f"        wdb.remove_format({self.book}, 'EPUB', delete_files='trash')"
        return _child(self.src, self.path, work, crash_at)

    def _trash_file(self):
        return Path(self.path).parent / ".caltrash" / "f" / str(self.book) / "epub"

    def test_removal_intent_crash_converges_before(self):
        result = self._trash_removal("journal_intent")
        self.assertEqual(result.returncode, 97, result.stderr)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertTrue(self.target.is_file())
        self.assertFalse(self._trash_file().exists())
        self.assertEqual(self._journals(), [])

    def test_removal_post_commit_crash_replays_the_trash_move(self):
        result = self._trash_removal("post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertTrue(self.target.is_file())
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertFalse(self.target.exists())
        self.assertTrue(self._trash_file().is_file())
        with CalibreDB(self.path) as db:
            self.assertEqual(db.get_book(self.book)["formats"], [])
        self.assertEqual(self._journals(), [])

    def test_removal_commit_window_resolves_through_the_row_witness(self):
        self._trash_removal("post_commit")
        _path, journal = self._journals()[0]
        journal.payload.pop("committed", None)
        journal._write()
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        # The batch's DELETE is committed: the absent data row proves the
        # after-state even without the marker.
        self.assertEqual([r.verdict for r in report], ["converged_after"])
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertTrue(self._trash_file().is_file())

    def _save_original(self, crash_at):
        work = f"        wdb.save_original_format({self.book}, 'EPUB')"
        return _child(self.src, self.path, work, crash_at)

    def _original_file(self):
        return Path(self.target).parent / "Alpha - A.original_epub"

    def test_original_save_post_commit_crash_replays_the_copy(self):
        result = self._save_original("post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertFalse(self._original_file().exists())
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._digest(self._original_file()), self._digest(self.target))
        self.assertEqual(self._journals(), [])

    def _add_pdf(self, crash_at):
        pdf = Path(self.root) / "doc.pdf"
        pdf.write_bytes(b"%PDF-1.4\n%fake")
        work = f"        wdb.add_format_file({self.book}, 'PDF', {str(pdf)!r})"
        return _child(self.src, self.path, work, crash_at)

    def _pdf_path(self):
        return Path(self.target).parent / "Alpha - A.pdf"

    def test_untracked_creation_crash_converges_before(self):
        result = self._add_pdf("journal_installed")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertTrue(self._pdf_path().is_file())  # placed, rows rolled back
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertFalse(self._pdf_path().exists())
        self.assertEqual(self._journals(), [])

    def test_untracked_creation_committed_keeps_the_file(self):
        result = self._add_pdf("post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertTrue(self._pdf_path().is_file())
        with CalibreDB(self.path) as db:
            self.assertEqual(db.get_book(self.book)["formats"], ["EPUB", "PDF"])
        self.assertEqual(self._journals(), [])


class TestPermanentRemovalRetry(TestRecoveryBase):
    def _add_pdf(self, wdb):
        pdf = Path(self.root) / "second.pdf"
        pdf.write_bytes(b"PDF")
        wdb.add_format_file(self.book, "PDF", str(pdf))
        with CalibreDB(self.path) as fresh:
            return Path(fresh.get_format_path(self.book, "PDF"))

    def test_partial_removal_surfaces_and_can_retry(self):
        from unittest.mock import patch

        with WritableCalibreDB(self.path) as wdb:
            pdf = self._add_pdf(wdb)
            directory = self.target.parent

            def fail_after_one_child(path, *, ignore_errors=False):
                self.assertEqual(Path(path), directory)
                self.target.unlink()
                if not ignore_errors:
                    raise PermissionError("cannot remove remaining files")

            with (
                patch("cquarry._write_paths.shutil.rmtree", fail_after_one_child),
                self.assertRaisesRegex(PermissionError, "cannot remove remaining"),
            ):
                wdb.remove_book(self.book, delete_files="permanent")

            with CalibreDB(self.path) as fresh:
                self.assertIsNone(fresh.get_book(self.book))
            self.assertFalse(self.target.exists())
            self.assertTrue(pdf.is_file())
            (pending,) = wdb.pending_file_operations()
            self.assertEqual(pending.action, "removal")
            self.assertEqual(pending.book_id, self.book)
            self.assertTrue(wdb.recovery_status())
            self.assertEqual(wdb.flush_pending_file_operations(), 1)
            self.assertFalse(directory.exists())
            self.assertEqual(wdb.pending_file_operations(), ())
            self.assertEqual(wdb.recovery_status(), ())

    def test_retry_after_directory_already_removed(self):
        import shutil
        from unittest.mock import patch

        directory = self.target.parent
        real_rmtree = shutil.rmtree

        def fail_after_removal(path, *, ignore_errors=False):
            self.assertEqual(Path(path), directory)
            real_rmtree(path)
            if not ignore_errors:
                raise OSError("failure after removing directory")

        with WritableCalibreDB(self.path) as wdb:
            with (
                patch("cquarry._write_paths.shutil.rmtree", fail_after_removal),
                self.assertRaisesRegex(OSError, "failure after removing directory"),
                wdb.batch(),
            ):
                wdb.remove_book(self.book, delete_files="permanent")

            self.assertFalse(directory.exists())
            self.assertEqual(len(wdb.pending_file_operations()), 1)
            self.assertTrue(wdb.recovery_status())
            self.assertEqual(wdb.flush_pending_file_operations(), 1)
            self.assertEqual(wdb.pending_file_operations(), ())
            self.assertEqual(wdb.recovery_status(), ())

    @unittest.skipUnless(
        os.name == "posix" and os.geteuid() != 0,
        "requires POSIX permissions and an unprivileged process",
    )
    def test_permission_failure_surfaces_and_can_retry(self):
        directory = self.target.parent
        with WritableCalibreDB(self.path) as wdb:
            pdf = self._add_pdf(wdb)
            original_mode = directory.stat().st_mode
            directory.chmod(0o555)
            try:
                if os.access(directory, os.W_OK):
                    self.skipTest("filesystem does not enforce directory permissions")
                with self.assertRaises(PermissionError):
                    wdb.remove_book(self.book, delete_files="permanent")
                with CalibreDB(self.path) as fresh:
                    self.assertIsNone(fresh.get_book(self.book))
                self.assertTrue(self.target.exists())
                self.assertTrue(pdf.exists())
                self.assertEqual(len(wdb.pending_file_operations()), 1)
                self.assertTrue(wdb.recovery_status())
            finally:
                directory.chmod(original_mode)
            self.assertEqual(wdb.flush_pending_file_operations(), 1)
            self.assertFalse(directory.exists())
            self.assertEqual(wdb.pending_file_operations(), ())
            self.assertEqual(wdb.recovery_status(), ())


class TestBookStagingCrashMatrix(TestRecoveryBase):
    """add_book's staged directory: the staging journal records every
    file and digest before bytes land; a rolled-back pass's staging is
    verified then removed, committed staging is kept."""

    def _add(self, crash_at):
        # Distinct bytes: the byte-identical re-import refusal fires
        # before anything is written (issue #10's never-imported-twice
        # invariant), so the staged book must not reuse setUp's source.
        fresh = Path(self.root) / "staged.epub"
        fresh.write_bytes(b"STAGED-BYTES")
        work = f"        wdb.add_book('Staged', ['S'], formats=[{str(fresh)!r}])"
        return _child(self.src, self.path, work, crash_at)

    def _staged_dir(self):
        matches = [
            p
            for p in (Path(self.path).parent / "S").glob("*")
            if p.is_dir() and p.name.startswith("Staged (")
        ]
        return matches[0] if matches else None

    def test_stage_intent_crash_leaves_nothing(self):
        result = self._add("journal_intent")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertIsNone(self._staged_dir())
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._journals(), [])

    def test_stage_installed_crash_removes_the_verified_staging(self):
        result = self._add("journal_installed")
        self.assertEqual(result.returncode, 97, result.stderr)
        staged = self._staged_dir()
        self.assertIsNotNone(staged)  # bytes landed, rows rolled back
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertFalse(staged.exists())
        self.assertEqual(self._journals(), [])

    def test_stage_committed_keeps_the_book(self):
        result = self._add("post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        staged = self._staged_dir()
        self.assertIsNotNone(staged)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertTrue(staged.is_dir())
        with CalibreDB(self.path) as db:
            self.assertEqual(db.get_book(2)["title"], "Staged")
        self.assertEqual(self._journals(), [])

    def test_unrecorded_bytes_in_the_staging_hold(self):
        result = self._add("journal_installed")
        self.assertEqual(result.returncode, 97, result.stderr)
        staged = self._staged_dir()
        (staged / "dropped.txt").write_text("not ours")
        # The classification reads converged-before (rows rolled back);
        # the verification that refuses foreign bytes fires at restore
        # time, and the staged directory survives untouched.
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("unrecorded bytes", report[0].reasons[0])
        self.assertTrue(staged.is_dir())  # never touched automatically

    def test_tampered_staged_bytes_hold(self):
        result = self._add("journal_installed")
        self.assertEqual(result.returncode, 97, result.stderr)
        staged = self._staged_dir()
        next(staged.glob("*.epub")).write_bytes(b"tampered")
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("changed after the record", report[0].reasons[0])
        self.assertTrue(staged.is_dir())


class TestOpfQueueCrashMatrix(TestRecoveryBase):
    """backup_metadata's sidecar writes install pre-commit; the honest
    no-row-witness window holds instead of guessing."""

    def _backup(self, crash_at):
        # backup_metadata owns its per-book transactions: no batch wrapper.
        work = f"    wdb.backup_metadata(book_ids=[{self.book}])"
        return _child_nobatch(self.src, self.path, work, crash_at)

    def _opf(self):
        return Path(self.target).parent / "metadata.opf"

    def test_opf_intent_crash_reaps(self):
        result = self._backup("journal_intent")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertFalse(self._opf().exists())
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._journals(), [])

    def test_opf_installed_without_a_marker_holds(self):
        # The install ran and the commit never landed (or its outcome is
        # unknowable): a sidecar has no row witness, so the window holds
        # for a person instead of guessing a restore.
        result = self._backup("journal_installed")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertTrue(self._opf().is_file())
        kept = self._digest(self._opf())
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("without a commit marker", report[0].reasons[0])
        self.assertEqual(self._digest(self._opf()), kept)  # untouched
        # The explicit escape retires the record; a normal backup then works.
        with WritableCalibreDB(self.path) as wdb:
            self.assertTrue(wdb.acknowledge_held(report[0].tx_id))
            self.assertEqual(
                wdb.backup_metadata(book_ids=[self.book])["written"], [self.book]
            )

    def test_opf_post_commit_crash_reaps(self):
        result = self._backup("post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertTrue(self._opf().is_file())
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertTrue(self._opf().is_file())
        self.assertEqual(self._journals(), [])


class TestWitnessRegressions(TestRecoveryBase):
    """The 2026-12-27 phase-2 review's window defects, pinned: rows that
    pre-exist a batch survive its rollback, so stem pairs -- never
    existence -- decide the commit window."""

    def test_original_overwrite_crash_keeps_the_old_original(self):
        # save_original_format overwrites a previously saved original:
        # the row pre-exists the batch, so a marker-absent record cannot
        # witness the window and must never replay (which would destroy
        # the old rollback safety net with the current file's bytes).
        with WritableCalibreDB(self.path) as wdb:
            wdb.save_original_format(self.book, "EPUB")
        old_original = Path(self.target).parent / "Alpha - A.original_epub"
        first_bytes = old_original.read_bytes()
        result = _child(
            self.src,
            self.path,
            f"        wdb.save_original_format({self.book}, 'EPUB')",
            "journal_intent",
        )
        self.assertEqual(result.returncode, 97, result.stderr)
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("matches both recorded stems", report[0].reasons[0])
        self.assertEqual(old_original.read_bytes(), first_bytes)
        # The committed marker short-circuits: the same overwrite that
        # lands replays cleanly.
        with WritableCalibreDB(self.path) as wdb:
            for entry in wdb.recovery_status():
                self.assertTrue(wdb.acknowledge_held(entry.tx_id))
            wdb.save_original_format(self.book, "EPUB")
        self.assertEqual(self._journals(), [])

    def test_readded_format_restore_crash_keeps_the_current_file(self):
        # The trashed format was re-added with different bytes: a
        # rolled-back restore must not replay (which would overwrite the
        # current file with the trashed bytes and consume the trash).
        with WritableCalibreDB(self.path) as wdb:
            wdb.remove_format(self.book, "EPUB", delete_files="trash")
        readded = Path(self.root) / "readded.epub"
        readded.write_bytes(b"NEWER-BYTES")
        with WritableCalibreDB(self.path) as wdb:
            wdb.add_format_file(self.book, "EPUB", str(readded))
        current = Path(self.target)
        self.assertEqual(self._digest(current), self._digest(readded))
        result = _child(
            self.src,
            self.path,
            f"        wdb.move_format_from_trash({self.book}, 'EPUB')",
            "journal_intent",
        )
        self.assertEqual(result.returncode, 97, result.stderr)
        # The re-added row pre-exists the restore batch and its stem is
        # the row's own, so the window cannot be witnessed: hold, never
        # overwrite the current file with the trashed bytes.
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        # The crash landed at the restore journal's intent; the cleanup
        # entry's journal was never created.
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertEqual(self._digest(current), self._digest(readded))
        self.assertTrue(
            (
                Path(self.path).parent / ".caltrash" / "f" / str(self.book) / "epub"
            ).is_file()
        )
        with WritableCalibreDB(self.path) as wdb:
            for entry in wdb.recovery_status():
                self.assertTrue(wdb.acknowledge_held(entry.tx_id))
        self.assertEqual(self._journals(), [])

    def test_two_relayouts_in_one_batch_replay_in_order(self):
        # A committed marker skips the row witnesses outright: a second
        # relayout of the same book in one batch would otherwise hold
        # spuriously against a path it never recorded.
        work = (
            f"        wdb.update_title({self.book}, 'First Title')\n"
            f"        wdb.update_title({self.book}, 'Second Title')"
        )
        result = _child(self.src, self.path, work, "post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        report = self._recover()
        self.assertEqual(sorted(r.verdict for r in report), ["recovered", "recovered"])
        with CalibreDB(self.path) as db:
            rel = db.get_book(self.book)["path"]
        final = Path(self.path).parent / rel
        self.assertEqual(
            [p.name for p in final.iterdir() if not p.name.startswith(".")],
            ["Second Title - A.epub"],
        )
        self.assertEqual(self._journals(), [])


class TestTrashRestoreCrashMatrix(TestRecoveryBase):
    """move_book_from_trash's queued move replays through the journal."""

    def _trash_first(self):
        with WritableCalibreDB(self.path) as wdb:
            wdb.remove_book(self.book, delete_files="trash")
        self.assertEqual(self._journals(), [])  # the removal flush completed

    def test_restore_post_commit_crash_replays_the_move(self):
        self._trash_first()
        trash_dir = Path(self.path).parent / ".caltrash" / "b" / str(self.book)
        self.assertTrue(trash_dir.is_dir())
        result = _child(
            self.src,
            self.path,
            f"        wdb.move_book_from_trash({self.book})",
            "post_commit",
        )
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertTrue(trash_dir.is_dir())  # the move never ran
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        with CalibreDB(self.path) as db:
            rel = db.get_book(self.book)["path"]
        self.assertTrue((Path(self.path).parent / rel).is_dir())
        self.assertFalse(trash_dir.exists())
        self.assertEqual(self._journals(), [])


class TestPendingGuardRegressions(TestRecoveryBase):
    """Issue #354: the write verbs v3.5.0's guard wave missed, the
    recovery verbs' batch refusal, and the public type exports."""

    def _leave_unresolved(self):
        result = self._swap("journal_intent")
        self.assertEqual(result.returncode, 97, result.stderr)
        self.assertEqual(len(self._journals()), 1)

    def test_relayout_setters_refuse_under_an_unresolved_journal(self):
        self._leave_unresolved()
        with WritableCalibreDB(self.path) as wdb:
            with self.assertRaises(RecoveryPendingError):
                wdb.update_title(self.book, "Beta")
            with self.assertRaises(RecoveryPendingError):
                wdb.set_authors(self.book, ["B"])
            with self.assertRaises(RecoveryPendingError):
                wdb.rename_entity("authors", "A", "B")
            with self.assertRaises(RecoveryPendingError):
                wdb.remove_entity_everywhere("authors", "A")
        # Nothing moved: the format file still sits at the recorded path.
        self.assertTrue(self.target.exists())

    def test_format_row_verbs_refuse_under_an_unresolved_journal(self):
        self._leave_unresolved()
        with WritableCalibreDB(self.path) as wdb:
            with self.assertRaises(RecoveryPendingError):
                wdb.add_format(self.book, "PDF", "Alpha - A", 5)
            with self.assertRaises(RecoveryPendingError):
                wdb.set_format(self.book, "EPUB", "Alpha - A", 99)
            with self.assertRaises(RecoveryPendingError):
                wdb.save_original_format(self.book, "EPUB")
            # The row-only path (delete_files=None) refuses like the
            # file-removing one does.
            with self.assertRaises(RecoveryPendingError):
                wdb.remove_format(self.book, "EPUB")

    def test_restore_database_refuses_under_an_unresolved_journal(self):
        from cquarry.write import restore_database

        self._leave_unresolved()
        with self.assertRaises(RecoveryPendingError):
            restore_database(os.path.dirname(self.path))

    def test_recovery_verbs_refuse_inside_a_batch(self):
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            with self.assertRaises(RuntimeError):
                wdb.recovery_status()
            with self.assertRaises(RuntimeError):
                wdb.recover_interrupted()
            with self.assertRaises(RuntimeError):
                wdb.acknowledge_held("no-such-tx")

    def test_recovery_types_are_exported(self):
        from cquarry.recovery import (
            RecoveryOp as ReadRecoveryOp,
        )
        from cquarry.recovery import (
            RecoveryPendingError as ReadPending,
        )
        from cquarry.recovery import (
            RecoveryReport as ReadReport,
        )
        from cquarry.write import (
            RecoveryOp,
            RecoveryPendingError,
            RecoveryReport,
        )

        self.assertIs(RecoveryPendingError, ReadPending)
        self.assertIs(RecoveryReport, ReadReport)
        self.assertIs(RecoveryOp, ReadRecoveryOp)


class TestContainmentRegressions(TestRecoveryBase):
    """Issue #355: forged ids and records hold; symlinks and traversal
    never steer recovery I/O outside the library."""

    def test_acknowledge_held_refuses_unsafe_ids(self):
        victim = Path(self.root) / "lib" / "victim.json"
        victim.write_text('{"important": true}')
        with WritableCalibreDB(self.path) as wdb:
            for bad in ("../victim", "/tmp/victim", "..", "a/b", ""):
                with self.assertRaises(ValueError):
                    wdb.acknowledge_held(bad)
        self.assertTrue(victim.exists())

    def test_a_forged_tx_id_holds_instead_of_writing_outside(self):
        outside = Path(self.root) / "outside_victim"
        outside.write_text("{}")
        self._forge(
            "legit.json",
            {
                "schema_version": 1,
                "tx_id": f"../{outside.name}",
                "library_uuid": None,
                "created": "x",
                "ops": [],
                "status": "in_flight",
            },
        )
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertTrue(outside.exists())  # nothing renamed outside
        # Convergence refuses to run and never crashes the pass.
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        self.assertEqual([r.verdict for r in report], ["held"])

    def test_a_symlinked_journal_directory_holds(self):
        root = os.path.dirname(self.path)
        real = os.path.join(self.root, "elsewhere")
        os.makedirs(os.path.join(real, JOURNAL_DIR), exist_ok=True)
        os.rmdir(os.path.join(root, JOURNAL_DIR))  # setUp's add_book left it
        os.symlink(real, os.path.join(root, JOURNAL_DIR))
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        with (
            self.assertRaises(RecoveryPendingError),
            WritableCalibreDB(self.path) as wdb,
        ):
            wdb.set_format(self.book, "EPUB", "Alpha - A", 5)

    def test_a_symlinked_journal_file_holds(self):
        root = os.path.join(os.path.dirname(self.path), JOURNAL_DIR)
        os.makedirs(root, exist_ok=True)
        os.symlink(
            os.path.join(self.root, "real.json"), os.path.join(root, "link.json")
        )
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])

    def test_a_non_directory_journal_directory_blocks_writes(self):
        root = os.path.dirname(self.path)
        blocker = os.path.join(root, JOURNAL_DIR)
        os.rmdir(blocker)  # setUp's add_book left the real directory
        with open(blocker, "w") as f:
            f.write("not a directory")
        with (
            self.assertRaises(RecoveryPendingError),
            WritableCalibreDB(self.path) as wdb,
        ):
            wdb.set_format(self.book, "EPUB", "Alpha - A", 5)
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])

    def test_malformed_op_records_fail_closed(self):
        good = self._format_path()
        old = b"ORIGINAL-BYTES"
        cases = [
            ["not an object"],
            [{"kind": "format_swap", "book_id": True, "fmt": "EPUB"}],
            [{"kind": "format_swap", "fmt": "EPUB"}],
            [{"kind": "format_swap", "book_id": 1, "target_rel": 123}],
            [{"kind": "relayout", "book_id": 1, "renames": "bad"}],
            [{"kind": "relayout", "book_id": 1, "renames": [["EPUB", "../escape"]]}],
            [self._swap_op(good, "installed", old, b"NEW", book="../x")],
        ]
        for ops in cases:
            self._forge(
                "malformed.json",
                {
                    "schema_version": 1,
                    "tx_id": "malformed",
                    "library_uuid": None,
                    "created": "x",
                    "ops": ops,
                    "status": "in_flight",
                },
            )
            with WritableCalibreDB(self.path) as wdb:
                report = wdb.recovery_status()
            self.assertEqual([r.verdict for r in report], ["held"], ops)
            with WritableCalibreDB(self.path) as wdb:
                wdb.recover_interrupted()  # must not raise
            os.unlink(
                os.path.join(os.path.dirname(self.path), JOURNAL_DIR, "malformed.json")
            )

    def test_a_backslash_traversal_recorded_path_holds(self):
        self._forge(
            "backslash.json",
            {
                "schema_version": 1,
                "tx_id": "backslash",
                "library_uuid": None,
                "created": "x",
                "ops": [
                    {
                        "kind": "format_swap",
                        "book_id": self.book,
                        "fmt": "EPUB",
                        "target_rel": "..\\..\\outside",
                        "old_sha256": "a" * 64,
                        "new_sha256": "b" * 64,
                        "new_size": 3,
                        "stage": "installed",
                    }
                ],
                "status": "in_flight",
            },
        )
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("escapes the library", report[0].reasons[0])


class TestClassificationRegressions(TestRecoveryBase):
    """Issue #356: strictest-verdict aggregation and the witnesses that
    used to misclassify same-size swaps, disagreed repairs, and stranded
    preserve_original artifacts."""

    def test_a_multi_op_journal_holds_when_any_op_was_externally_edited(self):
        t1 = self._format_path()
        t2 = Path(self.root) / "second.epub"
        t2.write_bytes(b"SECOND-BYTES")
        with WritableCalibreDB(self.path) as wdb:
            b2 = wdb.add_book("Beta", ["B"], formats=[str(t2)])
        t2 = self._format_path_for(b2)
        t2.write_bytes(b"EXTERNAL-EDIT-MUST-NOT-BE-OVERWRITTEN")
        self._forge(
            "multi.json",
            {
                "schema_version": 1,
                "tx_id": "multi",
                "library_uuid": None,
                "created": "x",
                "ops": [
                    self._swap_op(t1, "intent", b"ORIGINAL-BYTES", b"NEW-BYTES-1"),
                    self._swap_op(
                        t2, "installed", b"SECOND-BYTES", b"NEW-BYTES-2", book=b2
                    ),
                ],
                "status": "in_flight",
            },
        )
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        with WritableCalibreDB(self.path) as wdb:
            wdb.recover_interrupted()
        self.assertEqual(t2.read_bytes(), b"EXTERNAL-EDIT-MUST-NOT-BE-OVERWRITTEN")

    def _format_path_for(self, book):
        with CalibreDB(self.path) as db:
            return Path(db.get_format_path(book, "EPUB"))

    def _same_size_child(self, crash_at):
        same = Path(self.root) / "same.epub"
        same.write_bytes(b"REPLACEMENT-AA")  # 14 bytes, like the original
        work = f"        wdb.replace_format_file({self.book}, 'EPUB', {str(same)!r})"
        return _child(self.src, self.path, work, crash_at)

    def test_a_same_size_uncommitted_swap_never_converges_after(self):
        result = self._same_size_child("journal_installed")
        self.assertEqual(result.returncode, 97, result.stderr)
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        # The ambiguous new bytes stay in place (nothing was restored).
        self.assertEqual(self._digest(self.target), self._digest_of(b"REPLACEMENT-AA"))

    def test_an_identical_byte_committed_swap_converges_after(self):
        import hashlib

        digest = hashlib.sha256(b"ORIGINAL-BYTES").hexdigest()
        self._forge(
            "identical.json",
            {
                "schema_version": 1,
                "tx_id": "identical",
                "library_uuid": None,
                "created": "x",
                "committed": True,
                "ops": [
                    {
                        "kind": "format_swap",
                        "book_id": self.book,
                        "fmt": "EPUB",
                        "target_rel": os.path.relpath(
                            self._format_path(), os.path.dirname(self.path)
                        ),
                        "old_sha256": digest,
                        "new_sha256": digest,
                        "new_size": 14,
                        "stage": "installed",
                    }
                ],
                "status": "in_flight",
            },
        )
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["converged_after"])

    def test_a_repair_with_rows_on_the_new_path_but_only_the_old_dir_holds(self):
        drifted = "A/Wrong Name (1)"
        self._forge(
            "repair.json",
            {
                "schema_version": 1,
                "tx_id": "repair",
                "library_uuid": None,
                "created": "x",
                "ops": [
                    {
                        "kind": "path_repair",
                        "book_id": self.book,
                        "old_rel_dir": drifted,
                        "new_rel_dir": "A/Alpha (1)",
                        "renames": [],
                        "new_stem": "Alpha - A",
                        "stage": "intent",
                    }
                ],
                "status": "in_flight",
            },
        )
        # The row says the NEW path but only the OLD directory exists.
        with WritableCalibreDB(self.path) as wdb:
            wdb.conn.execute(
                "UPDATE books SET path = ? WHERE id = ?", (drifted, self.book)
            )
        os.makedirs(os.path.join(os.path.dirname(self.path), drifted), exist_ok=True)
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])

    def test_a_pathless_repair_never_journals(self):
        from cquarry._write_paths import _PathRepair

        with WritableCalibreDB(self.path) as wdb:
            wdb._pending_file_changes.append(
                _PathRepair(
                    book_id=self.book,
                    root=Path(self.path).parent,
                    old_rel="",
                    new_rel="A/Alpha (1)",
                    renames=[],
                    new_stem="Alpha - A",
                    has_formats=True,
                )
            )
            # The journal-open pass skips the no-disk repair entirely: the
            # empty old_rel_dir would otherwise strand a permanently held
            # record (#356).
            wdb._open_recovery_journals()
            self.assertEqual(wdb._recovery_journals, [])
        self.assertEqual(scan_journals(self.path), [])

    def test_a_crashed_preserve_original_swap_cleans_up(self):
        repl = Path(self.root) / "repl.epub"
        repl.write_bytes(b"PRESERVE-REPLACEMENT")
        work = (
            f"        wdb.replace_format_file({self.book}, 'EPUB', {str(repl)!r},"
            " preserve_original=True)"
        )
        result = _child(self.src, self.path, work, "journal_installed")
        self.assertEqual(result.returncode, 97, result.stderr)
        book_dir = self._format_path().parent
        untracked = list(book_dir.glob("*.original_epub"))
        staging = list(book_dir.glob(".cquarry-format-*"))
        self.assertEqual(len(untracked), 1)
        self.assertEqual(len(staging), 1)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(list(book_dir.glob("*.original_epub")), [])
        self.assertEqual(list(book_dir.glob(".cquarry-format-*")), [])
        # The stranded artifacts no longer block a later swap.
        with WritableCalibreDB(self.path) as wdb:
            self.assertTrue(
                wdb.replace_format_file(
                    self.book, "EPUB", str(repl), preserve_original=True
                )
            )


class TestAudit412Regressions(TestRecoveryBase):
    """#412: the v3.13.2 recovery regressions -- a rename-only repair's
    commit window, forged created_dirs, and the retry tail's bindings."""

    def _drift_stem(self):
        # rename-only drift: the format file and its data row move to a
        # wrong stem inside the same directory, so update_path's repair
        # is a rename-only relayout
        with CalibreDB(self.path) as db:
            fmt_path = Path(db.get_format_path(self.book, "EPUB"))
        os.rename(fmt_path, fmt_path.with_name("Wrong Stem.epub"))
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "UPDATE data SET name = 'Wrong Stem'"
                " WHERE book = ? AND format = 'EPUB'",
                (self.book,),
            )
        return fmt_path.stem

    def test_rename_only_post_commit_crash_converges_after(self):
        stem = self._drift_stem()
        result = _child(
            self.src,
            self.path,
            f"        wdb.update_path({self.book})",
            "post_commit",
        )
        self.assertEqual(result.returncode, 97, result.stderr)
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        with CalibreDB(self.path) as db:
            repaired = Path(db.get_format_path(self.book, "EPUB"))
        self.assertTrue(repaired.is_file())
        self.assertEqual(repaired.stem, stem)
        self.assertEqual(self._journals(), [])

    def test_forged_created_dirs_hold_instead_of_crashing(self):
        self._swap("journal_intent")  # a real journal record to forge
        _path, journal = self._journals()[0]
        journal.payload["ops"][0]["created_dirs"] = 123
        journal._write()
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recovery_status()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("created_dirs", report[0].reasons[0])

    def test_committed_cover_write_with_a_gone_book_converges_after(self):
        # set_cover and remove_book commit in one batch; the crash lands
        # after the commit and before the flush, so the books row the
        # cover witness needs is gone (#383's committed-removal rule)
        png = repr(_PNG)
        work = (
            f"        wdb.set_cover({self.book}, {png})\n"
            f"        wdb.remove_book({self.book})"
        )
        result = _child(self.src, self.path, work, "post_commit")
        self.assertEqual(result.returncode, 97, result.stderr)
        with CalibreDB(self.path) as db:
            count = db.conn.execute(
                "SELECT COUNT(*) FROM books WHERE id = ?", (self.book,)
            ).fetchone()[0]
        self.assertEqual(count, 0)
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        self.assertEqual([r.verdict for r in report], ["recovered"])
        self.assertEqual(self._journals(), [])

    def test_retry_tail_notes_its_installs_across_passes(self):
        # A flush that fails partway leaves a committed retry tail; the
        # next journal pass must keep the tail's bindings so executed
        # ops are noted installed -- a stale intent stage would replay
        # an already-executed op after a later crash. The failure is
        # injected at the flush's crash checkpoint so the queued
        # destinations pass their queue-time collision checks.
        import cquarry._write_paths as paths_mod

        original = paths_mod._maybe_crash

        def explode(point):
            if point == "queue_relayout_0":
                raise RuntimeError("injected flush failure")

        paths_mod._maybe_crash = explode
        try:
            wdb = self.enterContext(WritableCalibreDB(self.path))
            with self.assertRaises(RuntimeError), wdb.batch():
                wdb.update_title(self.book, "Renamed One")
                wdb.update_title(self.book, "Renamed Two")
        finally:
            paths_mod._maybe_crash = original
        self.assertEqual(len(wdb._pending_post_commit), 2)
        # pass 2: the first relayout executes and notes its install;
        # the second still fails on its occupied destination
        (Path(self.path).parent / "A" / "Renamed Two (1)").mkdir()
        with self.assertRaises(ValueError), wdb.batch():
            pass
        self.assertEqual(sorted(self._journal_stages()), ["installed", "intent"])
        # pass 3: the second destination frees; the tail completes
        (Path(self.path).parent / "A" / "Renamed Two (1)").rmdir()
        with wdb.batch():
            pass
        self.assertEqual(self._journals(), [])
        with CalibreDB(self.path) as db:
            self.assertTrue(Path(db.get_format_path(self.book, "EPUB")).is_file())

    def _journal_stages(self):
        stages = []
        for path, journal in self._journals():
            loaded = load_journal(self.path, path)
            self.assertNotIsInstance(loaded, str)
            stages.append(loaded.payload["ops"][0]["stage"])
        return stages


class TestAudit382Containment(TestRecoveryBase):
    """#382: recovery cleanup, replay, and acknowledge containment; the
    forged-record and pending-journal guards."""

    def _external_dir(self):
        outside = Path(self.root) / "outside"
        outside.mkdir(exist_ok=True)
        link = Path(os.path.dirname(self.path)) / "link"
        if not link.is_symlink():
            os.symlink(outside, link)
        return outside, link

    def test_complete_refuses_symlinked_parents(self):
        outside, _link = self._external_dir()
        keep = outside / "backup.bin"
        keep.write_bytes(b"keep me")
        payload = {
            "schema_version": scan_journals.__module__ and 1,
            "tx_id": "tested382",
            "ops": [
                {
                    "kind": "format_swap",
                    "book_id": self.book,
                    "fmt": "EPUB",
                    "target_rel": os.path.join(os.path.basename(self.root), "x.epub"),
                    "backup_rel": os.path.join("link", "backup.bin"),
                    "stage": "installed",
                }
            ],
            "status": "in_flight",
        }
        journal = RecoveryJournal(self.path, "tested382", payload)
        journal.complete()
        self.assertTrue(keep.is_file(), "the external backup must survive")

    def test_replay_ops_refuse_symlinked_paths(self):
        from cquarry._write_paths import _replay_queue_op

        outside, _link = self._external_dir()
        outside_file = outside / "moved.epub"
        outside_file.write_bytes(b"outside")
        root = os.path.dirname(self.path)
        db = type("DB", (), {"conn": CalibreDB(self.path).conn})()
        try:
            for op in (
                RecoveryOp(
                    kind="format_restore",
                    book_id=self.book,
                    fmt="EPUB",
                    src_rel=os.path.join("link", "moved.epub"),
                    dest_rel=os.path.join("A", "Alpha (1)", "x.epub"),
                ),
                RecoveryOp(
                    kind="format_sweep",
                    book_id=self.book,
                    fmt="EPUB",
                    target_rel=os.path.join("link", "moved.epub"),
                ),
            ):
                with self.assertRaises(ValueError):
                    _replay_queue_op(root, db, op)
            self.assertTrue(outside_file.is_file())
        finally:
            db.conn.close()

    def test_acknowledge_held_refuses_symlinks(self):
        from cquarry._write_recovery import RecoveryMixin

        lib_dir = os.path.dirname(self.path)
        root = os.path.join(lib_dir, JOURNAL_DIR)
        real = Path(lib_dir) / "real-journal-dir"
        real.mkdir(exist_ok=True)
        if os.path.islink(root):
            os.unlink(root)
        elif os.path.isdir(root):
            import shutil as _shutil

            _shutil.rmtree(root)
        os.symlink(real, root)
        writer = object.__new__(WritableCalibreDB)
        writer.db_path = self.path
        writer._batch_depth = 0
        writer._dry_run_active = False
        with self.assertRaises(ValueError):
            RecoveryMixin.acknowledge_held(writer, "whatever")
        os.unlink(root)
        os.makedirs(root, exist_ok=True)
        linkfile = os.path.join(root, "symlinked.json")
        os.symlink(os.path.join(self.root, "target.json"), linkfile)
        writer2 = object.__new__(WritableCalibreDB)
        writer2.db_path = self.path
        writer2._batch_depth = 0
        writer2._dry_run_active = False
        with self.assertRaises(ValueError):
            RecoveryMixin.acknowledge_held(writer2, "symlinked")

    def test_forged_files_field_holds_not_crashes(self):
        self._forge(
            "forged382.json",
            {
                "schema_version": 1,
                "tx_id": "forged382",
                "ops": [
                    {
                        "kind": "book_stage",
                        "book_id": 99,
                        "dir_rel": "A/Staged (99)",
                        "files": 123,
                        "stage": "intent",
                    }
                ],
                "status": "in_flight",
            },
        )
        with WritableCalibreDB(self.path) as wdb:
            report = wdb.recover_interrupted()
        held = [r for r in report if r.tx_id == "forged382"]
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0].verdict, "held")
        self.assertTrue(any("files" in reason for reason in held[0].reasons))

    def test_restore_stage_holds_on_subdirectory(self):
        from cquarry._write_recovery import _restore_stage

        stage_rel = os.path.join("A", "Staged (99)")
        stage_dir = Path(os.path.dirname(self.path)) / stage_rel
        (stage_dir / "sub").mkdir(parents=True)
        (stage_dir / "sub" / "book.epub").write_bytes(b"hidden")
        (stage_dir / "alpha.epub").write_bytes(b"recorded")
        op = RecoveryOp(
            kind="book_stage",
            book_id=99,
            dir_rel=stage_rel,
            files=[["EPUB", "alpha.epub", self._digest_of(b"recorded"), "8"]],
        )
        reason = _restore_stage(os.path.dirname(self.path), op)
        self.assertIsNotNone(reason)
        self.assertTrue(stage_dir.is_dir(), "the stage directory must survive")

    def test_restore_stage_holds_on_symlink(self):
        from cquarry._write_recovery import _restore_stage

        stage_rel = os.path.join("A", "Staged (98)")
        stage_dir = Path(os.path.dirname(self.path)) / stage_rel
        stage_dir.mkdir(parents=True)
        (stage_dir / "alpha.epub").write_bytes(b"recorded")
        os.symlink(self.replacement, stage_dir / "cover.jpg")
        op = RecoveryOp(
            kind="book_stage",
            book_id=98,
            dir_rel=stage_rel,
            files=[["EPUB", "alpha.epub", self._digest_of(b"recorded"), "8"]],
        )
        reason = _restore_stage(os.path.dirname(self.path), op)
        self.assertIsNotNone(reason)
        self.assertTrue(stage_dir.is_dir())

    def test_whole_library_verbs_refuse_pending_journals(self):
        work = (
            f"        wdb.replace_format_file({self.book}, 'EPUB', "
            f"{str(self.replacement)!r})"
        )
        _child(self.src, self.path, work, "journal_installed")
        self.assertTrue(self._journals())
        with WritableCalibreDB(self.path) as wdb:
            with self.assertRaises(RecoveryPendingError):
                wdb.refresh_format_sizes()
            with self.assertRaises(RecoveryPendingError):
                wdb.empty_trash()
            with self.assertRaises(RecoveryPendingError):
                wdb.expire_trash()
            with self.assertRaises(RecoveryPendingError):
                wdb.delete_trash_entry(self.book, "f")
            with self.assertRaises(RecoveryPendingError):
                wdb.add_data_file(self.book, "x.txt", b"data")

    def test_restore_database_refuses_symlinked_journal_root(self):
        from cquarry.write import restore_database

        lib_dir = os.path.dirname(self.path)
        root = os.path.join(lib_dir, JOURNAL_DIR)
        if os.path.isdir(root) and not os.path.islink(root):
            import shutil as _shutil

            _shutil.rmtree(root)
        real = Path(lib_dir) / "elsewhere"
        real.mkdir(exist_ok=True)
        os.symlink(real, root)
        with self.assertRaises(RecoveryPendingError):
            restore_database(lib_dir)


class TestAudit383Ordering(TestRecoveryBase):
    """#383: causal replay order, identical-byte witnesses, rename-only
    journaling, and retry-tail binding."""

    def test_journal_ids_carry_a_causal_sequence(self):
        from cquarry._write_recovery import RecoveryJournal

        first = RecoveryJournal.create(self.path, None, [])
        second = RecoveryJournal.create(self.path, None, [])
        self.assertLess(first.tx_id, second.tx_id)
        # Equal mtimes cannot reorder them: the name is the tie-break.
        stamp = 1_000_000_000_000_000_000
        for journal in (first, second):
            os.utime(journal.path, ns=(stamp, stamp))
        order = [journal.tx_id for path, journal in self._journals()]
        self.assertEqual(
            order, [first.tx_id, second.tx_id], "ties must keep causal order"
        )
        first.abort()
        second.abort()

    def test_identical_preserve_original_swap_keeps_the_original(self):
        # The commit-to-marker window is not a named checkpoint on the
        # plain swap path (commit() and note_committed() are adjacent),
        # so this child kills the process inside note_committed itself:
        # rows and the ORIGINAL_<fmt> row land, the durable marker
        # never does (#383).
        source = Path(self.root) / "identical.epub"
        source.write_bytes(b"ORIGINAL-BYTES")  # the same bytes as live
        script = (
            "import os, sys\n"
            f"sys.path.insert(0, {self.src!r})\n"
            f"os.environ['PYTHONPATH'] = {self.src!r}\n"
            "from cquarry._write_recovery import RecoveryJournal\n"
            "RecoveryJournal.note_committed = lambda self: os._exit(97)\n"
            "from cquarry.write import WritableCalibreDB\n"
            f"with WritableCalibreDB({self.path!r}) as wdb:\n"
            "    with wdb.batch():\n"
            f"        wdb.replace_format_file({self.book}, 'EPUB', {str(source)!r}, preserve_original=True)\n"
        )
        subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            timeout=120,
            check=False,
        )
        self.assertTrue(self._journals())
        report = self._recover()
        held = [r for r in report if r.verdict == "held"]
        self.assertEqual(held, [], f"the swap must converge after: {held}")
        with CalibreDB(self.path) as db:
            original_path = db.get_format_path(self.book, "ORIGINAL_EPUB")
        self.assertTrue(
            Path(original_path).is_file(),
            "the committed ORIGINAL file must survive recovery",
        )

    def test_rolled_back_commit_resets_only_new_queue_intents(self):
        import sqlite3
        from unittest.mock import patch

        with WritableCalibreDB(self.path) as wdb:
            other_book = wdb.add_book("Another book", ["Other author"])
            with (
                patch.object(
                    wdb, "_apply_relayout", side_effect=OSError("flush stalled")
                ),
                self.assertRaisesRegex(OSError, "flush stalled"),
                wdb.batch(),
            ):
                wdb.update_title(self.book, "First")
            self.assertEqual(wdb._queue_journaled_upto, 1)
            tail = wdb._pending_post_commit[0]

            def fail_commit():
                wdb._open_queue_journals()
                raise sqlite3.OperationalError("commit failed")

            with (
                patch.object(
                    wdb, "_commit_with_queue_intents", side_effect=fail_commit
                ),
                self.assertRaisesRegex(sqlite3.OperationalError, "commit failed"),
                wdb.batch(),
            ):
                wdb.update_title(other_book, "Second")
            self.assertEqual(wdb._pending_post_commit, [tail])
            self.assertEqual(wdb._queue_journaled_upto, 1)

            with (
                patch.object(
                    wdb, "_apply_relayout", side_effect=OSError("flush stalled")
                ),
                self.assertRaisesRegex(OSError, "flush stalled"),
                wdb.batch(),
            ):
                wdb.update_title(other_book, "Final")
            self.assertEqual(wdb._queue_journaled_upto, 2)
            self.assertEqual(len(self._journals()), 2)
            self.assertEqual(wdb.flush_pending_file_operations(), 2)

    def test_recovery_reaps_committed_opf_after_book_was_trashed(self):
        from cquarry._write_recovery import _classify_opf

        target = self.target.parent / "metadata.opf"
        target.write_bytes(b"<old/>")
        op = RecoveryOp(
            kind="opf_write",
            book_id=self.book,
            target_rel=os.path.relpath(target, os.path.dirname(self.path)),
            old_sha256=self._digest_of(b"<old/>"),
            new_sha256=self._digest_of(b"<new/>"),
        )
        with WritableCalibreDB(self.path) as wdb:
            wdb.remove_book(self.book, delete_files="trash")
            self.assertFalse(target.exists())
            verdict, _reason = _classify_opf(
                os.path.dirname(self.path), wdb, op, committed=True
            )
        self.assertEqual(verdict, "converged_after")

    def test_restore_create_removes_empty_directories_deepest_first(self):
        from cquarry._write_recovery import _restore_create

        root = Path(self.path).parent
        author = root / "New Author"
        book = author / "Example (9)"
        book.mkdir(parents=True)
        target = book / "Test.pdf"
        target.write_bytes(b"payload")
        op = RecoveryOp(
            kind="format_create",
            book_id=9,
            target_rel=target.relative_to(root).as_posix(),
            new_sha256=self._digest_of(b"payload"),
            created_dirs=[
                book.relative_to(root).as_posix(),
                author.relative_to(root).as_posix(),
            ],
        )
        self.assertIsNone(_restore_create(os.fspath(root), op))
        self.assertFalse(author.exists())

    def test_recovery_reports_exact_non_json_error_name(self):
        root = Path(self.path).parent / JOURNAL_DIR
        root.rmdir()
        root.write_text("not a journal directory", encoding="utf-8")
        with WritableCalibreDB(self.path) as wdb:
            (report,) = wdb.recovery_status()
            self.assertEqual(report.verdict, "held")
            self.assertEqual(report.tx_id, JOURNAL_DIR)

    def test_identical_opf_post_commit_converges_after(self):
        from cquarry._write_recovery import _classify_opf

        opf = self.target.parent / "metadata.opf"
        opf.write_bytes(b"<same/>")
        op = RecoveryOp(
            kind="opf_write",
            book_id=self.book,
            target_rel=os.path.relpath(opf, os.path.dirname(self.path)),
            old_sha256=self._digest_of(b"<same/>"),
            new_sha256=self._digest_of(b"<same/>"),
        )
        with CalibreDB(self.path) as db:
            verdict, _reason = _classify_opf(
                os.path.dirname(self.path), db, op, committed=True
            )
        self.assertEqual(verdict, "converged_after")

    def test_rename_only_update_path_journals_and_restores(self):
        # Rows AND file at a custom stem: update_path renames the stem
        # back to the computed one with books.path unchanged -- the
        # rename-only shape (#383).
        with WritableCalibreDB(self.path) as wdb:
            wdb.conn.execute(
                "UPDATE data SET name = 'customstem' WHERE book = ? AND format = 'EPUB'",
                (self.book,),
            )
            self.target.rename(self.target.with_name("customstem.epub"))
        work = f"        wdb.update_path({self.book})"
        _child(self.src, self.path, work, "pre_commit")
        journals = self._journals()
        self.assertTrue(journals, "a rename-only repair must journal")
        report = self._recover()
        self.assertTrue(
            all(r.verdict != "held" for r in report), f"{[r.reasons for r in report]}"
        )
        with CalibreDB(self.path) as db:
            row = db.conn.execute(
                "SELECT name FROM data WHERE book = ? AND format = 'EPUB'",
                (self.book,),
            ).fetchone()
        self.assertEqual(row["name"], "customstem", "rollback restores the stem")
        self.assertTrue(
            (self.target.parent / "customstem.epub").is_file(),
            "the pre-commit file rename must be restored",
        )

    def test_committed_removal_converges_stage_and_cover(self):
        from cquarry._write_recovery import _classify_cover, _classify_stage

        class _DB:
            class conn:  # noqa: N481 - shape only
                @staticmethod
                def execute(sql, *params):
                    class _R:
                        def fetchone(self_inner):
                            return None

                    return _R()

        verdict, _ = _classify_stage(
            _DB, RecoveryOp(kind="book_stage", book_id=9), True
        )
        self.assertEqual(verdict, "converged_after")

        # A cover the record created: a foreign cover.jpg names the
        # external edit instead of slipping past the old_sha256-None
        # gap (#383).
        with CalibreDB(self.path) as db:
            book_dir = Path(db.get_format_path(self.book, "EPUB")).parent
        foreign = book_dir / "cover.jpg"
        foreign.write_bytes(b"foreign-bytes")
        op = RecoveryOp(
            kind="cover_write",
            book_id=self.book,
            new_sha256=self._digest_of(b"expected-new"),
            old_sha256=None,
        )
        with CalibreDB(self.path) as db:
            verdict, reason = _classify_cover(
                os.path.dirname(self.path), db, op, False, False
            )
        self.assertEqual(verdict, "held")
        self.assertIn("neither recorded digest", reason)


class TestFolderSpellingRepair(TestRecoveryBase):
    """A repair that only respells the folder must converge (issue #586)."""

    def _respell(self, rename=False):
        with WritableCalibreDB(self.path) as wdb:
            rel = wdb.conn.execute("SELECT path FROM books").fetchone()[0]
            self.stored = rel.replace("/", "\\")
            wdb.conn.execute("UPDATE books SET path = ?", (self.stored,))
            if rename:
                wdb.conn.execute("UPDATE data SET name = 'stale'")
            wdb.conn.commit()
        if rename:
            self.target.rename(self.target.with_name("stale.epub"))
        return rel

    def _path_row(self):
        with WritableCalibreDB(self.path) as wdb:
            return wdb.conn.execute("SELECT path FROM books").fetchone()[0]

    def test_every_checkpoint_converges(self):
        points = {
            "journal_intent": "converged_before",
            "journal_installed": "converged_before",
            "pre_commit": "converged_before",
            "post_commit": "converged_after",
        }
        for rename in (False, True):
            for point, verdict in points.items():
                with self.subTest(point=point, rename=rename):
                    canonical = self._respell(rename)
                    work = f"        wdb.update_path({self.book})"
                    child = _child(self.src, self.path, work, point)
                    self.assertEqual(child.returncode, 97, child.stderr)
                    with WritableCalibreDB(self.path) as wdb:
                        status = wdb.recovery_status()
                    self.assertEqual([r.verdict for r in status], [verdict])
                    self.assertEqual(
                        [r.verdict for r in self._recover()], ["recovered"]
                    )
                    after = verdict == "converged_after"
                    self.assertEqual(
                        self._path_row(), canonical if after else self.stored
                    )
                    with WritableCalibreDB(self.path) as wdb:
                        # Rows and files agree, and the book accepts writes.
                        wdb.catalogued_format_path(self.book, "EPUB")
                        wdb.update_path(self.book)
                    self.assertEqual(self.target.read_bytes(), b"ORIGINAL-BYTES")

    def test_two_real_folders_still_hold(self):
        with WritableCalibreDB(self.path) as wdb:
            rel = wdb.conn.execute("SELECT path FROM books").fetchone()[0]
        root = Path(self.path).parent
        (root / rel).rename(root / "A" / "Old Name")
        with WritableCalibreDB(self.path) as wdb:
            wdb.conn.execute("UPDATE books SET path = 'A/Old Name'")
            wdb.conn.commit()
        work = f"        wdb.update_path({self.book})"
        _child(self.src, self.path, work, "post_commit")
        (root / "A" / "Old Name").mkdir()
        report = self._recover()
        self.assertEqual([r.verdict for r in report], ["held"])
        self.assertIn("both directories exist", report[0].reasons[0])


class TestAbortCleanup(TestRecoveryBase):
    """A rolled-back batch leaves nothing in the journal folder (#586)."""

    COVER = b"\xff\xd8\xff\xe0img"

    def _left(self):
        root = Path(self.path).parent / JOURNAL_DIR
        return sorted(p.name for p in root.iterdir()) if root.exists() else []

    def test_staged_cover_bytes_are_removed(self):
        with (
            WritableCalibreDB(self.path) as wdb,
            self.assertRaises(FileNotFoundError),
            wdb.batch(),
        ):
            wdb.set_cover(self.book, self.COVER)
            wdb.add_format_file(self.book, "PDF", self.replacement)
            self.replacement.unlink()
        self.assertEqual(self._left(), [])

    def _failed_trash_removal(self, wdb):
        with (
            mock.patch.object(
                _write_recovery.RecoveryJournal,
                "note_installed",
                side_effect=OSError("disk full"),
            ),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            wdb.remove_book(self.book, delete_files="trash")

    def test_opf_backup_is_removed(self):
        with WritableCalibreDB(self.path) as wdb:
            wdb.backup_metadata([self.book])
            opf = Path(wdb.book_dir_path(self.book)) / "metadata.opf"
            wdb.update_title(self.book, "Alpha")
            opf.write_bytes(b"old sidecar")
            self._failed_trash_removal(wdb)
        self.assertEqual(opf.read_bytes(), b"old sidecar")
        self.assertEqual(self._left(), [])

    def test_opf_backup_stays_when_the_rollback_failed(self):
        with WritableCalibreDB(self.path) as wdb:
            opf = Path(wdb.book_dir_path(self.book)) / "metadata.opf"
            opf.write_bytes(b"old sidecar")
            real = os.replace

            def refuse(src, dst, **kwargs):
                if os.path.basename(src) == "old.opf":
                    raise PermissionError("locked")
                return real(src, dst, **kwargs)

            with (
                mock.patch("os.replace", refuse),
                mock.patch.object(
                    _write_recovery.RecoveryJournal,
                    "note_installed",
                    side_effect=OSError("disk full"),
                ),
                self.assertRaises(OSError),
            ):
                wdb.remove_book(self.book, delete_files="trash")
        left = self._left()
        self.assertEqual([name.rpartition(".")[2] for name in left], ["backup"])
        saved = Path(self.path).parent / JOURNAL_DIR / left[0]
        self.assertEqual(saved.read_bytes(), b"old sidecar")


class TestSharedFolderRecovery(TestRecoveryBase):
    """Recovery never touches a folder another book now uses (issue #589)."""

    COVER = b"\xff\xd8\xff\xe0"

    def setUp(self):
        super().setUp()
        with WritableCalibreDB(self.path) as wdb:
            wdb.set_cover(self.book, self.COVER + b"old")
            self.other = wdb.add_book("Beta", ["A"])
        self.folder = self.target.parent

    def _crash(self, work, point="post_commit"):
        child = _child_nobatch(self.src, self.path, f"    {work}", point)
        self.assertEqual(child.returncode, 97, child.stderr)

    def _claim(self, folder):
        rel = os.path.relpath(folder, Path(self.path).parent)
        with WritableCalibreDB(self.path) as wdb:
            wdb.conn.execute(
                "UPDATE books SET path = ? WHERE id = ?", (rel, self.other)
            )
            wdb.conn.commit()

    def _bytes(self):
        return {
            str(p.relative_to(self.root)): p.read_bytes()
            for p in Path(self.path).parent.rglob("*")
            if p.is_file() and JOURNAL_DIR not in p.parts and p.suffix != ".db"
        }

    def _assert_held_then_recovers(self, folder):
        self._claim(folder)
        before = self._bytes()
        report = self._recover()
        held = [r for r in report if r.verdict == "held"]
        self.assertTrue(held, report)
        self.assertIn(f"also used by book(s) [{self.other}]", held[0].reasons[0])
        self.assertEqual(self._bytes(), before)
        # Once the other row is repaired, the same record converges.
        self._claim(Path(self.path).parent / "A" / f"Beta ({self.other})")
        self.assertEqual({r.verdict for r in self._recover()}, {"recovered"})
        self.assertEqual(self._journals(), [])

    def test_queued_work_holds(self):
        book, cover = self.book, self.COVER + b"new"
        for work in (
            f"wdb.set_cover({book}, {cover!r})",
            f"wdb.remove_cover({book})",
            f"wdb.save_original_format({book}, 'EPUB')",
            f"wdb.restore_original_format({book}, 'ORIGINAL_EPUB')",
            f"wdb.remove_format({book}, 'EPUB', delete_files='trash')",
            f"wdb.move_format_from_trash({book}, 'EPUB')",
            f"wdb.remove_format({book}, 'EPUB', delete_files='permanent')",
            f"wdb.remove_book({book}, delete_files='trash')",
        ):
            with self.subTest(work=work):
                self._crash(work)
                self._assert_held_then_recovers(self.folder)

    def test_a_held_restore_keeps_its_trash_copy(self):
        with WritableCalibreDB(self.path) as wdb:
            wdb.remove_format(self.book, "EPUB", delete_files="trash")
        self._crash(f"wdb.move_format_from_trash({self.book}, 'EPUB')")
        before = self._bytes()
        with mock.patch.object(
            _write_paths, "_place_stream", side_effect=PermissionError("read-only")
        ):
            report = self._recover()
        self.assertEqual([r.verdict for r in report], ["held", "held"])
        self.assertIn("trash copy is kept", report[1].reasons[0])
        self.assertEqual(self._bytes(), before)
        # Setting the restore's record aside must not release the copy either.
        with WritableCalibreDB(self.path) as wdb:
            self.assertTrue(wdb.acknowledge_held(report[0].tx_id))
            self.assertEqual([r.verdict for r in wdb.recover_interrupted()], ["held"])
        self.assertEqual(self._bytes(), before)

    def test_a_folder_nested_inside_holds(self):
        self._crash(f"wdb.remove_book({self.book}, delete_files='permanent')")
        nested = self.folder / "Nested"
        nested.mkdir()
        (nested / "b.epub").write_bytes(b"other")
        self._assert_held_then_recovers(nested)

    def test_a_queued_move_holds(self):
        self._crash(f"wdb.update_title({self.book}, 'Gamma')")
        self._assert_held_then_recovers(self.folder)

    def test_a_rolled_back_repair_holds(self):
        library = Path(self.path).parent
        rel = self.folder.relative_to(library)
        self.folder.rename(library / "A" / "Old Name")
        with WritableCalibreDB(self.path) as wdb:
            wdb.conn.execute(
                "UPDATE books SET path = 'A/Old Name' WHERE id = ?", (self.book,)
            )
            wdb.conn.commit()
        self._crash(f"wdb.update_path({self.book})", "pre_commit")
        self._assert_held_then_recovers(library / rel)

    def test_finished_work_does_not_hold(self):
        # The folder is already gone, so nothing of the other book's is at risk.
        self._crash(f"wdb.update_title({self.book}, 'Gamma')", "relayout_moved")
        self._claim(self.folder)
        self.assertEqual({r.verdict for r in self._recover()}, {"recovered"})


if __name__ == "__main__":
    unittest.main()
