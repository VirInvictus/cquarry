"""The machine-readable export surface (issue #165): every public module
declares __all__, star-importing it yields exactly that set, and no
declared name starts with an underscore."""

import importlib
import unittest

_MODULES = [
    "cquarry",
    "cquarry.search",
    "cquarry.helpers",
    "cquarry.config",
    "cquarry.opf",
    "cquarry.export",
    "cquarry.db",
    "cquarry.write",
    "cquarry.integrity",
    "cquarry.analytics",
    "cquarry.template",
    "cquarry.annotations",
    "cquarry.writenotes",
]


class TestModuleExports(unittest.TestCase):
    def test_every_public_module_declares_all(self):
        for name in _MODULES:
            with self.subTest(module=name):
                module = importlib.import_module(name)
                declared = getattr(module, "__all__", None)
                self.assertIsNotNone(declared, f"{name} declares no __all__")
                for entry in declared:
                    self.assertFalse(
                        entry.startswith("_"),
                        f"{name} declares private {entry!r} in __all__",
                    )

    def test_star_import_matches_all(self):
        for name in _MODULES:
            with self.subTest(module=name):
                star: dict = {}
                # The literal star import is the surface being pinned
                # (issue #165): a public name missing from __all__ would
                # diverge here.
                exec(f"from {name} import *", star)  # noqa: S102
                star = {k for k in star if not k.startswith("__")}
                declared = set(importlib.import_module(name).__all__)
                self.assertEqual(star, declared, name)


if __name__ == "__main__":
    unittest.main()
