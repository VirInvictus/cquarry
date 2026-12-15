"""Coverage fills for the discovery and formatting helpers (the wave-2
test-only lane): find_db's four-step resolution chain including the
EOFError/KeyboardInterrupt translation, the config save/get/set trio,
color(), normalize_author_display(), author_sort_key(), and a direct
canonical_language() test."""

import contextlib
import errno
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from cquarry import config, helpers
from cquarry.search import canonical_language
from cquarry.template import evaluate_template


class ConfigPathTrioTests(unittest.TestCase):
    """save_config / get_db_path / set_db_path against a temp config file."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = config.CONFIG_FILE
        config.CONFIG_FILE = os.path.join(self._tmp.name, "sub", "config.json")

    def tearDown(self):
        config.CONFIG_FILE = self._saved
        self._tmp.cleanup()

    def test_get_db_path_is_none_without_config(self):
        self.assertIsNone(config.get_db_path())

    def test_set_db_path_persists_absolute_expanded(self):
        config.set_db_path("rel/lib/metadata.db")
        saved = config.get_db_path()
        self.assertTrue(os.path.isabs(saved))
        self.assertEqual(saved, os.path.abspath("rel/lib/metadata.db"))
        # the write created the config's parent directories
        self.assertTrue(os.path.exists(config.CONFIG_FILE))

    def test_save_config_round_trips_the_dict(self):
        config.save_config({"db_path": "/x/metadata.db", "other": 1})
        with open(config.CONFIG_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        self.assertEqual(raw, {"db_path": "/x/metadata.db", "other": 1})
        self.assertEqual(config.load_config()["other"], 1)

    def test_set_db_path_preserves_other_config_keys(self):
        config.save_config({"other": 1})
        config.set_db_path("/x/metadata.db")
        self.assertEqual(config.load_config()["other"], 1)

    def test_set_db_path_reports_save_failure_to_caller(self):
        with (
            mock.patch.object(
                config,
                "save_config",
                side_effect=PermissionError(errno.EACCES, "Denied"),
            ),
            self.assertRaises(PermissionError),
        ):
            config.set_db_path("/x/metadata.db")


class FindDbChainTests(unittest.TestCase):
    """The four-step resolution order, and the aborted-prompt translation."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved_config_file = config.CONFIG_FILE
        self._saved_defaults = helpers.DEFAULT_DB_PATHS
        config.CONFIG_FILE = os.path.join(self._tmp.name, "config.json")
        helpers.DEFAULT_DB_PATHS = ()

    def tearDown(self):
        config.CONFIG_FILE = self._saved_config_file
        helpers.DEFAULT_DB_PATHS = self._saved_defaults
        self._tmp.cleanup()

    def _db(self) -> str:
        p = os.path.join(self._tmp.name, "metadata.db")
        open(p, "wb").close()
        return p

    def test_explicit_path_wins(self):
        p = self._db()
        self.assertEqual(helpers.find_db(p), os.path.abspath(p))

    def test_explicit_missing_raises(self):
        with self.assertRaisesRegex(FileNotFoundError, "nope.db"):
            helpers.find_db(os.path.join(self._tmp.name, "nope.db"))

    def test_saved_config_path_is_second(self):
        p = self._db()
        config.save_config({"db_path": p})
        with mock.patch.object(
            helpers, "_resolve_path", wraps=helpers._resolve_path
        ) as resolve:
            self.assertEqual(helpers.find_db(), p)
        resolve.assert_called_once_with(p)

    def test_default_path_is_third_and_persists(self):
        p = self._db()
        helpers.DEFAULT_DB_PATHS = (p,)
        with mock.patch.object(helpers, "get_db_path", return_value=None):
            found = helpers.find_db()
        self.assertEqual(found, os.path.abspath(p))
        # the discovery saved itself for the next run
        self.assertEqual(config.get_db_path(), os.path.abspath(p))

    def test_saved_directory_expands_and_requires_a_database_file(self):
        p = self._db()
        with (
            mock.patch.dict(
                os.environ, {"HOME": self._tmp.name, "USERPROFILE": self._tmp.name}
            ),
            mock.patch.object(helpers, "get_db_path", return_value="~"),
        ):
            self.assertEqual(helpers.find_db(), p)

    def test_find_db_skips_a_mistyped_saved_path_and_directory_named_metadata_db(self):
        bogus = os.path.join(self._tmp.name, "bogus")
        os.makedirs(os.path.join(bogus, "metadata.db"))
        with (
            mock.patch.object(helpers, "get_db_path", return_value=123),
            mock.patch.object(sys, "stdin") as stdin,
        ):
            stdin.isatty.return_value = False
            with self.assertRaises(FileNotFoundError):
                helpers.find_db()
            with self.assertRaises(FileNotFoundError):
                helpers.find_db(bogus)

    def test_default_path_works_with_read_only_config(self):
        p = self._db()
        helpers.DEFAULT_DB_PATHS = (p,)
        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(
                config,
                "save_config",
                side_effect=OSError(errno.EROFS, "Read-only file system"),
            ),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(helpers.find_db(), p)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("could not save database path", err.getvalue())
        self.assertIn("Read-only file system", err.getvalue())

    def test_non_tty_falls_through_to_not_found(self):
        with (
            mock.patch.object(helpers, "get_db_path", return_value=None),
            mock.patch.object(sys, "stdin") as stdin,
        ):
            stdin.isatty.return_value = False
            with self.assertRaises(FileNotFoundError):
                helpers.find_db()

    def test_interactive_prompt_resolves_and_saves(self):
        p = self._db()
        out = io.StringIO()
        with (
            mock.patch.object(helpers, "get_db_path", return_value=None),
            mock.patch.object(sys, "stdin") as stdin,
            mock.patch("builtins.input", return_value=p),
            contextlib.redirect_stdout(out),
        ):
            stdin.isatty.return_value = True
            found = helpers.find_db()
        self.assertEqual(found, os.path.abspath(p))
        self.assertEqual(config.get_db_path(), os.path.abspath(p))
        self.assertIn(f"Saved: {p}", out.getvalue())

    def test_interactive_prompt_works_when_config_save_is_denied(self):
        p = self._db()
        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(sys, "stdin") as stdin,
            mock.patch("builtins.input", return_value=p),
            mock.patch.object(
                config,
                "save_config",
                side_effect=PermissionError(errno.EACCES, "Denied"),
            ),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            stdin.isatty.return_value = True
            self.assertEqual(helpers.find_db(), p)
        self.assertNotIn("Saved:", out.getvalue())
        self.assertIn("could not save database path", err.getvalue())

    def test_aborted_prompt_translates_to_not_found(self):
        # The translation at the prompt: an aborted interactive prompt
        # means "no database found" (exit 1 with the actionable message),
        # and neither the EOFError nor the KeyboardInterrupt traceback
        # belongs in that story.
        for exc in (EOFError, KeyboardInterrupt):
            with (
                self.subTest(exc=exc),
                mock.patch.object(helpers, "get_db_path", return_value=None),
                mock.patch.object(sys, "stdin") as stdin,
                contextlib.redirect_stdout(io.StringIO()),
                mock.patch("builtins.input", side_effect=exc),
            ):
                stdin.isatty.return_value = True
                with self.assertRaisesRegex(FileNotFoundError, "Specify with --db"):
                    helpers.find_db()


