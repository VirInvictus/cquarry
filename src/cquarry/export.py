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

from cquarry._internal import remove_empty_directory
from cquarry.helpers import (
    _WINDOWS_RESERVED_NAMES,
    _ascii_filename,
    _contained_path,
    _publish_no_clobber,
)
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


def _component_budget(root: Path) -> int:
    """The destination's per-component byte budget for generated names
    (issue #230): the filesystem's own PC_NAME_MAX where the platform
    reports it, else the common 255-byte limit. A fresh destination does
    not exist yet, so the probe walks to the nearest existing ancestor
    (the #220 review pass): the volume that will hold the files answers,
    not the ENOENT fallback."""
    probe_path = os.fspath(root)
    while not os.path.exists(probe_path):
        parent = os.path.dirname(probe_path)
        if parent == probe_path:
            break
        probe_path = parent
    budget = 255
    try:
        probed = os.pathconf(probe_path, "PC_NAME_MAX")
    except AttributeError, OSError, ValueError:
        return budget
    if isinstance(probed, int) and probed > 0:
        budget = probed
    return budget


def _fit_bytes(value: str, budget: int) -> str:
    """Shorten to at most ``budget`` UTF-8 bytes on a character boundary."""
    encoded = value.encode("utf-8", "surrogatepass")
    if len(encoded) <= budget:
        return value
    cut = encoded[: max(budget, 0)]
    while cut:
        try:
            return cut.decode("utf-8", "strict")
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ""


def _export_component(
    value: str,
    *,
    asciiize: bool,
    lowercase: bool,
    replace_whitespace: bool,
    byte_budget: int | None = None,
) -> str:
    if asciiize:
        value = _ascii_filename(value)
    else:
        # A lone surrogate cannot be written in a UTF-8 file name (#588).
        value = "".join(
            "_"
            if char in '<>:"/\\|?*' or char < " " or "\ud800" <= char <= "\udfff"
            else char
            for char in value
        )
    if lowercase:
        value = value.lower()
    if replace_whitespace:
        value = "_".join(value.split())
    value = value[:100].strip(" .")
    if byte_budget is not None:
        # Issue #230: the 100-CHARACTER cap above lets one CJK character
        # cost three encoded bytes, so a supported non-ASCII name could
        # pass planning and fail at open() with ENAMETOOLONG. Generated
        # components also fit the destination's byte budget.
        value = _fit_bytes(value, byte_budget).strip(" .")
    value = value or "Unknown"
    if byte_budget is not None and len(value.encode("utf-8")) > byte_budget:
        # Issue #247: the fallback is bounded too -- a 7-byte "Unknown"
        # behind a 3-byte budget is exactly the ENAMETOOLONG #230 closed.
        value = _fit_bytes(value, byte_budget) or "_"
    if value.split(".", 1)[0].lower() in _WINDOWS_RESERVED_NAMES:
        # Issue #247: the reserved-name guard runs AFTER truncation, or
        # "CONé..." fits to raw "CON" and escapes guarded. The prefix
        # costs one byte, so the prefixed form re-fits inside the budget.
        value = "_" + value
        if byte_budget is not None:
            value = _fit_bytes(value, byte_budget).rstrip(" .")
    return value


