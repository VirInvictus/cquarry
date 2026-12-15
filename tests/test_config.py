"""Tests for cquarry.config (defaults, load/save, degradation)."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from cquarry import config


class TestLoadConfig(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        patcher = mock.patch.object(
            config, "CONFIG_FILE", os.path.join(self.temp_dir, "config.json")
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        import shutil

        shutil.rmtree(self.temp_dir)

    def test_missing_config_is_empty(self):
        self.assertEqual(config.load_config(), {})

    def test_valid_config_round_trips(self):
        with open(config.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump({"db_path": "/tmp/x/metadata.db"}, f)
        self.assertEqual(config.load_config(), {"db_path": "/tmp/x/metadata.db"})

    def test_broken_config_degrades_with_a_note(self):
        # The six-lens-audit LOW: a broken file used to fail silently into
        # the "no config" path; now the failure is narrowed (OSError and
        # JSONDecodeError only) and a note lands on stderr.
        with open(config.CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write("{not json")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(config.load_config(), {})
        self.assertIn("NOTE: ignoring unreadable config", err.getvalue())

    def test_serialization_failure_preserves_the_previous_config(self):
        config.save_config({"db_path": "/tmp/example/metadata.db"})
        with self.assertRaises(TypeError):
            config.save_config({"bad": object()})
        self.assertEqual(config.load_config(), {"db_path": "/tmp/example/metadata.db"})

    def test_save_config_supports_bare_filename_and_pathlike_db(self):
        from contextlib import chdir

        with (
            chdir(self.temp_dir),
            mock.patch.object(config, "CONFIG_FILE", "bare.json"),
        ):
            config.set_db_path(Path("metadata.db"))
            self.assertEqual(config.get_db_path(), os.path.abspath("metadata.db"))

    def test_non_object_json_degrades_with_a_note(self):
        with open(config.CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write("[]")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(config.load_config(), {})
            self.assertIsNone(config.get_db_path())
        self.assertIn("NOTE: ignoring unreadable config", err.getvalue())

    def test_unreadable_config_degrades_with_a_note(self):
        with open(config.CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write("{}")
        os.chmod(config.CONFIG_FILE, 0o000)
        try:
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(config.load_config(), {})
            self.assertIn("NOTE: ignoring unreadable config", err.getvalue())
        finally:
            os.chmod(config.CONFIG_FILE, 0o600)


class TestVersionCarrier(unittest.TestCase):
    def test_config_version_matches_package(self):
        from cquarry import VERSION

        self.assertEqual(config.VERSION, VERSION)


if __name__ == "__main__":
    unittest.main()
