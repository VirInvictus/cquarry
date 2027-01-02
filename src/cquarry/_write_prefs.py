"""Typed preferences, saved searches, blob writers, and annotation FTS reindex mixin."""

from __future__ import annotations

import io
import json
import math
import os
import sqlite3
import time
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from cquarry._atomic_files import _atomic_output
from cquarry._db_search_provider import (
    _canonical_pref_name,
    _custom_locations_from_columns,
    _decode_calibre_json,
    _hierarchy_separators,
)
from cquarry._write_tx import _reject_boolean_numbers
from cquarry.helpers import _read_preferences_map
from cquarry.search import (
    SearchEngine,
)
from cquarry.virtual_libraries import (
    VirtualLibraryDefinitions,
    VirtualLibraryLayout,
    VirtualLibraryPlan,
    _apply_on_writer,
    _plan_on_writer,
)


def _read_preference_value(
    conn: sqlite3.Connection,
    key: str,
    *,
    mode: Literal["decoded", "raw", "edit", "stored", "plain"] = "decoded",
    fallback: Any = None,
) -> tuple[bool, Any]:
    """Return presence and value from the active transaction.

    Raw and edit reads retain undecodable values. Edits also keep tagged
    objects as JSON so untouched entries can be written back losslessly.
    Stored reads compare the original text with set_preference's payload.
    Plain reads use standard JSON decoding, including legacy BLOB values.
    The fallback applies to missing keys and undecodable plain values.
    """
    row = conn.execute("SELECT val FROM preferences WHERE key = ?", (key,)).fetchone()
    if row is None:
        return False, fallback
    raw = row[0]
    if mode == "plain":
        try:
            return True, json.loads(raw)
        except ValueError, TypeError:
            return True, fallback
    if mode == "stored":
        return True, raw
    if isinstance(raw, str) and raw.strip():
        try:
            hook = None if mode == "edit" else _decode_calibre_json
            return True, json.loads(raw, object_hook=hook)
        except json.JSONDecodeError:
            pass
    return True, raw if mode in ("raw", "edit") else None