def _split_template_segments(template: str) -> list[str]:
    """Split the export template on ``/`` at brace depth 0 only
    (issue #247): a slash inside ``{...}`` -- a strftime spec like
    ``%Y/%m`` or a quoted literal like ``'Fic/SF'`` -- belongs to its
    segment, so ``{pubdate:%Y/%m}/{title}`` yields two segments, not
    three broken ones. Quotes are tracked inside braces only; outside
    them a quote is ordinary filename text. Unbalanced braces still
    surface as ``TemplateError`` from the per-segment evaluation."""
    segments: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for char in template:
        if quote is not None:
            buf.append(char)
            if char == quote:
                quote = None
            continue
        if char in ("'", '"') and depth:
            quote = char
            buf.append(char)
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        if char == "/" and depth == 0:
            segments.append("".join(buf))
            buf = []
            continue
        buf.append(char)
    segments.append("".join(buf))
    return segments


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
    component_budget = _component_budget(root)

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

    columns = list(db.get_custom_columns().values()) if "#" in template else []
    labels = {col["label"].lower() for col in columns}
    custom_keys = ["#" + col["label"] for col in columns]
    custom_keys.extend(
        f"#{col['label']}_index"
        for col in columns
        if col["datatype"] == "series" and f"{col['label'].lower()}_index" not in labels
    )
    # Materialize the selection once so generators and duplicate IDs
    # work like lists. Keep one format query for a healthy bulk export.
    book_ids = tuple(dict.fromkeys(book_ids))
    format_paths = db.get_formats_bulk(book_ids) if len(book_ids) > 1 else {}
    if len(book_ids) > 1 and db._bulk_read_pays(len(book_ids)):
        db.get_all_books()  # get_book() and book_to_opf() then need no queries.
    for book_id in book_ids:
        book = db.get_book(book_id)
        if book is None:
            raise ValueError(f"No book with id {book_id}")
        # Any '#' anywhere in the template segment can be a custom
        # reference -- a direct {#field} or an argument to a supported
        # function ({#ifempty(#shelf,...)}) -- so the substring trigger
        # is the reference character itself, not the '{#' pair (issue
        # #213). Ordinary templates without a '#' hydrate nothing.
        custom = {key: db.field(book_id, key) for key in custom_keys}
        raw_parts = [
            evaluate_template(part, book, custom)
            for part in _split_template_segments(template)
            if part
        ]
        if not raw_parts:
            raise ValueError("Export template needs a filename")
        parts = [
            _export_component(
                part,
                asciiize=asciiize,
                lowercase=lowercase,
                replace_whitespace=replace_whitespace,
                byte_budget=component_budget,
            )
            for part in raw_parts[:-1]
        ]
        # Issue #230: the generated base reserves room for its longest
        # suffix before the byte fit, so a fitted name still carries its
        # extension within the destination's component budget.
        extras = db.list_data_files(book_id) if save_extra_files else []
        suffixes = [4]  # ".opf" and ".jpg"
        for fmt in book["formats"]:
            if wanted is None or fmt.upper() in wanted:
                suffixes.append(len(fmt.lower().encode("utf-8")) + 1)
        if single_dir and extras:
            suffixes.append(len(" - data"))
        parts.append(
            _export_component(
                raw_parts[-1],
                asciiize=asciiize,
                lowercase=lowercase,
                replace_whitespace=replace_whitespace,
                byte_budget=max(1, component_budget - max(suffixes)),
            )
        )
        base = Path(*(parts[-1:] if single_dir else parts))
        bulk_paths = format_paths.get(book_id, {})
        for fmt in book["formats"]:
            if wanted is None or fmt.upper() in wanted:
                source = bulk_paths.get(fmt.upper(), {}).get("path")
                if not source or not os.path.exists(source):
                    # Bulk evidence omits unsafe rows and does not check
                    # the disk. The single-format API owns those errors.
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
            for extra in extras:
                # Caller-supplied names are preserved, never fitted: an
                # extra that cannot exist within the destination's budget
                # is reported before any write begins.
                oversized = [
                    part
                    for part in Path(extra["relpath"]).parts
                    if len(part.encode("utf-8", "surrogatepass")) > component_budget
                ]
                if oversized:
                    raise ValueError(
                        f"Extra file name exceeds the destination's "
                        f"{component_budget}-byte component limit: "
                        f"{extra['relpath']}"
                    )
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
    _write_plan(db, plan, destination)
    return plan


def _write_plan(
    db: CalibreDB,
    plan: Iterable[ExportFile],
    destination: str | os.PathLike[str],
) -> None:
    """Publish a :func:`plan_export` result, removing it all if one file fails."""
    library = Path(db.db_path).parent.resolve()
    root = Path(destination).expanduser().resolve()
    source_library = Path(db.db_path).parent.absolute()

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
                        rollback.callback(remove_empty_directory, parent)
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
                # Issue #220: the no-clobber publication fallback keeps
                # link-less destination volumes working; the staged temp
                # directory still cleans itself either way.
                _publish_no_clobber(os.fspath(staged), os.fspath(target))
                rollback.callback(target.unlink)
        rollback.pop_all()
