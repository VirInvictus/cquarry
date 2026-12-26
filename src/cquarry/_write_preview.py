"""Rollback-backed change plans for metadata and deferred filesystem operations."""

from __future__ import annotations

import contextlib
import inspect
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cquarry.helpers import read_preferences_map

if TYPE_CHECKING:
    from cquarry.write import WritableCalibreDB

__all__ = ["ChangePlan", "FieldDiff", "FileOperation", "SetDiff"]


@dataclass(frozen=True)
class FieldDiff:
    old: Any
    new: Any


@dataclass(frozen=True)
class SetDiff:
    added: tuple[Any, ...]
    removed: tuple[Any, ...]
    old_order: tuple[Any, ...]
    new_order: tuple[Any, ...]


@dataclass(frozen=True)
class FileOperation:
    action: str
    book_id: int
    source: str | None = None
    destination: str | None = None
    format: str | None = None
    source_sha256: str | None = None
    expected_target_sha256: str | None = None


@dataclass(frozen=True)
class _QueuedFileOperation:
    callback: Callable
    preview_file_operation: FileOperation
    related_format: str | None = None

    def __call__(self, *args) -> None:
        self.callback(*args)


@dataclass
class ChangePlan:
    books: dict[int, dict[str, FieldDiff | SetDiff]] = field(default_factory=dict)
    preferences: dict[str, FieldDiff] = field(default_factory=dict)
    custom_columns: dict[str, FieldDiff] = field(default_factory=dict)
    file_ops: tuple[FileOperation, ...] = ()
    cascade_book_ids: tuple[int, ...] = ()


_BOOK_WRITES = frozenset(
    {
        "update_title",
        "add_tag",
        "set_tags",
        "remove_tag",
        "clear_tags",
        "set_identifier",
        "set_identifiers",
        "clear_identifier",
        "set_authors",
        "apply_opf_contributors",
        "set_series",
        "set_series_index",
        "set_publisher",
        "set_rating",
        "clear_rating",
        "set_languages",
        "set_comments",
        "set_pubdate",
        "set_author_sort",
        "set_title_sort",
        "set_timestamp",
        "set_pages",
        "set_custom_column",
        "add_custom_column_values",
        "set_custom_series_index",
        "set_has_cover",
        "set_cover",
        "remove_cover",
        "update_path",
        "add_format",
        "set_format",
        "add_format_file",
        "replace_format_file",
        "remove_format",
        "remove_book",
        "save_original_format",
        "restore_original_format",
    }
)
_OTHER_WRITES = frozenset(
    {
        "rename_entity",
        "remove_entity_everywhere",
        "set_author_sort_name",
        "set_link_map",
        "create_custom_column",
        "delete_custom_column",
        "set_custom_column_metadata",
        "set_preference",
        "plan_virtual_library_changes",
        "apply_virtual_library_plan",
        "virtual_library_add",
        "virtual_library_rename",
        "virtual_library_delete",
        "virtual_libraries_delete",
        "saved_search_add",
        "saved_search_delete",
        "saved_search_rename",
    }
)
_ORDERED = frozenset({"authors", "author_sorts", "languages"})
_MULTI = frozenset({"tags", "formats"}) | _ORDERED


class _RollbackPreview(Exception):
    pass


class _PreviewOperations:
    """Expose only operations with transaction-local or deferred effects."""

    def __init__(self, writer: WritableCalibreDB):
        self._writer = writer
        self._direct_books: set[int] = set()
        self._page_books: set[int] = set()
        self._closed = False

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in _BOOK_WRITES | _OTHER_WRITES:
            raise RuntimeError(f"{name} is unavailable in a write preview")
        method = getattr(self._writer, name)

        def apply(*args, **kwargs):
            if self._closed:
                raise RuntimeError("The write preview has ended")
            signature = inspect.signature(method)
            bound = signature.bind(*args, **kwargs)
            result = method(*bound.args, **bound.kwargs)
            if name in _BOOK_WRITES:
                book_id = bound.arguments["book_id"]
                self._direct_books.add(book_id)
                if name == "set_pages":
                    self._page_books.add(book_id)
            return result

        return apply


