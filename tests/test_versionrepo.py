"""Tests for the version repository (#389): content-addressed
deduplication of identical bytes only, immutable manifests with
recorded role history, storage-failure and interruption honesty, the
dry-run-only retention plan, and restore into new copies. Pure module
tests: no database, no library writes."""

import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cquarry.versionrepo import (
    ROLES,
    VersionRepo,
    VersionRepoError,
    initialize_repository,
    manifest_digest,
)


def _file(path: Path, payload: bytes) -> Path:
    path.write_bytes(payload)
    return path


class _RepoCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.td = Path(self._tmp.name)
        self.root = initialize_repository(self.td / "repo")
        self.repo = VersionRepo(self.root)
        self.source = _file(self.td / "book.epub", b"original bytes")


class TestInitialization(_RepoCase):
    def test_refuses_non_empty_directory(self):
        occupied = self.td / "occupied"
        occupied.mkdir()
        _file(occupied / "something.txt", b"x")
        with self.assertRaises(VersionRepoError):
            initialize_repository(occupied)

    def test_refuses_inside_a_library(self):
        library = self.td / "Calibre Library"
        library.mkdir()
        _file(library / "metadata.db", b"sqlite")
        with self.assertRaises(VersionRepoError):
            initialize_repository(library / "repo")
        with self.assertRaises(VersionRepoError):
            initialize_repository(library)

    def test_missing_root_is_recorded_coverage_not_an_answer(self):
        ghost = VersionRepo(self.td / "never-initialized")
        self.assertFalse(ghost.available)
        self.assertTrue(ghost.unusable_reason)
        with self.assertRaises(VersionRepoError):
            ghost.history("some-uuid")

    def test_foreign_schema_is_unavailable(self):
        foreign = self.td / "foreign"
        foreign.mkdir()
        (foreign / "repository.json").write_text(
            json.dumps({"repository_schema_version": 99}), encoding="utf-8"
        )
        ghost = VersionRepo(foreign)
        self.assertFalse(ghost.available)
        self.assertIn("schema", ghost.unusable_reason)


class TestAcquisition(_RepoCase):
    def test_identical_bytes_share_one_object(self):
        first = self.repo.acquire(
            book_uuid="b-1",
            fmt="EPUB",
            source_path=self.source,
            role="master",
            library_uuid="lib-1",
        )
        second = self.repo.acquire(
            book_uuid="b-1",
            fmt="EPUB",
            source_path=self.source,
            role="accepted",
        )
        self.assertNotEqual(first["version_id"], second["version_id"])
        self.assertEqual(
            first["objects"][0]["storage_ref"],
            second["objects"][0]["storage_ref"],
        )
        stored = list((self.root / "objects").rglob("*"))
        stored = [p for p in stored if p.is_file()]
        self.assertEqual(len(stored), 1)

    def test_distinct_editions_never_share(self):
        other = _file(self.td / "translation.epub", b"different edition bytes")
        self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        self.repo.acquire(book_uuid="b-1", fmt="EPUB", source_path=other, role="master")
        stored = [p for p in (self.root / "objects").rglob("*") if p.is_file()]
        self.assertEqual(len(stored), 2)

    def test_objects_are_read_only_private_copies(self):
        manifest = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        object_path = self.root / manifest["objects"][0]["storage_ref"]
        mode = object_path.stat().st_mode & 0o777
        self.assertEqual(mode & stat.S_IWUSR, 0)
        # mutating the source afterwards never touches the stored copy
        self.source.write_bytes(b"changed under us")
        self.assertEqual(object_path.read_bytes(), b"original bytes")

    def test_repeated_repair_chains_predecessors(self):
        master = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        repaired = _file(self.td / "fixed.epub", b"repaired bytes")
        derived = self.repo.acquire(
            book_uuid="b-1",
            fmt="EPUB",
            source_path=repaired,
            role="derived",
            provenance="derived",
            predecessor=master["version_id"],
        )
        self.assertEqual(derived["predecessor"], master["version_id"])
        history = self.repo.history("b-1")
        self.assertEqual(
            {m["version_id"] for m in history},
            {derived["version_id"], master["version_id"]},
        )
        by_id = {m["version_id"]: m for m in history}
        self.assertEqual(
            by_id[derived["version_id"]]["predecessor"], master["version_id"]
        )

    def test_predecessor_never_crosses_books(self):
        master = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        with self.assertRaises(VersionRepoError):
            self.repo.acquire(
                book_uuid="b-2",
                fmt="EPUB",
                source_path=self.source,
                role="derived",
                predecessor=master["version_id"],
            )

    def test_bad_role_and_provenance_refuse(self):
        for kwargs in ({"role": "best"}, {"role": "held", "provenance": "planned"}):
            with self.assertRaises(VersionRepoError):
                self.repo.acquire(
                    book_uuid="b-1", fmt="EPUB", source_path=self.source, **kwargs
                )

    def test_missing_source_refuses(self):
        with self.assertRaises(VersionRepoError):
            self.repo.acquire(
                book_uuid="b-1",
                fmt="EPUB",
                source_path=self.td / "absent.epub",
                role="master",
            )


