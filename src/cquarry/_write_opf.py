"""OPF backup and import through the opt-in write transaction."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cquarry._db_hydration import _is_schema_error
from cquarry._write_paths import _PathRepair, _place_bytes, _QueuedRelayout
from cquarry._write_recovery import RecoveryPendingError
from cquarry.annotations import _clean_annotation
from cquarry.db import CalibreDB
from cquarry.helpers import (
    _book_directory,
    _contained_path,
    safe_data_relpath,
    unpipe_author,
)
from cquarry.opf import OPFContributor, contributor_authors, metadata_to_opf, parse_opf


@dataclass(frozen=True)
class _OpfWrite:
    book_id: int
    library: str
    relpath: str
    data: bytes

    def install(
        self,
        cleanup: contextlib.ExitStack,
        undo: contextlib.ExitStack,
        *,
        journal: Any = None,
        op_index: int = 0,
    ) -> None:
        directory = _book_directory(self.library, self.relpath)
        if not os.path.isdir(directory):
            raise FileNotFoundError(f"Missing book directory: {directory}")
        target = Path(_contained_path(directory, "metadata.opf"))
        if target.exists():
            if not target.is_file():
                raise ValueError(f"OPF target is not a regular file: {target}")
            temp = cleanup.enter_context(
                tempfile.TemporaryDirectory(dir=directory, prefix=".cquarry-opf-")
            )
            old = Path(temp, "old.opf")
            shutil.copy2(target, old)
            undo.callback(os.replace, old, target)
        else:
            undo.callback(target.unlink, missing_ok=True)
        _place_bytes(self.data, os.fspath(target))
        if journal is not None:
            # The undo entry exists before this note (registered above), so
            # a journal-write failure after the destructive step still
            # restores; a crash here leaves the journal for recovery to
            # classify against the rows and the sidecar digest (#303).
            journal.note_installed(op_index)


class _OpfWritesMixin:
    def _opf_reader(self) -> CalibreDB:
        # Borrow the writer connection so the normal hydration sees uncommitted edits.
        # The temporary facade never closes the borrowed connection.
        return CalibreDB._connection_view(self.db_path, self.conn)

    def apply_opf_contributors(
        self,
        book_id: int,
        evidence: Iterable[OPFContributor],
        *,
        author_indices: Iterable[int],
    ) -> bool:
        """Apply explicitly selected evidence as this book's ordered authors."""
        return self.set_authors(
            book_id, list(contributor_authors(evidence, select=author_indices))
        )

    def _book_opf_for_write(
        self, book_id: int, reader: CalibreDB | None = None
    ) -> bytes:
        # A caller rendering many books in one pass (backup_metadata,
        # issue #260) passes ONE shared reader: a fresh facade per book
        # re-hydrated the whole library per render, O(N^2) on
        # all_books=True. Single-render callers keep the fresh-reader
        # default so queue-time state stays current.
        if reader is None:
            reader = self._opf_reader()
        try:
            data = reader.book_to_opf(book_id, include_annotations=True)
        except sqlite3.OperationalError as error:
            if not _is_schema_error(error):
                raise
            # Old or partial catalogues may lack fields required for modern
            # hydration. Keep the core row and any available author links.
            row = self.conn.execute(
                "SELECT * FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"No book with id {book_id}") from error
            book = dict(row)
            with contextlib.suppress(sqlite3.OperationalError):
                book["authors"] = [
                    name
                    for (name,) in self.conn.execute(
                        "SELECT a.name FROM authors a JOIN books_authors_link l ON l.author = a.id "
                        "WHERE l.book = ? ORDER BY l.id",
                        (book_id,),
                    )
                ]
            data = metadata_to_opf(book)
        return data.encode()

    def _queue_trash_opf(self, book_id: int, directory: str) -> None:
        library = os.path.dirname(self.db_path)
        relpath = os.path.relpath(directory, library)
        physical = next(
            (
                op.old_rel
                for op in self._pending_post_commit
                if isinstance(op, _QueuedRelayout) and op.book_id == book_id
            ),
            relpath,
        )
        repair = None
        for change in self._pending_file_changes:
            if isinstance(change, _PathRepair) and change.book_id == book_id:
                repair = change
        if repair is not None:
            # A pending _PathRepair installs EARLIER in this same
            # pre-commit list, so by the time the appended _OpfWrite
            # installs, the directory already sits at the repair's
            # destination -- write there, skipping the isdir gate
            # because the move has not run yet at queue time (issue
            # #244: the silent skip left trashed books with no OPF).
            self._pending_file_changes.append(
                _OpfWrite(
                    book_id,
                    library,
                    repair.new_rel,
                    self._book_opf_for_write(book_id),
                )
            )
            return
        if physical and os.path.isdir(_book_directory(library, physical)):
            self._pending_file_changes.append(
                _OpfWrite(book_id, library, physical, self._book_opf_for_write(book_id))
            )

    def backup_metadata(
        self,
        book_ids: Iterable[int] | None = None,
        *,
        all_books: bool = False,
    ) -> dict:
        """Write metadata.opf files, clearing dirtied entries one success at a time."""
        if self._batch_depth:
            raise RuntimeError("backup_metadata owns its per-book transactions")
        dirty_table = self._table_exists("metadata_dirtied")
        if all_books:
            ids = [
                row["id"]
                for row in self.conn.execute("SELECT id FROM books ORDER BY id")
            ]
        elif dirty_table:
            ids = [
                row["book"]
                for row in self.conn.execute(
                    "SELECT book FROM metadata_dirtied ORDER BY book"
                )
            ]
        else:
            ids = []
        if book_ids is not None:
            selected = list(dict.fromkeys(int(book_id) for book_id in book_ids))
            if all_books:
                available = set(ids)
                ids = [book_id for book_id in selected if book_id in available]
            else:
                ids = selected
        result = {"written": [], "failed": {}, "skipped": []}
        library = os.path.dirname(self.db_path)
        # ONE hydration for the whole pass (issue #260): the loop only
        # deletes metadata_dirtied rows between renders, so the shared
        # reader's caches stay current while the fresh-facade-per-book
        # shape re-ran the 6-JOIN per book.
        reader = self._opf_reader()
        for book_id in ids:
            try:
                with self.batch():
                    directory = self._book_dir_path(book_id)
                    if directory is None:
                        result["skipped"].append(book_id)
                        continue
                    self._ensure_no_pending(book_id)
                    self._pending_file_changes.append(
                        _OpfWrite(
                            book_id,
                            library,
                            os.path.relpath(directory, library),
                            self._book_opf_for_write(book_id, reader),
                        )
                    )
                    if dirty_table:
                        self.conn.execute(
                            "DELETE FROM metadata_dirtied WHERE book = ?", (book_id,)
                        )
                result["written"].append(book_id)
            except (OSError, ValueError, RecoveryPendingError, sqlite3.Error) as error:
                # A book with an unresolved recovery journal fails alone
                # (#303): the pass keeps rendering the rest.
                result["failed"][book_id] = str(error)
        return result

    def set_metadata_from_opf(
        self,
        book_id: int,
        opf_source: str | bytes | os.PathLike[str],
        *,
        cover: str | bytes | os.PathLike[str] | None = None,
        allow_case_change: bool = False,
    ) -> bool:
        """Apply fields present in an OPF, leaving the destination UUID in place."""
        path = None
        if isinstance(opf_source, bytes) or (
            isinstance(opf_source, str)
            and opf_source.removeprefix("\ufeff").lstrip().startswith("<")
        ):
            meta = parse_opf(opf_source)
        else:
            path = Path(opf_source)
            meta = parse_opf(path.read_bytes())
        href = meta["cover_href"]
        if cover is None and path is not None and href:
            parts = safe_data_relpath(href, strict=True)
            if parts is None:
                raise ValueError("Invalid OPF cover path")
            ref = Path(_contained_path(os.fspath(path.parent), *parts))
            if ref.is_file():
                cover = ref
        with self.batch():
            self._require_book(book_id)

            def spelling(kind, value):
                if allow_case_change or not value:
                    return value
                table, column, _ = self._entity_name_table(kind)
                existing = self._resolve_entity_row(
                    table, column, value, columns=f"{column} AS name"
                )
                if existing is None:
                    return value
                return (
                    unpipe_author(existing["name"])
                    if kind == "authors"
                    else existing["name"]
                )

            changed = False
            title = meta["title"]
            current = self.conn.execute(
                "SELECT title FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if title is not None and title != current["title"]:
                self.update_title(book_id, title)
                changed = True
            if meta["authors"]:
                changed |= self.set_authors(
                    book_id, [spelling("authors", name) for name in meta["authors"]]
                )
            if meta["tags"]:
                changed |= self.set_tags(
                    book_id, [spelling("tags", tag) for tag in meta["tags"]]
                )
            if meta["series"]:
                changed |= self.set_series(
                    book_id, spelling("series", meta["series"]), meta["series_index"]
                )
            if meta["publisher"]:
                changed |= self.set_publisher(
                    book_id, spelling("publishers", meta["publisher"])
                )
            for key, setter in (
                ("rating", self.set_rating),
                ("languages", self.set_languages),
                ("identifiers", self.set_identifiers),
                ("pubdate", self.set_pubdate),
                ("timestamp", self.set_timestamp),
                ("comments", self.set_comments),
            ):
                value = meta[key]
                if value is not None and value not in ([], {}):
                    changed |= bool(
                        setter(book_id, value / 2 if key == "rating" else value)
                    )
            changed |= self._apply_opf_extras(book_id, meta)
            if cover is not None:
                changed |= self.set_cover(book_id, cover)
            return changed

    def _apply_opf_extras(self, book_id: int, meta: dict) -> bool:
        changed = False
        for name, sort in meta["author_sorts"].items():
            changed |= bool(self.set_author_sort_name(name, sort, update_books=False))
        for key, setter in (
            ("author_sort", self.set_author_sort),
            ("title_sort", self.set_title_sort),
        ):
            if meta[key]:
                changed |= setter(book_id, meta[key])
        for label, field in meta["custom_columns"].items():
            try:
                target = self._custom_column_meta(label)
            except ValueError:
                continue
            dtype = target["datatype"]
            if (
                not target["editable"]
                or dtype != field.get("datatype")
                or dtype == "composite"
                # Multiple-ness mismatch (issue #243): joined "&"-values
                # into a scalar column (or the reverse) corrupt the row,
                # so a backup whose shape disagrees with the live column
                # yields like the other mismatches.
                or bool(target.get("is_multiple")) != bool(field.get("is_multiple"))
            ):
                continue
            value = field.get("#value#")
            if value is None:
                # A sparse OPF records unset columns as null; applying it
                # must not wipe the destination's populated value -- the
                # same rule the standard fields follow above (#384).
                continue
            if dtype == "rating" and isinstance(value, (int, float)):
                value /= 2
            if dtype == "datetime" and isinstance(value, dict):
                value = value.get("__value__")
            index = field.get("#extra#") if dtype == "series" and value else None
            changed |= self.set_custom_column(book_id, label, value, series_index=index)
        for kind, links in meta["link_maps"].items():
            if kind == "publisher":
                kind = "publishers"
            if not isinstance(links, dict):
                continue
            if kind.startswith("#"):
                try:
                    column = self._custom_column_meta(kind)
                except ValueError:
                    continue
                if not column["editable"]:
                    # Non-editable columns never import values (above),
                    # so their links must not be written behind the
                    # skip (issue #243).
                    continue
                table = f"custom_column_{int(column['id'])}"
            elif kind in self._ENTITY_NAME_TABLES:
                table = self._entity_name_table(kind)[0]
            else:
                continue
            if "link" in {
                row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")
            }:
                changed |= bool(
                    self.set_link_map(kind, links, only_set_if_no_existing_link=True)
                )
        if meta["user_categories"] and self._table_exists("preferences"):
            # Calibre preferences can carry extra fields after the value and
            # location saved in the OPF. Keep the original entry intact.
            def member_key(member):
                return member[:2] if isinstance(member, list) else member

            categories = self._opf_reader().get_user_categories()
            for name, members in meta["user_categories"].items():
                if isinstance(members, list):
                    target = categories.setdefault(name, [])
                    keys = [member_key(entry) for entry in target]
                    for member in members:
                        key = member_key(member)
                        if key not in keys:
                            target.append(member)
                            keys.append(key)
            changed |= self.set_preference("user_categories", categories)
        annotations = {}
        for item in meta["annotations"]:
            user = item.get("user")
            if (
                isinstance(item.get("format"), str)
                and item["format"]
                # The same envelope merge_annotations() enforces
                # (issue #243): a bypassed validation here turned any
                # hostile user_type/user into a direct row merge. The
                # local tier additionally only ever names the built-in
                # "viewer" user, and a blank-after-strip user is
                # refused exactly like the sanctioned writer refuses it.
                and item.get("user_type") in ("local", "web")
                and (item["user_type"] != "local" or user == "viewer")
                and isinstance(user, str)
                and user.strip()
                and "annotation" in item
            ):
                key = (item["format"].upper(), item["user_type"], item["user"])
                annotations.setdefault(key, []).append(
                    _clean_annotation(item["annotation"], allow_removed=True)
                )
        for (fmt, user_type, user), rows in annotations.items():
            if self.conn.execute(
                "SELECT 1 FROM data WHERE book = ? AND UPPER(format) = ?",
                (book_id, fmt),
            ).fetchone():
                result = self._merge_annotation_rows(
                    book_id, fmt, user_type, user, rows
                )
                changed |= bool(result["imported"])
        return changed