def _catalogue_state(path: Path) -> tuple:
    entries = []
    for suffix in ("", "-wal", "-journal"):
        file = Path(os.fspath(path) + suffix)
        try:
            stat = file.stat()
        except FileNotFoundError:
            entries.append(None)
        else:
            if suffix == "-wal" and stat.st_size > 32:
                raise RuntimeError(
                    "Checkpoint the catalogue's WAL before previewing writes"
                )
            if suffix == "-journal":
                with file.open("rb") as stream:
                    header = stream.read(8)
                if any(header):
                    raise RuntimeError(
                        "Close the active catalogue transaction before previewing writes"
                    )
            entries.append(
                (
                    stat.st_dev,
                    stat.st_ino,
                    stat.st_mtime_ns,
                    stat.st_ctime_ns,
                    stat.st_size,
                )
            )
    return tuple(entries)


def _book_state(reader, book_id: int) -> tuple[dict, set[str]]:
    row = reader.get_book(book_id, include_comments=True)
    if row is None:
        return {}, set()
    row.pop("last_modified", None)
    row["link_maps"] = reader.get_all_link_maps_for_book(book_id)
    multiple = set(_MULTI)
    for column in reader.get_custom_columns().values():
        label = "#" + column["label"]
        if column["mark_for_delete"]:
            continue
        row[label] = reader.field(book_id, label)
        if column["is_multiple"]:
            multiple.add(label)
        if column["datatype"] == "series":
            row[label + "_index"] = reader.field(book_id, label + "_index")
    return row, multiple


def _fields(before: dict, after: dict, multi=()) -> dict:
    found = {}
    for key in sorted(before.keys() | after.keys()):
        old = before.get(key)
        new = after.get(key)
        if old == new:
            continue
        if key in multi:
            old_values, new_values = tuple(old or ()), tuple(new or ())
            added = tuple(value for value in new_values if value not in old_values)
            removed = tuple(value for value in old_values if value not in new_values)
            if added or removed or key in _ORDERED:
                found[key] = SetDiff(added, removed, old_values, new_values)
        else:
            found[key] = FieldDiff(old, new)
    return found


def _file_operations(writer: WritableCalibreDB) -> tuple[FileOperation, ...]:
    from cquarry._write_books import _FormatSwap
    from cquarry._write_opf import _OpfWrite
    from cquarry._write_paths import _PathRepair

    library = Path(writer.db_path).parent
    ops = []

    def path(value):
        return os.fspath(library / value) if value else None

    def layout(book_id, old, new, renames, stem):
        if old and old != new:
            ops.append(FileOperation("move_book", book_id, path(old), path(new)))
        for fmt, old_stem in renames:
            src = os.path.join(new, f"{old_stem}.{fmt.lower()}")
            dst = os.path.join(new, f"{stem}.{fmt.lower()}")
            ops.append(
                FileOperation("rename_format", book_id, path(src), path(dst), fmt)
            )

    repaired = {}
    for item in writer._pending_file_changes:
        if isinstance(item, _FormatSwap):
            action = (
                "add_format"
                if item.create
                else ("adopt_format" if item.adopted else "replace_format")
            )
            if item.original is not None:
                ops.append(
                    FileOperation(
                        "save_original",
                        item.book_id,
                        os.fspath(item.target),
                        os.fspath(item.original),
                        item.fmt,
                    )
                )
            ops.append(
                FileOperation(
                    action,
                    item.book_id,
                    os.fspath(item.source),
                    os.fspath(item.target),
                    item.fmt,
                    source_sha256=item.source_sha256,
                    expected_target_sha256=item.expected_digest,
                )
            )
        elif isinstance(item, _PathRepair):
            layout(
                item.book_id, item.old_rel, item.new_rel, item.renames, item.new_stem
            )
            if item.old_rel and item.old_rel != item.new_rel:
                repaired[path(item.old_rel)] = path(item.new_rel)
        elif isinstance(item, _OpfWrite):
            ops.append(
                FileOperation(
                    "write_opf",
                    item.book_id,
                    destination=path(os.path.join(item.relpath, "metadata.opf")),
                )
            )
    for kind, item in writer._pending_post_commit:
        if kind == "relayout":
            layout(*item)
        elif kind == "removal":
            book_id, directory, mode = item
            if mode == "trash":
                dest = path(os.path.join(".caltrash", "b", str(book_id)))
                ops.append(FileOperation("trash_book", book_id, directory, dest))
            else:
                ops.append(FileOperation("delete_book", book_id, directory))
        elif kind == "cover":
            directory, update = item
            operation = update.preview_file_operation
            target = os.path.join(repaired.get(directory, directory), "cover.jpg")
            ops.append(
                FileOperation(
                    operation.action,
                    operation.book_id,
                    source=operation.source,
                    destination=target,
                )
            )
        elif kind == "book_fs_op":
            ops.append(item[2].preview_file_operation)
    return tuple(ops)


