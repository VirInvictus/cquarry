"""Collision-checked export of Calibre library files and metadata sidecars."""

from __future__ import annotations

__all__ = [
    "DEFAULT_EXPORT_TEMPLATE",
    "ExportFile",
    "export_books",
    "plan_export",
]


import contextlib
import os
import shutil
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from cquarry.helpers import _WINDOWS_RESERVED_NAMES, _ascii_filename, _contained_path
from cquarry.template import evaluate_template

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

DEFAULT_EXPORT_TEMPLATE = "{author_sort}/{title}/{title} - {authors}"


@dataclass(frozen=True)
class ExportFile:
    """One planned copy or rendered sidecar."""

    book_id: int
    destination: Path
    source: Path | None = None
    data: bytes | None = None


def _export_component(
    value: str, *, asciiize: bool, lowercase: bool, replace_whitespace: bool
) -> str:
    if asciiize:
        value = _ascii_filename(value)
    else:
        value = "".join(
            "_" if char in '<>:"/\\|?*' or ord(char) < 32 else char for char in value
        )
    if lowercase:
        value = value.lower()
    if replace_whitespace:
        value = "_".join(value.split())
    value = value[:100].strip(" .") or "Unknown"
    if value.split(".", 1)[0].lower() in _WINDOWS_RESERVED_NAMES:
        value = "_" + value
    return value


def _export_target(root: Path, library: Path, relative: Path) -> Path:
    target = Path(_contained_path(os.fspath(root), *relative.parts))
    if target.resolve().is_relative_to(library):
        raise ValueError(f"Export target is inside the library: {target}")
    return target


def plan_export(
    db: CalibreDB,
    book_ids: Iterable[int],
    destination: str | os.PathLike[str],
    *,
    template: str = DEFAULT_EXPORT_TEMPLATE,
    formats: Iterable[str] | None = None,
    single_dir: bool = False,
    asciiize: bool = True,
    lowercase: bool = False,
    replace_whitespace: bool = False,
    write_opf: bool = True,
    save_cover: bool = True,
    save_extra_files: bool = True,
) -> tuple[ExportFile, ...]:
    """Plan all output files and reject collisions before writing anything."""
    library = Path(db.db_path).parent.resolve()
    root = Path(destination).expanduser().resolve()
    if root.is_relative_to(library):
        raise ValueError("Export destination must be outside the Calibre library")
    if root.exists() and not root.is_dir():
        raise ValueError(f"Export destination is not a directory: {root}")
    if isinstance(formats, str):
        formats = [formats]
    wanted = None if formats is None else {name.strip().upper() for name in formats}
    plan = []
    occupied = set()
    parent_keys = set()

    def add(book_id, relative, source=None, data=None):
        target = _export_target(root, library, relative)
        identity = os.fspath(target).casefold()
        parents = {
            os.fspath(parent).casefold()
            for parent in target.parents
            if parent.is_relative_to(root)
        }
        if (
            identity in occupied
            or identity in parent_keys
            or occupied.intersection(parents)
            or target.exists()
            or any(parent.exists() and not parent.is_dir() for parent in target.parents)
        ):
            raise FileExistsError(f"Export destination collision: {target}")
        occupied.add(identity)
        parent_keys.update(parents)
        plan.append(ExportFile(book_id, target, Path(source) if source else None, data))

    for book_id in dict.fromkeys(book_ids):
        book = db.get_book(book_id)
        if book is None:
            raise ValueError(f"No book with id {book_id}")
        # Any '#' anywhere in the template segment can be a custom
        # reference -- a direct {#field} or an argument to a supported
        # function ({#ifempty(#shelf,...)}) -- so the substring trigger
        # is the reference character itself, not the '{#' pair (issue
        # #213). Ordinary templates without a '#' hydrate nothing.
        custom = (
            {
                "#" + col["label"]: db.field(book_id, "#" + col["label"])
                for col in db.get_custom_columns().values()
            }
            if "#" in template
            else {}
        )
        components = [
            _export_component(
                evaluate_template(part, book, custom),
                asciiize=asciiize,
                lowercase=lowercase,
                replace_whitespace=replace_whitespace,
            )
            for part in template.split("/")
            if part
        ]
        if not components:
            raise ValueError("Export template needs a filename")
        base = Path(*(components[-1:] if single_dir else components))
        for fmt in book["formats"]:
            if wanted is None or fmt.upper() in wanted:
                source = db.get_format_path(book_id, fmt)
                if source:
                    add(book_id, base.parent / f"{base.name}.{fmt.lower()}", source)
        cover_name = f"{base.name}.jpg"
        cover = db.get_cover_path(book_id) if save_cover else None
        if cover:
            add(book_id, base.parent / cover_name, cover)
        if write_opf:
            data = db.book_to_opf(
                book_id, cover_href=cover_name if cover else None
            ).encode()
            add(book_id, base.parent / f"{base.name}.opf", data=data)
        if save_extra_files:
            data_dir = (
                base.parent / f"{base.name} - data"
                if single_dir
                else base.parent / "data"
            )
            for extra in db.list_data_files(book_id):
                add(book_id, data_dir / extra["relpath"], extra["path"])
    return tuple(plan)


def export_books(
    db: CalibreDB,
    book_ids: Iterable[int],
    destination: str | os.PathLike[str],
    **options,
) -> tuple[ExportFile, ...]:
    """Copy an entire validated plan without overwriting existing files."""
    plan = plan_export(db, book_ids, destination, **options)
    library = Path(db.db_path).parent.resolve()
    root = Path(destination).expanduser().resolve()
    source_library = Path(db.db_path).parent.absolute()

    def remove_empty(path):
        with contextlib.suppress(OSError):
            path.rmdir()

    with contextlib.ExitStack() as rollback:
        for entry in plan:
            target = _export_target(root, library, entry.destination.relative_to(root))
            for parent in reversed(target.parents):
                if not parent.exists():
                    try:
                        parent.mkdir()
                    except FileExistsError:
                        if not parent.is_dir():
                            raise
                    else:
                        rollback.callback(remove_empty, parent)
            with tempfile.TemporaryDirectory(
                prefix=".cquarry-export-", dir=target.parent
            ) as tmp:
                staged = Path(tmp, "content")
                if entry.source is not None:
                    source = Path(
                        _contained_path(
                            os.fspath(library),
                            *entry.source.relative_to(source_library).parts,
                        )
                    )
                    shutil.copyfile(source, staged)
                else:
                    staged.write_bytes(entry.data or b"")
                os.link(staged, target)
                rollback.callback(target.unlink)
        rollback.pop_all()
    return plan
