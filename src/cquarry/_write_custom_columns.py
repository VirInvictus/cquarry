"""Custom-column DML (Pattern A/B writers, series index) and DDL (create/delete/metadata) mixin."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Iterable
from typing import Any, Literal

from cquarry._write_tx import _normalize_pubdate, _normalize_ws, _reject_boolean_numbers
from cquarry.helpers import normalize_rating
from cquarry.search import BOOL_FALSE_WORDS, BOOL_TRUE_WORDS

# Calibre's custom-column datatypes by storage pattern (upstream
# create_custom_column: normalized is everything except datetime, comments,
# int, bool, float, composite). The writers dispatch on these; anything
# else raises instead of being silently stringified into the column.
_PATTERN_A_DATATYPES = frozenset({"text", "enumeration", "series", "rating"})


_PATTERN_B_DATATYPES = frozenset({"int", "float", "bool", "datetime", "comments"})


class _CustomColumnsMixin:
    def _custom_column_meta(self, label: str) -> dict[str, Any]:
        """One custom_columns row by label (case-insensitive), or ValueError.

        Schemas predating the editable/display columns raise the house
        ValueError too (the read side degrades with documented defaults; a
        writer cannot -- it would guess the column's contract)."""
        try:
            row = self.conn.execute(
                "SELECT id, label, name, datatype, is_multiple, editable, display "
                "FROM custom_columns WHERE label = ? COLLATE NOCASE",
                (label.lstrip("#"),),
            ).fetchone()
        except sqlite3.OperationalError as e:
            raise ValueError(
                f"Custom column #{label} is unreadable: the custom_columns "
                f"table predates the modern schema ({e})"
            ) from e
        if row is None:
            raise ValueError(f"Custom column #{label} not found")
        meta = dict(row)
        try:
            meta["display"] = json.loads(meta["display"]) if meta["display"] else {}
        except json.JSONDecodeError, TypeError:
            meta["display"] = {}
        return meta

    def _preview_custom_default(self, label: str, value: Any) -> Any:
        meta = self._custom_column_meta(label)
        cid = int(meta["id"])
        datatype = str(meta["datatype"]).lower()
        if not meta["editable"] or not self._table_exists(f"custom_column_{cid}"):
            return None
        if self._table_exists(f"books_custom_column_{cid}_link"):
            if datatype not in _PATTERN_A_DATATYPES:
                return None
            if (
                datatype == "series"
                and isinstance(value, (tuple, list))
                and len(value) == 1
            ):
                value = value[0]
            values = self._pattern_a_values(meta, value)
            if not values:
                return None
            if meta["is_multiple"]:
                return values
            if datatype == "rating":
                return normalize_rating(values[0])
            return values[0]
        if datatype in _PATTERN_B_DATATYPES:
            return self._pattern_b_value(meta, value)
        return None

    def _validate_enum(self, meta: dict[str, Any], sval: str) -> None:
        """Enumeration membership check shared by the Pattern-A writers.

        An empty ``enum_values`` rejects every value: upstream's writer
        filters any non-member, so an empty allowed set silently drops the
        whole write; cquarry says so with a raise instead.
        """
        allowed = (meta["display"] or {}).get("enum_values") or []
        if sval in allowed:
            return
        if allowed:
            raise ValueError(
                f"Value {sval!r} is not in #{meta['label']}'s enumeration: "
                f"{', '.join(map(str, allowed))}"
            )
        raise ValueError(
            f"#{meta['label']} has an empty enumeration (display.enum_values "
            "is missing or []); no value is writable"
        )

    def _edit_custom_item(
        self,
        label: str,
        old: str,
        new: str | None,
        scope: Iterable[int] | None,
        split_multi: bool,
        use_series_preference: bool,
    ) -> int:
        old = _normalize_ws(old)
        if not old:
            raise ValueError("Entity name must not be empty")
        selected = set(scope) if scope is not None else None
        with self.batch():
            meta = self._custom_column_meta(label)
            datatype = str(meta["datatype"]).lower()
            if (
                datatype not in {"text", "series", "enumeration"}
                or not meta["editable"]
            ):
                raise ValueError(
                    f"{label} must be an editable text, series, or enumeration column"
                )
            custom_id = int(meta["id"])
            table = f"custom_column_{custom_id}"
            links = f"books_custom_column_{custom_id}_link"
            if not self._table_exists(links):
                raise ValueError(f"{label} does not have normalized item storage")
            source = self._resolve_entity_row(table, "value", old, columns="id, value")
            if source is None:
                if new is None:
                    return 0
                raise ValueError(f"No {label} row matching {old!r}")
            source_id = source["id"]
            linked = [
                book_id
                for (book_id,) in self.conn.execute(
                    f"SELECT book FROM {links} WHERE value = ? ORDER BY book",
                    (source_id,),
                )
            ]
            books = [
                book_id for book_id in linked if selected is None or book_id in selected
            ]
            if not books:
                return 0
            if new is None:
                self.conn.executemany(
                    f"DELETE FROM {links} WHERE book = ? AND value = ?",
                    ((book_id, source_id) for book_id in books),
                )
                self._prune_unlinked(table, links, "value", source_id)
                for book_id in books:
                    self._touch_book(book_id)
                return len(books)
            parts = [new]
            if split_multi and meta["is_multiple"] and datatype == "text":
                separator = "&" if (meta.get("display") or {}).get("is_names") else ","
                parts = new.split(separator)
            spellings: dict[str, str] = {}
            for part in parts:
                if value := _normalize_ws(part):
                    spellings.setdefault(value.lower(), value)
            values = list(spellings.values())
            if not values:
                raise ValueError("Entity names must not be empty")
            if datatype == "enumeration":
                self._validate_enum(meta, values[0])
            resolved = {
                value: self._resolve_entity_row(
                    table, "value", value, columns="id, value"
                )
                for value in values
            }
            if len(values) == 1:
                value = values[0]
                target = resolved[value]
                same = target is not None and target["id"] == source_id
                if same and value == source["value"]:
                    return 0
                if len(books) == len(linked) and (target is None or same):
                    self.conn.execute(
                        f"UPDATE {table} SET value = ? WHERE id = ?", (value, source_id)
                    )
                    for book_id in books:
                        self._touch_book(book_id)
                    return len(books)
                if same:
                    raise ValueError(
                        "A case-only rename of a shared item requires all linked books"
                    )
            targets: set[int] = set()
            recased = False
            for value, row in resolved.items():
                if row is None:
                    # Another spelling in the same split may have just inserted this item.
                    row = self._resolve_entity_row(
                        table, "value", value, columns="id, value"
                    )
                if (
                    row is not None
                    and row["id"] == source_id
                    and row["value"] != value
                    and len(books) == len(linked)
                ):
                    # A split spelling that nocase-resolves to the source
                    # row re-cases it, exactly like the single-value
                    # branch (issue #250): "sci-fi" -> "Sci-Fi, Fantasy"
                    # must not leave the row storing the old spelling. A
                    # partial scope keeps the shared spelling, as
                    # _split_tag_item does (issue #327).
                    recased = True
                    self.conn.execute(
                        f"UPDATE {table} SET value = ? WHERE id = ?",
                        (value, source_id),
                    )
                    for book_id in linked:
                        self._touch_book(book_id)
                target_id = (
                    row["id"]
                    if row is not None
                    else self.conn.execute(
                        f"INSERT INTO {table} (value) VALUES (?)", (value,)
                    ).lastrowid
                )
                targets.add(target_id)
            changed = 0
            for book_id in books:
                before = self.conn.total_changes
                if meta["is_multiple"]:
                    self.conn.executemany(
                        f"INSERT OR IGNORE INTO {links}(book, value) VALUES (?, ?)",
                        (
                            (book_id, target)
                            for target in targets
                            if target != source_id
                        ),
                    )
                    if source_id not in targets:
                        self.conn.execute(
                            f"DELETE FROM {links} WHERE book = ? AND value = ?",
                            (book_id, source_id),
                        )
                else:
                    target = next(iter(targets))
                    # Pre-delete a colliding (book, target) row so the
                    # repoint cannot fight the link table's UNIQUE
                    # (issue #250, matching builtin rename_entity).
                    self.conn.execute(
                        f"DELETE FROM {links} WHERE book = ? AND value = ?",
                        (book_id, target),
                    )
                    self.conn.execute(
                        f"UPDATE {links} SET value = ? WHERE book = ? AND value = ?",
                        (target, book_id, source_id),
                    )
                if self.conn.total_changes != before:
                    self._touch_book(book_id)
                    changed += 1
                elif recased:
                    changed += 1
            if datatype == "series" and any(
                row is not None for row in resolved.values()
            ):
                if use_series_preference:
                    self._renumber_series_items(
                        links,
                        "value",
                        next(iter(targets)),
                        books,
                        self._series_write_preference(),
                    )
                else:
                    # Leaving colliding indices would silently reorder the
                    # series (issue #250).
                    self._renumber_series_items(
                        links, "value", next(iter(targets)), books
                    )
            self._prune_unlinked(table, links, "value", source_id)
            return changed

    def set_custom_column(
        self,
        book_id: int,
        label: str,
        value: Any,
        *,
        series_index: float | Literal["auto"] | None = None,
    ) -> bool:
        """Write one custom-column value (or clear with ``value=None``).

        Storage follows the column's physical layout, detected by whether the
        ``books_custom_column_N_link`` table exists (the same rule the reader
        uses):
          - Pattern A (link table): text / multi-valued text / enumeration /
            series-typed columns. Values live in ``custom_column_N`` and are
            joined through links; enumerations are validated against
            ``display.enum_values``.
          - Pattern B (direct): int / float / bool / datetime / comments.
        Composite columns are computed, not stored - writing raises.
        Returns True when stored state changed. Non-editable columns raise.
        """
        meta = self._custom_column_meta(label)
        if not meta["editable"]:
            raise ValueError(f"Custom column #{label} is not editable")
        # int() before any f-string SQL: a corrupt store's TEXT id must hit
        # the table names as a number, never as raw SQL text.
        cid = int(meta["id"])
        datatype = str(meta["datatype"]).lower()
        _reject_boolean_numbers(series_index=series_index)
        if (
            datatype == "series"
            and isinstance(value, (list, tuple))
            and len(value) == 1
        ):
            # One value in a sequence is that value (issue #327), so the
            # emptiness guard and the "auto" index see the series name.
            value = value[0]
        if series_index is not None and (
            datatype != "series"
            or not value
            or (isinstance(value, str) and not _normalize_ws(value))
        ):
            raise ValueError("series_index requires a nonempty custom series")
        if datatype == "composite":
            raise ValueError(
                f"#{label} is a composite column; Calibre computes it and it "
                "has no storage to write"
            )
        link_table = f"books_custom_column_{cid}_link"
        value_table = f"custom_column_{cid}"
        has_link = self._table_exists(link_table)
        # Datatype dispatch: only the datatypes Calibre ships may be written,
        # each through its own storage pattern. Unknown datatypes (and known
        # datatypes on the wrong layout) raise rather than being stringified.
        known = _PATTERN_A_DATATYPES if has_link else _PATTERN_B_DATATYPES
        if datatype not in known:
            raise ValueError(
                f"#{label} is a {datatype!r} column on "
                f"{'link-table' if has_link else 'direct'} storage; refusing to "
                "write it (unsupported datatype or datatype/layout mismatch)"
            )
        with self._write_tx():
            self._require_book(book_id)
            changed = False
            if has_link:
                changed = self._write_pattern_a(
                    meta, link_table, value_table, book_id, value
                )
            else:
                changed = self._write_pattern_b(meta, value_table, book_id, value)
            if series_index is not None:
                if series_index == "auto":
                    series_index = self._series_write_index(
                        _normalize_ws(str(value)), exclude_book=book_id, custom_id=cid
                    )
                changed = (
                    self._store_custom_series_index(
                        book_id, label, link_table, series_index
                    )
                    or changed
                )
            if changed:
                self._touch_book(book_id)
            return changed

    def _clear_pattern_a(self, link_table: str, value_table: str, book_id: int) -> None:
        self.conn.execute(f"DELETE FROM {link_table} WHERE book = ?", (book_id,))
        # Value rows are shared across books only via is_multiple joins;
        # single-valued columns can orphan rows once no link references them.
        self._prune_unlinked(value_table, link_table, "value")

    def _resolve_or_create_pattern_a_value(
        self, datatype, link_table, value_table, value
    ) -> int:
        """Reuse an exact value or apply the text-family case-change rule."""
        # The exact probe is explicitly BINARY (issue #255's fixture
        # tightening caught this): a bare ``value = ?`` inherits the
        # v28 column's COLLATE NOCASE, matched case-insensitively, and
        # the re-case arm below became unreachable -- a requested
        # spelling differing only by case silently kept the stored one
        # instead of re-casing the shared row (the change_case contract
        # since 1.28, issue #6). Numeric comparisons ignore collation.
        row = self.conn.execute(
            f"SELECT id, value FROM {value_table} WHERE value = ? COLLATE BINARY",
            (value,),
        ).fetchone()
        if row is None and datatype not in ("enumeration", "rating"):
            row = self.conn.execute(
                f"SELECT id, value FROM {value_table} WHERE value = ? COLLATE NOCASE",
                (value,),
            ).fetchone()
            if row is not None and row["value"] != value:
                self.conn.execute(
                    f"UPDATE {value_table} SET value = ? WHERE id = ?",
                    (value, row["id"]),
                )
                for linked in self.conn.execute(
                    f"SELECT book FROM {link_table} WHERE value = ? ORDER BY book",
                    (row["id"],),
                ).fetchall():
                    self._touch_book(linked["book"])
        if row is not None:
            return row["id"]
        return self.conn.execute(
            f"INSERT INTO {value_table} (value) VALUES (?)", (value,)
        ).lastrowid

    def _pattern_a_values(self, meta, value) -> list[Any]:
        datatype = str(meta["datatype"]).lower()
        is_multiple = bool(meta["is_multiple"])
        if not is_multiple and isinstance(value, (list, tuple)) and len(value) > 1:
            raise ValueError(f"#{meta['label']} accepts only one value")
        if value is None or value == "":
            return []
        if datatype == "enumeration":
            # Upstream routes enum values through the same single_text
            # adapter BEFORE validating (9.16 added the whitespace collapse;
            # the strip is older; 9.17 made it NBSP-preserving), so a
            # double-spaced spelling of a listed value normalizes to the
            # listed spelling, and a whitespace-only value reduces to None,
            # which clears.
            sval = _normalize_ws(str(value))
            if not sval:
                return []
            self._validate_enum(meta, sval)
            new_vals: list[Any] = [sval]
        elif datatype == "rating":
            # Custom ratings share builtin ratings' storage scale (0-10,
            # UNIQUE value rows) but the API takes stars, exactly like
            # set_rating, so one library never carries two conventions.
            # 0 stars means unrated: Calibre purges 0-rating rows.
            _reject_boolean_numbers(
                value=value, message=f"#{meta['label']} does not accept bool values"
            )
            stars = float(value)
            if not 0 <= stars <= 5:
                raise ValueError(f"Rating must be within 0-5 stars, got {stars:g}")
            internal = round(stars * 2)
            if internal == 0:
                return []
            new_vals = [internal]
        elif is_multiple or isinstance(value, (list, tuple)):
            # Each item normalizes like upstream's multiple_text adapter
            # (strip the ends, collapse breaking whitespace, preserve the
            # non-breaking spaces; mirrored since 1.26.2, NBSP-preserving
            # since 1.28.1 after upstream's fix landed in 9.17), and items
            # dedupe case-insensitively keeping the first spelling (upstream
            # many_many's uniq(vals, kmap) -- so ["ya", "YA"] stores one
            # "ya" row instead of fighting over the re-case).
            items: list[str] = []
            lowered: set[str] = set()
            if isinstance(value, (list, tuple)):
                for v in value:
                    if v is None:
                        # A None entry is skipped, never stringified into
                        # the literal 'None'.
                        continue
                    s = _normalize_ws(str(v))
                    if s and s.lower() not in lowered:
                        items.append(s)
                        lowered.add(s.lower())
            else:
                # A bare string is ONE value for ordinary multi-text columns
                # (so "Last, First" survives as one value); author-like
                # columns (`display.is_names`) use `&` as their UI separator
                # (upstream multiple_text sep='&'), keeping commas intact.
                is_names = datatype == "text" and bool(
                    (meta.get("display") or {}).get("is_names")
                )
                raw_parts = str(value).split("&") if is_names else [str(value)]
                for part in raw_parts:
                    s = _normalize_ws(part)
                    if s and s.lower() not in lowered:
                        items.append(s)
                        lowered.add(s.lower())
            new_vals = [x for x in items if x]
        else:  # text (single-valued) and series: one text value
            # Upstream's single_text adapter (9.16's collapse, 9.17's
            # NBSP preservation) collapses breaking whitespace runs and
            # reduces a whitespace-only value to None, which clears.
            collapsed = _normalize_ws(str(value))
            if not collapsed:
                return []
            new_vals = [collapsed]
        return new_vals

    def _write_pattern_a(self, meta, link_table, value_table, book_id, value) -> bool:
        old_rows = [
            r["v"]
            for r in self.conn.execute(
                f"SELECT c.value AS v FROM {link_table} l "
                f"JOIN {value_table} c ON c.id = l.value WHERE l.book = ? "
                f"ORDER BY l.rowid",
                (book_id,),
            ).fetchall()
        ]
        datatype = str(meta["datatype"]).lower()
        new_vals = self._pattern_a_values(meta, value)
        if new_vals == old_rows:
            return False
        if (
            datatype == "series"
            and len(old_rows) == len(new_vals) == 1
            and old_rows[0].lower() == new_vals[0].lower()
        ):
            # Re-casing preserves the index. A different series takes the
            # normal clear-and-insert path below and starts with index 1.0.
            own = self.conn.execute(
                f"SELECT value FROM {link_table} WHERE book = ?", (book_id,)
            ).fetchone()[0]
            target = self.conn.execute(
                f"SELECT id FROM {value_table} WHERE value = ? COLLATE NOCASE",
                (new_vals[0],),
            ).fetchone()
            if target is not None and target["id"] != own:
                # SQLite NOCASE is ASCII-only. A separate non-ASCII case
                # variant can already exist as a distinct value row.
                target_id = self._resolve_or_create_pattern_a_value(
                    datatype, link_table, value_table, new_vals[0]
                )
                self.conn.execute(
                    f"UPDATE {link_table} SET value = ? WHERE book = ?",
                    (target_id, book_id),
                )
                self._prune_unlinked(value_table, link_table, "value", own)
            else:
                self.conn.execute(
                    f"UPDATE {value_table} SET value = ? WHERE id = ?",
                    (new_vals[0], own),
                )
                for linked in self.conn.execute(
                    f"SELECT book FROM {link_table} WHERE value = ?", (own,)
                ).fetchall():
                    if linked["book"] != book_id:
                        self._touch_book(linked["book"])
            return True
        self._clear_pattern_a(link_table, value_table, book_id)
        if not new_vals:
            return True
        link_cols = {
            r[1] for r in self.conn.execute(f"PRAGMA table_info({link_table})")
        }
        for val in new_vals:
            vid = self._resolve_or_create_pattern_a_value(
                datatype, link_table, value_table, val
            )
            if datatype == "series" and "extra" in link_cols:
                # Upstream seeds a fresh series assignment's index at
                # 1.0 (db/write.py:365-368); leaving extra NULL made the
                # #label_index location permanently unreadable.
                self.conn.execute(
                    f"INSERT INTO {link_table} (book, value, extra) VALUES (?, ?, 1.0)",
                    (book_id, vid),
                )
            else:
                self.conn.execute(
                    f"INSERT INTO {link_table} (book, value) VALUES (?, ?)",
                    (book_id, vid),
                )
        return True

    @staticmethod
    def _pattern_b_value(meta, value) -> Any:
        datatype = str(meta["datatype"]).lower()
        stored: Any
        if value is None or value == "":
            stored = None
        elif datatype == "bool":
            if isinstance(value, str):
                # The engine's own tristate vocabulary (cquarry.search
                # BOOL_TRUE_WORDS/BOOL_FALSE_WORDS): a word search reads as
                # true/false must not raise here.
                low = value.strip().lower()
                if low in BOOL_TRUE_WORDS:
                    stored = 1
                elif low in BOOL_FALSE_WORDS:
                    stored = 0
                else:
                    raise ValueError(f"{value!r} is not a boolean for #{meta['label']}")
            else:
                stored = 1 if value else 0
        elif datatype == "int":
            _reject_boolean_numbers(
                value=value, message=f"#{meta['label']} does not accept bool values"
            )
            stored = int(value)
        elif datatype == "float":
            _reject_boolean_numbers(
                value=value, message=f"#{meta['label']} does not accept bool values"
            )
            stored = float(value)
            # Non-finite floats cannot round-trip: SQLite stores them
            # but the OPF sidecar's JSON gains invalid Infinity (issue
            # #250; isfinite subsumes the old NaN-only refusal).
            if not math.isfinite(stored):
                raise ValueError(f"#{meta['label']} does not accept non-finite floats")
        elif datatype == "datetime":
            # The set_pubdate convention: ISO text in UTC, never a naive
            # str() without the offset (Calibre reads these as timestamps).
            stored = _normalize_pubdate(value)
        elif datatype == "comments":
            stored = str(value)
        else:  # unreachable: set_custom_column's dispatch gate raised first
            raise ValueError(
                f"#{meta['label']}: {datatype!r} is not writable on direct storage"
            )
        return stored

    def _write_pattern_b(self, meta, value_table, book_id, value) -> bool:
        stored = self._pattern_b_value(meta, value)
        old = self.conn.execute(
            f"SELECT value FROM {value_table} WHERE book = ?", (book_id,)
        ).fetchone()
        if stored is None:
            if old is None or old["value"] is None:
                return False
            self.conn.execute(f"DELETE FROM {value_table} WHERE book = ?", (book_id,))
            return True
        if old is not None and old["value"] == stored:
            return False
        if old is None:
            self.conn.execute(
                f"INSERT INTO {value_table} (book, value) VALUES (?, ?)",
                (book_id, stored),
            )
        else:
            self.conn.execute(
                f"UPDATE {value_table} SET value = ? WHERE book = ?",
                (stored, book_id),
            )
        return True

    def add_custom_column_values(
        self,
        book_id: int,
        label: str,
        values: list[str] | tuple[str, ...] | str,
        *,
        split: bool = False,
    ) -> int:
        """Append values to a multi-valued custom column. Returns how many
        links were added.

        ``set_custom_column`` is replace-only, so adding a second audience
        beside an existing one took a read-modify-replace dance. This
        appends: values already on the book are deduped away (the link
        table is ``UNIQUE(book, value)``), duplicates within ``values``
        collapse, only genuinely new ones insert, and the returned count is
        honest. Values are normalized exactly like ``set_custom_column``'s
        multi branch (per-item whitespace collapse, since 1.26.2). A no-op
        append does not bump ``last_modified`` or queue anything.

        Only ``is_multiple`` Pattern-A (link-table) columns qualify; a
        single-valued column has one value to replace, so it raises with a
        pointer to ``set_custom_column``. A bare string is rejected rather
        than comma-split: for an append, ``"Rin, Brandon"`` naming one
        value or two is the caller's knowledge, not the API's guess.
        """
        meta = self._custom_column_meta(label)
        if not meta["editable"]:
            raise ValueError(f"Custom column #{label} is not editable")
        if str(meta["datatype"]).lower() == "composite":
            raise ValueError(
                f"#{label} is a composite column; Calibre computes it and it "
                "has no storage to write"
            )
        if not meta["is_multiple"]:
            raise ValueError(
                f"#{label} is not multi-valued; add_custom_column_values "
                "appends, and a single-valued column only has a value to "
                "replace (set_custom_column)"
            )
        datatype = str(meta["datatype"]).lower()
        if datatype not in _PATTERN_A_DATATYPES:
            raise ValueError(
                f"#{label}: {datatype!r} columns are not append targets; use "
                "set_custom_column"
            )
        if split and isinstance(values, str):
            separator = "&" if (meta.get("display") or {}).get("is_names") else ","
            values = values.split(separator)
        if isinstance(values, str) or not isinstance(values, (list, tuple)):
            raise TypeError(
                "values must be a list of strings; a bare string is "
                "ambiguous for an append (one value or comma-joined?) and "
                "is rejected"
            )
        items: list[str] = []
        lowered: set[str] = set()
        for v in values:
            if v is None:
                # A None entry is skipped, never stringified into 'None'.
                continue
            # Same per-item normalization as set_custom_column's multi
            # branch (upstream multiple_text, NBSP-preserving since 9.17),
            # so both verbs store rows that agree.
            s = _normalize_ws(str(v))
            if not s:
                continue
            if datatype == "enumeration":
                self._validate_enum(meta, s)
            # Case-insensitive within-call dedupe, first spelling wins
            # (upstream many_many's uniq(vals, kmap); the exact-spelling
            # form predates 1.28).
            if s not in items and s.lower() not in lowered:
                items.append(s)
                lowered.add(s.lower())
        cid = int(meta["id"])  # f-string SQL below; never interpolate raw ids
        link_table = f"books_custom_column_{cid}_link"
        value_table = f"custom_column_{cid}"
        if not self._table_exists(link_table):
            raise ValueError(
                f"#{label} has no link table (direct storage); use set_custom_column"
            )
        with self._write_tx():
            self._require_book(book_id)
            existing = {
                r["v"]: r["vid"]
                for r in self.conn.execute(
                    f"SELECT c.value AS v, c.id AS vid FROM {link_table} l "
                    f"JOIN {value_table} c ON c.id = l.value WHERE l.book = ?",
                    (book_id,),
                ).fetchall()
            }
            existing_ids = set(existing.values())
            added = 0
            for val in items:
                vid = self._resolve_or_create_pattern_a_value(
                    datatype, link_table, value_table, val
                )
                if vid in existing_ids:
                    continue
                self.conn.execute(
                    f"INSERT INTO {link_table} (book, value) VALUES (?, ?)",
                    (book_id, vid),
                )
                existing_ids.add(vid)
                added += 1
            if added:
                self._touch_book(book_id)
            return added

    def set_custom_series_index(
        self, book_id: int, label: str, index: float | None
    ) -> bool:
        """Set one custom series column's index for a book (upstream
        ``custom_series_index``): updates the link row's ``extra`` float
        in place, the value row untouched.

        The book must already belong to the series column's named series
        (``set_custom_column`` assigns one); ``None`` writes the schema's
        no-index value 1.0, exactly like the builtin ``set_series_index``'s
        clear semantics. ``label`` addresses the column as in
        ``set_custom_column``. Returns True when the extra changed, False
        on an equal value; unknown books/columns, a non-series column, or
        a book with no series in the column raise ValueError.
        """
        with self._write_tx():
            self._require_book(book_id)
            meta = self._custom_column_meta(label)
            if str(meta["datatype"]).lower() != "series":
                raise ValueError(f"{label!r} is not a series column")
            cid = int(meta["id"])
            link_table = f"books_custom_column_{cid}_link"
            if self._store_custom_series_index(book_id, label, link_table, index):
                self._touch_book(book_id)
                return True
            return False

    def _store_custom_series_index(
        self, book_id: int, label: str, link_table: str, index: float | None
    ) -> bool:
        _reject_boolean_numbers(index=index)
        row = self.conn.execute(
            f"SELECT value, extra FROM {link_table} WHERE book = ?",
            (book_id,),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"Book {book_id} has no series in {label!r} "
                "(set_custom_column assigns one first)"
            )
        new = round(float(index), 2) if index is not None else 1.0
        if not math.isfinite(new):
            raise ValueError("Series index must be finite")
        if row["extra"] is not None and float(row["extra"]) == new:
            return False
        self.conn.execute(
            f"UPDATE {link_table} SET extra = ? WHERE book = ? AND value = ?",
            (new, book_id, row["value"]),
        )
        return True

    # Upstream library/custom_columns.py CUSTOM_DATA_TYPES; the storage
    # mapping is create_custom_column's (backend.py:1384).
    _CUSTOM_DATA_TYPES = frozenset(
        {
            "rating",
            "text",
            "comments",
            "datetime",
            "int",
            "float",
            "bool",
            "series",
            "composite",
            "enumeration",
        }
    )

    # Datatypes stored directly (Pattern B); the rest are normalized
    # (Pattern A: value table + link table).
    _CUSTOM_DIRECT_TYPES = frozenset(
        {"datetime", "comments", "int", "bool", "float", "composite"}
    )

    _CUSTOM_DDL_TYPES = {
        "rating": "INT",
        "int": "INT",
        "text": "TEXT",
        "comments": "TEXT",
        "series": "TEXT",
        "composite": "TEXT",
        "enumeration": "TEXT",
        "float": "REAL",
        "datetime": "timestamp",
        "bool": "BOOL",
    }

    def create_custom_column(
        self,
        label: str,
        name: str,
        datatype: str,
        *,
        is_multiple: bool = False,
        editable: bool = True,
        display: dict[str, Any] | None = None,
    ) -> int:
        """Create a custom column and return its column number.

        Mirrors upstream's ``create_custom_column`` (backend.py:1384)
        DDL-for-DDL: the ``custom_columns`` row, the storage tables (value
        table + link table for the normalized datatypes
        text/enumeration/series/rating; a direct table for
        int/float/bool/datetime/comments/composite), the fkc guard
        triggers, the series ``extra`` index column, and the
        ``tag_browser_*`` views (including the ``filtered_`` one, whose
        ``books_list_filter()`` only evaluates inside Calibre -- views are
        lazy, so creating it is safe and keeps the schema faithful).
        Label rules are upstream's: lowercase letters/digits/underscores,
        starting with a letter, and since 2.11.0 (issue #146) a label
        ending in ``_index`` is refused outright, exactly like Calibre
        9.21's ``create_custom_column`` (4bad6a3151) and calibredb: such
        names are reserved for a series column's ``#<label>_index`` index
        location, and a column under one can leave a library unable to
        reopen (upstream's Launchpad #2191836). Pre-existing such columns
        still read; only creation is refused. ``is_multiple`` only applies
        to text (and
        composite). Also sets Calibre's
        ``update_all_last_mod_dates_on_start`` pref, exactly like upstream,
        so the next Calibre start refreshes every book's metadata. Once
        created, the standard write/read surface
        (:meth:`set_custom_column`, :meth:`load_custom_column
        <cquarry.db.CalibreDB.load_custom_column>`, the ``#label`` search
        locations) picks the column up automatically; a long-lived
        :class:`cquarry.db.CalibreDB` reader must ``refresh()`` to see it.
        """
        label = (label or "").strip()
        if not label:
            raise ValueError("No label was provided")
        if (
            re.match(r"^\w*$", label) is None
            or not label[0].isalpha()
            or label.lower() != label
        ):
            raise ValueError(
                "The label must contain only lower case letters, digits "
                "and underscores, and start with a letter"
            )
        if label.endswith("_index"):
            # Upstream 9.21's guard (4bad6a3151), word for word: the
            # suffix is reserved for a series column's index location.
            raise ValueError(
                "The label must not end with _index, as such names are "
                "reserved for the index of a series column"
            )
        datatype = (datatype or "").strip().lower()
        if datatype not in self._CUSTOM_DATA_TYPES:
            raise ValueError(f"{datatype!r} is not a supported data type")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Custom column name must not be empty")
        display = display if display is not None else {}
        if not isinstance(display, dict):
            raise TypeError("Custom column display must be a dict")
        if self.conn.execute(
            "SELECT 1 FROM custom_columns WHERE label = ?", (label,)
        ).fetchone():
            raise ValueError(f"A custom column with label {label!r} already exists")
        required = {"editable", "display", "normalized"}
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(custom_columns)")}
        if not required.issubset(cols):
            raise ValueError(
                "The custom_columns table predates the editable/display/"
                "normalized columns; column creation needs a modern schema"
            )
        normalized = datatype not in self._CUSTOM_DIRECT_TYPES
        is_multiple = bool(is_multiple) and datatype in ("text", "composite")
        with self.batch():
            # The column number must not collide with storage tables that
            # still exist for a flag-deleted column (Calibre purges those
            # tables at its next startup, so a fresh id can otherwise land
            # on a live table). One past the highest row id AND table
            # number is always free -- a deliberate, documented deviation
            # from upstream's bare lastrowid.
            num = self.conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM custom_columns"
            ).fetchone()[0]
            for (tbl,) in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND "
                "(name LIKE 'custom_column_%' OR name LIKE 'books_custom_column_%')"
            ):
                m = re.search(r"(\d+)(?:_link)?$", tbl)
                if m:
                    num = max(num, int(m.group(1)))
            num += 1
            self.conn.execute(
                "INSERT INTO custom_columns"
                "(id,label,name,datatype,is_multiple,editable,display,normalized)"
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    num,
                    label,
                    name,
                    datatype,
                    int(is_multiple),
                    int(editable),
                    json.dumps(display),
                    int(normalized),
                ),
            )
            table, lt = f"custom_column_{num}", f"books_custom_column_{num}_link"
            dt = self._CUSTOM_DDL_TYPES[datatype]
            collate = "COLLATE NOCASE" if dt == "TEXT" else ""
            # One statement per execute(): executescript() would COMMIT
            # the open batch transaction (Python's legacy transaction
            # control), breaking the pass's atomicity.
            stmts: list[str] = []
            if normalized:
                extra = "extra REAL," if datatype == "series" else ""
                stmts.append(f"""
                    CREATE TABLE {table}(
                        id    INTEGER PRIMARY KEY AUTOINCREMENT,
                        value {dt} NOT NULL {collate},
                        link TEXT NOT NULL DEFAULT "",
                        UNIQUE(value));""")
                stmts.append(f"CREATE INDEX {table}_idx ON {table} (value {collate});")
                stmts.append(f"""
                    CREATE TABLE {lt}(
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        book INTEGER NOT NULL,
                        value INTEGER NOT NULL,
                        {extra}
                        UNIQUE(book, value));""")
                stmts.append(f"CREATE INDEX {lt}_aidx ON {lt} (value);")
                stmts.append(f"CREATE INDEX {lt}_bidx ON {lt} (book);")
                stmts.append(f"""
                    CREATE TRIGGER fkc_update_{lt}_a
                            BEFORE UPDATE OF book ON {lt}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from books WHERE id=NEW.book) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: book not in books')
                                END;
                            END;""")
                # Upstream writes `BEFORE UPDATE OF author` here -- a column
                # this link table does not have -- so that guard can never
                # fire; the value column is what is actually being guarded.
                stmts.append(f"""
                    CREATE TRIGGER fkc_update_{lt}_b
                            BEFORE UPDATE OF value ON {lt}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from {table} WHERE id=NEW.value) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: value not in {table}')
                                END;
                            END;""")
                stmts.append(f"""
                    CREATE TRIGGER fkc_insert_{lt}
                            BEFORE INSERT ON {lt}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from books WHERE id=NEW.book) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: book not in books')
                                    WHEN (SELECT id from {table} WHERE id=NEW.value) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: value not in {table}')
                                END;
                            END;""")
                stmts.append(f"""
                    CREATE TRIGGER fkc_delete_{lt}
                            AFTER DELETE ON {table}
                            BEGIN
                                DELETE FROM {lt} WHERE value=OLD.id;
                            END;""")
                stmts.append(f"""
                    CREATE VIEW tag_browser_{table} AS SELECT
                        id,
                        value,
                        (SELECT COUNT(id) FROM {lt} WHERE value={table}.id) count,
                        (SELECT AVG(r.rating)
                         FROM {lt},
                              books_ratings_link as bl,
                              ratings as r
                         WHERE {lt}.value={table}.id and bl.book={lt}.book and
                               r.id = bl.rating and r.rating <> 0) avg_rating,
                        value AS sort
                    FROM {table};""")
                stmts.append(f"""
                    CREATE VIEW tag_browser_filtered_{table} AS SELECT
                        id,
                        value,
                        (SELECT COUNT({lt}.id) FROM {lt} WHERE value={table}.id AND
                        books_list_filter(book)) count,
                        (SELECT AVG(r.rating)
                         FROM {lt},
                              books_ratings_link as bl,
                              ratings as r
                         WHERE {lt}.value={table}.id AND bl.book={lt}.book AND
                               r.id = bl.rating and r.rating <> 0 AND
                               books_list_filter(bl.book)) avg_rating,
                        value AS sort
                    FROM {table};""")
            else:
                stmts.append(f"""
                    CREATE TABLE {table}(
                        id    INTEGER PRIMARY KEY AUTOINCREMENT,
                        book  INTEGER,
                        value {dt} NOT NULL {collate},
                        UNIQUE(book));""")
                stmts.append(f"CREATE INDEX {table}_idx ON {table} (book);")
                stmts.append(f"""
                    CREATE TRIGGER fkc_insert_{table}
                            BEFORE INSERT ON {table}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from books WHERE id=NEW.book) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: book not in books')
                                END;
                            END;""")
                stmts.append(f"""
                    CREATE TRIGGER fkc_update_{table}
                            BEFORE UPDATE OF book ON {table}
                            BEGIN
                                SELECT CASE
                                    WHEN (SELECT id from books WHERE id=NEW.book) IS NULL
                                    THEN RAISE(ABORT, 'Foreign key violation: book not in books')
                                END;
                            END;""")
            for statement in stmts:
                self.conn.execute(statement)
            # Upstream sets this pref so the next Calibre start refreshes
            # every book's last_modified (new column = new metadata shape).
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("update_all_last_mod_dates_on_start", "true"),
            )
        # The DDL invalidated the sqlite_master cache (1.31.0).
        self._table_cache.clear()
        return num

    def delete_custom_column(self, label: str) -> bool:
        """Flag a custom column for deletion (returns True when flagged).

        Upstream's ``delete_custom_column`` does NOT drop the storage: it
        sets ``mark_for_delete=1`` on the ``custom_columns`` row, and the
        physical purge (value tables, link tables, the row itself) happens
        at Calibre's next startup. cquarry keeps that contract -- nothing
        is dropped here -- and, faithful to the reader, the flagged column
        stays listed and functional until Calibre's purge. Raises
        ValueError for an unknown label, and on schemas predating the
        ``mark_for_delete`` column (deletion needs a modern schema).
        """
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(custom_columns)")}
        if "mark_for_delete" not in cols:
            # Checked first: resolving the column on such a schema would
            # fail confusingly on its missing modern columns anyway.
            raise ValueError(
                "The custom_columns table predates mark_for_delete; "
                "column deletion needs a modern schema"
            )
        row = self._custom_column_meta(label)
        with self._write_tx():
            self.conn.execute(
                "UPDATE custom_columns SET mark_for_delete = 1 WHERE id = ?",
                (row["id"],),
            )
            return True

    def set_custom_column_metadata(
        self,
        label: str,
        *,
        name: str | None = None,
        editable: bool | None = None,
        display: dict[str, Any] | None = None,
    ) -> bool:
        """Modify an existing custom column's name, editable flag, or
        display JSON (upstream ``set_custom_column_metadata``,
        backend.py:1407). Returns True when stored state changed.

        This is the verb that populates an enumeration's value list without
        Calibre open: ``display={"enum_values": ["A", "B"]}`` and
        :meth:`set_custom_column` accepts those values from here on. The
        display dict REPLACES the stored payload wholesale, exactly like
        upstream; ``None`` leaves a field untouched, and an honest no-op
        (all-None or equal values) returns False without touching the
        database.

        There is deliberately no datatype parameter: a column's type is
        baked into its storage layout, and changing it would strand every
        stored value, so type changes are refused by omission (schema
        compatibility is a hard rule; Calibre's own UI refuses them too).
        Label changes are not offered either: the label IS the ``#label``
        search token. Upstream pairs a rename with changes to the notes
        sidecar, whose writes are managed by ``cquarry.writenotes``.

        A change also sets Calibre's
        ``update_all_last_mod_dates_on_start`` preference, exactly like
        upstream's wrapper, so the next Calibre start refreshes every book's
        ``last_modified`` for the new metadata shape. Column metadata is not
        book state, so nothing is queued in ``metadata_dirtied``.
        """
        meta = self._custom_column_meta(label)
        if name is None and editable is None and display is None:
            return False
        updates: dict[str, Any] = {}
        if name is not None:
            clean = name.strip()
            if not clean:
                raise ValueError("Custom column name must not be empty")
            if clean != meta["name"]:
                updates["name"] = clean
        if editable is not None:
            flag = 1 if editable else 0
            if flag != int(bool(meta["editable"])):
                updates["editable"] = flag
        if display is not None:
            if not isinstance(display, dict):
                raise TypeError(
                    "display must be a dict (the decoded display payload), "
                    f"got {type(display).__name__}"
                )
            if display != meta["display"]:
                updates["display"] = json.dumps(display)
        if not updates:
            return False
        with self._write_tx():
            sets = ", ".join(f"{column} = ?" for column in updates)
            self.conn.execute(
                f"UPDATE custom_columns SET {sets} WHERE id = ?",
                (*updates.values(), meta["id"]),
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("update_all_last_mod_dates_on_start", "true"),
            )
            return True
