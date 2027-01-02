"""The version-sync guard: every carrier of the version must agree.

Seven files carry the version (VERSION, pyproject.toml,
src/cquarry/__init__.py, src/cquarry/config.py, spec.md, API.md, and the
patchnotes head), and these tests check all seven. The annotated v tag is
not checked here: the publish workflow compares it with pyproject.toml
before it builds. The 2026-09-08 sweep noted
nothing guarded them and carriers had drifted before (1.12.0 shipped
with config.py and API.md stale). The 2026-09-15 blitz added the
patchnotes head (a release forgetting its entry used to pass the suite)
and __init__.py to the guard.

2026-09-16: this file was plain pytest-style functions, which
``unittest discover`` (how CI runs the suite) silently collected ZERO
of -- so v1.23.1 shipped with four stale carriers while CI stayed
green. The guard is now a TestCase like the rest of the suite, so the
discover run that gates every push actually executes it."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from cquarry import VERSION

_REPO = Path(__file__).resolve().parent.parent


def _read_text(name: str) -> str:
    return (_REPO / name).read_text(encoding="utf-8")


def _pyproject_version() -> str:
    raw = _read_text("pyproject.toml")
    match = re.search(r'^version = "([^"]+)"$', raw, re.MULTILINE)
    assert match, "pyproject.toml has no version line"
    return match.group(1)


class TestVersionSync(unittest.TestCase):
    def test_version_carriers_agree(self):
        self.assertEqual(_pyproject_version(), VERSION, "pyproject.toml")
        for name in ("src/cquarry/config.py", "src/cquarry/__init__.py"):
            self.assertIn(f'VERSION = "{VERSION}"', _read_text(name), name)
        for name in ("spec.md", "API.md"):
            versions = re.findall(
                r"^\*\*Version:\*\*[ \t]+(\S+)[ \t]*$", _read_text(name), re.MULTILINE
            )
            self.assertEqual(versions, [VERSION], name)
        self.assertEqual(_read_text("VERSION").strip(), VERSION, "VERSION")

    def test_package_exposes_inline_typing_marker(self):
        from importlib.resources import files

        self.assertTrue(files("cquarry").joinpath("py.typed").is_file())
        self.assertIn('"Typing :: Typed"', _read_text("pyproject.toml"))

    def test_patchnotes_head_is_the_current_release(self):
        first = _read_text("patchnotes.md").splitlines()[0]
        self.assertTrue(
            first.startswith(f"## v{VERSION} ("),
            f"patchnotes head {first!r} is not the current release's entry",
        )


class TestReleaseNotes(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("git") and shutil.which("sh"), "needs git and a POSIX shell"
    )
    def test_workflow_notes_are_the_exact_tag_message(self):
        # The publish workflow added a newline of its own (issue #535).
        workflow = _read_text(".github/workflows/publish.yml")
        emitter = re.search(
            r"^\s*(git cat-file .*) > /tmp/release-notes\.md$", workflow, re.MULTILINE
        )
        self.assertIsNotNone(emitter, "the release-notes command moved")
        message = b"## v9.9.9 (2027-01-02): Title\n\n- **One.** Caf\xc3\xa9\n\n\nEnd.\n"
        with tempfile.TemporaryDirectory() as repo:
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
            for command in (
                ["init", "-q"],
                ["commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "commit"],
                ["tag", "-a", "--no-sign", "--cleanup=verbatim", "-F", "-", "v9.9.9"],
            ):
                subprocess.run(
                    git + command, cwd=repo, input=message, check=True, timeout=30
                )
            emitted = subprocess.run(
                ["sh", "-c", emitter[1]],
                cwd=repo,
                env=os.environ | {"TAG": "v9.9.9"},
                capture_output=True,
                check=True,
                timeout=30,
            ).stdout
        self.assertEqual(emitted, message)


if __name__ == "__main__":
    unittest.main()
