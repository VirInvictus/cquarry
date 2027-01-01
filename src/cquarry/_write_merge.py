"""Opt-in merging of one book's content into another (issue #513)."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from cquarry._internal import file_sha256
from cquarry._write_tx import _reject_boolean_numbers
from cquarry.annotations import _ANNOTATION_ID_FIELDS, _annotation_datetime
from cquarry.helpers import _book_directory, _format_file_path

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
    return annotation, stamp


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
        """Each catalogued format and its file, None when the file is missing.

        A format waiting to be installed by the current batch answers with the
        file it will be installed from.
        """
        from cquarry._write_books import _FormatSwap
        from cquarry._write_paths import _PathRepair

        if self._has_deferred_layout_work(book_id) or any(
            isinstance(change, _PathRepair) and change.book_id == book_id
            for change in self._pending_file_changes
        ):
            raise ValueError(
                f"Merge annotations before changing the files of book {book_id}, "
                "or in a separate batch"
            )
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
            files[row["fmt"]] = path if path and os.path.isfile(path) else None
        return files

    def _plan_annotation_merge(
        self, dest_id: int, sources: list[int], dest_files: Mapping[str, str | None]
    ) -> _AnnotationMerge:
        """Work out a merge without writing. ``dest_files`` maps each format
        ``dest_id`` has, or is about to have, to its file."""
        plan = _AnnotationMerge()
        if not self._table_exists("annotations"):
            return plan
        merged: dict[_GroupKey, dict] = {}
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
            src_files = self._format_files(src_id)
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
                    merged[key] = self._annotation_state(dest_id, key)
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

    def _annotation_state(
        self, book_id: int, key: _GroupKey
    ) -> dict[tuple[str, str], tuple[dict[str, Any], float]]:
        """One reader's stored annotations by type and identity. An unreadable
        one keeps its place with no content."""
        state = {}
        for row in self._annotation_rows(book_id):
            if (row["format"].upper(), row["user_type"], row["user"]) != key:
                continue
            parsed = _parse_annotation(row["annot_data"])
            state[row["annot_type"], row["annot_id"]] = (
                parsed[0] if parsed else {},
                float(row["timestamp"]),
            )
        return state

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