class _WriteValidationProvider:
    """In-transaction MetadataProvider for static search-expression validation.

    Reads ``custom_columns`` and ``preferences`` directly from the active write
    connection (with optional candidate overrides for ``virtual_libraries`` or
    ``saved_searches``) without opening a second connection or hydrating books.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        vls_override: dict[str, str] | None = None,
        ss_override: dict[str, str] | None = None,
    ) -> None:
        self._conn = conn
        self._vls_override = vls_override
        self._ss_override = ss_override

    def _pref(self, key: str) -> Any:
        try:
            _, value = _read_preference_value(self._conn, key)
        except sqlite3.OperationalError:
            return None
        return value

    def _pref_dict(self, key: str) -> dict[str, Any]:
        decoded = self._pref(key)
        return decoded if isinstance(decoded, dict) else {}

    def hierarchy_separators(self) -> dict[str, str]:
        return _hierarchy_separators(
            self._pref("categories_using_hierarchy"),
            self._pref("categories_hierarchy_separators"),
        )

    def all_ids(self) -> set[int]:
        return set()

    def field(self, book_id: int, location: str) -> Any:
        return None

    def vl_expression(self, name: str) -> str | None:
        entries = (
            self._vls_override
            if self._vls_override is not None
            else self._pref_dict("virtual_libraries")
        )
        key = _canonical_pref_name(name, entries)
        return entries[key] if key is not None else None

    def saved_search(self, name: str) -> str | None:
        entries = (
            self._ss_override
            if self._ss_override is not None
            else self._pref_dict("saved_searches")
        )
        key = _canonical_pref_name(name, entries)
        return entries[key] if key is not None else None

    def custom_locations(self) -> dict[str, str]:
        # The writer's own in-transaction schema read (uncommitted
        # create_custom_column definitions must be visible here), through
        # the ONE shared translation (#210).
        try:
            rows = self._conn.execute(
                "SELECT label, datatype, is_multiple FROM custom_columns"
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        by_label = {str(r[0]).lower(): (r[1], bool(r[2])) for r in rows}
        return _custom_locations_from_columns(by_label)

    def grouped_search_terms(self) -> dict[str, list[str]]:
        return self._pref_dict("grouped_search_terms")

    def user_categories(self) -> dict[str, list[Any]]:
        return self._pref_dict("user_categories")


def _unframe_conversion_blob(blob: bytes) -> bytes:
    """Strip upstream's protocol-2 BINSTRING frame from a stored
    conversion-options blob (b'\x80\x02T' + 4-byte LE length + payload +
    b'.'), returning the inner payload. A blob that does not carry a
    self-consistent frame returns verbatim -- pre-1.26 cquarry rows and
    hand-written payloads are stored raw."""
    if (
        len(blob) > 8
        and blob[:3] == b"\x80\x02T"
        and blob[-1:] == b"."
        and int.from_bytes(blob[3:7], "little") == len(blob) - 8
    ):
        return blob[7:-1]
    return blob


class _PrefsMixin:
    def reindex_annotations(self, book_ids: list[int] | None = None) -> int:
        """Rebuild the external-content annotation search indexes.

        ``book_ids=None`` rebuilds both indexes library-wide (SQLite's
        table-level ``'rebuild'``) and returns the library-wide annotation
        count. ``book_ids`` scopes the rebuild itself since 2.17.0 (issue
        #160): each in-scope annotation is deleted and reinserted through
        its stored text when the index already carries it, reinserted
        directly when the index is missing it, and out-of-scope books are
        left untouched. Presence is read from the ``*_docsize`` shadows,
        one FTS5 row per indexed rowid; a schema without them
        (``columnsize=0``, which neither Calibre nor cquarry produces) has
        no presence oracle, so the call degrades to the honest
        library-wide rebuild. Out-of-band drift between stored text and
        indexed tokens (raw SQL surgery; every sanctioned write path goes
        through the sync triggers) still needs ``None``. An empty list
        skips the rebuild and returns 0. Raises ``ValueError`` if either
        index is missing.
        """
        tables = ("annotations_fts", "annotations_fts_stemmed")
        if not all(self._table_exists(table) for table in tables):
            raise ValueError("Schema is missing annotations_fts tables")
        ids = None
        if book_ids is not None:
            requested = list(book_ids)
            for book_id in requested:
                _reject_boolean_numbers(book_id=book_id)
            ids = {int(book_id) for book_id in requested}
        if ids is not None and not ids:
            return 0
        with self._write_tx():
            if ids is None:
                for table in tables:
                    self.conn.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
                return self.conn.execute("SELECT COUNT(*) FROM annotations").fetchone()[
                    0
                ]
            rows = [
                (row[0], row[1])
                for row in self.conn.execute(
                    "SELECT id, searchable_text FROM annotations "
                    "WHERE book IN (SELECT value FROM json_each(?)) ORDER BY id",
                    (json.dumps(sorted(ids)),),
                ).fetchall()
            ]
            if not rows:
                return 0
            scope_json = json.dumps([row_id for row_id, _ in rows])
            for table in tables:
                docsize = f"{table}_docsize"
                if not self._table_exists(docsize):
                    # No presence oracle without the docsize shadow, and
                    # reinserting an already-indexed row corrupts the
                    # index: degrade to the library-wide rebuild.
                    self.conn.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
                    continue
                indexed = {
                    row[0]
                    for row in self.conn.execute(
                        f"SELECT rowid FROM {docsize} "
                        "WHERE rowid IN (SELECT value FROM json_each(?))",
                        (scope_json,),
                    )
                }
                stale = [row for row in rows if row[0] in indexed]
                if stale:
                    self.conn.executemany(
                        f"INSERT INTO {table}({table}, rowid, searchable_text) "
                        "VALUES('delete', ?, ?)",
                        stale,
                    )
                self.conn.executemany(
                    f"INSERT INTO {table}(rowid, searchable_text) VALUES (?, ?)", rows
                )
            return len(rows)

    def write_metadata_db_prefs_backup(self) -> str:
        """Write ``metadata_db_prefs_backup.json`` beside metadata.db
        (issue #35, upstream ``write_serialized``): the whole preferences
        table JSON-encoded, ``set``/``datetime``/``bytearray`` values
        tagged with their ``__class__`` so Calibre's own
        ``read_serialized`` revives them. Returns the path. Calibre
        rewrites this on every GUI close, so a cquarry-written copy is a
        snapshot, not an authority.
        """
        self._require_live_writer()
        prefs = _read_preferences_map(self.conn)
        path = os.path.join(
            os.path.dirname(self.db_path), "metadata_db_prefs_backup.json"
        )

        with (
            _atomic_output(path, preserve_mode=True) as payload,
            open(payload, "w", encoding="utf-8") as f,
        ):
            json.dump(prefs, f, indent=2)
        return path

    def set_plugin_data(self, book_id: int, name: str, val: Any | None) -> bool:
        """Upsert one ``books_plugin_data`` row (upstream
        ``add_custom_book_data``, per book); ``None`` deletes the row.

        The row is the (book, name, val) UNIQUE pair the read side's
        :meth:`CalibreDB.get_plugin_data` surfaces. Serialization: every
        payload goes through ``json.dumps(val, default=str)`` (since 1.26.0;
        upstream's reader json.loads with a revive hook, so a verbatim plain
        string is unreadable to it -- the 1.25 str-verbatim shortcut is
        gone). Returns True when a row was written or deleted, False when a
        delete found nothing. Raises ValueError for an empty name, an
        unknown book, or a schema predating the table.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("Plugin-data name must not be empty")
        with self._write_tx():
            self._require_book(book_id)
            self._require_table("books_plugin_data")
            if val is None:
                before = self.conn.total_changes
                self.conn.execute(
                    "DELETE FROM books_plugin_data WHERE book = ? AND name = ?",
                    (book_id, name),
                )
                return self.conn.total_changes > before
            # Upstream add_custom_data json.dumps EVERY value (its reader
            # json.loads with a revive hook), so a verbatim plain string is
            # unreadable to Calibre -- the 1.25 str-verbatim shortcut is
            # gone; payloads serialize exactly like upstream's writer.
            payload = json.dumps(val, default=str)
            self.conn.execute(
                "INSERT OR REPLACE INTO books_plugin_data (book, name, val) "
                "VALUES (?, ?, ?)",
                (book_id, name, payload),
            )
            return True

    def conversion_options_payload(self, book_id: int, fmt: str = "PIPE"):
        """Decode one conversion-options blob (issue #35).

        A restricted unpickler permits the set types used by protocol-2
        recipes. Text in older BINSTRING frames is decoded as UTF-8.
        Returns the decoded payload or None when absent or undecodable.
        The default format is Calibre's ``PIPE``.

        Read-side callers should go through the write module's
        :class:`WritableCalibreDB` -- the decode is deliberately not on
        :class:`CalibreDB` so the read-only class keeps zero pickle
        machinery.
        """
        fmt = (fmt or "").strip().upper()
        if not self._table_exists("conversion_options"):
            return None
        row = self.conn.execute(
            "SELECT data FROM conversion_options WHERE book = ? AND format = ?",
            (book_id, fmt),
        ).fetchone()
        if row is None:
            return None
        import pickle as _pickle

        class _RestrictedUnpickler(_pickle.Unpickler):
            def find_class(self, module, name):
                if module in ("builtins", "__builtin__"):
                    if name == "set":
                        return set
                    if name == "frozenset":
                        return frozenset
                raise _pickle.UnpicklingError(
                    f"Forbidden global {module}.{name} in conversion-options "
                    "payload (restricted unpickler)"
                )

        try:
            return _RestrictedUnpickler(io.BytesIO(row[0]), encoding="utf-8").load()
        except Exception:
            return None

    def set_conversion_options(
        self,
        book_id: int,
        data: str | bytes | None,
        *,
        fmt: str = "PIPE",
    ) -> bool:
        """Upsert one ``conversion_options`` blob (upstream
        ``set_conversion_options``); ``None`` deletes the row.

        The ``(format, book)`` UNIQUE pair behind the read side's
        :meth:`CalibreDB.get_conversion_profiles`; ``fmt`` defaults to
        Calibre's ``PIPE`` profile. Passthrough by recorded scope: bytes
        store verbatim, ``str`` encodes UTF-8 -- upstream pickles its
        recipe payloads in-process, and reproducing that serialization for
        callers is this blob's boundary (hand it the bytes you want
        stored). Returns True when a row was written or deleted, False
        when a delete found nothing; unknown books and schemas predating
        the table raise ValueError.
        """
        with self._write_tx():
            self._require_book(book_id)
            self._require_table("conversion_options")
            fmt = (fmt or "").strip().upper()
            if not fmt:
                raise ValueError("Conversion-option format must not be empty")
            if data is None:
                before = self.conn.total_changes
                self.conn.execute(
                    "DELETE FROM conversion_options WHERE book = ? AND format = ?",
                    (book_id, fmt),
                )
                return self.conn.total_changes > before
            raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
            # Upstream set_conversion_options wraps the payload in a fixed
            # protocol-2 BINSTRING pickle frame (backend.py:2955-2964:
            # b'\x80\x02T' + 4-byte LE length + payload + b'.'). The frame
            # is deterministic bytes -- no pickle module needed to WRITE it;
            # without it Calibre's unpickling reader answers None for every
            # fresh cquarry-written row.
            payload = b"\x80\x02T" + len(raw).to_bytes(4, "little") + raw + b"."
            self.conn.execute(
                "INSERT OR REPLACE INTO conversion_options (book, format, data) "
                "VALUES (?, ?, ?)",
                (book_id, fmt, payload),
            )
            return True

    # Upstream validate_book_storage (db/book_storage.py): the data map's
    # keys AND values must be str, the serialized size caps at 1 MiB counted
    # as the SUM OF UTF-16 CODE UNITS of keys and values (book_storage_size;
    # the old utf-16-le encoding of the whole JSON counted syntax punctuation
    # and 2 bytes per BMP character, rejecting valid payloads past ~512 KiB
    # of content -- issue #34.2), and the timestamp is a non-negative float.
    # Matching the rule here keeps every cquarry-written row readable by
    # Calibre's viewer.
    _BOOK_STORAGE_MAX_CODE_UNITS = 1024 * 1024

    @staticmethod
    def _utf16_length(text: str) -> int:
        # Upstream utf16_length: UTF-16 code units, so a non-BMP
        # character is 2.
        return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)

    @staticmethod
    def _validate_book_storage(data: dict[str, Any]) -> None:
        for key, value in data.items():
            if not isinstance(key, str) or not isinstance(value, str):
                # Upstream raises InvalidBookStorage -- a ValueError -- for
                # both shapes; noqa:TRY004 is the deliberate exception-type
                # mapping, not an isinstance slip.
                raise ValueError(  # noqa: TRY004
                    "Book-storage keys and values must be strings "
                    "(upstream validate_book_storage rejects anything else)"
                )
        size = sum(
            _PrefsMixin._utf16_length(key) + _PrefsMixin._utf16_length(value)
            for key, value in data.items()
        )
        if size > _PrefsMixin._BOOK_STORAGE_MAX_CODE_UNITS:
            raise ValueError("Book-storage payload exceeds the 1 MiB cap")

    def set_book_storage(
        self,
        book_id: int,
        fmt: str,
        data: dict[str, str] | None,
        *,
        user_type: str = "local",
        user: str = "viewer",
    ) -> bool:
        """Upsert one ``book_storage`` entry (upstream
        ``update_book_storage_for_book``, the viewers' per-book
        localStorage); ``None`` deletes the row.

        The ``data`` column stores ONLY the payload map, JSON-encoded with
        ``ensure_ascii=False`` exactly like upstream (the timestamp lives in
        its own REAL column); storing the wrapped ``{'timestamp', 'data'}``
        entry there was the 1.25 shape bug -- upstream's reader validates the
        column as the bare str->str map and silently dropped every
        cquarry-written row. Upstream's other guards are reproduced: keys and
        values must be ``str``, the UTF-16 payload caps at 1 MiB, and an
        OLDER entry never overwrites a newer one (newest-timestamp-wins).
        ``fmt`` uppercases; the (book, format, user_type, user) key is
        UNIQUE. Returns True when a row was written or deleted, False when a
        delete found nothing or an older entry was refused; unknown books and
        schemas predating the (newer-Calibre) table raise ValueError.
        """
        fmt = (fmt or "").strip().upper()
        if not fmt:
            raise ValueError("Book-storage format must not be empty")
        with self._write_tx():
            self._require_book(book_id)
            self._require_table("book_storage")
            if data is not None and not isinstance(data, dict):
                raise ValueError("Book-storage payload must be a dict or None")
            if data is None:
                before = self.conn.total_changes
                self.conn.execute(
                    "DELETE FROM book_storage WHERE book = ? AND format = ? "
                    "AND user_type = ? AND user = ?",
                    (book_id, fmt, user_type, user),
                )
                return self.conn.total_changes > before
            self._validate_book_storage(data)
            timestamp = time.time()
            existing = self.conn.execute(
                "SELECT timestamp FROM book_storage WHERE book = ? AND "
                "format = ? AND user_type = ? AND user = ?",
                (book_id, fmt, user_type, user),
            ).fetchone()
            if existing is not None:
                try:
                    old_timestamp = float(existing["timestamp"])
                except TypeError, ValueError:
                    old_timestamp = None
                if (
                    old_timestamp is not None
                    and math.isfinite(old_timestamp)
                    and old_timestamp > timestamp
                ):
                    # Keep a valid newer entry. An invalid timestamp can be repaired.
                    return False
            self.conn.execute(
                "INSERT OR REPLACE INTO book_storage "
                "(book, format, user_type, user, timestamp, data) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    book_id,
                    fmt,
                    user_type,
                    user,
                    timestamp,
                    json.dumps(data, ensure_ascii=False),
                ),
            )
            return True

    # The GUI-state rows cquarry reads and now writes: search-grammar state
    # the ecosystem composes from. Anything else stays out: the preferences
    # table is full of GUI internals a stdlib writer has no business
    # guessing at.
    _TYPED_PREFERENCE_KEYS = frozenset(
        {
            "saved_searches",
            "virtual_libraries",
            "user_categories",
            "grouped_search_terms",
            "categories_using_hierarchy",
            "categories_hierarchy_separators",
            "fts_enabled",
        }
    )

    def _validate_preference(self, key: str, value: Any) -> str:
        """Type-check one writable preference payload; returns the JSON."""
        if key == "fts_enabled":
            if not isinstance(value, bool):
                raise ValueError("fts_enabled takes a bool")
        elif key in ("saved_searches", "virtual_libraries"):
            if not isinstance(value, dict):
                raise ValueError(f"{key} is a dict of name -> search expression")
            for name, expr in value.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError(f"{key}: every name must be a non-empty string")
                if not isinstance(expr, str) or not expr.strip():
                    raise ValueError(
                        f"{key}: {name!r} needs a non-empty search expression"
                    )
        elif key == "grouped_search_terms":
            if not isinstance(value, dict):
                raise ValueError("grouped_search_terms is a dict of name -> locations")
            for name, members in value.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("grouped_search_terms: names must be non-empty")
                if (
                    not isinstance(members, list)
                    or not members
                    or not all(isinstance(m, str) and m.strip() for m in members)
                ):
                    raise ValueError(
                        f"grouped_search_terms: {name!r} needs a non-empty list "
                        "of member locations"
                    )
        elif key == "categories_using_hierarchy":
            if not isinstance(value, list) or not all(
                isinstance(k, str) and k.strip() for k in value
            ):
                raise ValueError(
                    "categories_using_hierarchy is a list of category names"
                )
        elif key == "categories_hierarchy_separators":
            if not isinstance(value, dict):
                raise ValueError(
                    "categories_hierarchy_separators is a dict of category -> separator"
                )
            from cquarry.helpers import HIERARCHY_SEPARATORS

            for name, sep in value.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError(
                        "categories_hierarchy_separators: names must be "
                        "non-empty strings"
                    )
                if sep not in HIERARCHY_SEPARATORS:
                    raise ValueError(
                        f"categories_hierarchy_separators: {name!r} needs a "
                        f"separator from HIERARCHY_SEPARATORS, got {sep!r}"
                    )
        elif key == "user_categories":
            if not isinstance(value, dict):
                raise ValueError("user_categories is a dict of name -> member lists")
            for name, members in value.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("user_categories: names must be non-empty")
                if not isinstance(members, list):
                    raise TypeError(
                        f"user_categories: {name!r} needs a list of members"
                    )
                for member in members:
                    if (
                        not isinstance(member, (list, tuple))
                        or len(member) < 2
                        or not all(
                            isinstance(part, str) and part.strip()
                            for part in member[:2]
                        )
                    ):
                        raise ValueError(
                            f"user_categories: {name!r} has a malformed member "
                            "(each is [value, location, ...])"
                        )
        else:
            raise ValueError(
                f"{key!r} is not a writable preference. Writable: "
                + ", ".join(sorted(self._TYPED_PREFERENCE_KEYS))
            )
        return json.dumps(value)

    def _validate_search_expression(
        self,
        expression: str,
        *,
        vls_override: dict[str, str] | None = None,
        ss_override: dict[str, str] | None = None,
        initial_seen: frozenset[str] = frozenset(),
    ) -> None:
        provider = _WriteValidationProvider(
            self.conn, vls_override=vls_override, ss_override=ss_override
        )
        SearchEngine(provider)._compile_with_seen(expression, initial_seen)

    def set_preference(self, key: str, value: Any, *, validate: bool = False) -> bool:
        """Typed upsert of one search-grammar preference row (1.24).

        The keys are the GUI-state rows cquarry already reads and the
        ecosystem composes from: ``saved_searches`` (name -> expression),
        ``virtual_libraries`` (name -> expression), ``user_categories``
        (name -> ``[value, location, ...]`` member lists),
        ``grouped_search_terms`` (name -> member locations),
        ``categories_using_hierarchy`` (the hierarchical category names,
        2.12.0) and ``categories_hierarchy_separators`` (category ->
        separator, each from the ``HIERARCHY_SEPARATORS`` vocabulary;
        2.12.0, issue #147), and
        ``fts_enabled`` (bool; Calibre builds the sidecar and drains the
        queue on its next start). Each payload is validated by key BEFORE
        anything is written -- a typo'd dict must not become GUI-visible
        state -- and the whole payload is stored as one JSON row, exactly
        the shape Calibre reads. When ``validate=True`` on ``virtual_libraries``
        or ``saved_searches``, each expression is statically compiled against
        the in-transaction schema and candidate preference map, raising
        :class:`cquarry.search.ParseException` on syntax, operand, or cycle
        errors. Returns True when the stored JSON changed; the callers that
        mutate one entry inside a map are :meth:`saved_search_add` /
        :meth:`saved_search_delete` / :meth:`saved_search_rename` and
        :meth:`virtual_library_add` / :meth:`virtual_library_rename` /
        :meth:`virtual_library_delete` / :meth:`virtual_libraries_delete`.
        """
        if key not in self._TYPED_PREFERENCE_KEYS:
            raise ValueError(
                f"{key!r} is not a writable preference. Writable: "
                + ", ".join(sorted(self._TYPED_PREFERENCE_KEYS))
            )
        payload = self._validate_preference(key, value)
        with self._write_tx():
            if validate and key == "virtual_libraries":
                for name, expr in value.items():
                    seen = frozenset({"vl:" + name.strip().strip('"').strip().lower()})
                    self._validate_search_expression(
                        expr, vls_override=value, initial_seen=seen
                    )
            elif validate and key == "saved_searches":
                for name, expr in value.items():
                    seen = frozenset(
                        {
                            "ss:"
                            + name.strip().removeprefix("=").strip().strip('"').lower()
                        }
                    )
                    self._validate_search_expression(
                        expr, ss_override=value, initial_seen=seen
                    )
            exists, stored = _read_preference_value(self.conn, key, mode="stored")
            if exists and stored == payload:
                return False
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                (key, payload),
            )
            return True

    def _read_pref_map(self, key: str, *, for_update: bool = False) -> dict[str, Any]:
        _, decoded = _read_preference_value(
            self.conn, key, mode="edit" if for_update else "decoded"
        )
        return decoded if isinstance(decoded, dict) else {}

    def _read_pref_raw(self, key: str, *, for_update: bool = False) -> tuple[bool, Any]:
        return _read_preference_value(
            self.conn, key, mode="edit" if for_update else "raw"
        )

    def _write_pref_json(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
            (key, json.dumps(value)),
        )

    def _sync_vl_ui_prefs(
        self,
        *,
        rename: tuple[str, str] | None = None,
        removed: set[str] | None = None,
    ) -> None:
        """Update ``virtual_lib_on_startup``, ``virt_libs_order``, and
        ``virt_libs_hidden`` inside the current transaction after a VL rename
        or deletion."""
        removed_lower = {r.lower() for r in (removed or set())}
        old_lower = rename[0].lower() if rename is not None else None
        new_name = rename[1] if rename is not None else None

        exists, startup = self._read_pref_raw("virtual_lib_on_startup")
        if exists and isinstance(startup, str) and startup:
            if old_lower is not None and startup.lower() == old_lower:
                self._write_pref_json("virtual_lib_on_startup", new_name)
            elif startup.lower() in removed_lower:
                self._write_pref_json("virtual_lib_on_startup", "")

        exists, order = self._read_pref_raw("virt_libs_order", for_update=True)
        if exists:
            if isinstance(order, dict):
                if old_lower is not None and new_name is not None:
                    updated_order: dict[str, Any] = {}
                    changed = False
                    for k, v in order.items():
                        if str(k).lower() == old_lower:
                            updated_order[new_name] = v
                            changed = True
                        else:
                            updated_order[k] = v
                    if changed:
                        self._write_pref_json("virt_libs_order", updated_order)
                elif removed_lower:
                    filtered_order = {
                        k: v
                        for k, v in order.items()
                        if str(k).lower() not in removed_lower
                    }
                    if len(filtered_order) != len(order):
                        self._write_pref_json("virt_libs_order", filtered_order)
            elif isinstance(order, list):
                if old_lower is not None and new_name is not None:
                    updated_list = [
                        new_name if str(x).lower() == old_lower else x for x in order
                    ]
                    if updated_list != order:
                        self._write_pref_json("virt_libs_order", updated_list)
                elif removed_lower:
                    filtered_list = [
                        x for x in order if str(x).lower() not in removed_lower
                    ]
                    if len(filtered_list) != len(order):
                        self._write_pref_json("virt_libs_order", filtered_list)

        exists, hidden = self._read_pref_raw("virt_libs_hidden", for_update=True)
        if exists and isinstance(hidden, list):
            if old_lower is not None and new_name is not None:
                updated_hidden = [
                    new_name if str(x).lower() == old_lower else x for x in hidden
                ]
                if updated_hidden != hidden:
                    self._write_pref_json("virt_libs_hidden", updated_hidden)
            elif removed_lower:
                filtered_hidden = [
                    x for x in hidden if str(x).lower() not in removed_lower
                ]
                if len(filtered_hidden) != len(hidden):
                    self._write_pref_json("virt_libs_hidden", filtered_hidden)

    def plan_virtual_library_changes(
        self,
        definitions: VirtualLibraryDefinitions | None = None,
        *,
        rename: Mapping[str, str] | None = None,
        delete: Iterable[str] = (),
        layout: VirtualLibraryLayout | None = None,
        mode: Literal["merge", "replace"] = "merge",
        conflict: Literal["error", "keep", "overwrite"] = "error",
    ) -> VirtualLibraryPlan:
        """Preview strict lifecycle, import and layout changes in one view."""
        return _plan_on_writer(
            self,
            definitions,
            rename=rename,
            delete=delete,
            layout=layout,
            mode=mode,
            conflict=conflict,
        )

    def apply_virtual_library_plan(self, plan: VirtualLibraryPlan) -> bool:
        """Apply a revalidated plan atomically. Raise on a stale preview."""
        return _apply_on_writer(self, plan)

    def virtual_library_add(
        self,
        name: str,
        expression: str,
        *,
        replace: bool = False,
        validate: bool = True,
    ) -> bool:
        """Add (or with ``replace=True``, overwrite) one virtual library.

        Rejects empty names/expressions and names starting with ``*``
        (reserved for temporary GUI virtual libraries). When ``validate=True``
        (default), statically compiles ``expression`` against the candidate
        virtual-library table and rejects syntax, operand, or cycle errors
        before writing. Returns True when the stored preferences changed.
        """
        name = (name or "").strip()
        expression = (expression or "").strip()
        if not name:
            raise ValueError("Virtual library name must not be empty")
        if name.startswith("*"):
            raise ValueError("Virtual library name must not start with '*'")
        if not expression:
            raise ValueError("Virtual library expression must not be empty")
        with self._write_tx():
            vls = self._read_pref_map("virtual_libraries", for_update=True)
            existing = next(
                (k for k in vls if k == name),
                next((k for k in vls if k.lower() == name.lower()), None),
            )
            if existing is not None and not replace:
                raise ValueError(
                    f"Virtual library {existing!r} already exists; "
                    "pass replace=True to overwrite it"
                )
            if existing is not None:
                updated = {
                    (name if k == existing else k): (expression if k == existing else v)
                    for k, v in vls.items()
                }
            else:
                updated = dict(vls)
                updated[name] = expression
            if validate:
                seen = frozenset({"vl:" + name.strip().strip('"').strip().lower()})
                self._validate_search_expression(
                    expression, vls_override=updated, initial_seen=seen
                )
            if existing == name and vls.get(name) == expression:
                return False
            self._write_pref_json("virtual_libraries", updated)
            if existing is not None and existing != name:
                self._sync_vl_ui_prefs(rename=(existing, name))
            return True

    def virtual_library_rename(self, old_name: str, new_name: str) -> bool:
        """Rename one virtual library, preserving order and syncing UI prefs.

        Resolves ``old_name`` exact-first then case-insensitively. Rejects
        empty names, ``*``-prefixed targets, and collisions with another
        existing virtual library. Updates ``virtual_lib_on_startup``,
        ``virt_libs_order``, and ``virt_libs_hidden`` in the same transaction.
        """
        old_name = (old_name or "").strip()
        new_name = (new_name or "").strip()
        if not old_name or not new_name:
            raise ValueError("Virtual library names must not be empty")
        if new_name.startswith("*"):
            raise ValueError("Virtual library name must not start with '*'")
        with self._write_tx():
            vls = self._read_pref_map("virtual_libraries", for_update=True)
            if old_name in vls:
                stored = old_name
            else:
                stored = next(
                    (n for n in vls if n.lower() == old_name.lower()),
                    None,
                )
                if stored is None:
                    raise ValueError(f"No virtual library named {old_name!r}")
            if stored == new_name:
                return False
            collision = next(
                (n for n in vls if n != stored and n.lower() == new_name.lower()),
                None,
            )
            if collision is not None:
                raise ValueError(
                    f"A virtual library named {collision!r} already exists; "
                    "renaming would overwrite it"
                )
            updated = {(new_name if k == stored else k): v for k, v in vls.items()}
            self._write_pref_json("virtual_libraries", updated)
            self._sync_vl_ui_prefs(rename=(stored, new_name))
            return True

    def virtual_library_delete(self, name: str) -> bool:
        """Delete one virtual library and clean up startup/UI preferences.

        Resolves exact-first then case-insensitively. Returns True when a
        virtual library was removed, False when absent.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("Virtual library name must not be empty")
        with self._write_tx():
            vls = self._read_pref_map("virtual_libraries", for_update=True)
            stored = (
                name
                if name in vls
                else next((n for n in vls if n.lower() == name.lower()), None)
            )
            if stored is None:
                return False
            del vls[stored]
            self._write_pref_json("virtual_libraries", vls)
            self._sync_vl_ui_prefs(removed={stored})
            return True

    def virtual_libraries_delete(self, names: Iterable[str]) -> int:
        """Delete one or more virtual libraries atomically.

        Mirrors ``calibredb virtual_libraries remove``: fails loudly with
        ``ValueError`` if any requested name is missing before modifying
        preferences, removes all requested entries in one transaction, and
        cleans ``virtual_lib_on_startup``, ``virt_libs_order``, and
        ``virt_libs_hidden``. Returns the number of libraries deleted.
        """
        raw_names = [((n or "").strip()) for n in names]
        if not raw_names:
            raise ValueError("At least one virtual library name is required")
        if any(not n for n in raw_names):
            raise ValueError("Virtual library names must not be empty")
        with self._write_tx():
            vls = self._read_pref_map("virtual_libraries", for_update=True)
            resolved: list[str] = []
            missing: list[str] = []
            for req in raw_names:
                stored = (
                    req
                    if req in vls
                    else next((n for n in vls if n.lower() == req.lower()), None)
                )
                if stored is None:
                    missing.append(req)
                elif stored not in resolved:
                    resolved.append(stored)
            if missing:
                raise ValueError(
                    "Unknown virtual libraries: " + ", ".join(repr(m) for m in missing)
                )
            for stored in resolved:
                del vls[stored]
            self._write_pref_json("virtual_libraries", vls)
            self._sync_vl_ui_prefs(removed=set(resolved))
            return len(resolved)

    def saved_search_add(
        self, name: str, expression: str, *, validate: bool = False
    ) -> bool:
        """Add (or replace) one saved search. Returns True when changed.

        The calibredb ``saved_searches`` parity verb over the typed
        preference writer: an upsert on the name, the expression stored
        stripped like upstream. When ``validate=True``, statically compiles
        ``expression`` against the candidate saved-search table (catching
        syntax, operand, and cycle errors) before writing. An identical
        re-add is an honest False."""
        name = (name or "").strip()
        expression = (expression or "").strip()
        if not name:
            raise ValueError("Saved search name must not be empty")
        if not expression:
            raise ValueError("Saved search expression must not be empty")
        with self._write_tx():
            searches = self._read_pref_map("saved_searches", for_update=True)
            updated = dict(searches)
            # The engine resolves saved-search names case-insensitively,
            # so a case-variant spelling REPLACES the existing entry
            # (re-casing it) instead of shadowing it (issue #251, the
            # virtual_library_add rule).
            stored = next((n for n in searches if n.lower() == name.lower()), None)
            if stored is not None and stored != name:
                del updated[stored]
            updated[name] = expression
            if validate:
                seen = frozenset(
                    {"ss:" + name.strip().removeprefix("=").strip().strip('"').lower()}
                )
                self._validate_search_expression(
                    expression, ss_override=updated, initial_seen=seen
                )
            if (
                stored is not None
                and stored == name
                and searches.get(name) == expression
            ):
                return False
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("saved_searches", json.dumps(updated)),
            )
            return True

    def saved_search_delete(self, name: str) -> bool:
        """Delete one saved search by its stored spelling. Returns True
        when a row was removed; an unknown name is an honest False
        (upstream's exact-key pop, not a case-folding lookup)."""
        name = (name or "").strip()
        if not name:
            raise ValueError("Saved search name must not be empty")
        with self._write_tx():
            searches = self._read_pref_map("saved_searches", for_update=True)
            if name not in searches:
                return False
            del searches[name]
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("saved_searches", json.dumps(searches)),
            )
            return True

    def saved_search_rename(self, old_name: str, new_name: str) -> bool:
        """Rename one saved search, keeping its expression. Returns True
        when changed.

        The old name resolves against the stored spellings first exactly,
        then case-insensitively (the house entity-resolution rule).
        Renaming onto another EXISTING saved search raises instead of
        upstream's silent overwrite -- losing a saved search to a typo'd
        rename is not recoverable here. An equal-spelling rename is an
        honest False."""
        old_name = (old_name or "").strip()
        new_name = (new_name or "").strip()
        if not old_name or not new_name:
            raise ValueError("Saved search names must not be empty")
        with self._write_tx():
            searches = self._read_pref_map("saved_searches", for_update=True)
            if old_name in searches:
                stored = old_name
            else:
                stored = next(
                    (n for n in searches if n.lower() == old_name.lower()),
                    None,
                )
                if stored is None:
                    raise ValueError(f"No saved search named {old_name!r}")
            if stored == new_name:
                return False
            # The collision probe folds case (issue #251): a rename onto
            # a case-variant of a DIFFERENT entry is the same overwrite
            # refusal, while re-casing the entry itself stays allowed.
            existing = next(
                (n for n in searches if n.lower() == new_name.lower()), None
            )
            if existing is not None and existing != stored:
                raise ValueError(
                    f"A saved search named {new_name!r} already exists; "
                    "renaming would overwrite it (upstream does overwrite; "
                    "this deliberately refuses)"
                )
            searches[new_name] = searches.pop(stored)
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("saved_searches", json.dumps(searches)),
            )
            return True