def _preferences(connection: sqlite3.Connection) -> dict:
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'preferences' AND type = 'table'"
        ).fetchone()
        is None
    ):
        return {}
    return read_preferences_map(connection)


def _native_pages(conn: sqlite3.Connection, book_id: int) -> dict | None:
    row = conn.execute(
        "SELECT pages, algorithm, format, format_size, needs_scan "
        "FROM books_pages_link WHERE book = ?",
        (book_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _collect_plan(
    writer: WritableCalibreDB,
    baseline: sqlite3.Connection,
    direct_books: set[int],
    page_books: set[int],
) -> ChangePlan:
    current = writer._opf_reader()
    original = writer._opf_reader()
    original.conn = baseline
    books = {}
    for book_id in sorted((writer._preview_touched or set()) | direct_books):
        before, old_multiple = _book_state(original, book_id)
        after, new_multiple = _book_state(current, book_id)
        if book_id in page_books:
            before["native_pages"] = _native_pages(baseline, book_id)
            after["native_pages"] = _native_pages(writer.conn, book_id)
        changes = _fields(before, after, old_multiple | new_multiple)
        if changes:
            books[book_id] = changes
    return ChangePlan(
        books=books,
        preferences=_fields(_preferences(baseline), _preferences(writer.conn)),
        custom_columns=_fields(
            {col["label"]: col for col in original.get_custom_columns().values()},
            {col["label"]: col for col in current.get_custom_columns().values()},
        ),
        file_ops=_file_operations(writer),
        cascade_book_ids=tuple(sorted(books.keys() - direct_books)),
    )


@contextlib.contextmanager
def _dry_run(source: WritableCalibreDB):
    from cquarry.write import WritableCalibreDB, register_udfs

    if source._batch_depth or source.conn.in_transaction or source._dry_run_active:
        raise RuntimeError("A write preview must start outside an active transaction")
    if source._pending_post_commit or source._pending_file_changes:
        raise RuntimeError(
            "Finish queued filesystem operations before previewing writes"
        )
    database = Path(source.db_path)
    signature = _catalogue_state(database)
    plan = ChangePlan()
    with (
        contextlib.closing(sqlite3.connect(":memory:")) as baseline,
        contextlib.closing(sqlite3.connect(":memory:")) as working,
        contextlib.closing(
            sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as reader,
    ):
        # Immutable mode avoids writes to WAL bookkeeping. Reject any
        # uncheckpointed or changing source instead of previewing stale pages.
        reader.backup(baseline)
        if _catalogue_state(database) != signature:
            raise RuntimeError(
                "Catalogue changed while taking the write preview snapshot"
            )
        for conn in (baseline, working):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA temp_store = MEMORY")
            register_udfs(conn)
        baseline.backup(working)
        preview = object.__new__(WritableCalibreDB)
        preview.db_path, preview.conn = source.db_path, working
        preview._init_write_state()
        preview._fts_state = False
        preview._preview_touched = set()
        handle = _PreviewOperations(preview)
        source._dry_run_active = True
        try:
            try:
                with preview.batch():
                    yield handle, plan
                    if not preview._batch_poisoned:
                        result = _collect_plan(
                            preview, baseline, handle._direct_books, handle._page_books
                        )
                        if _catalogue_state(database) != signature:
                            raise RuntimeError(
                                "Catalogue changed during the write preview"
                            )
                        plan.books = result.books
                        plan.preferences = result.preferences
                        plan.custom_columns = result.custom_columns
                        plan.file_ops = result.file_ops
                        plan.cascade_book_ids = result.cascade_book_ids
                    raise _RollbackPreview
            except _RollbackPreview:
                pass
        finally:
            handle._closed = True
            source._dry_run_active = False
