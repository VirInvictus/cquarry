"""BagIt export and offline verification (issue #462)."""

import hashlib
import json
import os
import shutil
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from cquarry.bagit import _events_for, export_bag, verify_bag
from cquarry.db import CalibreDB
from cquarry.preservation import PreservationStore, make_receipt
from cquarry.versionrepo import VersionRepo, VersionRepoError, initialize_repository
from cquarry.write import WritableCalibreDB, create_library


def _codes(result):
    return [(finding.code, finding.path) for finding in result.findings]


def _write_bag(root, payload, *, version="1.0", algorithms=("sha256",), end="\n"):
    """A small bag made without the exporter, as another tool would."""
    root = Path(root)
    for name, data in payload.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "bagit.txt").write_bytes(
        f"BagIt-Version: {version}{end}Tag-File-Character-Encoding: UTF-8{end}".encode()
    )
    for algorithm in algorithms:
        (root / f"manifest-{algorithm}.txt").write_bytes(
            "".join(
                f"{hashlib.new(algorithm, data).hexdigest()}  {name}{end}"
                for name, data in payload.items()
            ).encode()
        )
    return root


class TestExportBag(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.library = self.root / "Library"
        db_path = create_library(self.library)
        source = self.root / "book.epub"
        source.write_bytes(b"EPUB" * 1000)
        with WritableCalibreDB(db_path) as writer:
            self.first = writer.add_book("First", ["Author"], formats=[str(source)])
            source.write_bytes(b"SECOND")
            self.second = writer.add_book("Second", ["Author"], formats=[str(source)])
        self.db = CalibreDB(db_path)
        self.addCleanup(self.db.close)
        self.bag = self.root / "bag"

    def _extra(self, name):
        directory = self.library / self.db.get_book(self.first)["path"] / "data"
        directory.mkdir(exist_ok=True)
        (directory / name).write_bytes(b"extra")

    def test_a_version_repository_takes_a_book_from_a_bag(self):
        # Issue #595: the OPF travels too, so the format picks the book file.
        export_bag(self.db, [self.first], self.bag, algorithms=("sha512",))
        repo = VersionRepo(initialize_repository(self.root / "repo"))
        book = self.db.get_book(self.first)["uuid"]
        with self.assertRaisesRegex(VersionRepoError, "pass fmt"):
            repo.acquire_from_bag(self.bag, book_uuid=book, role="accepted")
        found = repo.acquire_from_bag(
            self.bag, book_uuid=book, role="accepted", fmt="EPUB"
        )
        self.assertEqual(
            found["objects"][0]["digest"], self.db.format_hash(self.first, "EPUB")
        )

    def test_round_trip_needs_no_library(self):
        result = export_bag(
            self.db,
            [self.first, self.second],
            self.bag,
            algorithms=("sha256", "sha512"),
        )
        self.assertEqual(len(result.files), 4)
        info = (self.bag / "bag-info.txt").read_text(encoding="utf-8")
        self.assertIn(f"Payload-Oxum: {result.payload_bytes}.4\n", info)
        self.assertIn(f"Calibre-Library-UUID: {self.db.get_library_uuid()}\n", info)
        self.assertEqual(
            sorted(path.name for path in result.tag_files),
            [
                "bag-info.txt",
                "bagit.txt",
                "manifest-sha256.txt",
                "manifest-sha512.txt",
                "tagmanifest-sha256.txt",
                "tagmanifest-sha512.txt",
            ],
        )
        self.db.close()
        shutil.rmtree(self.library)
        before = {p: p.stat().st_mtime_ns for p in self.bag.rglob("*")}
        full = verify_bag(self.bag)
        self.assertEqual(full.findings, ())
        self.assertTrue(full.valid)
        self.assertEqual(full.algorithms, ("sha256", "sha512"))
        self.assertEqual(
            (full.payload_files, full.payload_bytes), (4, result.payload_bytes)
        )
        fast = verify_bag(self.bag, fast=True)
        self.assertTrue(fast.ok)
        self.assertFalse(fast.valid)
        self.assertEqual(fast.to_dict()["findings"], [])
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.bag.rglob("*")})

    def test_export_options_reach_the_plan(self):
        result = export_bag(
            self.db, [self.first], self.bag, template="{title}", write_opf=False
        )
        self.assertEqual(
            [entry.destination for entry in result.files],
            [self.bag.resolve() / "data" / "First.epub"],
        )

    def test_escaped_names_round_trip(self):
        for name in ("100%.txt", "literal%0A.txt", "next\x85line.txt", "caf\u00e9.txt"):
            self._extra(name)
        if os.name != "nt":
            self._extra("line\nbreak.txt")
        export_bag(self.db, [self.first], self.bag, template="{title}")
        manifest = (self.bag / "manifest-sha256.txt").read_text(encoding="utf-8")
        self.assertIn("data/data/100%25.txt\n", manifest)
        self.assertIn("data/data/literal%250A.txt\n", manifest)
        self.assertEqual(verify_bag(self.bag).findings, ())

    @unittest.skipIf(os.name == "nt", "POSIX byte filenames")
    def test_unlistable_name_refused_before_writing(self):
        try:
            self._extra(os.fsdecode(b"bad\xff.txt"))
        except OSError:
            self.skipTest("the filesystem refuses non-UTF-8 names")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            export_bag(self.db, [self.first], self.bag)
        self.assertFalse(self.bag.exists())

    def test_refusals_write_nothing(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            export_bag(self.db, [self.first], self.library / "bag")
        for algorithms in ((), ("md5",), "sha1"):
            with self.subTest(algorithms=algorithms), self.assertRaises(ValueError):
                export_bag(self.db, [self.first], self.bag, algorithms=algorithms)
        with self.assertRaisesRegex(ValueError, "no files"):
            export_bag(self.db, [], self.bag)
        self.assertFalse(self.bag.exists())
        self.bag.mkdir()
        (self.bag / "keep.txt").write_text("mine")
        with self.assertRaisesRegex(FileExistsError, "not empty"):
            export_bag(self.db, [self.first], self.bag)
        (self.bag / "keep.txt").rename(self.bag / "data")
        with self.assertRaisesRegex(FileExistsError, "not empty"):
            export_bag(self.db, [self.first], self.bag)
        self.assertEqual([p.name for p in self.bag.iterdir()], ["data"])

    def test_late_failure_removes_everything_it_wrote(self):
        nested = self.root / "new" / "bag"
        with (
            mock.patch("cquarry.bagit._file_digests", side_effect=OSError("disk")),
            self.assertRaisesRegex(OSError, "disk"),
        ):
            export_bag(self.db, [self.first], nested)
        self.assertFalse(nested.parent.exists())
        self.bag.mkdir()
        real = open

        def fail(path, mode="r", *args, **kwargs):
            if mode == "xb" and os.fspath(path).endswith("bagit.txt"):
                raise OSError("disk")
            return real(path, mode, *args, **kwargs)

        with (
            mock.patch("cquarry.bagit.open", fail, create=True),
            self.assertRaisesRegex(OSError, "disk"),
        ):
            export_bag(self.db, [self.first], self.bag)
        self.assertEqual(list(self.bag.iterdir()), [])

    def test_export_rejects_regular_file_before_planning(self):
        self.bag.write_bytes(b"keep me")
        with (
            mock.patch("cquarry.bagit.plan_export") as plan,
            self.assertRaises(FileExistsError) as error,
        ):
            export_bag(self.db, [self.first], self.bag)
        plan.assert_not_called()
        self.assertEqual(
            str(error.exception), f"Bag destination is not a directory: {self.bag}"
        )
        self.assertEqual(self.bag.read_bytes(), b"keep me")

    def test_malformed_preservation_predecessors_do_not_name_events(self):
        library_uuid = self.db.get_library_uuid()
        book_uuid = self.db.get_book(self.first)["uuid"]
        other_uuid = self.db.get_book(self.second)["uuid"]
        ledger = self.root / "malformed.jsonl"
        receipts = [
            {"event_id": "number", "record_uuid": book_uuid, "predecessors": 123},
            {"event_id": "string", "record_uuid": book_uuid, "predecessors": "x"},
            {"event_id": "object", "record_uuid": book_uuid, "predecessors": {"x": 0}},
            {
                "event_id": "list",
                "record_uuid": book_uuid,
                "predecessors": ["parent", 123],
            },
            {
                "event_id": "parent",
                "record_uuid": other_uuid,
                "predecessors": ["ancestor"],
            },
            {"event_id": "ancestor", "record_uuid": other_uuid},
            {"event_id": "x", "record_uuid": other_uuid},
        ]
        for receipt in receipts:
            receipt["library_uuid"] = library_uuid
        data = "".join(json.dumps(receipt) + "\n" for receipt in receipts)
        ledger.write_text(data, encoding="utf-8")

        result = export_bag(
            self.db,
            [self.first],
            self.bag,
            include_preservation=PreservationStore(str(ledger)),
        )

        exported = (self.bag / "metadata/preservation-events.jsonl").read_text("utf-8")
        self.assertEqual(result.event_count, 6)
        self.assertEqual(
            [json.loads(line) for line in exported.splitlines()], receipts[:-1]
        )
        self.assertEqual(ledger.read_text("utf-8"), data)

    def test_receipts_need_one_query_for_any_number_of_books(self):
        store = PreservationStore(str(self.root / "ledger.jsonl"))
        store.append(
            make_receipt(
                library_uuid=self.db.get_library_uuid(),
                record_uuid=self.db.get_book(self.second)["uuid"],
                action="repair",
                outcome="completed",
                completed="2026-12-31T00:00:00+00:00",
            )
        )
        counts = []
        for book_ids in ((self.second,), (self.first, self.second)):
            with CalibreDB(self.db.db_path) as db:
                statements = []
                db.conn.set_trace_callback(statements.append)
                events, _torn = _events_for(db, store, book_ids)
                db.conn.set_trace_callback(None)
            self.assertEqual(len(events), 1)
            counts.append(sum("FROM books" in text for text in statements))
        self.assertEqual(counts, [1, 1])

    def test_preservation_events_cover_the_exported_books_only(self):
        library_uuid = self.db.get_library_uuid()
        store = PreservationStore(str(self.root / "ledger.jsonl"))
        with self.assertRaises(FileNotFoundError):
            export_bag(self.db, [self.first], self.bag, include_preservation=store)

        def receipt(book_id, **fields):
            made = make_receipt(
                library_uuid=library_uuid,
                record_uuid=self.db.get_book(book_id)["uuid"],
                action="repair",
                outcome="completed",
                completed="2026-12-31T00:00:00+00:00",
                **fields,
            )
            store.append(made)
            return made.event_id

        named = receipt(self.second)
        unrelated = receipt(self.second)
        kept = receipt(self.first, predecessors=(named,))
        with open(store.path, "ab") as stream:
            stream.write(b'{"torn')
        result = export_bag(self.db, [self.first], self.bag, include_preservation=store)
        self.assertEqual((result.event_count, result.torn_event_lines), (2, (4,)))
        blob = (self.bag / "metadata/preservation-events.jsonl").read_text("utf-8")
        self.assertIn(kept, blob)
        self.assertNotIn(unrelated, blob)
        copied = PreservationStore(str(self.root / "copy.jsonl"))
        self.assertEqual(len(copied.import_events(blob, library_uuid=library_uuid)), 2)
        self.assertTrue(verify_bag(self.bag).valid)


class TestVerifyBag(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.bag = _write_bag(
            self.root / "bag", {"data/a.txt": b"alpha", "data/sub/b.txt": b"beta"}
        )

    def _tag(self, name, text):
        (self.bag / name).write_bytes(text.encode())

    def test_foreign_bags_verify(self):
        self.assertTrue(verify_bag(self.bag).valid)
        for number, (version, algorithms, end) in enumerate(
            (("0.97", ("md5", "sha1"), "\r\n"), ("1.0", ("sha512",), "\r"))
        ):
            with self.subTest(version=version, end=end):
                bag = _write_bag(
                    self.root / f"foreign-{number}",
                    {"data/a.txt": b"alpha"},
                    version=version,
                    algorithms=algorithms,
                    end=end,
                )
                self.assertEqual(verify_bag(bag).findings, ())

    def test_bit_rot_needs_the_full_check(self):
        self._tag("bag-info.txt", "Payload-Oxum: 9.2\n")
        (self.bag / "data/a.txt").write_bytes(b"alphb")
        self.assertEqual(
            _codes(verify_bag(self.bag)), [("BAG-DIGEST-MISMATCH", "data/a.txt")]
        )
        fast = verify_bag(self.bag, fast=True)
        self.assertTrue(fast.ok)
        self.assertFalse(fast.valid)

    def test_missing_and_extra_payload(self):
        self._tag("bag-info.txt", "payload-oxum: 9.2\n")
        (self.bag / "data/a.txt").unlink()
        (self.bag / "data/new.txt").write_bytes(b"added")
        expected = [
            ("BAG-MISSING-PAYLOAD", "data/a.txt"),
            ("BAG-EXTRA-PAYLOAD", "data/new.txt"),
        ]
        # Same total size and count, so only the file lists show it.
        self.assertEqual(_codes(verify_bag(self.bag)), expected)
        self.assertEqual(_codes(verify_bag(self.bag, fast=True)), expected)
        (self.bag / "data/new.txt").write_bytes(b"longer than before")
        self.assertIn(
            ("BAG-OXUM-MISMATCH", "bag-info.txt"),
            _codes(verify_bag(self.bag, fast=True)),
        )

    def test_inventory_needs_no_oxum_and_reads_no_payload(self):
        (self.bag / "data/a.txt").write_bytes(b"alphb")
        opened = []

        def spy(path, *args, **kwargs):
            opened.append(Path(path).relative_to(self.bag).as_posix())
            return open(path, *args, **kwargs)

        with mock.patch("cquarry.bagit.open", spy, create=True):
            result = verify_bag(self.bag, inventory=True)
        self.assertIn("bagit.txt", opened)
        self.assertEqual([name for name in opened if name.startswith("data/")], [])
        self.assertEqual(result.findings, ())
        self.assertEqual((result.check, result.ok), ("inventory", True))
        self.assertFalse(result.valid)
        record = result.to_dict()
        self.assertEqual((record["check"], record["fast"]), ("inventory", False))

    def test_inventory_reports_what_the_lists_show(self):
        (self.bag / "data/a.txt").unlink()
        (self.bag / "data/new.txt").write_bytes(b"added")
        self._tag("bag-info.txt", "Payload-Oxum: 1.1\n")
        codes = _codes(verify_bag(self.bag, inventory=True))
        for expected in (
            ("BAG-MISSING-PAYLOAD", "data/a.txt"),
            ("BAG-EXTRA-PAYLOAD", "data/new.txt"),
            ("BAG-OXUM-MISMATCH", "bag-info.txt"),
        ):
            self.assertIn(expected, codes)

    def test_inventory_never_digests_tag_files(self):
        self._tag("bag-info.txt", "Note: original\n")
        names = ("bagit.txt", "bag-info.txt", "manifest-sha256.txt")
        self._tag(
            "tagmanifest-sha256.txt",
            "".join(
                f"{hashlib.sha256((self.bag / name).read_bytes()).hexdigest()}  {name}\n"
                for name in names
            ),
        )
        self.assertTrue(verify_bag(self.bag).valid)
        self._tag("bag-info.txt", "Note: modified\n")
        self.assertEqual(
            _codes(verify_bag(self.bag)), [("BAG-DIGEST-MISMATCH", "bag-info.txt")]
        )
        self.assertEqual(verify_bag(self.bag, inventory=True).findings, ())
        (self.bag / "bag-info.txt").unlink()
        for options in ({}, {"inventory": True}):
            with self.subTest(**options):
                self.assertEqual(
                    _codes(verify_bag(self.bag, **options)),
                    [("BAG-MISSING-TAG", "bag-info.txt")],
                )

    def test_inventory_of_an_old_bag_without_an_oxum(self):
        bag = _write_bag(self.root / "old", {"data/a.txt": b"alpha"}, version="0.97")
        self.assertEqual(verify_bag(bag, inventory=True).findings, ())
        (bag / "data/new.txt").write_bytes(b"added")
        self.assertEqual(
            _codes(verify_bag(bag, inventory=True)),
            [("BAG-EXTRA-PAYLOAD", "data/new.txt")],
        )

    def test_inventory_refuses_links_in_the_payload(self):
        outside = self.root / "outside.txt"
        outside.write_bytes(b"alpha")
        (self.bag / "data/a.txt").unlink()
        try:
            (self.bag / "data/a.txt").symlink_to(outside)
        except OSError:
            self.skipTest("symlinks are not available")
        full = _codes(verify_bag(self.bag))
        self.assertEqual(_codes(verify_bag(self.bag, inventory=True)), full)
        self.assertEqual({path for _code, path in full}, {"data/a.txt"})

    def test_each_check_names_itself(self):
        self.assertEqual(verify_bag(self.bag).check, "full")
        self.assertEqual(verify_bag(self.bag, fast=True).check, "fast")
        with self.assertRaisesRegex(ValueError, "either fast or inventory"):
            verify_bag(self.bag, fast=True, inventory=True)

    def test_oxum_is_read_strictly(self):
        self.assertEqual(
            _codes(verify_bag(self.bag, fast=True)),
            [("BAG-MISSING-OXUM", "bag-info.txt")],
        )
        for text in (
            "Payload-Oxum: 9\n",
            "Payload-Oxum: 9.2\nPayload-Oxum: 9.2\n",
            f"Payload-Oxum: {'9' * 5000}.2\n",
            "Payload-Oxum : 9.2\n",
            "Payload-Oxum:9.2\n",
            "Payload-Oxum: 9.2\ngarbage\n",
        ):
            with self.subTest(text=text[:40]):
                self._tag("bag-info.txt", text)
                self.assertEqual(
                    _codes(verify_bag(self.bag)), [("BAG-INVALID-TAG", "bag-info.txt")]
                )
        self._tag("bag-info.txt", "Note: see\n  Payload-Oxum: 1.1\n")
        self.assertTrue(verify_bag(self.bag).valid)

    def test_info_continuations_are_validated(self):
        for version, separator in (("1.0", ": "), ("0.97", " :  ")):
            self._tag(
                "bagit.txt",
                f"BagIt-Version: {version}\nTag-File-Character-Encoding: UTF-8\n",
            )
            valid = f"Payload-Oxum{separator}9.2\n"
            for fast in (False, True):
                for malformed in (
                    valid + " truncated count\n",
                    " orphan line\n" + valid,
                    "\torphan line\n" + valid,
                    valid + "\t2\n",
                ):
                    with self.subTest(version=version, fast=fast, text=malformed):
                        self._tag("bag-info.txt", malformed)
                        result = verify_bag(self.bag, fast=fast)
                        self.assertFalse(result.ok)
                        self.assertFalse(result.valid)
                        self.assertEqual(
                            _codes(result), [("BAG-INVALID-TAG", "bag-info.txt")]
                        )
                self._tag(
                    "bag-info.txt",
                    valid
                    + f"External-Description{separator}First line\n second line\n\tthird line\n",
                )
                result = verify_bag(self.bag, fast=fast)
                self.assertTrue(result.ok)
                self.assertEqual(result.valid, not fast)
                self._tag("bag-info.txt", f"Payload-Oxum{separator}8.2\n")
                self.assertEqual(
                    _codes(verify_bag(self.bag, fast=fast)),
                    [("BAG-OXUM-MISMATCH", "bag-info.txt")],
                )

    def test_bagit_097_info_requires_label_and_colon_and_bool_options(self):
        self._tag(
            "bagit.txt",
            "BagIt-Version: 0.97\nTag-File-Character-Encoding: UTF-8\n",
        )
        for malformed in (
            "GARBAGE LINE WITHOUT COLON\nPayload-Oxum: 9.2\n",
            ": value\nPayload-Oxum: 9.2\n",
            "Payload-Oxum : 9.2\nno-colon-here\n",
        ):
            with self.subTest(text=malformed):
                self._tag("bag-info.txt", malformed)
                result = verify_bag(self.bag)
                self.assertFalse(result.ok)
                self.assertFalse(result.valid)
                self.assertEqual(_codes(result), [("BAG-INVALID-TAG", "bag-info.txt")])

        self._tag(
            "bag-info.txt",
            "External-Description \t : \t padded value\n\tfolded line\nPayload-Oxum :  9.2\n",
        )
        valid_res = verify_bag(self.bag)
        self.assertTrue(valid_res.ok)
        self.assertTrue(valid_res.valid)

        for kwargs in (
            {"fast": "no"},
            {"fast": 1},
            {"inventory": "yes"},
            {"inventory": 1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(TypeError):
                verify_bag(self.bag, **kwargs)

    def test_tag_manifest_checks(self):
        digest = hashlib.sha256((self.bag / "manifest-sha256.txt").read_bytes())
        line = f"{digest.hexdigest().upper()}  manifest-sha256.txt\n"
        self._tag("tagmanifest-sha256.txt", line)
        self.assertTrue(verify_bag(self.bag).valid)
        self._tag("tagmanifest-sha256.txt", line + f"{'0' * 64}  gone.txt\n")
        self.assertEqual(
            _codes(verify_bag(self.bag)), [("BAG-MISSING-TAG", "gone.txt")]
        )
        self._tag("tagmanifest-sha256.txt", f"{'0' * 64}  bagit.txt\n")
        self.assertEqual(
            _codes(verify_bag(self.bag)),
            [
                ("BAG-INVALID-TAG", "tagmanifest-sha256.txt"),
                ("BAG-DIGEST-MISMATCH", "bagit.txt"),
            ],
        )

    def test_tag_manifest_must_not_list_another(self):
        def line(name):
            digest = hashlib.sha256((self.bag / name).read_bytes()).hexdigest()
            return f"{digest}  {name}\n"

        listed = hashlib.sha512((self.bag / "manifest-sha256.txt").read_bytes())
        self._tag(
            "tagmanifest-sha512.txt", f"{listed.hexdigest()}  manifest-sha256.txt\n"
        )
        self.assertTrue(verify_bag(self.bag).valid)
        self._tag(
            "tagmanifest-sha256.txt",
            line("manifest-sha256.txt") + line("tagmanifest-sha512.txt"),
        )
        self.assertEqual(
            _codes(verify_bag(self.bag)),
            [("BAG-INVALID-TAG", "tagmanifest-sha256.txt")],
        )

    def test_older_bags_may_pad_the_colon(self):
        self._tag(
            "bagit.txt", "BagIt-Version : 0.97\nTag-File-Character-Encoding:  UTF-8\n"
        )
        self._tag("bag-info.txt", "Payload-Oxum  :  9.2\n")
        self.assertTrue(verify_bag(self.bag).valid)

    def test_asterisk_is_part_of_the_name(self):
        manifest = (self.bag / "manifest-sha256.txt").read_text()
        self._tag("manifest-sha256.txt", manifest.replace("  data/a", " *data/a"))
        self.assertEqual(
            _codes(verify_bag(self.bag)),
            [
                ("BAG-UNSAFE-PATH", "*data/a.txt"),
                ("BAG-EXTRA-PAYLOAD", "data/a.txt"),
            ],
        )

    def test_missing_structure(self):
        (self.bag / "bagit.txt").unlink()
        (self.bag / "manifest-sha256.txt").unlink()
        shutil.rmtree(self.bag / "data")
        self.assertEqual(
            _codes(verify_bag(self.bag)),
            [
                ("BAG-MISSING-TAG", "bagit.txt"),
                ("BAG-MISSING-PAYLOAD", "data"),
                ("BAG-MISSING-TAG", "manifest-sha256.txt"),
            ],
        )
        with self.assertRaises(FileNotFoundError):
            verify_bag(self.root / "nowhere")
        with self.assertRaises(NotADirectoryError):
            verify_bag(__file__)

    def test_unreadable_declarations(self):
        for text in (
            "",
            "BagIt-Version: 1.0\n",
            "BagIt-Version: 2.0\nTag-File-Character-Encoding: UTF-8\n",
            "BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-16\n",
            "BagIt-Version: 1.0\nTag-File-Character-Encoding: nonsense\n",
            "BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF\x008\n",
            "BagIt-Version:1.0\nTag-File-Character-Encoding: UTF-8\n",
            "\ufeffBagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n",
        ):
            with self.subTest(text=text):
                self._tag("bagit.txt", text)
                self.assertEqual(
                    _codes(verify_bag(self.bag)), [("BAG-INVALID-TAG", "bagit.txt")]
                )

    def test_unsafe_manifest_paths_are_never_opened(self):
        secret = self.root / "secret.txt"
        secret.write_bytes(b"outside")
        digest = hashlib.sha256(b"outside").hexdigest()
        manifest = (self.bag / "manifest-sha256.txt").read_text()
        unsafe = ("../secret.txt", "data/../../secret.txt", str(secret), "bagit.txt")
        for path in unsafe:
            with self.subTest(path=path):
                self._tag("manifest-sha256.txt", f"{manifest}{digest}  {path}\n")
                self.assertEqual(
                    _codes(verify_bag(self.bag)), [("BAG-UNSAFE-PATH", path)]
                )

    def test_links_are_refused(self):
        target = self.root / "outside"
        target.mkdir()
        (target / "b.txt").write_bytes(b"beta")
        (self.bag / "data/a.txt").rename(target / "a.txt")
        shutil.rmtree(self.bag / "data/sub")
        try:
            (self.bag / "data/a.txt").symlink_to(target / "a.txt")
            (self.bag / "data/sub").symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("links are not available")
        for fast in (False, True):
            codes = _codes(verify_bag(self.bag, fast=fast))
            self.assertIn(("BAG-UNSAFE-PATH", "data/a.txt"), codes)
            self.assertIn(("BAG-UNSAFE-PATH", "data/sub"), codes)
            self.assertIn(("BAG-MISSING-PAYLOAD", "data/sub/b.txt"), codes)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_special_files_do_not_block(self):
        (self.bag / "data/a.txt").unlink()
        os.mkfifo(self.bag / "data/a.txt")
        self.assertEqual(
            _codes(verify_bag(self.bag)), [("BAG-UNSAFE-PATH", "data/a.txt")]
        )

    def test_unicode_form_changes_are_matched(self):
        composed = "data/caf\u00e9.txt"
        bag = _write_bag(self.root / "nfc", {composed: b"x"})
        (bag / composed).unlink()
        (bag / unicodedata.normalize("NFD", composed)).write_bytes(b"x")
        self.assertTrue(verify_bag(bag).valid)
        (bag / unicodedata.normalize("NFD", composed)).write_bytes(b"y")
        self.assertEqual(
            [f.code for f in verify_bag(bag).findings], ["BAG-DIGEST-MISMATCH"]
        )

    def test_malformed_and_repeated_lines(self):
        manifest = (self.bag / "manifest-sha256.txt").read_text()
        first = manifest.splitlines()[0]
        for extra in ("nonsense", "abc  data/a.txt", first):
            with self.subTest(extra=extra):
                self._tag("manifest-sha256.txt", f"{manifest}{extra}\n")
                self.assertEqual(
                    _codes(verify_bag(self.bag)),
                    [("BAG-INVALID-TAG", "manifest-sha256.txt")],
                )

    def test_every_manifest_must_be_complete_in_1_0(self):
        self._tag(
            "manifest-sha1.txt", f"{hashlib.sha1(b'alpha').hexdigest()}  data/a.txt\n"
        )
        self.assertEqual(
            _codes(verify_bag(self.bag)), [("BAG-INVALID-TAG", "manifest-sha1.txt")]
        )
        self._tag(
            "bagit.txt", "BagIt-Version: 0.97\nTag-File-Character-Encoding: UTF-8\n"
        )
        self.assertTrue(verify_bag(self.bag).valid)

    def test_unknown_algorithm_is_not_a_pass(self):
        (self.bag / "manifest-sha256.txt").unlink()
        self._tag("manifest-blake9.txt", "abcd  data/a.txt\nabcd  data/sub/b.txt\n")
        self.assertEqual(
            _codes(verify_bag(self.bag)),
            [("BAG-UNSUPPORTED-ALGORITHM", "manifest-blake9.txt")],
        )


if __name__ == "__main__":
    unittest.main()
