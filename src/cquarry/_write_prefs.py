"""Typed preferences, saved searches, blob writers, and annotation FTS reindex mixin."""

from __future__ import annotations

import io
import json
import os
import time
from datetime import datetime
from typing import Any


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
        """Rebuild the ``annotations_fts`` / ``annotations_fts_stemmed``
        rows for one book list or the whole library (issue #35): the FTS
        tables are content-less external-content tables (content=
        'annotations', content_rowid='id'), so the rebuild is DELETE by
        rowid + reINSERT of the annotations table's searchable_text --
        exactly what the insert triggers do. ``None`` reindexes every
        annotation; returns the count. Raises ``ValueError`` on schemas
        without the FTS tables (they arrived with Calibre 6; the writer
        refuses instead of silently no-oping a schema Calibre itself
        would have indexed).
        """
        if not self._table_exists("annotations_fts"):
            raise ValueError("Schema predates the annotations_fts tables")
        scope = ""
        params: list[Any] = []
        if book_ids is not None:
            ids = [int(b) for b in book_ids]
            scope = " WHERE " + ",".join("?" * len(ids)) if ids else " WHERE 0"
            params = list(ids)
        with self._write_tx():
            for table in ("annotations_fts", "annotations_fts_stemmed"):
                self.conn.execute(f"DELETE FROM {table}{scope}", params)
            self.conn.execute(
                f"INSERT INTO annotations_fts(rowid, searchable_text)"
                f" SELECT id, searchable_text FROM annotations{scope}",
                params,
            )
            self.conn.execute(
                f"INSERT INTO annotations_fts_stemmed(rowid, searchable_text)"
                f" SELECT id, searchable_text FROM annotations{scope}",
                params,
            )
            count = self.conn.execute(
                "SELECT COUNT(*) FROM annotations" + scope, params
            ).fetchone()[0]
        return count

    def write_metadata_db_prefs_backup(self) -> str:
        """Write ``metadata_db_prefs_backup.json`` beside metadata.db
        (issue #35, upstream ``write_serialized``): the whole preferences
        table JSON-encoded, ``set``/``datetime``/``bytearray`` values
        tagged with their ``__class__`` so Calibre's own
        ``read_serialized`` revives them. Returns the path. Calibre
        rewrites this on every GUI close, so a cquarry-written copy is a
        snapshot, not an authority.
        """
        prefs = {k: v for k, v in self._write_preferences_dump().items()}
        path = os.path.join(
            os.path.dirname(self.db_path), "metadata_db_prefs_backup.json"
        )

        def _to_json(obj):
            if isinstance(obj, set):
                return {"__class__": "set", "__value__": tuple(obj)}
            if isinstance(obj, datetime):
                return {
                    "__class__": "datetime.datetime",
                    "__value__": obj.isoformat(),
                }
            if isinstance(obj, bytearray):
                import base64

                return {
                    "__class__": "bytearray",
                    "__value__": base64.standard_b64encode(bytes(obj)).decode("ascii"),
                }
            raise TypeError(repr(obj) + " is not JSON serializable")

        with open(path, "wb") as f:
            f.write(json.dumps(prefs, indent=2, default=_to_json).encode("utf-8"))
        return path

    def _write_preferences_dump(self) -> dict[str, Any]:
        rows = self.conn.execute("SELECT key, val FROM preferences").fetchall()
        prefs: dict[str, Any] = {}
        for row in rows:
            raw = row["val"]
            if isinstance(raw, str) and raw.strip():
                try:
                    prefs[row["key"]] = json.loads(raw)
                    continue
                except json.JSONDecodeError:
                    pass
            prefs[row["key"]] = raw
        return prefs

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
        """Decode one ``conversion_options`` blob's option dict (issue
        #35; Brandon's recorded 2026-12-01 reversal: the decode is SAFE --
        a restricted ``pickle.Unpickler`` allowlisting only the container
        types upstream's recipe dicts use, rejecting every global lookup,
        so an untrusted database cannot execute code through it). Returns
        the decoded payload (typically a dict) or None when the row is
        absent/undecodable. ``fmt`` defaults to Calibre's ``PIPE``.

        Read-side callers should go through the write module's
        :class:`WritableCalibreDB` -- the decode is deliberately not on
        :class:`CalibreDB` so the read-only class keeps zero pickle
        machinery.
        """
        fmt = (fmt or "").strip().upper()
        row = self.conn.execute(
            "SELECT data FROM conversion_options WHERE book = ? AND format = ?",
            (book_id, fmt),
        ).fetchone()
        if row is None:
            return None
        import pickle as _pickle

        class _RestrictedUnpickler(_pickle.Unpickler):
            def find_class(self, module, name):
                # Only the containers/atoms upstream's recipe dicts use.
                # Everything else -- every __builtin__ global, every
                # module class -- raises UnpicklingError.
                raise _pickle.UnpicklingError(
                    f"Forbidden global {module}.{name} in conversion-options "
                    "payload (restricted unpickler)"
                )

        try:
            return _RestrictedUnpickler(io.BytesIO(row[0])).load()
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
            if existing is not None and float(existing["timestamp"]) > timestamp:
                # Upstream's guard: a newer stored entry never regresses.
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
                        or not str(member[0]).strip()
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

    def set_preference(self, key: str, value: Any) -> bool:
        """Typed upsert of one search-grammar preference row (1.24).

        The keys are the GUI-state rows cquarry already reads and the
        ecosystem composes from: ``saved_searches`` (name -> expression),
        ``virtual_libraries`` (name -> expression), ``user_categories``
        (name -> ``[value, location, ...]`` member lists),
        ``grouped_search_terms`` (name -> member locations), and
        ``fts_enabled`` (bool; Calibre builds the sidecar and drains the
        queue on its next start). Each payload is validated by key BEFORE
        anything is written -- a typo'd dict must not become GUI-visible
        state -- and the whole payload is stored as one JSON row, exactly
        the shape Calibre reads. Returns True when the stored JSON changed;
        the callers that mutate one entry inside a map are
        :meth:`saved_search_add` / :meth:`saved_search_delete` /
        :meth:`saved_search_rename`.
        """
        if key not in self._TYPED_PREFERENCE_KEYS:
            raise ValueError(
                f"{key!r} is not a writable preference. Writable: "
                + ", ".join(sorted(self._TYPED_PREFERENCE_KEYS))
            )
        payload = self._validate_preference(key, value)
        with self._write_tx():
            row = self.conn.execute(
                "SELECT val FROM preferences WHERE key = ?", (key,)
            ).fetchone()
            if row is not None and row["val"] == payload:
                return False
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                (key, payload),
            )
            self._commit()
            return True

    def _read_pref_map(self, key: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT val FROM preferences WHERE key = ?", (key,)
        ).fetchone()
        if row is None or not isinstance(row["val"], str) or not row["val"].strip():
            return {}
        try:
            decoded = json.loads(row["val"])
        except json.JSONDecodeError:
            return {}
        return decoded if isinstance(decoded, dict) else {}

    def saved_search_add(self, name: str, expression: str) -> bool:
        """Add (or replace) one saved search. Returns True when changed.

        The calibredb ``saved_searches`` parity verb over the typed
        preference writer: an upsert on the name, the expression stored
        stripped like upstream. An identical re-add is an honest False."""
        name = (name or "").strip()
        expression = (expression or "").strip()
        if not name:
            raise ValueError("Saved search name must not be empty")
        if not expression:
            raise ValueError("Saved search expression must not be empty")
        with self._write_tx():
            searches = self._read_pref_map("saved_searches")
            if searches.get(name) == expression:
                return False
            searches[name] = expression
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("saved_searches", json.dumps(searches)),
            )
            self._commit()
            return True

    def saved_search_delete(self, name: str) -> bool:
        """Delete one saved search by its stored spelling. Returns True
        when a row was removed; an unknown name is an honest False
        (upstream's exact-key pop, not a case-folding lookup)."""
        name = (name or "").strip()
        if not name:
            raise ValueError("Saved search name must not be empty")
        with self._write_tx():
            searches = self._read_pref_map("saved_searches")
            if name not in searches:
                return False
            del searches[name]
            self.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("saved_searches", json.dumps(searches)),
            )
            self._commit()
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
            searches = self._read_pref_map("saved_searches")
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
            if new_name in searches:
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
            self._commit()
            return True
