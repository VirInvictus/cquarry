"""Run the README examples and catalogue operations against an installed wheel."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import venv
from pathlib import Path


def _example(text: str, heading: str) -> str:
    section = text.split(f"### {heading}\n", 1)[1]
    return section.split("```python\n", 1)[1].split("```", 1)[0]


def _exercise_examples(wheel_dir: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    (wheel,) = wheel_dir.resolve().glob("cquarry-*.whl")
    version = (repo / "VERSION").read_text(encoding="utf-8").strip()
    readme = (repo / "README.md").read_text(encoding="utf-8")
    read_code = _example(readme, "Read a catalogue")
    write_code = _example(readme, "Try a write on a disposable library")
    public_modules = sorted(
        path.stem
        for path in (repo / "src" / "cquarry").glob("*.py")
        if not path.stem.startswith("_")
    )
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        env = root / "venv"
        venv.EnvBuilder().create(env)
        interpreter = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [interpreter, "-I", "-B", "-m", "ensurepip"], cwd=root, check=True
        )
        subprocess.run(
            [
                interpreter,
                "-I",
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--no-index",
                wheel,
            ],
            cwd=root,
            check=True,
        )
        path = root / "Catalogue with café" / "metadata.db"
        for name, code in (
            ("read_example.py", read_code),
            ("write_example.py", write_code),
        ):
            (root / name).write_text(code, encoding="utf-8")

        def run(*args: str) -> str:
            return subprocess.check_output(
                [interpreter, "-I", "-B", "-X", "utf8", *args],
                cwd=root,
                text=True,
                encoding="utf-8",
            )

        run(
            "-c",
            f"""
from importlib import import_module
from importlib.metadata import distribution
from importlib.resources import files
from pkgutil import iter_modules
from pathlib import Path
import sys
import cquarry
from cquarry.db import CalibreDB
from cquarry.search import ParseException
from cquarry.write import WritableCalibreDB, create_library

assert cquarry.VERSION == {version!r}
package = distribution("cquarry")
assert package.version == cquarry.VERSION and not package.requires
assert Path(cquarry.__file__).is_relative_to(Path(sys.prefix))
assert files("cquarry").joinpath("py.typed").is_file()
installed = sorted(info.name for info in iter_modules(cquarry.__path__) if not info.name.startswith("_"))
assert installed == {public_modules!r}, installed
for name in installed:
    module = import_module(f"cquarry.{{name}}")
    assert Path(module.__file__).is_relative_to(Path(sys.prefix)), name
create_library({str(path.parent)!r})
""",
        )
        assert "No matching books." in run("read_example.py", str(path))
        assert "Audited" in run("write_example.py")
        run(
            "-c",
            f"""
from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB

path = {str(path)!r}
with WritableCalibreDB(path) as db:
    b = db.add_book("Beta", ["Author"], tags=["Fiction"])
    a = db.add_book("Alpha", ["Author"], tags=["Fiction"])
    with db.dry_run() as (preview, plan):
        preview.add_tag(a, "Audited")
    assert plan.books[a]["tags"].added == ("Audited",)
with CalibreDB(path) as db:
    assert not db.search("tags:Audited")
    assert [row["id"] for row in db.list_books(ids=db.search("tags:Fiction"), limit=2)] == [a, b]
with WritableCalibreDB(path) as db, db.batch():
    db.add_tag(a, "Audited")
with CalibreDB(path) as db:
    assert db.search("tags:Audited") == {{a}}
""",
        )
        assert "Alpha" in run("read_example.py", str(path))
        print("Installed wheel and README examples passed")


if __name__ == "__main__":
    _exercise_examples(Path(sys.argv[1]))
