"""Opt-in merging of one book's content into another (issue #513)."""

from __future__ import annotations

import contextlib
import json
import operator
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from cquarry._internal import file_sha256, remove_empty_directory
from cquarry._write_entities import _clean_identifier, _clean_identifier_type
from cquarry._write_recovery import RecoveryOp
from cquarry._write_tx import _reject_boolean_numbers, _same_instant
from cquarry.annotations import _ANNOTATION_ID_FIELDS, _annotation_datetime
from cquarry.helpers import (
    SENTINEL_DATE_PREFIXES,
    _book_directory,
    _contained_path,
    _format_file_path,
    _publish_no_clobber,
    construct_book_path,
    is_safe_book_path,
    sniff_image_format,
    unpipe_author,
)

# One reader's marks in one format: (format, user_type, user).
_GroupKey = tuple[str, str, str]


@dataclass
class _AnnotationMerge:
    """A planned annotation merge: the report, and the rows it would write."""

    carried: list[dict[str, Any]] = field(default_factory=list)
    uncarried: list[dict[str, Any]] = field(default_factory=list)
    writes: list[tuple[_GroupKey, list[dict[str, Any]]]] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        return {
            "written": sum(len(rows) for _key, rows in self.writes),
            "carried": self.carried,
            "uncarried": self.uncarried,
        }


@dataclass(frozen=True)
class _ExtraFileCopies:
    """Files a merge copies into the kept book's folder before the commit.

    Each file is ``(source, path below the book folder, size, sha256)``.
    ``last_modified`` is the book's value before the merge touched it, which
    lets recovery tell a rolled-back merge from a committed one.
    """

    book_id: int
    library: Path
    directory: str
    files: tuple[tuple[str, str, int, str], ...]
    last_modified: str

    def _target_rel(self, relpath: str) -> str:
        return f"{self.directory}/{relpath}"

    def recovery_ops(self, conn: sqlite3.Connection) -> list[RecoveryOp]:
        row = conn.execute(
            "SELECT last_modified FROM books WHERE id = ?", (self.book_id,)
        ).fetchone()
        ops = []
        for _source, relpath, size, digest in self.files:
            target_rel = self._target_rel(relpath)
            created = []
            for parent in Path(target_rel).parents:
                if parent == Path() or (self.library / parent).exists():
                    break
                created.append(parent.as_posix())
            ops.append(
                RecoveryOp(
                    kind="file_create",
                    book_id=self.book_id,
                    target_rel=target_rel,
                    new_sha256=digest,
                    new_size=size,
                    created_dirs=created,
                    witness_value=f"{self.last_modified}|{row[0] if row else ''}",
                )
            )
        return ops

    def install(
        self,
        cleanup: contextlib.ExitStack,
        undo: contextlib.ExitStack,
        *,
        journal: Any = None,
        op_index: int = 0,
    ) -> None:
        def make_directory(path: Path) -> None:
            for parent in (*reversed(path.parents), path):
                if parent.is_relative_to(self.library) and not parent.exists():
                    parent.mkdir()
                    cleanup.callback(remove_empty_directory, parent)

        book_dir = Path(_book_directory(os.fspath(self.library), self.directory))
        make_directory(book_dir)
        stage = Path(
            cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix=".cquarry-merge-", dir=book_dir)
            )
        )
        if journal is not None:
            journal.note_paths(
                op_index, stage_dir_rel=stage.relative_to(self.library).as_posix()
            )
        for offset, (source, relpath, size, digest) in enumerate(self.files):
            staged = stage / str(offset)
            shutil.copyfile(source, staged)
            if (
                staged.stat().st_size != size
                or file_sha256(os.fspath(staged)) != digest
            ):
                raise ValueError(
                    f"The file changed after the merge was planned: {source}"
                )
            shutil.copystat(source, staged)
            with staged.open("rb") as stream:
                os.fsync(stream.fileno())
            target = Path(_contained_path(os.fspath(book_dir), *relpath.split("/")))
            make_directory(target.parent)
            _publish_no_clobber(os.fspath(staged), os.fspath(target))
            undo.callback(target.unlink)
            if journal is not None:
                journal.note_installed(op_index + offset)


@dataclass
class _BookMerge:
    """A planned book merge: what :meth:`merge_books` reports and applies."""

    dest_id: int
    sources: list[int]
    removed: list[int]
    formats: list[tuple[int, str, str]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)  # the fields, merged
    # Custom column writes: (datatype, label, value, series index). A
    # multi-value column lists only the values to add.
    columns: list[tuple[str, str, Any, float | None]] = field(default_factory=list)
    cover: tuple[int, str] | None = None
    files: list[tuple[int, str, str, str]] = field(default_factory=list)
    annotations: _AnnotationMerge = field(default_factory=_AnnotationMerge)
    problems: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        return {
            "dest_id": self.dest_id,
            "sources": self.sources,
            "formats": {
                "added": [{"book": b, "format": fmt} for b, fmt, _path in self.formats],
                "skipped": self.skipped,
            },
            "fields": self.fields,
            "conflicts": self.conflicts,
            "cover": self.cover[0] if self.cover else None,
            "files": [
                {"book": book, "relpath": relpath, "written_as": written}
                for book, relpath, _path, written in self.files
            ],
            "annotations": self.annotations.report(),
            "removed": self.removed,
            "problems": self.problems,
            "warnings": self.warnings,
        }