class TestFailureHonesty(_RepoCase):
    def test_storage_failure_records_nothing(self):
        def blow_up(source, digest):
            raise OSError(28, "No space left on device")

        with (
            mock.patch.object(VersionRepo, "_write_staged_object", side_effect=blow_up),
            self.assertRaises(VersionRepoError),
        ):
            self.repo.acquire(
                book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
            )
        self.assertEqual(list((self.root / "versions").glob("*.json")), [])
        self.assertEqual(self.repo.history("b-1"), [])
        # the source file is untouched by the failed acquisition
        self.assertEqual(self.source.read_bytes(), b"original bytes")

    def test_interrupted_publish_leaves_an_unreferenced_object(self):
        # an object landed but the manifest never did (crash window):
        digest_dir = self.root / "objects" / "ab"
        digest_dir.mkdir(parents=True)
        (digest_dir / ("ab" * 32)).write_bytes(b"orphaned bytes")
        report = self.repo.verify()
        codes = {f["code"] for f in report["findings"]}
        self.assertIn("OBJECT-UNREFERENCED", codes)
        self.assertTrue(report["valid"])  # coverage, not a defect

    def test_broken_and_missing_objects_are_defects(self):
        manifest = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        object_path = self.root / manifest["objects"][0]["storage_ref"]
        object_path.chmod(0o644)
        object_path.write_bytes(b"tampered bytes")
        corrupt = self.repo.verify(book_uuid="b-1")
        self.assertFalse(corrupt["valid"])
        self.assertIn("OBJECT-CORRUPT", {f["code"] for f in corrupt["findings"]})

        object_path.unlink()
        missing = self.repo.verify(book_uuid="b-1")
        self.assertFalse(missing["valid"])
        self.assertIn("OBJECT-MISSING", {f["code"] for f in missing["findings"]})

    def test_moved_root_stays_verified(self):
        self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        moved = self.td / "moved-repo"
        import shutil

        shutil.copytree(self.root, moved)
        relocated = VersionRepo(moved)
        self.assertTrue(relocated.verify()["valid"])

    def test_verify_ignores_its_own_staging_files(self):
        staging = self.root / "objects" / "cd"
        staging.mkdir(parents=True)
        (staging / ("cd" * 32 + ".tmp-999")).write_bytes(b"partial")
        report = self.repo.verify()
        self.assertNotIn("OBJECT-UNREFERENCED", {f["code"] for f in report["findings"]})


class TestRoleTransitions(_RepoCase):
    def _master(self):
        return self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )

    def test_held_to_accepted_records_history(self):
        held = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="held"
        )
        moved = self.repo.set_role(held["version_id"], "accepted", note="reviewed")
        self.assertEqual(moved["role"], "accepted")
        self.assertEqual(moved["role_history"][-1]["from"], "held")
        self.assertEqual(moved["role_history"][-1]["note"], "reviewed")

    def test_master_is_terminal(self):
        master = self._master()
        with self.assertRaises(VersionRepoError):
            self.repo.set_role(master["version_id"], "held")

    def test_rejected_is_terminal(self):
        held = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="held"
        )
        self.repo.set_role(held["version_id"], "rejected")
        with self.assertRaises(VersionRepoError):
            self.repo.set_role(held["version_id"], "accepted")

    def test_manifest_digest_ignores_created_only(self):
        master = self._master()
        digest_before = manifest_digest(master)
        master["created"] = "2000-01-01T00:00:00+00:00"
        self.assertEqual(manifest_digest(master), digest_before)


