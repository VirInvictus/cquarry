"""Tests for the version repository (#389): content-addressed
deduplication of identical bytes only, immutable manifests with
recorded role history, storage-failure and interruption honesty, the
dry-run-only retention plan, and restore into new copies. Pure module
tests: no database, no library writes."""

import hashlib
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cquarry.bagit import verify_bag
from cquarry.versionrepo import (
    ROLES,
    VersionRepo,
    VersionRepoError,
    export_version_bag,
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
    def test_init_refuses_dangling_symlink(self):
        link = self.td / "dangling"
        missing = self.td / "does-not-exist"
        try:
            link.symlink_to(missing, target_is_directory=True)
        except OSError, NotImplementedError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(VersionRepoError):
            initialize_repository(link)
        with self.assertRaises(VersionRepoError):
            initialize_repository(link / "child")
        self.assertTrue(link.is_symlink())
        self.assertFalse(missing.exists())

    def test_invalid_utf8_marker_is_recorded_as_unavailable(self):
        (self.root / "repository.json").write_bytes(b"\xff")
        repo = VersionRepo(self.root)
        self.assertFalse(repo.available)
        self.assertIn("unreadable", repo.unusable_reason)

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
    def test_acquire_rejects_non_utf8_metadata_before_storing_objects(self):
        base = {
            "book_uuid": "b1",
            "fmt": "EPUB",
            "source_path": self.source,
            "role": "held",
        }
        for name in ("book_uuid", "fmt", "library_uuid", "note"):
            with self.subTest(field=name):
                with self.assertRaises(VersionRepoError):
                    self.repo.acquire(**{**base, name: "\ud800"})
                self.assertEqual(list((self.root / "objects").iterdir()), [])
                self.assertEqual(list((self.root / "versions").iterdir()), [])
        self.assertEqual(self.source.read_bytes(), b"original bytes")
        manifest = self.repo.acquire(**base, note="Café")
        self.assertEqual(manifest["note"], "Café")
        self.assertTrue(self.repo.verify()["valid"])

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
    def test_staging_fsync_error_is_reported_as_storage_failure(self):
        with (
            mock.patch(
                "cquarry.versionrepo.os.fsync", side_effect=OSError("disk full")
            ),
            self.assertRaisesRegex(VersionRepoError, "object could not be stored"),
        ):
            self.repo.acquire(
                book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
            )
        self.assertEqual(list((self.root / "versions").iterdir()), [])
        self.assertEqual(list((self.root / "objects").iterdir()), [])

    def test_verify_ignores_active_staging_directory(self):
        staging = self.root / "objects" / ".cquarry-running"
        staging.mkdir()
        (staging / "object").write_bytes(b"pending")
        self.assertEqual(self.repo.verify()["findings"], [])

    def test_storage_failure_records_nothing(self):
        with (
            mock.patch(
                "cquarry.versionrepo.os.replace",
                side_effect=OSError(28, "No space left on device"),
            ),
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

    def test_role_update_rejects_non_utf8_without_writing(self):
        manifest = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        vid = manifest["version_id"]
        before = {p.name: p.read_bytes() for p in (self.root / "versions").iterdir()}
        with self.assertRaises(VersionRepoError):
            self.repo.set_role(vid, "accepted", note="\ud800")
        self.assertEqual(
            {p.name: p.read_bytes() for p in (self.root / "versions").iterdir()},
            before,
        )
        self.assertEqual(self.repo.manifest(vid), manifest)
        self.assertTrue(self.repo.verify()["valid"])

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


def _write_manifest(repo_dir: Path, manifest: dict) -> str:
    """Hand-place a manifest file, for forgery cases. Returns the id."""
    version_id = manifest["version_id"]
    (repo_dir / "versions" / f"{version_id}.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    return version_id


class TestContainment(_RepoCase):
    """#407: a manifest's word is never proof, and the repository root
    never sits inside a Calibre library at any depth."""

    def test_init_refuses_two_levels_inside_a_library(self):
        lib = self.td / "CalibreLib"
        lib.mkdir()
        (lib / "metadata.db").write_bytes(b"SQLite format 3\x00")
        with self.assertRaises(VersionRepoError):
            initialize_repository(lib / "Author" / "Book (1)" / "repo")

    def test_init_refuses_a_symlink_resolving_into_a_library(self):
        lib = self.td / "CalibreLib"
        (lib / "Author").mkdir(parents=True)
        (lib / "metadata.db").write_bytes(b"SQLite format 3\x00")
        link = self.td / "link"
        link.symlink_to(lib / "Author")
        with self.assertRaises(VersionRepoError):
            initialize_repository(link / "deeper" / "repo")

    def test_init_refuses_an_existing_regular_file(self):
        somefile = _file(self.td / "somefile", b"x")
        with self.assertRaises(VersionRepoError):
            initialize_repository(somefile)

    def test_acquire_refuses_traversal_formats(self):
        for bad in ("../escaped", "/abs/path", "a/b", "", "."):
            with self.assertRaises(VersionRepoError):
                self.repo.acquire(
                    book_uuid="b1", fmt=bad, source_path=self.source, role="held"
                )

    def test_acquire_still_accepts_plain_format_names(self):
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        self.assertTrue(self.repo.verify()["valid"])

    def test_forged_storage_ref_is_an_unsafe_finding_not_a_read(self):
        secret = _file(self.td / "secret.txt", b"outside bytes")
        manifest = json.loads(
            json.dumps(
                self.repo.acquire(
                    book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
                )
            )
        )
        forged = {
            **manifest,
            "version_id": "f" * 32,
            "objects": [
                {
                    "format": "EPUB",
                    "algorithm": "sha256",
                    "digest": "a" * 64,
                    "size": 13,
                    "storage_ref": "../secret.txt",
                    "provenance": "verified",
                }
            ],
        }
        _write_manifest(self.root, forged)
        report = self.repo.verify()
        codes = [f["code"] for f in report["findings"]]
        self.assertIn("OBJECT-UNSAFE-REF", codes)
        self.assertFalse(report["valid"])
        # the outside file was never hashed or copied anywhere
        self.assertEqual(secret.read_bytes(), b"outside bytes")

    def test_conflicting_digests_are_both_checked_not_overwritten(self):
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        (ref_row,) = self.repo.history("b1")[0]["objects"]
        forged = {
            "manifest_schema_version": 1,
            "version_id": "e" * 32,
            "book_uuid": "b1",
            "library_uuid": None,
            "role": "held",
            "created": "2026-01-01T00:00:00+00:00",
            "predecessor": None,
            "objects": [{**ref_row, "digest": "b" * 64}],
            "receipt_digests": [],
            "note": "",
            "role_history": [],
        }
        _write_manifest(self.root, forged)
        report = self.repo.verify()
        corrupt = [f for f in report["findings"] if f["code"] == "OBJECT-CORRUPT"]
        self.assertEqual(
            len(corrupt), 1
        )  # the forged digest fails; the real one passes

    def test_scoped_verify_never_flags_other_books_objects(self):
        other_source = _file(self.td / "other.epub", b"other bytes")
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="master"
        )
        self.repo.acquire(
            book_uuid="b2", fmt="EPUB", source_path=other_source, role="master"
        )
        report = self.repo.verify(book_uuid="b1")
        unreferenced = [
            f for f in report["findings"] if f["code"] == "OBJECT-UNREFERENCED"
        ]
        self.assertEqual(unreferenced, [])
        self.assertEqual(report["versions_scanned"], 1)
        self.assertTrue(report["valid"])

    def test_acquire_refuses_a_symlinked_object_slot(self):
        manifest = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        digest = manifest["objects"][0]["digest"]
        object_path = self.root / "objects" / digest[:2] / digest
        outside = _file(self.td / "impostor", b"impostor bytes")
        object_path.unlink()
        object_path.symlink_to(outside)
        with self.assertRaises(VersionRepoError):
            self.repo.acquire(
                book_uuid="b2", fmt="EPUB", source_path=self.source, role="held"
            )
        self.assertEqual(outside.read_bytes(), b"impostor bytes")

    def test_acquire_refuses_linked_object_ancestors(self):
        objects = self.root / "objects"
        bucket = objects / hashlib.sha256(self.source.read_bytes()).hexdigest()[:2]
        for link_type in ("is_symlink", "is_junction"):
            for linked_path in (objects, bucket):
                with (
                    self.subTest(link_type=link_type, linked_path=linked_path),
                    mock.patch.object(
                        Path,
                        link_type,
                        autospec=True,
                        side_effect=lambda path, expected=linked_path: path == expected,
                    ),
                    mock.patch("cquarry.versionrepo.os.replace") as replace,
                ):
                    with self.assertRaises(VersionRepoError):
                        self.repo.acquire(
                            book_uuid="b1",
                            fmt="EPUB",
                            source_path=self.source,
                            role="held",
                        )
                    replace.assert_not_called()

    def test_restore_plan_refuses_linked_target(self):
        manifest = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        target = self.td / "restored"
        with mock.patch.object(
            Path, "is_symlink", autospec=True, side_effect=lambda path: path == target
        ):
            for method in (self.repo.restore_plan, self.repo.restore):
                with self.assertRaisesRegex(VersionRepoError, "linked"):
                    method(manifest["version_id"], target)
        self.assertFalse(target.exists())

    def test_acquire_reads_the_source_once(self):
        # #415: the source is streamed into staging while it is hashed;
        # a new object reads the file exactly once.
        real_open = Path.open
        calls = []

        def counting_open(path_self, mode="r", *args, **kwargs):
            if path_self == self.source:
                calls.append(mode)
            return real_open(path_self, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", counting_open):
            self.repo.acquire(
                book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
            )
        self.assertEqual(calls, ["rb"])

    def test_deduplication_verifies_the_stored_object_not_the_source(self):
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        manifest = self.repo.history("b1")[0]
        digest = manifest["objects"][0]["digest"]
        object_path = self.root / "objects" / digest[:2] / digest
        # the stored object is corrupted AFTER the first acquisition: a
        # second identical acquisition must refuse, not re-store bytes
        # from the (clean) source over the tampered object silently
        object_path.chmod(0o644)
        object_path.write_bytes(b"tampered bytes")
        with self.assertRaises(VersionRepoError):
            self.repo.acquire(
                book_uuid="b2", fmt="EPUB", source_path=self.source, role="held"
            )

    def test_restore_plan_refuses_a_regular_file_target(self):
        manifest = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        occupied = _file(self.td / "occupied_target", b"x")
        with self.assertRaises(VersionRepoError):
            self.repo.restore_plan(manifest["version_id"], occupied)

    def test_forged_manifest_format_cannot_traverse_the_restore_target(self):
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        (row,) = self.repo.history("b1")[0]["objects"]
        forged = {
            "manifest_schema_version": 1,
            "version_id": "d" * 32,
            "book_uuid": "b1",
            "library_uuid": None,
            "role": "held",
            "created": "2026-01-01T00:00:00+00:00",
            "predecessor": None,
            "objects": [{**row, "format": "../escaped"}],
            "receipt_digests": [],
            "note": "",
            "role_history": [],
        }
        _write_manifest(self.root, forged)
        target = self.td / "restore_target"
        with self.assertRaises(VersionRepoError):
            self.repo.restore("d" * 32, target)
        self.assertFalse(target.exists())

    def test_multi_object_restore_failure_leaves_nothing_behind(self):
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        (good_row,) = self.repo.history("b1")[0]["objects"]
        other_source = _file(self.td / "other.epub", b"other bytes")
        second = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=other_source, role="held"
        )
        second["objects"][0]["digest"] = "c" * 64  # stored bytes now mismatch
        manifest = {
            "manifest_schema_version": 1,
            "version_id": "9" * 32,
            "book_uuid": "b1",
            "library_uuid": None,
            "role": "held",
            "created": "2026-01-01T00:00:00+00:00",
            "predecessor": None,
            "objects": [good_row, second["objects"][0]],
            "receipt_digests": [],
            "note": "",
            "role_history": [],
        }
        _write_manifest(self.root, manifest)
        target = self.td / "restore_target"
        with self.assertRaises(VersionRepoError):
            self.repo.restore("9" * 32, target)
        self.assertFalse(target.exists())
        self.assertEqual(
            (
                self.root / "objects" / good_row["digest"][:2] / good_row["digest"]
            ).read_bytes(),
            b"original bytes",
        )


class TestValidation(_RepoCase):
    """#408: schema-version strictness, input validation, and
    deterministic ordering."""

    def test_bool_schema_version_is_unavailable(self):
        bool_root = self.td / "bool_repo"
        bool_root.mkdir()
        (bool_root / "repository.json").write_text(
            json.dumps(
                {
                    "repository_schema_version": True,
                    "repository_uuid": "x" * 32,
                    "created": "2026-01-01T00:00:00+00:00",
                }
            )
        )
        repo = VersionRepo(bool_root)
        self.assertFalse(repo.available)
        self.assertIn("schema", repo.unusable_reason)

    def test_bool_manifest_schema_version_is_foreign(self):
        forged = {
            "manifest_schema_version": True,
            "version_id": "c" * 32,
            "book_uuid": "b1",
            "objects": [],
        }
        _write_manifest(self.root, forged)
        with self.assertRaises(VersionRepoError):
            self.repo.manifest("c" * 32)

    def test_acquire_rejects_bare_string_and_malformed_receipt_digests(self):
        with self.assertRaises(VersionRepoError):
            self.repo.acquire(
                book_uuid="b1",
                fmt="EPUB",
                source_path=self.source,
                role="held",
                receipt_digests="abcdef",
            )
        with self.assertRaises(VersionRepoError):
            self.repo.acquire(
                book_uuid="b1",
                fmt="EPUB",
                source_path=self.source,
                role="held",
                receipt_digests=("not-a-digest",),
            )
        ok = self.repo.acquire(
            book_uuid="b1",
            fmt="EPUB",
            source_path=self.source,
            role="held",
            receipt_digests=("a" * 64,),
        )
        self.assertEqual(ok["receipt_digests"], ["a" * 64])

    def test_acquire_rejects_blank_book_uuids(self):
        for bad in ("", "   ", None, 123):
            with self.assertRaises(VersionRepoError):
                self.repo.acquire(
                    book_uuid=bad, fmt="EPUB", source_path=self.source, role="held"
                )

    def test_history_tie_breaks_version_id_ascending(self):
        for version_id in (
            "22222222222222222222222222222222",
            "11111111111111111111111111111111",
        ):
            _write_manifest(
                self.root,
                {
                    "manifest_schema_version": 1,
                    "version_id": version_id,
                    "book_uuid": "b1",
                    "library_uuid": None,
                    "role": "held",
                    "created": "2026-01-01T00:00:00+00:00",
                    "predecessor": None,
                    "objects": [],
                    "receipt_digests": [],
                    "note": "",
                    "role_history": [],
                },
            )
        ids = [m["version_id"] for m in self.repo.history("b1")]
        self.assertEqual(
            ids,
            ["11111111111111111111111111111111", "22222222222222222222222222222222"],
        )

    def test_set_role_refuses_malformed_manifests(self):
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        manifest = self.repo.history("b1")[0]
        no_role = {**manifest, "version_id": "b" * 32}
        del no_role["role"]
        _write_manifest(self.root, no_role)
        with self.assertRaises(VersionRepoError):
            self.repo.set_role("b" * 32, "accepted")

        bad_history = {**manifest, "version_id": "a" * 32, "role_history": 5}
        _write_manifest(self.root, bad_history)
        with self.assertRaises(VersionRepoError):
            self.repo.set_role("a" * 32, "accepted")

    def test_malformed_objects_are_foreign_and_refused_by_named_operations(self):
        valid = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        row = valid["objects"][0]
        malformed = [
            None,
            "bad",
            ["bad"],
            [{"format": "EPUB", "storage_ref": [], "digest": row["digest"]}],
            [{**row, "digest": {}}],
            [{**row, "format": []}],
            [{"storage_ref": row["storage_ref"], "digest": row["digest"]}],
        ]
        for objects in malformed:
            with self.subTest(objects=objects):
                vid = "f" * 32
                path = self.root / "versions" / f"{vid}.json"
                _write_manifest(
                    self.root, {**valid, "version_id": vid, "objects": objects}
                )
                report = self.repo.verify()
                self.assertFalse(report["valid"])
                self.assertIn(
                    {"code": "MANIFEST-FOREIGN", "path": path.name}, report["findings"]
                )
                plan = self.repo.retention_plan()
                self.assertEqual(
                    [v["version_id"] for v in plan["versions"]], [valid["version_id"]]
                )
                with self.assertRaises(VersionRepoError):
                    self.repo.diff(valid["version_id"], vid)
                with self.assertRaises(VersionRepoError):
                    self.repo.restore_plan(vid, self.td / "restore")
                self.assertFalse((self.td / "restore").exists())

    def test_retention_plan_skips_foreign_manifests(self):
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        (self.root / "versions" / "88888888888888888888888888888888.json").write_text(
            json.dumps({"not": "a manifest"})
        )
        plan = self.repo.retention_plan()
        self.assertEqual(len(plan["versions"]), 1)

    def test_retention_unique_sharing_versions(self):
        objects = []
        ids = []
        for book in ("b1", "b2", "b3"):
            source = _file(self.td / f"{book}.epub", book.encode())
            manifest = self.repo.acquire(
                book_uuid=book, fmt="EPUB", source_path=source, role="held"
            )
            ids.append(manifest["version_id"])
            objects.extend(manifest["objects"])
            # Each later version also references all the earlier objects.
            path = self.root / "versions" / f"{ids[-1]}.json"
            path.write_text(
                json.dumps({**manifest, "objects": objects}), encoding="utf-8"
            )

        plan = self.repo.retention_plan(book_uuid="b3")
        (row,) = plan["versions"]
        self.assertEqual(row["shared_with_versions"], sorted(ids[:2]))
        self.assertEqual(plan["reclaimable_bytes_if_pruned"], objects[-1]["size"])

    def test_retention_plan_counts_sharing_per_object(self):
        self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        first = self.repo.history("b1")[0]
        other = _file(self.td / "other.epub", b"other bytes")
        self.repo.acquire(book_uuid="b2", fmt="EPUB", source_path=other, role="held")
        second = self.repo.history("b2")[0]
        # book2's manifest now shares book1's object AND carries its own
        (self.root / "versions" / f"{second['version_id']}.json").write_text(
            json.dumps({**second, "objects": first["objects"] + second["objects"]}),
            encoding="utf-8",
        )
        plan = self.repo.retention_plan(book_uuid="b2")
        (row,) = plan["versions"]
        self.assertEqual(row["shared_with_versions"], [first["version_id"]])
        # only the unique object is reclaimable, not the shared one
        unique_size = second["objects"][0]["size"]
        self.assertEqual(plan["reclaimable_bytes_if_pruned"], unique_size)


class TestManifestSidecars(_RepoCase):
    """#419: acquire() and set_role() write OCFL-style digest sidecars
    as their final atomic step; silent manifest editing fails verify()
    as a defect, and legacy sidecar-less manifests are informational."""

    def test_corrupt_sidecars_are_defects_only_in_scope(self):
        manifest = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        self.repo.acquire(
            book_uuid="b2", fmt="EPUB", source_path=self.source, role="held"
        )
        sidecar = self.root / "versions" / f"{manifest['version_id']}.json.sha256"
        sidecar.write_bytes(b"\xff")
        self.assertEqual(self.repo.verify(book_uuid="b2")["findings"], [])
        full = self.repo.verify()
        self.assertFalse(full["valid"])
        self.assertEqual(
            [row["code"] for row in full["findings"]], ["MANIFEST-DIGEST-MISMATCH"]
        )

        sidecar.unlink()
        sidecar.mkdir()
        self.assertEqual(
            [row["code"] for row in self.repo.verify()["findings"]],
            ["MANIFEST-DIGEST-MISMATCH"],
        )

    def test_invalid_utf8_manifest_is_an_unreadable_finding(self):
        manifest = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        version_id = manifest["version_id"]
        (self.root / "versions" / f"{version_id}.json").write_bytes(b"\xff")
        self.assertIn(
            "MANIFEST-UNREADABLE",
            {row["code"] for row in self.repo.verify()["findings"]},
        )
        with self.assertRaisesRegex(VersionRepoError, "unreadable"):
            self.repo.restore_plan(version_id, self.td / "restored")

    def test_verify_refuses_linked_manifests_and_sidecars(self):
        manifest = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        manifest_path = self.root / "versions" / f"{manifest['version_id']}.json"
        sidecar = manifest_path.with_suffix(".json.sha256")
        for linked, code in (
            (manifest_path, "MANIFEST-UNREADABLE"),
            (sidecar, "MANIFEST-DIGEST-MISMATCH"),
        ):
            with (
                self.subTest(linked=linked),
                mock.patch.object(
                    Path,
                    "is_symlink",
                    autospec=True,
                    side_effect=lambda path, expected=linked: path == expected,
                ),
            ):
                report = self.repo.verify()
                self.assertFalse(report["valid"])
                self.assertIn(code, {row["code"] for row in report["findings"]})

    def test_sidecars_detect_tampering_and_tolerate_legacy_manifests(self):
        manifest = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        version_id = manifest["version_id"]
        sidecar = self.root / "versions" / f"{version_id}.json.sha256"
        expected_digest, _, recorded_name = (
            sidecar.read_text(encoding="utf-8").strip().partition(" ")
        )
        self.assertEqual(recorded_name, f"{version_id}.json")
        self.assertRegex(expected_digest, r"^[0-9a-f]{64}$")
        report = self.repo.verify()
        self.assertEqual(
            [f["code"] for f in report["findings"] if "DIGEST" in f["code"]], []
        )
        self.assertTrue(report["valid"])

        # silent editing: the manifest is rewritten in place
        manifest_path = self.root / "versions" / f"{version_id}.json"
        forged = json.loads(manifest_path.read_text(encoding="utf-8"))
        forged["note"] = "tampered"
        manifest_path.write_text(json.dumps(forged), encoding="utf-8")
        report = self.repo.verify()
        self.assertIn(
            "MANIFEST-DIGEST-MISMATCH", [f["code"] for f in report["findings"]]
        )
        self.assertFalse(report["valid"])

        # remove the tampered version before the legacy check so the
        # two shapes are observed separately
        manifest_path.unlink()
        (self.root / "versions" / f"{version_id}.json.sha256").unlink()

        # a legacy manifest without a sidecar is coverage, not a defect
        legacy = self.repo.acquire(
            book_uuid="b1", fmt="EPUB", source_path=self.source, role="held"
        )
        (self.root / "versions" / f"{legacy['version_id']}.json.sha256").unlink()
        report = self.repo.verify()
        self.assertIn(
            "MANIFEST-DIGEST-MISSING", [f["code"] for f in report["findings"]]
        )
        self.assertTrue(report["valid"])

        # a role move refreshes the sidecar to the rewritten bytes
        self.repo.set_role(legacy["version_id"], "accepted")
        report = self.repo.verify()
        self.assertEqual(
            [
                f["code"]
                for f in report["findings"]
                if f["code"].startswith("MANIFEST-DIGEST")
            ],
            [],
        )
        self.assertTrue(report["valid"])


class TestBagInterchange(_RepoCase):
    """Issue #595: one version to a BagIt bag, and a verified bag back in."""

    def setUp(self):
        super().setUp()
        self.version = self.repo.acquire(
            book_uuid="book-1",
            fmt="EPUB",
            source_path=self.source,
            role="master",
            library_uuid="library-1",
            receipt_digests=("a" * 64,),
            note="first",
        )
        self.id = self.version["version_id"]
        self.bag = self.td / "out" / "bag"

    def _export(self, **options):
        return export_version_bag(self.repo, self.id, self.bag, **options)

    def _stored(self):
        return sorted(
            (p.relative_to(self.root).as_posix(), p.read_bytes())
            for p in self.root.rglob("*")
            if p.is_file()
        )

    def _outside(self):
        return sorted(p for p in self.td.rglob("*") if self.root not in p.parents)

    def _refused(self, pattern, bag=None, **options):
        before = self._stored()
        options = {"book_uuid": "book-1", "role": "held", **options}
        with self.assertRaisesRegex(VersionRepoError, pattern):
            self.repo.acquire_from_bag(bag or self.bag, **options)
        self.assertEqual(self._stored(), before)
        self.assertEqual(list(self.root.rglob(".cquarry-*")), [])

    def test_round_trip_into_another_repository(self):
        result = self._export(algorithms=("sha256", "sha512"))
        self.assertTrue(verify_bag(self.bag).valid)
        digest = self.version["objects"][0]["digest"]
        (file,) = result.files
        self.assertEqual(file.destination, self.bag / "data" / f"{digest[:12]}.epub")
        self.assertEqual(file.destination.read_bytes(), b"original bytes")
        self.assertEqual(result.payload_bytes, len(b"original bytes"))
        self.assertEqual(
            {p for p in self.bag.rglob("*") if p.is_file()},
            {file.destination, *result.tag_files},
        )
        info = (self.bag / "bag-info.txt").read_text(encoding="utf-8")
        for line in (
            "Calibre-Library-UUID: library-1",
            "Calibre-Book-UUID: book-1",
            f"Version-ID: {self.id}",
            "Version-Role: master",
        ):
            self.assertIn(line + "\n", info)
        self.assertEqual(
            json.loads((self.bag / "metadata/version.json").read_text("utf-8")),
            self.version,
        )
        before = sorted((p, p.stat().st_mtime_ns) for p in self.bag.rglob("*"))
        other = VersionRepo(initialize_repository(self.td / "other"))
        found = other.acquire_from_bag(
            self.bag, book_uuid="book-1", role="accepted", note="moved"
        )
        self.assertEqual(
            (found["objects"][0]["digest"], found["objects"][0]["format"]),
            (digest, "EPUB"),
        )
        self.assertEqual((found["role"], found["note"]), ("accepted", "moved"))
        self.assertTrue(other.verify()["valid"])
        self.assertEqual(other.history("book-1"), [found])
        after = sorted((p, p.stat().st_mtime_ns) for p in self.bag.rglob("*"))
        self.assertEqual(after, before)

    def test_every_object_of_a_version_is_exported(self):
        second = self.repo.acquire(
            book_uuid="book-1",
            fmt="PDF",
            source_path=_file(self.td / "b.pdf", b"pdf bytes"),
            role="held",
        )
        path = self.root / "versions" / f"{self.id}.json"
        manifest = json.loads(path.read_text("utf-8"))
        manifest["objects"] += second["objects"]
        path.write_text(json.dumps(manifest), encoding="utf-8")
        names = [f.destination.suffix for f in self._export().files]
        self.assertEqual(sorted(names), [".epub", ".pdf"])
        self._refused("2 payload files")
        self._refused("0 MOBI payload files", fmt="MOBI")
        found = self.repo.acquire_from_bag(
            self.bag, book_uuid="book-1", role="held", fmt="pdf"
        )
        self.assertEqual(found["objects"][0]["digest"], second["objects"][0]["digest"])

    def test_export_destinations_are_refused(self):
        library = self.td / "Library"
        library.mkdir()
        _file(library / "metadata.db", b"sqlite")
        occupied = self.td / "occupied"
        occupied.mkdir()
        _file(occupied / "x", b"x")
        before = self._outside(), self._stored()
        for target, reason in (
            (library / "bag", "inside a Calibre library"),
            (self.root / "bag", "inside the repository"),
            (self.root, "not empty"),
            (occupied, "not empty"),
            (self.source, "not a directory"),
        ):
            with (
                self.subTest(target=target.name),
                self.assertRaisesRegex(VersionRepoError, reason),
            ):
                export_version_bag(self.repo, self.id, target)
        with self.assertRaisesRegex(ValueError, "Unknown bag algorithms"):
            self._export(algorithms=("md5",))
        with self.assertRaisesRegex(VersionRepoError, "no such version"):
            export_version_bag(self.repo, "0" * 32, self.bag)
        self.assertEqual((self._outside(), self._stored()), before)

    def test_a_failed_export_leaves_nothing(self):
        import cquarry.bagit

        real = open
        written = []

        def count(path, mode="r", *args, **kwargs):
            if "x" in mode:
                written.append(Path(path).name)
                if len(written) > limit:
                    raise OSError(28, "No space left on device")
            return real(path, mode, *args, **kwargs)

        before = self._outside()
        for limit in range(5):
            written.clear()
            with (
                self.subTest(limit=limit),
                mock.patch.object(cquarry.bagit, "open", count, create=True),
                self.assertRaises(OSError),
            ):
                self._export()
            self.assertEqual(self._outside(), before)
        self.bag.mkdir(parents=True)
        before = self._outside()
        with (
            mock.patch("cquarry.versionrepo.os.replace", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self._export()
        self.assertEqual(self._outside(), before)

    def test_a_damaged_object_is_not_exported(self):
        stored = self.root / self.version["objects"][0]["storage_ref"]
        stored.chmod(stat.S_IRUSR | stat.S_IWUSR)
        stored.write_bytes(b"0riginal bytes")
        before = self._outside()
        with self.assertRaisesRegex(VersionRepoError, "did not verify"):
            self._export()
        stored.unlink()
        with self.assertRaisesRegex(VersionRepoError, "missing from the repository"):
            self._export()
        self.assertEqual(self._outside(), before)

    def test_an_invalid_bag_is_refused(self):
        (file,) = self._export().files
        self._refused("No bag at", bag=self.td / "absent")
        file.destination.write_bytes(b"0riginal bytes")
        self._refused("BAG-DIGEST-MISMATCH")
        file.destination.unlink()
        self._refused("BAG-MISSING-PAYLOAD")
        try:
            file.destination.symlink_to(self.source)
        except OSError:
            self.skipTest("symlinks are not available")
        self._refused("BAG-UNSAFE-PATH")

    def test_a_file_changed_after_the_check_is_refused(self):
        from cquarry import versionrepo

        (file,) = self._export().files
        real = versionrepo._check_bag

        def check_then_change(path):
            found = real(path)
            file.destination.write_bytes(b"swapped bytes!")
            return found

        with mock.patch.object(versionrepo, "_check_bag", check_then_change):
            self._refused("changed after the bag was verified")

    def test_the_other_arguments_are_those_of_acquire(self):
        self._export()
        self._refused("role 'nope'", role="nope")
        self._refused("book_uuid", book_uuid=" ")
        self._refused("different book", book_uuid="book-2", predecessor=self.id)
        found = self.repo.acquire_from_bag(
            self.bag, book_uuid="book-1", role="held", predecessor=self.id
        )
        self.assertEqual(found["predecessor"], self.id)
        # The same bytes are stored once.
        self.assertEqual(
            found["objects"][0]["storage_ref"],
            self.version["objects"][0]["storage_ref"],
        )


if __name__ == "__main__":
    unittest.main()