class ColorTests(unittest.TestCase):
    def test_tty_gets_ansi_wrapping(self):
        with (
            mock.patch.dict(os.environ, {"NO_COLOR": ""}),
            mock.patch.object(sys, "stdout") as out,
            self.assertWarns(DeprecationWarning),
        ):
            out.isatty.return_value = True
            self.assertEqual(helpers.color("x", "31"), "\033[31mx\033[0m")

    def test_color_remains_callable_with_deprecation_warning(self):
        with self.assertWarnsRegex(DeprecationWarning, "terminal styling"):
            helpers.color("x", "31")

    def test_piped_output_stays_plain(self):
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertWarns(DeprecationWarning),
        ):
            self.assertEqual(helpers.color("x", "31"), "x")


class TemplateTests(unittest.TestCase):
    def test_renders_fields_and_keeps_literal_text(self):
        self.assertEqual(
            evaluate_template(
                "Shelf: {#shelf}, book {id:04d}", {"id": 7}, {"#shelf": "Top"}
            ),
            "Shelf: Top, book 0007",
        )


class AuthorDisplayTests(unittest.TestCase):
    def test_none_is_unknown(self):
        self.assertEqual(helpers.normalize_author_display(None), "Unknown Author")

    def test_string_splits_on_commas(self):
        self.assertEqual(helpers.normalize_author_display("A, B"), "A & B")

    def test_native_list_is_joined(self):
        self.assertEqual(helpers.normalize_author_display(["A", "B"]), "A & B")

    def test_primary_only_takes_the_first(self):
        self.assertEqual(
            helpers.normalize_author_display(["A", "B"], primary_only=True), "A"
        )

    def test_empty_string_is_unknown(self):
        self.assertEqual(helpers.normalize_author_display("  "), "Unknown Author")


class AuthorSortKeyTests(unittest.TestCase):
    def test_key_is_lowercased(self):
        self.assertEqual(helpers.author_sort_key("Herbert, Frank"), "herbert, frank")

    def test_none_is_empty(self):
        self.assertEqual(helpers.author_sort_key(None), "")

    def test_primary_only_stops_at_the_ampersand(self):
        self.assertEqual(
            helpers.author_sort_key("Herbert, Frank & Second, Author", True),
            "herbert, frank",
        )


class CanonicalLanguageTests(unittest.TestCase):
    def test_full_name_maps(self):
        self.assertEqual(canonical_language("English"), "eng")

    def test_two_letter_code_maps(self):
        self.assertEqual(canonical_language("en"), "eng")

    def test_exact_prefixed_form_maps(self):
        # the "=" prefix is the search engine's exact-match spelling; the
        # map keys are full names, so "=german" (not "=ger") canonicalizes
        self.assertEqual(canonical_language("=german"), "deu")

    def test_unknown_passes_through(self):
        self.assertEqual(canonical_language("Klingon"), "Klingon")

    def test_empty_stays_empty(self):
        self.assertEqual(canonical_language("  "), "  ")


if __name__ == "__main__":
    unittest.main()