class _FreeNames:
    """Hands out paths in the kept book's folder that nothing else uses."""

    def __init__(self, directory: str | None, taken: Iterable[str] = ()) -> None:
        self._directory = directory
        self._files = {name.casefold() for name in taken}
        self._folders: set[str] = set()

    def _can_hold(self, folder: str) -> bool:
        """True when every part of ``folder`` is a real folder or unused."""
        parts = folder.split("/") if folder else []
        for depth in range(1, len(parts) + 1):
            if "/".join(parts[:depth]).casefold() in self._files:
                return False
            if self._directory is None:
                continue
            try:
                path = _contained_path(self._directory, *parts[:depth])
            except ValueError:
                return False
            if os.path.lexists(path) and not os.path.isdir(path):
                return False
        return True

    def is_free(self, relpath: str) -> bool:
        if relpath.casefold() in self._files | self._folders:
            return False
        if not self._can_hold(relpath.rpartition("/")[0]):
            return False
        return self._directory is None or not os.path.lexists(
            os.path.join(self._directory, *relpath.split("/"))
        )

    def take(self, relpath: str) -> str:
        """``relpath``, or the same name in upstream's ``merge conflict``
        folder beside it. When a file already has the name of its folder, the
        whole path goes below a ``merge conflict`` folder at the top."""
        folder, _slash, name = relpath.rpartition("/")
        found = relpath
        number = 0
        while not self.is_free(found):
            conflict = f"merge conflict {number}" if number else "merge conflict"
            if not self._can_hold(folder):
                found = f"{conflict}/{relpath}"
            else:
                found = "/".join(filter(None, (folder, conflict, name)))
            number += 1
        self._files.add(found.casefold())
        parts = found.casefold().split("/")
        self._folders.update("/".join(parts[:n]) for n in range(1, len(parts)))
        return found


def _has_undefined_date(value: object) -> bool:
    """Upstream's ``is_date_undefined``: the newest sentinel or anything earlier."""
    return not value or str(value)[:10] <= max(SENTINEL_DATE_PREFIXES)


def _missing_name(name: str | None) -> bool:
    return (name or "").strip() in ("", "Unknown")


def _missing_value(value: object) -> bool:
    return value in (None, "", [])


def _same_date(left: str, right: str) -> bool:
    def aware(value: str) -> str:
        # The writer stores UTC, so a stored date without an offset is UTC.
        with contextlib.suppress(ValueError, TypeError):
            date = datetime.fromisoformat(value)
            if date.tzinfo is None:
                return date.replace(tzinfo=UTC).isoformat()
        return value

    return left == right or _same_instant(aware(left), aware(right))


def _clean_identifiers(stored: Mapping[str, str]) -> dict[str, list[str]]:
    """Every value stored under each identifier type as the writer spells it."""
    found: dict[str, list[str]] = {}
    for kind, value in stored.items():
        with contextlib.suppress(ValueError):
            kind, value = _clean_identifier(kind, value)
            found.setdefault(kind, []).append(value or "")
    return found


def _union(current: Iterable[str], incoming: Iterable[str]) -> list[str]:
    found = {value.casefold(): value for value in current}
    for value in incoming:
        found.setdefault(value.casefold(), value)
    return list(found.values())


def _append_comments(current: str | None, original: str | None, incoming: str | None):
    """Calibre's rule: skip only what equals the kept book's first text."""
    if not incoming or incoming == original:
        return current
    return f"{current}\n\n{incoming}" if current else incoming


def _parse_annotation(raw: object) -> tuple[dict[str, Any], float] | None:
    """A stored bookmark or highlight and its epoch, or None when unusable."""
    try:
        annotation = json.loads(raw)  # type: ignore[arg-type]
        identity = annotation[_ANNOTATION_ID_FIELDS[annotation["type"]]]
        stamp = _annotation_datetime(annotation["timestamp"]).timestamp()
    except ValueError, TypeError, KeyError, OverflowError:
        return None
    if not isinstance(identity, str) or not identity:
        return None
    # The writer indexes live highlight text and notes as strings. Reject
    # malformed stored values while planning, rather than losing them or
    # crashing after a successful dry run. Tombstones do not index text.
    if (
        annotation["type"] == "highlight"
        and not annotation.get("removed")
        and any(
            not isinstance(annotation.get(key, ""), str)
            for key in ("highlighted_text", "notes")
        )
    ):
        return None
    return annotation, stamp


def _annotation_state(
    rows: Iterable[Any],
) -> dict[tuple[str, str], tuple[dict[str, Any], float]]:
    """One reader's stored annotations by type and identity. An unreadable
    one keeps its place with no content."""
    state = {}
    for row in rows:
        parsed = _parse_annotation(row["annot_data"])
        state[row["annot_type"], row["annot_id"]] = (
            parsed[0] if parsed else {},
            float(row["timestamp"]),
        )
    return state


def _same_file(left: str, right: str) -> bool:
    if os.path.samefile(left, right):
        return True
    if os.path.getsize(left) != os.path.getsize(right):
        return False
    return file_sha256(left) == file_sha256(right)


def _keep_all_bookmarks(
    incoming: list[tuple[dict[str, Any], float]],
    existing: Mapping[tuple[str, str], tuple[dict[str, Any], float]],
) -> tuple[list[tuple[dict[str, Any], float]], dict[str, str]]:
    """Upstream's keep_all_bookmarks (db/copy_to_library.py, v9.22).

    Only a title identifies a bookmark, so an incoming one never replaces or
    deletes another: a clash at a different position gets a numbered title.
    Returns the annotations to merge and the titles that changed.
    """
    taken = {title for kind, title in existing if kind == "bookmark"}
    taken |= {a["title"] for a, _stamp in incoming if a["type"] == "bookmark"}

    def place(annotation: dict[str, Any]) -> tuple[Any, Any]:
        return annotation.get("pos_type"), annotation.get("pos")

    kept = []
    renamed = {}
    for annotation, stamp in incoming:
        if annotation["type"] != "bookmark":
            kept.append((annotation, stamp))
            continue
        if annotation.get("removed"):
            continue
        title = annotation["title"]
        current = existing.get(("bookmark", title))
        if current is None or (current[0].get("removed") and stamp > current[1]):
            kept.append((annotation, stamp))
            continue
        number = 1
        while (
            current is None
            or not current[0]
            or current[0].get("removed")
            or place(annotation) != place(current[0])
        ):
            number += 1
            new_title = f"{title} ({number})"
            current = existing.get(("bookmark", new_title))
            if new_title not in taken:
                taken.add(new_title)
                kept.append((annotation | {"title": new_title}, stamp))
                renamed[title] = new_title
                break
    return kept, renamed