class TestDiffAndRetention(_RepoCase):
    def test_diff_reports_byte_changes_only(self):
        master = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        repaired = _file(self.td / "fixed.epub", b"repaired bytes")
        derived = self.repo.acquire(
            book_uuid="b-1",
            fmt="EPUB",
            source_path=repaired,
            role="derived",
            predecessor=master["version_id"],
        )
        report = self.repo.diff(master["version_id"], derived["version_id"])
        self.assertEqual(report["objects"][0]["status"], "CHANGED-BYTES")
        same = self.repo.diff(master["version_id"], master["version_id"])
        self.assertEqual(same["objects"][0]["status"], "IDENTICAL-BYTES")

    def test_diff_refuses_cross_book(self):
        a = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        b = self.repo.acquire(
            book_uuid="b-2", fmt="EPUB", source_path=self.source, role="master"
        )
        with self.assertRaises(VersionRepoError):
            self.repo.diff(a["version_id"], b["version_id"])

    def test_shared_object_is_never_reclaimable(self):
        self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        # the same bytes as another book's master: shared storage
        self.repo.acquire(
            book_uuid="b-2", fmt="EPUB", source_path=self.source, role="master"
        )
        plan = self.repo.retention_plan(book_uuid="b-1")
        row = next(r for r in plan["versions"] if r["book_uuid"] == "b-1")
        others = sorted(m["version_id"] for m in self.repo.history("b-2"))
        self.assertEqual(row["shared_with_versions"], others)
        self.assertEqual(plan["reclaimable_bytes_if_pruned"], 0)

    def test_unique_object_is_reclaimable_in_the_plan(self):
        self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="held"
        )
        plan = self.repo.retention_plan(book_uuid="b-1")
        self.assertEqual(plan["versions"][0]["shared_with_versions"], [])
        self.assertGreater(plan["reclaimable_bytes_if_pruned"], 0)
        # and nothing was deleted by planning
        self.assertEqual(len(self.repo.history("b-1")), 1)


class TestRestore(_RepoCase):
    def test_restore_into_new_directory_verifies_bytes(self):
        manifest = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        target = self.td / "scratch"
        written = self.repo.restore(manifest["version_id"], target)
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0].read_bytes(), b"original bytes")

    def test_restore_refuses_an_occupied_target(self):
        manifest = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        target = self.td / "scratch"
        target.mkdir()
        _file(target / "existing.txt", b"x")
        with self.assertRaises(VersionRepoError):
            self.repo.restore(manifest["version_id"], target)

    def test_restore_works_after_the_working_copy_is_gone(self):
        manifest = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        self.source.unlink()  # the live copy is deleted
        written = self.repo.restore(manifest["version_id"], self.td / "scratch")
        self.assertEqual(written[0].read_bytes(), b"original bytes")

    def test_restore_refuses_a_missing_object(self):
        manifest = self.repo.acquire(
            book_uuid="b-1", fmt="EPUB", source_path=self.source, role="master"
        )
        (self.root / manifest["objects"][0]["storage_ref"]).unlink()
        with self.assertRaises(VersionRepoError):
            self.repo.restore(manifest["version_id"], self.td / "scratch")

    def test_unicode_paths_and_deterministic_manifests(self):
        unicode_source = _file(self.td / "Émile Zola.epub", b"contenu")
        manifest = self.repo.acquire(
            book_uuid="b-é", fmt="EPUB", source_path=unicode_source, role="master"
        )
        reread = self.repo.manifest(manifest["version_id"])
        self.assertEqual(reread["book_uuid"], "b-é")
        self.assertEqual(manifest_digest(reread), manifest_digest(manifest))
        self.assertTrue(self.repo.verify()["valid"])

    def test_role_vocabulary_is_the_documented_five(self):
        self.assertEqual(ROLES, ("master", "accepted", "derived", "held", "rejected"))


if __name__ == "__main__":
    unittest.main()
