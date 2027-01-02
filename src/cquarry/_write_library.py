"""Create, clone, and recover a local Calibre library on the opt-in write path."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import tempfile
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cquarry._write_paths import _reject_unsafe_format_parts
from cquarry._write_recovery import JOURNAL_DIR, RecoveryPendingError, scan_journals
from cquarry._write_schema import initialize_schema
from cquarry.db import CalibreDB
from cquarry.helpers import (
    _contained_path,
    _publish_no_clobber,
    _read_preferences_map,
    db_uri_ro,
)
from cquarry.integrity import _looks_like_ebook_file
from cquarry.opf import parse_opf

_BACKUP_NAME = "metadata_db_prefs_backup.json"
_BOOK_DIR = re.compile(r".+ \(([1-9]\d*)\)\Z")


def _directory(path: str | os.PathLike[str]) -> Path:
    return Path(path).expanduser().absolute()


def _init_database(path: Path, prefs, custom_columns) -> None:
    from cquarry.write import WritableCalibreDB, register_udfs

    with contextlib.closing(sqlite3.connect(path)) as conn:
        register_udfs(conn)
        initialize_schema(conn)
    with WritableCalibreDB(path) as writer, writer.batch():
        for field in custom_columns:
            writer.create_custom_column(
                field["label"],
                field["name"],
                field["datatype"],
                is_multiple=bool(field.get("is_multiple")),
                editable=bool(field.get("editable", field.get("is_editable", True))),
                display=field.get("display"),
            )
        for key, value in prefs.items():
            writer._write_pref_json(key, value)


def create_library(
    dest_dir: str | os.PathLike[str],
    *,
    prefs: Mapping[str, Any] | None = None,
    custom_columns: Sequence[Mapping[str, Any]] | None = None,
    allow_nonempty: bool = False,
) -> str:
    """Create a Calibre v28 library, preserving any existing destination files."""
    destination = _directory(dest_dir)
    # The symlink/junction refusal must precede mkdir(): a dangling
    # symlink makes exists() False and mkdir() raise a raw
    # FileExistsError instead of this ValueError (#384).
    if destination.is_symlink() or destination.is_junction():
        raise ValueError("Library destination cannot be a symlink or junction")
    was_present = destination.exists()
    destination.mkdir(parents=True, exist_ok=True)
    try:
        if not allow_nonempty and any(destination.iterdir()):
            raise ValueError(f"Library destination is not empty: {destination}")
        target = Path(_contained_path(os.fspath(destination), "metadata.db"))
        backup = Path(_contained_path(os.fspath(destination), _BACKUP_NAME))
        if target.exists() or backup.exists():
            raise FileExistsError(f"Library metadata already exists in {destination}")
        properties = dict(prefs or {})
        columns = list(custom_columns or ())
        with tempfile.TemporaryDirectory(
            dir=destination, prefix=".cquarry-create-"
        ) as tmp:
            scratch = Path(tmp)
            _init_database(scratch / "metadata.db", properties, columns)
            field_metadata = {
                "#" + column["label"]: {
                    **column,
                    # The same chain _init_database reads (issue #248):
                    # OPF-style dicts carry is_editable without
                    # "editable", and the backup used to record True
                    # while SQLite stored editable=0.
                    "is_editable": bool(
                        column.get("editable", column.get("is_editable", True))
                    ),
                }
                for column in columns
            }
            backup_source = scratch / _BACKUP_NAME
            backup_source.write_text(
                json.dumps(
                    {**properties, "field_metadata": field_metadata},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            with contextlib.ExitStack() as undo:
                # Issue #220: publication falls back to a no-clobber copy
                # on volumes without hard links; both targets are
                # verified absent above, so a late appearance still
                # refuses (the fallback's exclusive-create open).
                _publish_no_clobber(os.fspath(backup_source), os.fspath(backup))
                undo.callback(backup.unlink)
                _publish_no_clobber(
                    os.fspath(scratch / "metadata.db"), os.fspath(target)
                )
                undo.pop_all()
        return os.fspath(target)
    except BaseException:
        if not was_present:
            with contextlib.suppress(OSError):
                destination.rmdir()
        raise


def clone_library(
    source: CalibreDB | str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
) -> str:
    """Clone preferences and custom-column definitions into an empty library."""
    if not isinstance(source, CalibreDB):
        with CalibreDB(source) as reader:
            return clone_library(reader, dest_dir)
    source_dir = Path(source.db_path).parent.resolve()
    destination = _directory(dest_dir).resolve()
    if destination == source_dir or destination.is_relative_to(source_dir):
        raise ValueError("Clone destination must be outside the source library")
    prefs = _read_preferences_map(source.conn)
    prefs.pop("field_metadata", None)
    columns = sorted(
        (
            col
            for col in source.get_custom_columns().values()
            if not col["mark_for_delete"]
        ),
        key=lambda col: col["id"],
    )
    return create_library(dest_dir, prefs=prefs, custom_columns=columns)


@dataclass(frozen=True)
class _RecoveredBook:
    book_id: int
    relpath: str
    opf: bytes
    metadata: dict
    formats: tuple[tuple[str, str, int], ...]
    cover: bool


def _scan_books(library: Path) -> tuple[list[_RecoveredBook], list[dict]]:
    found: dict[int, _RecoveredBook] = {}
    seen_ids: set[int] = set()
    errors: list[dict] = []
    # Upstream's restore walk (db/restore.py scan_library): book
    # directories are discovered at EVERY depth, a recognized book folder
    # stops the descent so its own files cannot count as further books,
    # and a pattern-named directory WITHOUT its OPF is reported but still
    # walked into (issue #207: the old two-level loop silently dropped
    # valid nested books and reported success for the shrunken set).
    pending: deque[Path] = deque([library])
    while pending:
        current = pending.popleft()
        try:
            children = sorted(current.iterdir())
        except OSError as error:
            errors.append(
                {
                    "book_id": None,
                    "path": current.relative_to(library).as_posix() or ".",
                    "error": str(error),
                }
            )
            continue
        for path in children:
            if path.is_symlink() or path.is_junction() or not path.is_dir():
                continue
            if current == library and path.name.startswith("."):
                # Administrative trees (.caltrash, .calnotes, .calnotes-
                # snapshots, the restore scratch dirs) live at the library
                # root; deeper hidden names keep the old two-level scan's
                # eligibility.
                continue
            if (
                path.name == "data"
                and current != library
                and _BOOK_DIR.fullmatch(current.name)
            ):
                # Never look for books among the data files of a book whose
                # OPF is missing or unusable (issue #512). The library
                # folder itself can be named like a book folder, but data/
                # in it is an author.
                continue
            match = _BOOK_DIR.fullmatch(path.name)
            if match is None:
                pending.append(path)
                continue
            book_id = int(match[1])
            relpath = path.relative_to(library).as_posix()
            try:
                opf_path = Path(
                    _contained_path(
                        os.fspath(library),
                        *path.relative_to(library).parts,
                        "metadata.opf",
                    )
                )
            except (OSError, ValueError) as error:
                # A linked sidecar is never followed, and one bad folder
                # must not stop recovery of the rest (issue #328).
                errors.append(
                    {"book_id": book_id, "path": relpath, "error": str(error)}
                )
                continue
            if not opf_path.is_file():
                errors.append(
                    {
                        "book_id": book_id,
                        "path": relpath,
                        "error": "Book directory has no metadata.opf",
                    }
                )
                pending.append(path)
                continue
            try:
                opf = opf_path.read_bytes()
                meta = parse_opf(opf)
                # Identity check (issue #211, Brandon's call: report and
                # skip): a sidecar whose OPF carries a Calibre book ID
                # that disagrees with the folder suffix is a COPIED
                # sidecar -- applying its metadata would restore a
                # demonstrably different entry under this id, so the
                # directory is reported and skipped. OPFs without the ID
                # (legacy and portable sidecars) stay accepted.
                opf_id = meta["calibre_book_id"]
                if opf_id is not None and str(opf_id).strip() != str(book_id):
                    errors.append(
                        {
                            "book_id": book_id,
                            "path": relpath,
                            "error": (
                                f"OPF Calibre book ID mismatch: sidecar "
                                f"carries {opf_id!r}, folder suffix says "
                                f"{book_id}"
                            ),
                        }
                    )
                    continue
                # Issue #219: ID ownership is claimed only by a VALIDATED
                # candidate, so an empty or malformed decoy sharing the
                # folder suffix cannot block the real book regardless of
                # scan order (its own scan error still reports). Two usable
                # candidates claiming the same id keep the old ambiguity
                # policy: both reported, neither installed.
                if book_id in seen_ids:
                    previous = found.pop(book_id, None)
                    if previous is not None:
                        errors.append(
                            {
                                "book_id": book_id,
                                "path": previous.relpath,
                                "error": "Duplicate book directory ID",
                            }
                        )
                    errors.append(
                        {
                            "book_id": book_id,
                            "path": relpath,
                            "error": "Duplicate book directory ID",
                        }
                    )
                    continue
                formats = {}
                for candidate in sorted(
                    path.iterdir(),
                    key=lambda file: (".collision-" in file.stem, file.name),
                ):
                    if (
                        candidate.is_symlink()
                        or candidate.is_junction()
                        or not candidate.is_file()
                    ):
                        continue
                    if _looks_like_ebook_file(candidate.name):
                        fmt = candidate.suffix[1:].upper()
                        # The same safe-format-parts guard
                        # move_book_from_trash applies (issue #248): an
                        # unsafe stem ("a:b.epub"; a leading-dot name
                        # like "..epub" never reaches here, the
                        # structural classifier already refuses it)
                        # used to pass the dry run and then abort the
                        # whole book's restore rows; it skips like
                        # every other non-format file instead.
                        try:
                            _reject_unsafe_format_parts(fmt, candidate.stem)
                        except ValueError:
                            continue
                        formats.setdefault(
                            fmt, (fmt, candidate.stem, candidate.stat().st_size)
                        )
                cover = path / "cover.jpg"
                seen_ids.add(book_id)
                found[book_id] = _RecoveredBook(
                    book_id,
                    relpath,
                    opf,
                    meta,
                    tuple(formats.values()),
                    not cover.is_symlink() and cover.is_file(),
                )
            except (OSError, ValueError) as error:
                errors.append(
                    {"book_id": book_id, "path": relpath, "error": str(error)}
                )
                # An unreadable or unparseable OPF is an error row, but the
                # folder still does not stop the walk: a valid nested book
                # beneath it must stay discoverable (issue #207).
                pending.append(path)
    return list(found.values()), errors


def _recover_preferences(
    library: Path, books: Sequence[_RecoveredBook], errors: list[dict]
):
    prefs = {}
    try:
        path = Path(_contained_path(os.fspath(library), _BACKUP_NAME))
        if path.is_file():
            value = json.loads(path.read_bytes())
            if not isinstance(value, dict):
                raise ValueError("Invalid preferences backup")
            prefs = value
    except (OSError, ValueError) as error:
        errors.append({"book_id": None, "path": _BACKUP_NAME, "error": str(error)})
    columns = {}
    from_backup = prefs.pop("field_metadata", {})
    if isinstance(from_backup, dict):
        for label, data in from_backup.items():
            if label.startswith("#") and isinstance(data, dict):
                columns[label] = {**data, "label": label[1:]}
    for book in books:
        for label, data in book.metadata["custom_columns"].items():
            existing = columns.get(label)
            if existing and existing.get("datatype") != data.get("datatype"):
                errors.append(
                    {
                        "book_id": None,
                        "path": book.relpath,
                        "error": f"Conflicting custom column type for {label}",
                    }
                )
                continue
            if existing is None:
                columns[label] = {
                    **data,
                    "label": label[1:],
                    "name": data.get("name") or label[1:],
                }
    return prefs, list(columns.values())


def _restore_rows(
    database: Path,
    books: Sequence[_RecoveredBook],
    errors: list[dict],
    editable_flags: Mapping[str, bool] | None = None,
) -> int:
    from cquarry._write_paths import _QueuedRelayout
    from cquarry.write import WritableCalibreDB

    restored = 0
    with WritableCalibreDB(database) as writer:
        for book in books:
            try:
                with writer.batch():
                    queue_mark = len(writer._pending_post_commit)
                    writer.conn.execute(
                        "INSERT INTO books (id, title, path, has_cover) VALUES (?, ?, ?, ?)",
                        (
                            book.book_id,
                            book.metadata["title"] or "Unknown",
                            "",
                            book.cover,
                        ),
                    )
                    for fmt, stem, size in book.formats:
                        writer.conn.execute(
                            "INSERT INTO data (book, format, name, uncompressed_size) VALUES (?, ?, ?, ?)",
                            (book.book_id, fmt, stem, size),
                        )
                    writer.set_metadata_from_opf(
                        book.book_id, book.opf, allow_case_change=False
                    )
                    writer.conn.execute(
                        "UPDATE books SET path = ? WHERE id = ?",
                        (book.relpath, book.book_id),
                    )
                    for fmt, stem, _ in book.formats:
                        writer.conn.execute(
                            "UPDATE data SET name = ? WHERE book = ? AND format = ?",
                            (stem, book.book_id, fmt),
                        )
                    if book.metadata["uuid"]:
                        writer.conn.execute(
                            "UPDATE books SET uuid = ? WHERE id = ?",
                            (book.metadata["uuid"], book.book_id),
                        )
                    # The stage contains only a database. The original layout
                    # has just been restored in the rows, so the temporary
                    # relayouts for this book have no filesystem work to do.
                    writer._pending_post_commit[queue_mark:] = [
                        entry
                        for entry in writer._pending_post_commit[queue_mark:]
                        if not (
                            isinstance(entry, _QueuedRelayout)
                            and entry.book_id == book.book_id
                        )
                    ]
                    writer._mark_dirty(book.book_id)
                restored += 1
            except (OSError, ValueError, TypeError, sqlite3.Error) as error:
                errors.append(
                    {"book_id": book.book_id, "path": book.relpath, "error": str(error)}
                )
        if editable_flags:
            # Restore the stored editability on the staged catalogue
            # (issue #208): the columns were staged editable so the OPF
            # replay's normal edit path accepted their values, and the
            # published library must carry the original flags again. The
            # live writer's own editability check keeps refusing edits on
            # the restored library; computed columns were never imported
            # (the same datatype exclusion as before, so no stored values
            # appear for them either way).
            with writer.batch():
                for label, editable in editable_flags.items():
                    writer.conn.execute(
                        "UPDATE custom_columns SET editable = ? WHERE label = ?",
                        (1 if editable else 0, label),
                    )
        outcome = [row[0] for row in writer.conn.execute("PRAGMA integrity_check")]
        if outcome != ["ok"]:
            raise ValueError(f"Recovered catalogue failed integrity check: {outcome}")
    return restored


def _identity(path: Path) -> tuple[int, ...] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _link_conflicts(books: Sequence[_RecoveredBook]) -> list[dict]:
    """Issue #224: conflicting nonempty entity links across the recovery
    set. Selection stays first-wins (scan order feeds ``set_metadata_from_opf``'s
    only-set-if-empty rule); the report exists so the winner is never
    silent. Matching links and absent values are not conflicts; each
    distinct value keeps its first carrying book."""
    seen: dict[tuple[str, str], dict] = {}
    for book in books:
        maps = book.metadata.get("link_maps")
        if not isinstance(maps, Mapping):
            continue
        for kind, links in maps.items():
            if kind == "publishers":
                kind = "publisher"
            if not isinstance(links, Mapping):
                continue
            for name, value in links.items():
                if not isinstance(value, str) or not value.strip():
                    continue
                entry = seen.setdefault(
                    (kind, str(name)), {"values": [], "book_ids": [], "paths": []}
                )
                if value not in entry["values"]:
                    entry["values"].append(value)
                    entry["book_ids"].append(book.book_id)
                    entry["paths"].append(book.relpath)
    return [
        {
            "kind": kind,
            "name": name,
            "values": entry["values"],
            "book_ids": entry["book_ids"],
            "paths": entry["paths"],
            "selected": entry["values"][0],
        }
        for (kind, name), entry in seen.items()
        if len(entry["values"]) > 1
    ]


def restore_database(
    library_dir: str | os.PathLike[str],
    *,
    dry_run: bool = False,
) -> dict:
    """Recover a catalogue from the on-disk OPFs. Close Calibre before applying.

    The report carries ``conflicts`` (issue #224): entity links whose
    backups disagree are listed with every distinct value, its first
    carrying book, and the value the first-wins selection installs. The
    selection policy itself is unchanged."""
    library = _directory(library_dir)
    if not library.is_dir() or library.is_symlink() or library.is_junction():
        raise ValueError(f"Invalid library directory: {library}")
    # A restore replaces the catalogue the recovery journals classify
    # against; a surviving record would classify its pre-restore rows
    # against the restored catalogue, and its uninstalled file operations
    # could mislead the on-disk scan itself. Refuse before scanning, for
    # the dry-run plan and the apply alike, until it is resolved or
    # acknowledged (#354).
    # The same scanner the recovery verbs use (#382): a symlinked or
    # regular-file .cquarry-journal is an unreadable blocker, not a
    # silent pass, and journals load with their real reasons.
    journal_db = str(Path(library, "metadata.db"))
    live_records = scan_journals(journal_db)
    if live_records:
        raise RecoveryPendingError(
            "Resolve or acknowledge the unresolved write journal first "
            f"({Path(library, JOURNAL_DIR)}); a restore would reclassify "
            "its records against the restored catalogue"
        )
    books, errors = _scan_books(library)
    prefs, custom = _recover_preferences(library, books, errors)
    conflicts = _link_conflicts(books)
    # Non-editable stored columns are staged EDITABLE so the OPF replay's
    # normal edit path accepts the values their sidecars carry, and the
    # stored flags go back on the staged catalogue before it publishes
    # (issue #208): recovery previously recreated the column with its
    # flag and silently dropped every value.
    editable_flags = {
        field["label"]: bool(field.get("editable", field.get("is_editable", True)))
        for field in custom
    }
    staged_columns = [{**field, "editable": True} for field in custom]
    # Every OPF tag the parser did not consume, aggregated by name with
    # the books carrying it (issue #257): an operator sees what a
    # rebuild will not restore before committing to it.
    unrecognized_meta: dict[str, list[int]] = {}
    for book in books:
        for tag in book.metadata.get("unrecognized") or ():
            unrecognized_meta.setdefault(tag, []).append(book.book_id)
    result = {
        "dry_run": dry_run,
        "recoverable": len(books),
        "restored": 0,
        "failed": sum(error["book_id"] is not None for error in errors),
        "errors": errors,
        "conflicts": conflicts,
        "pre_restore_path": None,
        "custom_columns": [field["label"] for field in custom],
        "unrecognized_meta": {
            tag: sorted(ids) for tag, ids in sorted(unrecognized_meta.items())
        },
    }
    if dry_run or not books:
        return result
    source = Path(_contained_path(os.fspath(library), "metadata.db"))
    backup = Path(_contained_path(os.fspath(library), "metadata_pre_restore.db"))
    if backup.exists():
        raise FileExistsError(
            f"Preserve the existing recovery backup before continuing: {backup}"
        )
    journals = [Path(str(source) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if any(os.path.lexists(journal) for journal in journals):
        raise ValueError(
            "Close Calibre and clear active SQLite journals before restoring"
        )
    original = _identity(source)
    with tempfile.TemporaryDirectory(dir=library, prefix=".cquarry-restore-") as tmp:
        database = Path(tmp, "metadata.db")
        _init_database(database, prefs, staged_columns)
        if original is not None:
            # Retain the previous identity when the old catalogue can still report it.
            with contextlib.suppress(sqlite3.Error):
                with contextlib.closing(
                    sqlite3.connect(db_uri_ro(str(source)), uri=True)
                ) as conn:
                    row = conn.execute("SELECT uuid FROM library_id LIMIT 1").fetchone()
                if row is not None:
                    with contextlib.closing(sqlite3.connect(database)) as conn, conn:
                        conn.execute("UPDATE library_id SET uuid = ?", (row[0],))
        restored = _restore_rows(database, books, errors, editable_flags)
        result["restored"] = restored
        result["failed"] = sum(error["book_id"] is not None for error in errors)
        if not restored:
            return result
        if any(os.path.lexists(journal) for journal in journals) or (
            _identity(source) != original
        ):
            raise ValueError("Library catalogue changed during recovery")
        with contextlib.ExitStack() as undo:
            if original is not None:
                # Issue #220: the retained backup publishes through the
                # no-clobber fallback on link-less volumes; the copy is
                # fully on disk before the staged catalogue replaces the
                # original, so the staged-backup requirement holds.
                _publish_no_clobber(os.fspath(source), os.fspath(backup))
                undo.callback(backup.unlink)
                result["pre_restore_path"] = os.fspath(backup)
                os.replace(database, source)
            else:
                _publish_no_clobber(os.fspath(database), os.fspath(source))
            undo.pop_all()
    return result
