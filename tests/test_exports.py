"""The machine-readable export surface (issue #165): every public module
declares __all__, star-importing it yields exactly that set, and no
declared name starts with an underscore."""

import ast
import importlib
import pkgutil
import tempfile
import unittest
from importlib.util import resolve_name
from pathlib import Path
from unittest import mock

import cquarry
import cquarry.analytics
import cquarry.opf
from cquarry.db import CalibreDB

# Discovered, so a new public module cannot land without __all__.
_MODULES = [
    "cquarry",
    *(
        f"cquarry.{info.name}"
        for info in pkgutil.iter_modules(cquarry.__path__)
        if not info.name.startswith("_")
    ),
]


def _write_module(name):
    return name.startswith("_write_") or name in {
        "write",
        "writenotes",
        "_writenotes_runner",
        "writerelations",
        "versionrepo",
    }


def _runtime_imports(node):
    """Yield (line, sibling module) for imports, including those inside functions."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        prefix = ""
        if isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            prefix = resolve_name(base, "cquarry") + "."
        for alias in node.names:
            name = prefix + alias.name
            if name.startswith("cquarry."):
                yield node.lineno, name.split(".", 2)[1]
        return

    # An else branch still executes when the type checker is absent.
    if (
        isinstance(node, ast.If)
        and isinstance(node.test, (ast.Name, ast.Attribute))
        and ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}
    ):
        children = node.orelse
    else:
        children = ast.iter_child_nodes(node)
    for child in children:
        yield from _runtime_imports(child)


class TestReadOnlyImports(unittest.TestCase):
    def test_readers_do_not_import_writers(self):
        root = Path(cquarry.__file__).parent
        for path in sorted(root.glob("*.py")):
            if _write_module(path.stem):
                continue
            with self.subTest(module=path.stem):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for line, name in _runtime_imports(tree):
                    if (path.stem, name) == ("recovery", "_write_recovery"):
                        continue
                    self.assertFalse(
                        _write_module(name),
                        f"{path.name}:{line} imports cquarry.{name}",
                    )


class TestExportComponents(unittest.TestCase):
    def test_lone_surrogates_become_underscores(self):
        # Issue #588: one in a title raised a raw UnicodeEncodeError.
        from cquarry.export import _export_component

        for asciiize in (False, True):
            for budget in (None, 3, 255):
                with self.subTest(asciiize=asciiize, budget=budget):
                    name = _export_component(
                        "B\ud800ok\udfff",
                        asciiize=asciiize,
                        lowercase=False,
                        replace_whitespace=False,
                        byte_budget=budget,
                    )
                    self.assertEqual(name, "B_ok_"[:budget])

    def test_a_planned_export_has_writable_names(self):
        from cquarry.export import export_books
        from cquarry.write import WritableCalibreDB, create_library

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = create_library(root / "lib")
        source = root / "s.epub"
        source.write_bytes(b"book")
        with WritableCalibreDB(path) as wdb:
            book = wdb.add_book("Book", ["Ann"], formats=[source])
        with CalibreDB(path) as db:
            # SQLite text cannot hold a surrogate, but a caller's row can.
            row = {**db.get_book(book), "title": "Book\ud800 é"}
            with mock.patch.object(db, "get_book", return_value=row):
                plan = export_books(
                    db,
                    [book],
                    root / "out",
                    asciiize=False,
                    template="{title}",
                    write_opf=False,
                )
        self.assertEqual([entry.destination.name for entry in plan], ["Book_ é.epub"])
        self.assertTrue(plan[0].destination.is_file())


class TestExportReads(unittest.TestCase):
    """Issue #592: one library read for a large share, none for a small one."""

    def test_the_selection_size_decides_the_read(self):
        from cquarry.export import plan_export
        from cquarry.write import WritableCalibreDB, create_library

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = create_library(root / "lib")
        with WritableCalibreDB(path) as wdb, wdb.batch():
            books = [wdb.add_book(f"Book {n}", ["Ann"]) for n in range(25)]
        plans = {}
        for count, bulk in ((1, False), (2, False), (3, True), (25, True)):
            with self.subTest(count=count), CalibreDB(path) as db:
                plans[count] = plan_export(db, books[:count], root / "out")
                self.assertEqual(db._books_cache is not None, bulk)
        for count, plan in plans.items():
            self.assertEqual(plan, plans[25][: len(plan)], count)
        with CalibreDB(path) as db, self.assertRaisesRegex(ValueError, "No book"):
            plan_export(db, [*books, 999], root / "out")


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

    def test_every_public_definition_is_exported(self):
        # Issue #597: one helper had a public name but was not in __all__.
        for name in _MODULES:
            module = importlib.import_module(name)
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            defined = {
                node.name
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.ClassDef))
                and not node.name.startswith("_")
            }
            with self.subTest(module=name):
                self.assertEqual(defined - set(module.__all__), set())

    def test_documented_types_are_exported(self):
        self.assertIn("cquarry.catalogue", _MODULES)
        self.assertIn("cquarry.virtual_libraries", _MODULES)
        self.assertIn("GenreDistribution", cquarry.analytics.__all__)
        self.assertIn("DC", cquarry.opf.__all__)

    def test_names_retired_in_3_0_stay_gone(self):
        from cquarry.db import CalibreDB
        from cquarry.write import WritableCalibreDB

        for owner, name in (
            (cquarry.helpers, "color"),
            (cquarry.helpers, "C_HEADER"),
            (cquarry.helpers, "calibre_rating_to_stars"),
            (CalibreDB, "custom_column_links"),
            (WritableCalibreDB, "transaction"),
        ):
            self.assertFalse(hasattr(owner, name), name)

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