class _MergeMixin:
    def merge_book_annotations(
        self, dest_id: int, src_ids: Iterable[int], *, dry_run: bool = False
    ) -> dict[str, Any]:
        """Copy the highlights and bookmarks of other books into ``dest_id``.

        Run it before removing duplicates, in the same :meth:`batch`:
        :meth:`remove_book` deletes a book's annotations with it. The rules are
        Calibre 9.22's for merging book records:

        - Each reader's annotations in a format are merged with that reader's
          own. They move only when both books hold the same file, byte for
          byte, because a position means nothing in a different file.
        - Highlights match by UUID and the newest version wins, including a
          deletion.
        - Bookmarks match only by title, so none replaces or deletes another.
          A clash at a different position becomes ``Title (2)``. The same title
          at the same position is already there.

        The source books keep their annotations, and last-read positions are
        not copied. Calibre drops what it cannot carry without saying so; here
        ``uncarried`` lists it, so a caller can stop before it removes a book.

        Returns ``written`` (rows added or updated), ``carried``, and
        ``uncarried``. Each entry names the source ``book``, ``format``,
        ``user_type``, and ``user``. A carried entry has ``written``,
        ``unchanged``, and ``renamed`` (old title to new). An uncarried entry
        has its live ``highlights`` and ``bookmarks`` counts, and a ``reason``:
        ``no_format`` (``dest_id`` lacks the format), ``file_missing``,
        ``file_differs``, or ``unreadable`` (with a ``count`` instead).

        A format added earlier in the same batch counts as present.
        ``dry_run=True`` returns the same report and writes nothing. Raises
        ValueError for an unknown book, an empty ``src_ids``, or ``dest_id``
        among the sources.
        """
        sources = self._merge_sources(dest_id, src_ids)
        if dry_run:
            return self._plan_annotation_merge(
                dest_id, sources, self._format_files(dest_id)
            ).report()
        with self.batch():
            plan = self._plan_annotation_merge(
                dest_id, sources, self._format_files(dest_id)
            )
            self._apply_annotation_merge(dest_id, plan)
        return plan.report()

    def merge_books(
        self,
        dest_id: int,
        src_ids: Iterable[int],
        *,
        metadata: bool = True,
        replace_cover: bool = False,
        save_alternate_covers: bool = False,
        sources: Literal["trash", "permanent", "keep"] = "trash",
        uncarried: Literal["refuse", "drop"] = "refuse",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Merge other books into ``dest_id`` and remove them (issue #513).

        The caller names the book to keep; nothing here looks for duplicates.
        The rules are Calibre 9.22's, with sources applied in order and the
        kept book winning every conflict:

        - Formats the kept book lacks are added. None is replaced.
        - Title and authors change only when missing or "Unknown". Publisher,
          rating, series, and publication date fill when empty. Tags are
          combined, missing identifiers are added, and comments are appended.
        - Custom columns fill when empty. Multi-value text is combined, and
          comments are appended.
        - A missing cover is filled. ``replace_cover`` takes the first source
          cover, and ``save_alternate_covers`` keeps the others as
          ``data/cover-001.jpg`` and so on.
        - Extra files, in ``data/`` or beside the formats, are copied. A name
          already in use goes to a ``merge conflict`` folder.
        - Highlights and bookmarks follow :meth:`merge_book_annotations`.

        ``metadata=False`` merges only formats, extra files, and annotations.
        ``sources`` moves the other books to Calibre's trash, deletes them
        permanently, or keeps them. Languages, conversion options, plugin data,
        UUIDs, added dates, and last-read positions are not merged.

        Before writing, this checks for content that would be lost with a
        removed source: annotations made in a different file, an unreadable
        cover, a linked file, a value a column does not accept. It then raises
        ValueError unless ``uncarried="drop"``. It always refuses when the kept
        book lists a format whose file is missing or empty while a source to be
        removed has a good copy, when a source's trash folder is occupied, when
        a source folder is shared with another catalogue row, when a source's
        extra files or subdirectories cannot be read, or when a filled title or
        author would move the kept book into an occupied folder. A shared kept
        folder also blocks any plan that installs or moves files there.

        Everything lands in one batch. A failure before the catalogue commits
        leaves every book, file, and annotation as it was. A file operation
        that fails after the commit, such as a move to the trash, raises with
        the merge already in the catalogue. Fix the cause and call
        :meth:`flush_pending_file_operations` on this handle, or call
        :meth:`recover_interrupted` after reopening. Do not run the merge
        again: its sources may be gone.

        ``dry_run=True`` writes nothing and returns the
        same report, with what would be refused under ``problems`` and the
        losses you accepted under ``warnings``. Other changes to the same
        books' files belong in a separate batch. The relationship catalogue and
        the version repository are separate stores and may still name a
        removed book.
        """
        if sources not in ("trash", "permanent", "keep"):
            raise ValueError("sources must be 'trash', 'permanent', or 'keep'")
        if uncarried not in ("refuse", "drop"):
            raise ValueError("uncarried must be 'refuse' or 'drop'")
        if not metadata and (replace_cover or save_alternate_covers):
            raise ValueError("The cover options need metadata=True")
        src_ids = self._merge_sources(dest_id, src_ids)

        def planned() -> _BookMerge:
            return self._plan_book_merge(
                dest_id,
                src_ids,
                metadata=metadata,
                replace_cover=replace_cover,
                save_alternate_covers=save_alternate_covers,
                sources=sources,
                uncarried=uncarried,
            )

        if dry_run:
            return planned().report()
        # ATTACH must precede the transaction (see _ensure_fts_attached).
        self._ensure_fts_attached()
        with self.batch():
            plan = planned()
            if plan.problems:
                found = "; ".join(
                    f"book {p['book']}: {p['kind']} {p['name']}: {p['reason']}"
                    for p in plan.problems
                )
                raise ValueError(f"The merge would lose or overwrite content: {found}")
            self._apply_book_merge(plan, sources)
        return plan.report()

    def _plan_book_merge(
        self,
        dest_id: int,
        src_ids: list[int],
        *,
        metadata: bool,
        replace_cover: bool,
        save_alternate_covers: bool,
        sources: str,
        uncarried: str,
    ) -> _BookMerge:
        books = {dest_id, *src_ids}
        for change in (*self._pending_file_changes, *self._pending_post_commit):
            target = getattr(change, "operation", change)
            book_id = getattr(change, "book_id", getattr(target, "book_id", None))
            if book_id in books:
                raise ValueError(
                    f"Merge book {book_id} in a separate batch from other changes "
                    "to its files"
                )
        plan = _BookMerge(dest_id, src_ids, [] if sources == "keep" else list(src_ids))

        def problem(
            book: int, kind: str, name: str, reason: str, *, blocks: bool | None = None
        ) -> None:
            if blocks is None:
                blocks = sources != "keep" and uncarried == "refuse"
            entry = {"book": book, "kind": kind, "name": name, "reason": reason}
            (plan.problems if blocks else plan.warnings).append(entry)

        # A source whose directory belongs to another row is not safe to
        # copy or remove. Report it before treating that row's files as extra
        # merge content, regardless of whether the other row was selected.
        for src_id in src_ids:
            if shared := self._shared_book_folder_ids(src_id):
                problem(
                    src_id,
                    "book",
                    "folder",
                    f"it is shared with book(s) {shared}",
                    blocks=True,
                )
            if nested := self._nested_book_folder_ids(src_id):
                problem(
                    src_id,
                    "book",
                    "folder",
                    f"it contains the folder of book(s) {nested}",
                    blocks=True,
                )
        if plan.problems:
            return plan

        kept_files = self._format_files(dest_id)
        final_files = dict(kept_files)
        source_files = {src_id: self._format_files(src_id) for src_id in src_ids}
        taken = ["cover.jpg", "cover.png", "metadata.opf"]
        for src_id in src_ids:
            for fmt, path in source_files[src_id].items():
                reason = None
                if fmt in kept_files and kept_files[fmt] is None and path:
                    problem(
                        dest_id,
                        "format",
                        fmt,
                        f"its file is missing or empty, and book {src_id} has a copy",
                        blocks=sources != "keep",
                    )
                if fmt in final_files:
                    reason = "kept_book_has_it"
                elif path is None:
                    reason = "file_missing"
                if reason:
                    plan.skipped.append(
                        {"book": src_id, "format": fmt, "reason": reason}
                    )
                    continue
                final_files[fmt] = path
                plan.formats.append((src_id, fmt, path))
                try:
                    target = self._preflight_format_install(
                        dest_id, fmt, path, original=True
                    )
                except ValueError as error:
                    problem(src_id, "format", fmt, str(error), blocks=True)
                else:
                    taken.append(os.path.basename(target))

        dest_dir = self._book_dir_path(dest_id)
        names = _FreeNames(dest_dir, taken)
        reader = self._opf_reader()
        rows = {
            b: reader.get_book(b, include_comments=True) for b in (dest_id, *src_ids)
        }
        if metadata:
            self._plan_covers(
                plan, rows, names, problem, replace_cover, save_alternate_covers
            )
            self._plan_fields(plan, reader, rows, problem)
        for src_id in src_ids:
            for relpath, path, error in self._extra_files(src_id):
                if error is not None:
                    problem(src_id, "file", relpath, error, blocks=True)
                elif path is None:
                    problem(
                        src_id, "file", relpath, "it is a link or has an unsafe name"
                    )
                else:
                    plan.files.append((src_id, relpath, path, names.take(relpath)))
        # A row-only merge may repair a damaged catalogue, but writing or
        # moving files in a shared destination could modify another book.
        if (
            plan.formats
            or plan.files
            or plan.cover
            or {"title", "authors"}.intersection(plan.fields)
        ) and (shared := self._shared_book_folder_ids(dest_id)):
            problem(
                dest_id,
                "book",
                "folder",
                f"it is shared with book(s) {shared}",
                blocks=True,
            )
        else:
            self._preflight_merge_relayout(plan, problem)
        if (
            (plan.files or plan.cover)
            and not plan.formats
            and (dest_dir is None or not os.path.isdir(dest_dir))
        ):
            problem(dest_id, "book", "folder", "it does not exist", blocks=True)

        plan.annotations = self._plan_annotation_merge(
            dest_id, src_ids, final_files, source_files
        )
        for entry in plan.annotations.uncarried:
            problem(entry["book"], "annotations", entry["format"], entry["reason"])
        if sources == "trash":
            for src_id in src_ids:
                if os.path.lexists(self._trash_entry_path("b", src_id)):
                    problem(
                        src_id, "trash", "folder", "it is already occupied", blocks=True
                    )
        return plan

    def _preflight_merge_relayout(self, plan: _BookMerge, problem) -> None:
        """Report a folder move that a filled title or author cannot make.

        Applying the plan moves the folder once per changed field, so each
        step is checked against the folder on disk now.
        """
        dest_id = plan.dest_id
        row = self.conn.execute(
            "SELECT path, title FROM books WHERE id = ?", (dest_id,)
        ).fetchone()
        current, title = row["path"] or "", row["title"] or ""
        author = self._first_author_name(dest_id)
        targets = []
        if "title" in plan.fields:
            title = plan.values["title"].strip()
            targets.append(construct_book_path(title, [author], dest_id))
        if "authors" in plan.fields:
            author = plan.values["authors"][0]
            targets.append(construct_book_path(title, [author], dest_id))
        for target in targets:
            if target == current:
                continue
            try:
                self._refuse_occupied_folder(dest_id, current, target)
                self._check_relayout_folders(current, target)
            except ValueError as error:
                problem(dest_id, "book", "folder", str(error), blocks=True)
                return

    def _plan_covers(
        self, plan, rows, names, problem, replace_cover: bool, save_alternates: bool
    ) -> None:
        def cover_of(book_id: int) -> tuple[int, str] | None:
            directory = self._book_dir_path(book_id)
            if not rows[book_id]["has_cover"] or directory is None:
                return None
            try:
                path = _contained_path(directory, "cover.jpg")
            except ValueError:
                if book_id != plan.dest_id:
                    problem(book_id, "cover", "cover.jpg", "it is a link")
                # Never use a linked kept cover as an alternate, either.
                # A planned replacement checks both target names below.
                return None
            return (book_id, path) if os.path.isfile(path) else None

        def header_of(cover: tuple[int, str]) -> bytes | None:
            try:
                with open(cover[1], "rb") as stream:
                    return stream.read(16)
            except OSError:
                problem(cover[0], "cover", "cover.jpg", "cannot read file", blocks=True)
                return None

        original = current = cover_of(plan.dest_id)
        alternates = []
        for src_id in plan.sources:
            found = cover_of(src_id)
            if found is None:
                continue
            header = header_of(found)
            if header is None:
                continue
            if sniff_image_format(header) is None:
                problem(src_id, "cover", "cover.jpg", "it is not a JPEG or PNG")
                continue
            if current is None or replace_cover:
                if save_alternates and current is not None:
                    alternates.append(current)
                current = found
                replace_cover = False
            elif save_alternates:
                alternates.append(found)
        if original in alternates:
            header_of(original)  # Copying it later must not be the first read.
        if current is not original:
            plan.cover = current
            directory = self._book_dir_path(plan.dest_id)
            if directory is not None:
                for filename in ("cover.jpg", "cover.png"):
                    try:
                        _contained_path(directory, filename)
                    except ValueError as error:
                        problem(
                            plan.dest_id, "cover", filename, str(error), blocks=True
                        )
        if alternates and not names._can_hold("data"):
            problem(
                plan.dest_id,
                "file",
                "data",
                "it cannot hold alternate cover files",
                blocks=True,
            )
            return
        number = 0
        for book_id, path in alternates:
            written = None
            while written is None:
                number += 1
                wanted = f"data/cover-{number:03}.jpg"
                if names.is_free(wanted):
                    written = names.take(wanted)
            plan.files.append((book_id, "cover.jpg", path, written))

    def _plan_fields(self, plan, reader, rows, problem) -> None:
        kept = rows[plan.dest_id]
        authors = [unpipe_author(name) for name in kept["authors"]]
        before = {
            "title": kept["title"],
            "title_sort": kept["title_sort"],
            "authors": authors,
            "author_sort": kept["author_sort"],
            "tags": kept["tags"],
            "identifiers": reader.get_identifiers(plan.dest_id),
            "comments": kept["comments"] or None,
            "publisher": kept["publisher"],
            "rating": kept["rating"] or None,
            "series": kept["series"],
            "series_index": kept["series_index"],
            "pubdate": kept["pubdate"],
        }
        after = dict(before)
        after["identifiers"] = dict(before["identifiers"])
        held = {_clean_identifier_type(kind) for kind in before["identifiers"]}
        for src_id in plan.sources:
            row = rows[src_id]
            if after["title"] in (None, "", "Unknown") and not _missing_name(
                row["title"]
            ):
                after["title"] = row["title"]
                # A blank sort key falls back to the one the title would get.
                after["title_sort"] = (
                    row["title_sort"]
                    if (row["title_sort"] or "").strip()
                    else self._computed_title_sort(plan.dest_id, row["title"])
                )
            names = [unpipe_author(name) for name in row["authors"]]
            if names[:1] not in ([], ["Unknown"]) and after["authors"][:1] in (
                [],
                ["Unknown"],
            ):
                after["authors"] = names
                after["author_sort"] = (
                    row["author_sort"]
                    if (row["author_sort"] or "").strip()
                    else self._computed_author_sort(src_id)
                )
            after["tags"] = _union(after["tags"], row["tags"])
            for kind, value in reader.get_identifiers(src_id).items():
                # The writer stores the cleaned type, so "ISBN" and "isbn" are
                # one identifier and the first book to have it wins.
                try:
                    kind, value = _clean_identifier(kind, value)
                except ValueError as error:
                    problem(src_id, "identifier", kind, str(error))
                    continue
                if value and kind not in held:
                    held.add(kind)
                    after["identifiers"][kind] = value
            after["comments"] = _append_comments(
                after["comments"], before["comments"], row["comments"]
            )
            after["publisher"] = after["publisher"] or row["publisher"]
            after["rating"] = after["rating"] or row["rating"] or None
            if not after["series"] and row["series"]:
                after["series"] = row["series"]
                after["series_index"] = row["series_index"]
            if _has_undefined_date(after["pubdate"]) and not _has_undefined_date(
                row["pubdate"]
            ):
                after["pubdate"] = row["pubdate"]
        for column in reader.get_custom_columns().values():
            if column["datatype"] != "composite" and not column["mark_for_delete"]:
                self._plan_custom_field(plan, reader, column, before, after, problem)
        self._plan_conflicts(plan, reader, rows, after)
        plan.values = after
        plan.fields = {
            name: {"old": before[name], "new": after[name]}
            for name in after
            if after[name] != before[name]
        }

    def _plan_conflicts(self, plan, reader, rows, after) -> None:
        """List the single values a source loses because another book's won."""

        def compare(
            name: str,
            values: Mapping[int, Any],
            chosen: Any,
            missing: Callable[[Any], bool] = _missing_value,
            same: Callable[[Any, Any], bool] = operator.eq,
        ) -> None:
            incoming = [
                {"book": book_id, "value": values[book_id]}
                for book_id in plan.sources
                if not missing(values[book_id]) and not same(values[book_id], chosen)
            ]
            if incoming:
                kept = values[plan.dest_id]
                plan.conflicts.append(
                    {
                        "field": name,
                        "kept": None if missing(kept) else kept,
                        "chosen": chosen,
                        "incoming": incoming,
                    }
                )

        def compare_series(name: str, names: dict, indices: dict, chosen, index):
            compare(name, names, chosen)
            if plan.conflicts and plan.conflicts[-1]["field"] == name:
                for entry in plan.conflicts[-1]["incoming"]:
                    entry["index"] = indices[entry["book"]]
            # Two indexes conflict only within one series.
            inside = {
                book_id: indices[book_id] if series and series == chosen else None
                for book_id, series in names.items()
            }
            compare(f"{name}_index", inside, index)

        def column(name: str) -> dict[int, Any]:
            return {book_id: row[name] for book_id, row in rows.items()}

        compare("title", column("title"), after["title"], _missing_name)
        compare(
            "authors",
            {b: [unpipe_author(n) for n in row["authors"]] for b, row in rows.items()},
            after["authors"],
            lambda names: all(map(_missing_name, names)),
        )
        compare("publisher", column("publisher"), after["publisher"])
        compare("rating", column("rating"), after["rating"], operator.not_)
        compare_series(
            "series",
            column("series"),
            column("series_index"),
            after["series"],
            after["series_index"],
        )
        compare(
            "pubdate",
            column("pubdate"),
            after["pubdate"],
            _has_undefined_date,
            _same_date,
        )
        identifiers = {b: _clean_identifiers(reader.get_identifiers(b)) for b in rows}
        for kind, held in _clean_identifiers(after["identifiers"]).items():
            incoming = [
                {"book": book_id, "value": value}
                for book_id in plan.sources
                for value in identifiers[book_id].get(kind, [])
                if value and value not in held
            ]
            if incoming:
                kept = identifiers[plan.dest_id].get(kind, [""])
                plan.conflicts.append(
                    {
                        "field": f"identifiers:{kind}",
                        "kept": kept[0] or None,
                        "chosen": held[0],
                        "incoming": incoming,
                    }
                )
        for custom in reader.get_custom_columns().values():
            datatype = custom["datatype"]
            if (
                datatype in ("composite", "comments")
                or custom["mark_for_delete"]
                or (datatype == "text" and custom["is_multiple"])
            ):
                continue
            label = "#" + custom["label"]
            values = {b: reader.field(b, label) for b in rows}
            chosen = after.get(label, values[plan.dest_id])
            if _missing_value(chosen):
                continue  # A refused value is listed under problems instead.
            if datatype == "series":
                indices = {b: reader.field(b, label + "_index") for b in rows}
                index = next(
                    # A filled series with no stored index is written as 1.
                    (
                        1.0 if i is None else i
                        for _type, name, _value, i in plan.columns
                        if name == label
                    ),
                    indices[plan.dest_id],
                )
                compare_series(label, values, indices, chosen, index)
            else:
                compare(
                    label,
                    values,
                    chosen,
                    operator.not_ if datatype == "rating" else _missing_value,
                    _same_date if datatype == "datetime" else operator.eq,
                )

    def _plan_custom_field(self, plan, reader, column, before, after, problem) -> None:
        label = "#" + column["label"]
        datatype = column["datatype"]
        multiple = datatype == "text" and column["is_multiple"]
        original = value = reader.field(plan.dest_id, label)
        if multiple:
            original = value = list(value or [])
        index = None
        for src_id in plan.sources:
            incoming = reader.field(src_id, label)
            if incoming in (None, "", []):
                continue
            if datatype == "comments":
                wanted = _append_comments(value, original, incoming)
            elif multiple:
                wanted = _union(value, incoming)
            else:
                wanted = incoming if value in (None, "") else value
            if wanted == value:
                continue
            allowed = (column["display"] or {}).get("enum_values") or []
            if not column["editable"]:
                problem(src_id, "column", label, "the column is not editable")
            elif datatype == "enumeration" and incoming not in allowed:
                problem(
                    src_id, "column", label, f"{incoming!r} is not a permitted value"
                )
            else:
                value = wanted
                if datatype == "series":
                    index = reader.field(src_id, label + "_index")
        if value != original:
            before[label], after[label] = original, value
            added = [v for v in value if v not in original] if multiple else value
            plan.columns.append(
                ("multiple" if multiple else datatype, label, added, index)
            )

    def _extra_files(self, book_id: int) -> list[tuple[str, str | None, str | None]]:
        """Extra files (upstream's iter_extra_files), unsafe paths, and scan
        errors. Unsafe paths and errors have no usable source path."""
        directory = self._book_dir_path(book_id)
        if directory is None or not os.path.isdir(directory):
            return []
        known = {"cover.jpg", "metadata.opf"}
        known |= {
            f"{row['name']}.{row['format'].lower()}"
            for row in self.conn.execute(
                "SELECT name, format FROM data WHERE book = ?", (book_id,)
            )
        }
        found: list[tuple[str, str | None, str | None]] = []

        def scan_error(error: OSError) -> None:
            relpath = os.path.relpath(error.filename or directory, directory)
            found.append(
                (relpath.replace(os.sep, "/"), None, "cannot inspect directory")
            )

        for folder, subfolders, files in os.walk(directory, onerror=scan_error):
            linked = [
                name
                for name in subfolders
                if os.path.islink(os.path.join(folder, name))
                or os.path.isjunction(os.path.join(folder, name))
            ]
            subfolders[:] = [
                name
                for name in subfolders
                if name not in linked and not name.startswith(".cquarry-")
            ]
            for name in (*linked, *files):
                path = os.path.join(folder, name)
                relpath = os.path.relpath(path, directory).replace(os.sep, "/")
                if relpath not in known:
                    regular = os.path.isfile(path) and not os.path.islink(path)
                    if not regular or not is_safe_book_path(relpath):
                        found.append((relpath, None, None))
                        continue
                    try:
                        with open(path, "rb") as stream:
                            stream.read(1)
                    except OSError:
                        found.append((relpath, None, "cannot read file"))
                    else:
                        found.append((relpath, path, None))
        return sorted(found, key=lambda entry: entry[0])

    def _apply_book_merge(self, plan: _BookMerge, sources: str) -> None:
        dest_id = plan.dest_id
        modified = self.conn.execute(
            "SELECT last_modified FROM books WHERE id = ?", (dest_id,)
        ).fetchone()[0]
        for _book, fmt, path in plan.formats:
            self._add_format_file(dest_id, fmt, path)
        # Files and the cover go in before the fields: a new title or author
        # queues a move of the folder, which then takes them along.
        if plan.files:
            row = self.conn.execute(
                "SELECT path FROM books WHERE id = ?", (dest_id,)
            ).fetchone()
            self._pending_file_changes.append(
                _ExtraFileCopies(
                    dest_id,
                    Path(self.db_path).parent,
                    row["path"],
                    tuple(
                        (path, written, os.path.getsize(path), file_sha256(path))
                        for _book, _relpath, path, written in plan.files
                    ),
                    str(modified),
                )
            )
        if plan.cover:
            self.set_cover(dest_id, plan.cover[1])
        self._apply_fields(plan)
        self._apply_annotation_merge(dest_id, plan.annotations)
        if plan.files:
            self._touch_book(dest_id)
        for src_id in plan.removed:
            self.remove_book(src_id, delete_files=sources)

    def _apply_fields(self, plan: _BookMerge) -> None:
        dest_id, fields = plan.dest_id, plan.fields
        new = plan.values
        # Each of these setters would work out its own sort key or index, so
        # the merged one is always written with it.
        if "title" in fields:
            self.update_title(dest_id, new["title"])
        if "title" in fields or "title_sort" in fields:
            self.set_title_sort(dest_id, new["title_sort"])
        if "authors" in fields:
            self.set_authors(dest_id, new["authors"])
            self.set_author_sort(dest_id, new["author_sort"])
        if "series" in fields:
            self.set_series(dest_id, new["series"], new["series_index"])
        for name, setter in (
            ("comments", self.set_comments),
            ("publisher", self.set_publisher),
            ("pubdate", self.set_pubdate),
        ):
            if name in fields:
                setter(dest_id, new[name])
        if "rating" in fields:
            self.set_rating(dest_id, new["rating"] / 2)
        if "tags" in fields:
            for tag in new["tags"]:
                if tag not in fields["tags"]["old"]:
                    self.add_tag(dest_id, tag)
        if "identifiers" in fields:
            for kind, value in new["identifiers"].items():
                if kind not in fields["identifiers"]["old"]:
                    self.set_identifier(dest_id, kind, value)
        for datatype, label, value, index in plan.columns:
            if datatype == "multiple":
                self.add_custom_column_values(dest_id, label, value)
            else:
                self.set_custom_column(
                    dest_id,
                    label,
                    bool(value) if datatype == "bool" else value,
                    series_index=index,
                )

    def _merge_sources(self, dest_id: int, src_ids: Iterable[int]) -> list[int]:
        """Validate the books of a merge and return the distinct sources."""
        sources = list(src_ids)
        for book_id in (dest_id, *sources):
            _reject_boolean_numbers(book_id=book_id)
        sources = list(dict.fromkeys(sources))
        if not sources:
            raise ValueError("Name at least one book to merge from")
        if dest_id in sources:
            raise ValueError(f"Book {dest_id} cannot be merged into itself")
        for book_id in (dest_id, *sources):
            self._require_book(book_id)
            self._ensure_no_pending(book_id)
        return sources

    def _format_files(self, book_id: int) -> dict[str, str | None]:
        """Each catalogued format and its file, None when missing or empty.

        A format waiting to be installed by the current batch answers with the
        file it will be installed from.
        """
        from cquarry._write_books import _FormatSwap

        self._refuse_queued_file_work(book_id)
        pending = {
            change.fmt: os.fspath(change.source)
            for change in self._pending_file_changes
            if isinstance(change, _FormatSwap) and change.book_id == book_id
        }
        library = os.path.dirname(self.db_path)
        files: dict[str, str | None] = {}
        for row in self.conn.execute(
            "SELECT b.path, d.name, upper(d.format) AS fmt "
            "FROM data d JOIN books b ON b.id = d.book WHERE d.book = ? ORDER BY d.id",
            (book_id,),
        ):
            path = pending.get(row["fmt"])
            if path is None and row["path"]:
                path = _format_file_path(
                    _book_directory(library, row["path"]), row["name"], row["fmt"]
                )
            usable = path and os.path.isfile(path) and os.path.getsize(path)
            files[row["fmt"]] = path if usable else None
        return files

    def _refuse_queued_file_work(self, book_id: int) -> None:
        from cquarry._write_paths import _PathRepair

        if self._has_deferred_layout_work(book_id) or any(
            isinstance(change, _PathRepair) and change.book_id == book_id
            for change in self._pending_file_changes
        ):
            raise ValueError(
                f"Merge annotations before changing the files of book {book_id}, "
                "or in a separate batch"
            )

    def _plan_annotation_merge(
        self,
        dest_id: int,
        sources: list[int],
        dest_files: Mapping[str, str | None],
        source_files: Mapping[int, Mapping[str, str | None]] | None = None,
    ) -> _AnnotationMerge:
        """Work out a merge without writing. ``dest_files`` maps each format
        ``dest_id`` has, or is about to have, to its file. ``source_files``
        gives the same for each source, when the caller has it already."""
        plan = _AnnotationMerge()
        if not self._table_exists("annotations"):
            return plan
        merged: dict[_GroupKey, dict] = {}
        stored: dict[_GroupKey, list] | None = None
        for src_id in sources:
            groups: dict[_GroupKey, list] = {}
            unreadable: dict[_GroupKey, int] = {}
            for row in self._annotation_rows(src_id):
                if row["annot_type"] == "last-read":
                    continue
                key = (row["format"].upper(), row["user_type"], row["user"])
                parsed = _parse_annotation(row["annot_data"])
                if parsed is None:
                    unreadable[key] = unreadable.get(key, 0) + 1
                else:
                    groups.setdefault(key, []).append(parsed)
            src_files: Mapping[str, str | None] = {}
            if source_files is not None:
                src_files = source_files[src_id]
            elif groups:
                src_files = self._format_files(src_id)
            else:
                self._refuse_queued_file_work(src_id)
            reasons: dict[str, str | None] = {}
            for key, incoming in groups.items():
                fmt = key[0]
                if fmt not in reasons:
                    reasons[fmt] = self._uncarried_reason(fmt, src_files, dest_files)
                entry = {
                    "book": src_id,
                    "format": fmt,
                    "user_type": key[1],
                    "user": key[2],
                }
                if reason := reasons[fmt]:
                    live = [a["type"] for a, _s in incoming if not a.get("removed")]
                    if live:
                        plan.uncarried.append(
                            entry
                            | {
                                "reason": reason,
                                "highlights": live.count("highlight"),
                                "bookmarks": live.count("bookmark"),
                            }
                        )
                    continue
                if key not in merged:
                    if stored is None:
                        stored = self._grouped_annotation_rows(dest_id)
                    merged[key] = _annotation_state(stored.get(key, []))
                current = merged[key]
                kept, renamed = _keep_all_bookmarks(incoming, current)
                rows = []
                for annotation, stamp in kept:
                    kind = annotation["type"]
                    identity = (kind, annotation[_ANNOTATION_ID_FIELDS[kind]])
                    if identity in current and stamp <= current[identity][1]:
                        continue
                    current[identity] = annotation, stamp
                    rows.append(annotation)
                if rows:
                    plan.writes.append((key, rows))
                plan.carried.append(
                    entry
                    | {
                        "written": len(rows),
                        "unchanged": len(incoming) - len(rows),
                        "renamed": renamed,
                    }
                )
            plan.uncarried.extend(
                {
                    "book": src_id,
                    "format": fmt,
                    "user_type": user_type,
                    "user": user,
                    "reason": "unreadable",
                    "count": count,
                }
                for (fmt, user_type, user), count in unreadable.items()
            )
        return plan

    def _apply_annotation_merge(self, dest_id: int, plan: _AnnotationMerge) -> None:
        for (fmt, user_type, user), rows in plan.writes:
            self._merge_annotation_rows(dest_id, fmt, user_type, user, rows)

    def _annotation_rows(self, book_id: int) -> list:
        return self.conn.execute(
            "SELECT format, user_type, user, timestamp, annot_id, annot_type, annot_data "
            "FROM annotations WHERE book = ? ORDER BY id",
            (book_id,),
        ).fetchall()

    def _grouped_annotation_rows(self, book_id: int) -> dict[_GroupKey, list]:
        groups: dict[_GroupKey, list] = {}
        for row in self._annotation_rows(book_id):
            key = (row["format"].upper(), row["user_type"], row["user"])
            groups.setdefault(key, []).append(row)
        return groups

    @staticmethod
    def _uncarried_reason(
        fmt: str,
        src_files: Mapping[str, str | None],
        dest_files: Mapping[str, str | None],
    ) -> str | None:
        if fmt not in dest_files:
            return "no_format"
        source, target = src_files.get(fmt), dest_files[fmt]
        if source is None or target is None:
            return "file_missing"
        return None if _same_file(source, target) else "file_differs"
