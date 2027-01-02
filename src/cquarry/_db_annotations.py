"""Read-only annotations, FTS sidecar, notes.db, and metadata portability mixin."""

from __future__ import annotations

import base64
import contextlib
import html as _html
import json
import mimetypes
import os
import re
import sqlite3
from collections.abc import Iterable
from typing import Any

from cquarry._db_hydration import (
    _checked_book_ids,
    _is_schema_error,
    _reject_boolean_book_id,
)
from cquarry._db_snapshot import _open_ro_with_snapshot
from cquarry.annotations import (
    _COLLECTION_TYPE,
    annotation_sort_key,
    annotations_to_markdown,
)
from cquarry.helpers import (
    _NOTE_RESOURCE_HASH,
    _note_resource_path,
    sniff_image_format,
    strip_html,
    unpipe_author,
)
from cquarry.search import _fold

_NOTE_RESOURCE_URI = re.compile(
    r"calres://([A-Za-z0-9]+)/([A-Fa-f0-9]{2,})"
    r"(?:\?placement=[A-Fa-f0-9]{8}(?:-[A-Fa-f0-9]{4}){3}-[A-Fa-f0-9]{12})?"
)
_CALRES_SPAN_RE = re.compile(r"""calres://[^\s"'<>]+""")
_HTML_TAG_WITH_CALRES_RE = re.compile(
    r"""(<[A-Za-z][^<>]*?)(["'])(calres://[^"'<>]+)(\2)([^<>]*?)(/?\s*>)""",
    re.DOTALL,
)
_NOTE_BUILTIN_FIELDS = frozenset({"authors", "series", "publisher", "tags"})


def _check_limit(limit: Any) -> None:
    """Refuse values SQLite would read as one row or no limit (#593)."""
    if limit is None:
        return
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError(f"limit must be an integer, got {type(limit).__name__}")
    if limit < 0:
        raise ValueError("limit must be >= 0")


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _annotation_scope(
    book_id: int | None, book_ids: Iterable[int] | None, column: str
) -> tuple[list[str], list[Any]]:
    conditions: list[str] = []
    params: list[Any] = []
    _reject_boolean_book_id(book_id)
    if book_id is not None:
        if not isinstance(book_id, int):
            raise TypeError(f"book_id must be an integer, got {type(book_id).__name__}")
        conditions.append(f"{column} = ?")
        params.append(book_id)
    ids = _checked_book_ids(book_ids, require_int=True)
    if ids is not None:
        conditions.append(f"{column} IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(tuple(ids)))
    return conditions, params


def _missing_annotation_schema(
    exc: sqlite3.OperationalError,
    conn: sqlite3.Connection,
    sql: str,
    params: list[Any],
) -> bool:
    if not _is_schema_error(exc):
        return False
    message = str(exc).lower()
    if not message.startswith("no such column:"):
        return message.startswith("no such table:")

    # An unknown FTS5 field and a missing SQL column can produce identical
    # errors. EXPLAIN resolves the SQL columns without evaluating MATCH.
    try:
        conn.execute("EXPLAIN " + sql, params)
    except sqlite3.OperationalError as probe:
        if _is_schema_error(probe) and str(probe) == str(exc):
            return True
        raise
    return False


def _annotation_match_filter(
    table: str,
    query: str,
    *,
    book_id: int | None,
    book_ids: Iterable[int] | None,
    user_type: str | None,
    user: str | None,
    annotation_type: str | None,
    ignore_removed: bool,
) -> tuple[str, list[Any]]:
    """The shared WHERE half of the FTS5 annotation row search and count
    (issue #226): FROM..JOIN..MATCH plus the book scope, user/type, and
    removed filters. One implementation, so a one-sided filter change can
    never split the count from the rows."""
    sql = f" FROM {table} f JOIN annotations a ON a.id = f.rowid WHERE {table} MATCH ?"
    params: list[Any] = [query]
    conditions, scope_params = _annotation_scope(book_id, book_ids, "a.book")
    params.extend(scope_params)
    for name, value in (
        ("user_type", user_type),
        ("user", user),
        ("annot_type", annotation_type),
    ):
        if value is not None:
            conditions.append(f"a.{name} = ?")
            params.append(value)
    if ignore_removed:
        conditions.append(
            "CASE WHEN json_valid(a.annot_data) THEN "
            "COALESCE(json_extract(a.annot_data, '$.removed'), 0) = 0 ELSE 1 END"
        )
    if conditions:
        sql += " AND " + " AND ".join(conditions)
    return sql, params


def _extract_folded_snippet(
    text: str,
    query: str,
    *,
    match_start: str = "",
    match_end: str = "",
    snippet_size: int = 32,
) -> str | None:
    """Return an excerpt around the first case/accent-folded match of ``query``.

    Builds a parallel folded-character index map so diacritic differences
    never slice off-by-one in the original string. ``snippet_size`` sets the
    approximate word-window budget around the match (or character budget for
    unspaced text).
    """
    needle = _fold(query)
    if not needle or not text:
        return None
    if text.isascii():
        orig_start = text.lower().find(needle)
        if orig_start < 0:
            return None
        orig_end = orig_start + len(needle)
    else:
        folded_chars: list[str] = []
        orig_positions: list[int] = []
        for idx, ch in enumerate(text):
            f = _fold(ch)
            if not f:
                continue
            for fc in f:
                folded_chars.append(fc)
                orig_positions.append(idx)
        folded = "".join(folded_chars)
        pos = folded.find(needle)
        if pos < 0:
            return None
        orig_start = orig_positions[pos]
        end_pos = min(pos + len(needle) - 1, len(orig_positions) - 1)
        orig_end = orig_positions[end_pos] + 1
        while orig_end < len(text) and not _fold(text[orig_end]):
            orig_end += 1

    radius = max(16, int(snippet_size) * 4)
    win_start = max(0, orig_start - radius)
    win_end = min(len(text), orig_end + radius)
    if win_start > 0:
        sp = text.find(" ", win_start, orig_start)
        if sp != -1:
            win_start = sp + 1
    if win_end < len(text):
        sp = text.rfind(" ", orig_end, win_end)
        if sp != -1:
            win_end = sp

    prefix = "..." if win_start > 0 else ""
    suffix = "..." if win_end < len(text) else ""
    matched = text[orig_start:orig_end]
    snippet = (
        prefix
        + text[win_start:orig_start]
        + match_start
        + matched
        + match_end
        + text[orig_end:win_end]
        + suffix
    )
    return re.sub(r"\s+", " ", snippet).strip()


class _AnnotationsMixin:
    def _notes_connect(self) -> sqlite3.Connection | None:
        """Open the library's ``.calnotes/notes.db`` read-only (cached),
        the sidecar Calibre attaches as ``notes_db`` (issue #35; Brandon's
        recorded 2026-12-01 reversal of the 2026-09-05 no-data decline --
        the build goes in against synthetic fixtures, live-data risk
        noted). A missing sidecar, or one without the ``notes``
        table, returns no records until the sidecar is ready. Same
        lock-escape as metadata.db: a locked sidecar snapshots through
        the backup API and reads from the copy.
        """
        if self._notes_conn is not None:
            return self._notes_conn
        path = os.path.join(os.path.dirname(self.db_path), ".calnotes", "notes.db")
        if not os.path.exists(path):
            return None
        self._notes_conn, self._notes_tmp_path = _open_ro_with_snapshot(
            path,
            "SELECT 1 FROM main.notes LIMIT 1",
            prefix="cquarry_notes_",
            leash=self.SNAPSHOT_LEASH,
            optional=True,
        )
        if self._notes_tmp_path is not None:
            # Issue #221: the snapshot copy joins the GC ownership cell.
            self._track_sidecar_snapshot(self._notes_conn, self._notes_tmp_path)
        return self._notes_conn

    def get_entity_notes(
        self, item: int | None = None, colname: str | None = None
    ) -> list[dict[str, Any]]:
        """Read-only entity notes from ``.calnotes/notes.db`` (issue #35;
        Brandon's recorded 2026-12-01 reversal of the 2026-09-05 decline):
        one dict per note -- ``item`` (the entity's id in its own table),
        ``colname`` (which field the note documents, ``"authors"``,
        ``"publisher"``, ...), ``doc`` (HTML stored by Calibre), ``ctime``,
        ``mtime`` -- ordered by item then colname. Scopes to one entity
        with ``item``/``colname``. Empty list when the sidecar is absent
        or predates the notes tables; pass ``doc`` through
        :func:`helpers.strip_html` (or call :meth:`export_note_text`) for
        plain text. Writes to ``.calnotes/notes.db`` stay outside pure-stdlib
        ``cquarry.write`` because ``notes_fts`` triggers invoke Calibre's
        compiled C ``calibre`` FTS5 tokenizer.
        """
        # True is an int in Python and aliased item 1 (#386, #413); the
        # guard matches get_book's refusal.
        if item is not None and (isinstance(item, bool) or not isinstance(item, int)):
            raise TypeError(f"item must be an integer, got {type(item).__name__}")
        conn = self._notes_connect()
        if conn is None:
            return []
        sql = "SELECT item, colname, doc, ctime, mtime FROM main.notes"
        conditions: list[str] = []
        params: list[Any] = []
        if item is not None:
            conditions.append("item = ?")
            params.append(int(item))
        if colname is not None:
            conditions.append("colname = ?")
            params.append(str(colname))
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY item, colname"
        return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_note_resource_path(self, resource_hash: str) -> str | None:
        """Resolve a Calibre resource hash or calres URI to an existing file.

        Calibre includes an optional placement UUID in URIs embedded in
        notes. The resource path depends only on the algorithm and digest.
        Malformed identifiers and linked paths raise ValueError.
        """
        match = None
        if isinstance(resource_hash, str):
            match = _NOTE_RESOURCE_HASH.fullmatch(
                resource_hash
            ) or _NOTE_RESOURCE_URI.fullmatch(resource_hash)
        if match is None:
            raise ValueError(
                f"Invalid Calibre note resource identifier: {resource_hash!r}"
            )
        algorithm, digest = match.groups()
        path = _note_resource_path(os.path.dirname(self.db_path), algorithm, digest)
        return path if os.path.isfile(path) else None

    def get_entity_note_resources(
        self, item: int, colname: str
    ) -> list[dict[str, str | None]]:
        """List resources linked to an entity note, ordered by name and hash.

        Each result contains the resource hash, name, and path. A missing
        file gives a None path. A missing sidecar, note, or resource table
        gives an empty list.
        """
        # True is an int in Python and aliased item 1 (#386, #413).
        if isinstance(item, bool) or not isinstance(item, int):
            raise TypeError(f"item must be an integer, got {type(item).__name__}")
        conn = self._notes_connect()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT r.hash, r.name FROM main.notes n "
                "JOIN main.notes_resources_link l ON l.note = n.id "
                "JOIN main.resources r ON r.hash = l.resource "
                "WHERE n.item = ? AND n.colname = ? ORDER BY r.name, r.hash",
                (int(item), str(colname)),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []  # schema predates the notes tables
        return [
            {
                "hash": row["hash"],
                "name": row["name"],
                "path": self.get_note_resource_path(row["hash"]),
            }
            for row in rows
        ]

    def field_supports_notes(self, field: str | None = None) -> bool | frozenset[str]:
        """Return whether ``field`` supports entity notes, or the full supported set.

        Mirrors Calibre ``cache.py:891``: builtin ``authors``, ``series``,
        ``publisher``, and ``tags`` plus normalized ``text``, ``series``, and
        ``enumeration`` custom columns keyed ``#label``.
        """
        supported = set(_NOTE_BUILTIN_FIELDS)
        for col in self.get_custom_columns().values():
            if col.get("normalized") and col.get("datatype") in (
                "text",
                "series",
                "enumeration",
            ):
                supported.add("#" + str(col["label"]).lower())
        frozen = frozenset(supported)
        if field is None:
            return frozen
        return field.strip().lower() in frozen

    def _note_entity_name_map(self, colname: str) -> dict[int, str]:
        """Map entity item_id -> display name for one note-supporting column."""
        key = colname.strip().lower()
        table_map = {
            "authors": ("authors", "name", True),
            "series": ("series", "name", False),
            "publisher": ("publishers", "name", False),
            "tags": ("tags", "name", False),
        }
        if key in table_map:
            table, col, unpipe = table_map[key]
            try:
                rows = self.conn.execute(f"SELECT id, {col} FROM {table}").fetchall()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                return {}
            return {
                int(r[0]): (unpipe_author(str(r[1])) if unpipe else str(r[1]))
                for r in rows
            }
        if key.startswith("#"):
            cc = self.find_custom_column(key)
            if cc is None or not cc.get("normalized"):
                return {}
            cid = int(cc["id"])
            try:
                rows = self.conn.execute(
                    f"SELECT id, value FROM custom_column_{cid}"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                return {}
            return {int(r[0]): str(r[1]) for r in rows}
        return {}

    def list_entity_notes(self, colname: str | None = None) -> list[dict[str, Any]]:
        """List entity notes with resolved display names, sorted by ``(colname, name)``.

        Returns ``[{"colname", "item", "name", "ctime", "mtime"}]``. Author
        names are unpiped to display form. An orphaned note whose entity row
        was deleted reports ``name=None``.
        """
        conn = self._notes_connect()
        if conn is None:
            return []
        sql = "SELECT item, colname, ctime, mtime FROM main.notes"
        params: list[Any] = []
        if colname is not None:
            sql += " WHERE lower(colname) = ?"
            params.append(str(colname).strip().lower())
        rows = conn.execute(sql, params).fetchall()
        name_maps: dict[str, dict[int, str]] = {}
        out: list[dict[str, Any]] = []
        for row in rows:
            col = str(row["colname"])
            item_id = int(row["item"])
            nmap = name_maps.get(col.lower())
            if nmap is None:
                nmap = name_maps[col.lower()] = self._note_entity_name_map(col)
            out.append(
                {
                    "colname": col,
                    "item": item_id,
                    "name": nmap.get(item_id),
                    "ctime": row["ctime"],
                    "mtime": row["mtime"],
                }
            )
        out.sort(
            key=lambda e: (
                e["colname"].lower(),
                (e["name"] or "").lower(),
                e["item"],
            )
        )
        return out

    def items_with_notes_in_book(
        self, book_id: int
    ) -> dict[str, list[tuple[int, str]]]:
        """Return every entity linked to ``book_id`` that carries a note.

        Returns ``{colname: [(item_id, display_name), ...]}`` omitting fields
        with no noted entities. Empty dict when the book or notes DB is absent.
        """
        _reject_boolean_book_id(book_id)
        # True is an int in Python and aliased book 1 (#386); the guard
        # matches get_book's refusal.
        if not isinstance(book_id, int):
            raise TypeError(f"book_id must be an integer, got {type(book_id).__name__}")
        conn = self._notes_connect()
        if conn is None:
            return {}
        exists = self.conn.execute(
            "SELECT 1 FROM books WHERE id = ?", (int(book_id),)
        ).fetchone()
        if exists is None:
            return {}
        noted: dict[str, set[int]] = {}
        for row in conn.execute("SELECT colname, item FROM main.notes"):
            noted.setdefault(str(row["colname"]).lower(), set()).add(int(row["item"]))
        if not noted:
            return {}

        out: dict[str, list[tuple[int, str]]] = {}
        builtin_queries = (
            (
                "authors",
                (
                    "SELECT a.id, a.name FROM books_authors_link l "
                    "JOIN authors a ON a.id = l.author WHERE l.book = ? ORDER BY l.id"
                ),
                True,
            ),
            (
                "series",
                (
                    "SELECT s.id, s.name FROM books_series_link l "
                    "JOIN series s ON s.id = l.series WHERE l.book = ? ORDER BY l.id"
                ),
                False,
            ),
            (
                "publisher",
                (
                    "SELECT p.id, p.name FROM books_publishers_link l "
                    "JOIN publishers p ON p.id = l.publisher WHERE l.book = ? ORDER BY l.id"
                ),
                False,
            ),
            (
                "tags",
                (
                    "SELECT t.id, t.name FROM books_tags_link l "
                    "JOIN tags t ON t.id = l.tag WHERE l.book = ? ORDER BY t.name"
                ),
                False,
            ),
        )
        for colname, sql, unpipe in builtin_queries:
            ids_with_notes = noted.get(colname)
            if not ids_with_notes:
                continue
            try:
                rows = self.conn.execute(sql, (int(book_id),)).fetchall()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                continue
            matches = [
                (
                    int(r[0]),
                    unpipe_author(str(r[1])) if unpipe else str(r[1]),
                )
                for r in rows
                if int(r[0]) in ids_with_notes
            ]
            if matches:
                out[colname] = matches

        for col in self.get_custom_columns().values():
            if not col.get("normalized") or col.get("datatype") not in (
                "text",
                "series",
                "enumeration",
            ):
                continue
            key = "#" + str(col["label"]).lower()
            ids_with_notes = noted.get(key)
            if not ids_with_notes:
                continue
            cid = int(col["id"])
            try:
                rows = self.conn.execute(
                    f"SELECT c.id, c.value FROM books_custom_column_{cid}_link l "
                    f"JOIN custom_column_{cid} c ON c.id = l.value "
                    f"WHERE l.book = ? ORDER BY c.value",
                    (int(book_id),),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                continue
            matches = [
                (int(r[0]), str(r[1])) for r in rows if int(r[0]) in ids_with_notes
            ]
            if matches:
                out[key] = matches
        return out

    def _note_resource_metadata(
        self, resource_path: str, algorithm: str, digest: str
    ) -> tuple[str | None, str]:
        """Return ``(filename_or_None, mime_type)`` for one resolved note resource."""
        filename: str | None = None
        meta_path = resource_path + ".metadata"
        # A symlinked .metadata sidecar is refused like the resource
        # files themselves (#413): the name it carries must come from
        # inside .calnotes/resources/, never from a link's target.
        if not os.path.islink(meta_path) and os.path.isfile(meta_path):
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
                if isinstance(meta, dict) and isinstance(meta.get("name"), str):
                    filename = meta["name"].strip() or None
            except OSError, ValueError:
                filename = None
        if filename is None:
            conn = self._notes_connect()
            if conn is not None:
                try:
                    row = conn.execute(
                        "SELECT name FROM main.resources WHERE hash = ? LIMIT 1",
                        (f"{algorithm}:{digest}",),
                    ).fetchone()
                    if row and isinstance(row["name"], str) and row["name"].strip():
                        filename = row["name"].strip()
                except sqlite3.OperationalError as exc:
                    if not _is_schema_error(exc):
                        raise
        mime: str | None = None
        if filename:
            mime, _ = mimetypes.guess_type(filename)
        if not mime:
            try:
                with open(resource_path, "rb") as f:
                    head = f.read(16)
                fmt = sniff_image_format(head)
                if fmt == "jpg":
                    mime = "image/jpeg"
                elif fmt == "png":
                    mime = "image/png"
            except OSError:
                pass
        return filename, (mime or "application/octet-stream")

    def export_note_html(self, colname: str, item_id: int) -> str | None:
        """Export one entity note's HTML with ``calres://`` attachments inlined.

        Replaces ``calres://<alg>/<digest>`` URIs with self-contained
        ``data:<mime>;base64,...`` URIs and adds ``data-filename`` from the
        resource metadata sidecar when present. Malformed resource hashes and
        out-of-root/linked resource paths raise ``ValueError`` via
        :meth:`get_note_resource_path`. Returns None when the note is absent.
        """
        # True is an int in Python and aliased item 1 (#386, #413).
        if isinstance(item_id, bool) or not isinstance(item_id, int):
            raise TypeError(f"item_id must be an integer, got {type(item_id).__name__}")
        notes = self.get_entity_notes(item=int(item_id), colname=str(colname))
        if not notes:
            return None
        doc = str(notes[0].get("doc") or "")

        resolved_cache: dict[str, tuple[str, str | None] | None] = {}

        def _resolve(uri: str) -> tuple[str, str | None] | None:
            if uri in resolved_cache:
                return resolved_cache[uri]
            path = self.get_note_resource_path(uri)
            if path is None:
                resolved_cache[uri] = None
                return None
            match = _NOTE_RESOURCE_URI.fullmatch(uri)
            assert match is not None
            algorithm, digest = match.groups()
            filename, mime = self._note_resource_metadata(path, algorithm, digest)
            with open(path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
            result = (f"data:{mime};base64,{b64}", filename)
            resolved_cache[uri] = result
            return result

        # Validate every calres:// span up front so malformed/escaped hashes
        # always raise even outside standard quoted attributes.
        for span_match in _CALRES_SPAN_RE.finditer(doc):
            _resolve(span_match.group(0))

        def _replace_tag(match: re.Match[str]) -> str:
            pre, quote, uri, _q2, post, close = match.groups()
            entry = _resolve(uri)
            if entry is None:
                return match.group(0)
            data_uri, filename = entry
            extra = ""
            if (
                filename
                and "data-filename=" not in pre.lower()
                and "data-filename=" not in post.lower()
            ):
                extra = f' data-filename="{_html.escape(filename, quote=True)}"'
            return f"{pre}{quote}{data_uri}{quote}{post}{extra}{close}"

        rendered = _HTML_TAG_WITH_CALRES_RE.sub(_replace_tag, doc)

        def _replace_bare(match: re.Match[str]) -> str:
            uri = match.group(0)
            entry = _resolve(uri)
            return entry[0] if entry is not None else uri

        return _CALRES_SPAN_RE.sub(_replace_bare, rendered)

    def export_note_text(self, colname: str, item_id: int) -> str | None:
        """Export one entity note as plain text via :func:`helpers.strip_html`."""
        # True is an int in Python and aliased item 1 (#386, #413).
        if isinstance(item_id, bool) or not isinstance(item_id, int):
            raise TypeError(f"item_id must be an integer, got {type(item_id).__name__}")
        notes = self.get_entity_notes(item=int(item_id), colname=str(colname))
        if not notes:
            return None
        return strip_html(notes[0].get("doc"))

    def search_notes_text(
        self,
        query: str,
        *,
        colname: str | None = None,
        snippets: bool = False,
        match_start: str = "",
        match_end: str = "",
        snippet_size: int = 32,
    ) -> list[dict[str, Any]]:
        """Case- and accent-folded full-text scan over ``.calnotes/notes.db``.

        Scans ``notes.searchable_text`` (falling back to stripped ``doc`` when
        ``searchable_text`` is absent or empty), returning
        ``[{"colname", "item", "name", "snippet"}]`` sorted by
        ``(colname, name, item)``. Empty queries raise ``ValueError``.
        """
        needle = _fold((query or "").strip())
        if not needle:
            raise ValueError("Search query must not be empty")
        conn = self._notes_connect()
        if conn is None:
            return []
        cols = {row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()}
        has_searchable = "searchable_text" in cols
        select = (
            "SELECT item, colname, searchable_text, doc FROM main.notes"
            if has_searchable
            else "SELECT item, colname, NULL AS searchable_text, doc FROM main.notes"
        )
        params: list[Any] = []
        if colname is not None:
            select += " WHERE lower(colname) = ?"
            params.append(str(colname).strip().lower())
        name_maps: dict[str, dict[int, str]] = {}
        out: list[dict[str, Any]] = []
        for row in conn.execute(select, params):
            raw_text = row["searchable_text"]
            text = (
                str(raw_text)
                if isinstance(raw_text, str) and raw_text.strip()
                else strip_html(row["doc"])
            )
            if not text or needle not in _fold(text):
                continue
            col = str(row["colname"])
            item_id = int(row["item"])
            nmap = name_maps.get(col.lower())
            if nmap is None:
                nmap = name_maps[col.lower()] = self._note_entity_name_map(col)
            snippet = (
                _extract_folded_snippet(
                    text,
                    query.strip(),
                    match_start=match_start,
                    match_end=match_end,
                    snippet_size=snippet_size,
                )
                if snippets
                else None
            )
            out.append(
                {
                    "colname": col,
                    "item": item_id,
                    "name": nmap.get(item_id),
                    "snippet": snippet,
                }
            )
        out.sort(
            key=lambda e: (
                e["colname"].lower(),
                (e["name"] or "").lower(),
                e["item"],
            )
        )
        return out

    def get_annotations(
        self,
        book_id: int | None = None,
        *,
        sort_by_cfi: bool = False,
        book_ids: Iterable[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Extract e-reader highlights, bookmarks and notes.

        Reads the ``annotations`` table (populated by Calibre's wireless
        reader driver and the viewer). Returns a list of dicts with keys
        ``id``, ``book``, ``format``, ``user_type``, ``user``, ``timestamp``,
        ``annot_id``, ``annot_type`` and ``annot_data`` (decoded JSON when the
        payload parses, else the raw string). Pass ``sort_by_cfi=True`` to
        order each book's annotations in EPUB CFI reading order instead of
        timestamp order (issue #35). Older databases without the table return
        an empty list.
        """
        cur = self.conn.cursor()
        sql = (
            "SELECT id, book, format, user_type, user, timestamp, annot_id, "
            "annot_type, annot_data FROM annotations"
        )
        conditions, params = _annotation_scope(book_id, book_ids, "book")
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY book, timestamp, id"
        try:
            cur.execute(sql, params)
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        out: list[dict[str, Any]] = []
        for row in cur.fetchall():
            rec = dict(row)
            data = rec.get("annot_data")
            if isinstance(data, str):
                with contextlib.suppress(json.JSONDecodeError, TypeError):
                    rec["annot_data"] = json.loads(data)
            out.append(rec)
        if sort_by_cfi:
            out.sort(
                key=lambda r: (
                    r.get("book") or 0,
                    annotation_sort_key(r),
                    r.get("id") or 0,
                )
            )
        return out

    def export_annotations_markdown(
        self,
        book_id: int | None = None,
        *,
        book_ids: Iterable[int] | None = None,
        as_markdown: bool = True,
        link_prefix: str | None = None,
        include_removed: bool = False,
        user_type: str | None = None,
        user: str | None = None,
    ) -> str:
        """Render annotations in chapter and CFI order, grouped by book."""
        rows = self._export_annotation_rows(
            book_id, book_ids, user_type, user, include_removed
        )
        if book_id is not None:
            return annotations_to_markdown(
                rows,
                as_markdown=as_markdown,
                link_prefix=link_prefix,
                sort_by_cfi=False,
                include_removed=include_removed,
            )
        if not rows:
            return ""
        grouped = {}
        for row in rows:
            grouped.setdefault(row["book"], []).append(row)
        if self._books_by_id is not None:
            titles = {
                book: self._books_by_id[book]["title"]
                for book in grouped
                if book in self._books_by_id
            }
        else:
            titles = dict(
                self.conn.execute(
                    "SELECT id, title FROM books WHERE id IN (SELECT value FROM json_each(?))",
                    (json.dumps(list(grouped)),),
                )
            )
        sections = []
        for group, book_rows in grouped.items():
            title = titles.get(group) or f"Book {group}"
            label = " ".join(title.split())
            body = annotations_to_markdown(
                book_rows,
                as_markdown=as_markdown,
                link_prefix=link_prefix,
                sort_by_cfi=False,
                include_removed=include_removed,
            ).strip()
            if body:
                prefix = "# " if as_markdown else ""
                sections.append(f"{prefix}{label}\n\n{body}")
        return "\n\n".join(sections) + ("\n" if sections else "")

    def _export_annotation_rows(
        self,
        book_id: int | None,
        book_ids: Iterable[int] | None,
        user_type: str | None,
        user: str | None,
        include_removed: bool,
    ) -> list[dict[str, Any]]:
        rows = (
            self.get_annotations(book_id, sort_by_cfi=True)
            if book_ids is None
            else self.get_annotations(book_id, sort_by_cfi=True, book_ids=book_ids)
        )
        return [
            row
            for row in rows
            if (user_type is None or row["user_type"] == user_type)
            and (user is None or row["user"] == user)
            and isinstance(row["annot_data"], dict)
            and (include_removed or not row["annot_data"].get("removed"))
        ]

    def export_annotations_collection(
        self,
        *,
        book_ids: Iterable[int] | None = None,
        user_type: str | None = None,
        user: str | None = None,
        annotation_type: str | None = None,
    ) -> dict[str, Any]:
        """Return the Calibre v1 JSON collection shape for active annotations."""
        result = []
        for row in self._export_annotation_rows(None, book_ids, user_type, user, False):
            if annotation_type is not None and row["annot_type"] != annotation_type:
                continue
            if row["annot_type"] not in ("bookmark", "highlight"):
                continue
            result.append(
                dict(
                    row["annot_data"],
                    book_id=row["book"],
                    format=row["format"],
                    user_type=row["user_type"],
                    user=row["user"],
                )
            )
        return {"type": _COLLECTION_TYPE, "version": 1, "annotations": result}

    def get_last_read_positions(
        self,
        book_id: int | None = None,
        *,
        fmt: str | None = None,
        user: str | None = None,
        order_by: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Map reading progress per device from ``last_read_positions``.

        Each row carries ``book``, ``format``, ``user``, ``device``, ``cfi``,
        ``epoch`` (unix seconds — sort key for "most recent") and
        ``pos_frac`` (0.0-1.0 progress fraction). Columns follow Calibre's
        real schema exactly (there is no ``user_type`` and the time column is
        ``epoch``, not ``epoch_time``). The 1.25 filters mirror upstream's:
        ``fmt``/``user`` narrow the rows (format case-insensitive),
        ``order_by`` accepts ``"pos_frac"`` or ``"epoch"`` (descending, the
        most-progressed / most-recent first) and ``limit`` caps the count
        -- the "where was I in THIS book" read. Rows default to
        ``ORDER BY book, device``. Any other ``order_by`` raises ValueError,
        and ``limit`` must be a non-negative integer.
        """
        _reject_boolean_book_id(book_id)
        _check_limit(limit)
        if order_by not in (None, "pos_frac", "epoch"):
            raise ValueError(
                f"Unknown order_by {order_by!r}. Available: 'pos_frac', 'epoch'"
            )
        cur = self.conn.cursor()
        sql = (
            "SELECT id, book, format, user, device, cfi, epoch, pos_frac "
            "FROM last_read_positions"
        )
        conds: list[str] = []
        params: list[Any] = []
        if book_id is not None:
            # True is an int in Python and aliased book 1 (#386, #413).
            if not isinstance(book_id, int):
                raise TypeError(
                    f"book_id must be an integer, got {type(book_id).__name__}"
                )
            conds.append("book = ?")
            params.append(book_id)
        if fmt:
            conds.append("format = ?")
            params.append(fmt.upper())
        if user:
            conds.append("user = ?")
            params.append(user)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        if order_by is not None:
            sql += f" ORDER BY {order_by} DESC"
        else:
            sql += " ORDER BY book, device"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        try:
            cur.execute(sql, tuple(params))
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        return [dict(row) for row in cur.fetchall()]

    def get_plugin_data(
        self, book_id: int | None = None, name: str | None = None
    ) -> list[dict[str, Any]]:
        """Read third-party plugin payloads from ``books_plugin_data``.

        Plugins such as Goodreads sync or WordCount store their values here
        keyed by ``name`` (e.g. ``goodreads_id``, ``wordcount``, ``pages``).
        Filter by ``name`` to pull one metric across the library.
        """
        _reject_boolean_book_id(book_id)
        cur = self.conn.cursor()
        sql = "SELECT book, name, val FROM books_plugin_data"
        conds, params = [], []
        if book_id is not None:
            conds.append("book = ?")
            params.append(book_id)
        if name is not None:
            conds.append("name = ?")
            params.append(name)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY book, name"
        try:
            cur.execute(sql, tuple(params))
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        return [dict(row) for row in cur.fetchall()]

    def get_book_storage(
        self,
        book_id: int,
        fmt: str,
        *,
        user_type: str = "local",
        user: str = "viewer",
    ) -> dict[str, Any] | None:
        """One book's viewer localStorage entry (upstream
        ``Cache.book_storage_for_book``; the read half of
        :meth:`cquarry.write.WritableCalibreDB.set_book_storage`'s table).

        Returns ``{'timestamp': float, 'data': {key: value}}`` -- the
        timestamp from the row's REAL column reassembled with the JSON-
        decoded ``data`` column, exactly upstream's reassembly -- or None
        when no row exists, the schema predates the (newer-Calibre) table,
        or the stored payload fails upstream's validation (a str->str map;
        invalid rows are what upstream's viewer also answers None to).
        ``fmt`` is case-insensitive.
        """
        _reject_boolean_book_id(book_id)
        fmt = (fmt or "").strip().upper()
        if not fmt:
            raise ValueError("Book-storage format must not be empty")
        cur = self.conn.cursor()
        try:
            row = cur.execute(
                "SELECT timestamp, data FROM book_storage WHERE book = ? "
                "AND format = ? AND user_type = ? AND user = ?",
                (book_id, fmt, user_type, user),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return None  # schema predates the table
        if row is None:
            return None
        try:
            data = json.loads(row["data"])
        except json.JSONDecodeError, TypeError:
            return None
        if not isinstance(data, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in data.items()
        ):
            return None  # upstream validate_book_storage's rule
        try:
            timestamp = float(row["timestamp"])
        except TypeError, ValueError:
            return None
        return {"timestamp": timestamp, "data": data}

    def get_conversion_profiles(
        self, book_id: int | None = None
    ) -> list[dict[str, Any]]:
        """List books with manual conversion overrides.

        Reads the ``conversion_options`` table. The ``data`` column is
        Calibre's pickled recipe blob; it is surfaced as raw bytes under
        ``data`` (and its length under ``data_size``) so consumers can detect
        overrides without unpickling untrusted payloads.
        """
        _reject_boolean_book_id(book_id)
        cur = self.conn.cursor()
        sql = "SELECT book, format, data FROM conversion_options"
        params: tuple = ()
        if book_id is not None:
            sql += " WHERE book = ?"
            params = (book_id,)
        sql += " ORDER BY book, format"
        try:
            cur.execute(sql, params)
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        out: list[dict[str, Any]] = []
        for row in cur.fetchall():
            rec = dict(row)
            blob = rec.get("data")
            rec["data_size"] = len(blob) if isinstance(blob, (bytes, bytearray)) else 0
            out.append(rec)
        return out

    def _fts_connect(self) -> sqlite3.Connection | None:
        """Open the library's full-text-search.db read-only (cached).

        Same lock-escape as metadata.db: a locked sidecar is snapshot-copied
        (with ``-wal``/``-shm``) and read from the copy. A missing sidecar,
        or one without the plain ``books_text`` table, is cached as absent so
        every sidecar read degrades to empty instead of erroring. Only the
        plain table is readable here: the FTS5 index tables tokenize through
        Calibre's custom ``calibre`` tokenizer, which does not exist in the
        stdlib sqlite build.
        """
        if self._fts_missing:
            return None
        if self._fts_conn is not None:
            return self._fts_conn
        path = os.path.join(os.path.dirname(self.db_path), "full-text-search.db")
        if not os.path.exists(path):
            self._fts_missing = True
            return None
        self._fts_conn, self._fts_tmp_path = _open_ro_with_snapshot(
            path,
            "SELECT 1 FROM books_text LIMIT 1",
            prefix="cquarry_fts_",
            leash=self.SNAPSHOT_LEASH,
            locked_notice="NOTE: full-text-search.db is locked (Calibre is running). Reading from a snapshot copy.",
            optional=True,
        )
        if self._fts_tmp_path is not None:
            # Issue #221: the snapshot copy joins the GC ownership cell.
            self._track_sidecar_snapshot(self._fts_conn, self._fts_tmp_path)
        self._fts_missing = self._fts_conn is None
        return self._fts_conn

    def get_book_text(self, book_id: int, fmt: str) -> dict[str, Any] | None:
        """One format's extracted plain text from ``full-text-search.db``.

        Returns the sidecar's plain ``books_text`` row (``book``, ``format``,
        ``format_size``, ``format_hash``, ``searchable_text``, ``text_size``,
        ``text_hash``, ``err_msg``, ``timestamp``) or None when the sidecar
        is absent or the (book, format) pair has no row. ``fmt`` is
        case-insensitive. The text is what Calibre extracted for its reader
        search; ``err_msg`` is non-empty when extraction failed (see
        :func:`cquarry.integrity.find_failed_text_extraction`). No FTS5
        machinery is involved: the index tables are unqueryable outside
        Calibre, the plain table is all there is here.
        """
        _reject_boolean_book_id(book_id)
        conn = self._fts_connect()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT book, format, format_size, format_hash, searchable_text, "
                "text_size, text_hash, err_msg, timestamp "
                "FROM books_text WHERE book = ? AND upper(format) = upper(?)",
                (book_id, fmt),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return None  # sidecar lost its table mid-session: degrade
        return dict(row) if row is not None else None

    def get_text_extractions(self, book_id: int | None = None) -> list[dict[str, Any]]:
        """Bulk extraction-status rows from the FTS sidecar, WITHOUT the text.

        One dict per ``books_text`` row carrying ``book``, ``format``,
        ``format_size``, ``format_hash``, ``text_size``, ``text_hash``,
        ``err_msg`` and ``timestamp`` -- everything except
        ``searchable_text``, which can be megabytes per format (read one
        row's text via :meth:`get_book_text`). Feeds integrity predicates
        (``err_msg``) and format-hash change detection. Empty list when the
        sidecar is absent or the schema predates the table.
        """
        _reject_boolean_book_id(book_id)
        conn = self._fts_connect()
        if conn is None:
            return []
        sql = (
            "SELECT book, format, format_size, format_hash, text_size, "
            "text_hash, err_msg, timestamp FROM books_text"
        )
        params: tuple = ()
        if book_id is not None:
            sql += " WHERE book = ?"
            params = (book_id,)
        sql += " ORDER BY book, format"
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        return [dict(r) for r in rows]

    def fts_indexing_progress(self) -> tuple[int, int]:
        """Return the dirty-format count and the catalogue format count."""
        conn = self._fts_connect()
        if conn is None:
            return (0, 0)
        try:
            remaining = conn.execute("SELECT COUNT(*) FROM dirtied_formats").fetchone()[
                0
            ]
            total = self.conn.execute("SELECT COUNT(*) FROM data").fetchone()[0]
        except sqlite3.OperationalError as error:
            if not _is_schema_error(error):
                raise
            return (0, 0)
        return remaining, total

    def search_book_text(
        self,
        query: str,
        *,
        fmt: str | None = None,
        ids: set[int] | None = None,
        snippets: bool = False,
        match_start: str = "",
        match_end: str = "",
        snippet_size: int = 64,
    ) -> dict[int, set[str]] | dict[int, dict[str, str]]:
        """Python-side content search over the sidecar's extracted text.

        Case- and accent-folded substring match (the search engine's default
        text semantics) of ``query`` against each format's
        ``searchable_text``; returns ``{book_id: {FORMAT, ...}}`` naming the
        formats that matched. ``fmt`` restricts to one format; ``ids``
        restricts the book set (the usual ``search()``-then-look-inside
        composition). An empty query raises ValueError. The scan is linear
        over the sidecar's rows -- the FTS5 index is unqueryable outside
        Calibre (custom tokenizer), so this read IS the content index here.
        With snippets, each matching format maps to an excerpt containing
        the marked match. The result is empty when the sidecar is absent.
        """
        checked_ids = _checked_book_ids(ids)
        ids = set(checked_ids) if checked_ids is not None else None
        q = _fold(query or "")
        if not q:
            raise ValueError("query must not be empty")
        if snippets and snippet_size <= 0:
            raise ValueError("snippet_size must be positive")
        conn = self._fts_connect()
        if conn is None:
            return {}
        sql = "SELECT book, format, searchable_text FROM books_text"
        params: tuple = ()
        if fmt is not None:
            sql += " WHERE upper(format) = upper(?)"
            params = (fmt,)
        sql += " ORDER BY book, format"
        out: dict[int, set[str]] = {}
        excerpts: dict[int, dict[str, str]] = {}
        try:
            for row in conn.execute(sql, params):
                if ids is not None and row["book"] not in ids:
                    continue
                text = row["searchable_text"]
                if text and q in _fold(text):
                    if snippets:
                        excerpt = _extract_folded_snippet(
                            text,
                            query,
                            match_start=match_start,
                            match_end=match_end,
                            snippet_size=snippet_size,
                        )
                        if excerpt is not None:
                            excerpts.setdefault(row["book"], {})[
                                row["format"].upper()
                            ] = excerpt
                    else:
                        out.setdefault(row["book"], set()).add(row["format"].upper())
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}
        return excerpts if snippets else out

    def _annotations_text(self, book_id: int) -> str:
        """Concatenated annotation searchable text for one book (cached).

        Feeds the ``annotations:`` search location. Empty string when the
        book has no annotations or the schema predates the table. Within a
        stored ``searchable_text``, an annotation's notes follow its
        highlighted text joined by ``\n\x1f\n`` (LF, ASCII unit separator,
        LF; upstream ``annot_db_data``). The map loads in ONE query for the
        whole library (the per-book query was an N+1: one annotations:
        token swept the library one probe per book).
        """
        if self._annotations_text_cache is None:
            rows: dict[int, list[str]] = {}
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT book, searchable_text FROM annotations "
                    "WHERE searchable_text IS NOT NULL ORDER BY id"
                )
                for r in cur.fetchall():
                    if r[1]:
                        rows.setdefault(r[0], []).append(r[1])
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                # schema predates the table
            self._annotations_text_cache = {
                book: "\n".join(parts) for book, parts in rows.items()
            }
        return self._annotations_text_cache.get(book_id, "")

    def search_annotations(
        self,
        query: str,
        *,
        book_id: int | None = None,
        stemmed: bool = True,
        limit: int | None = None,
        book_ids: Iterable[int] | None = None,
        user_type: str | None = None,
        user: str | None = None,
        annotation_type: str | None = None,
        ignore_removed: bool = True,
        include_snippets: bool = False,
        highlight_start: str = "",
        highlight_end: str = "",
        snippet_size: int = 32,
    ) -> list[dict[str, Any]]:
        """FTS5 annotation search over ``annotations_fts`` /
        ``annotations_fts_stemmed`` (issue #35; Brandon's recorded
        2026-12-01 reversal: these two tables use SQLite's BUILT-IN
        ``unicode61`` / ``porter unicode61`` tokenizers -- no custom C
        tokenizer -- so they are fully queryable outside Calibre, unlike
        the full-text-search.db side whose ``calibre`` tokenizer keeps
        that sidecar opaque).

        ``query`` is raw FTS5 MATCH syntax (the caller's responsibility;
        an FTS5 syntax error surfaces as ``sqlite3.OperationalError``).
        Rows carry the annotation columns joined back from ``annotations``.
        ``annot_data`` holds the raw JSON text and ``rank`` is the FTS5
        bm25 rank, best first. ``book_id`` scopes to one book,
        ``stemmed=False`` searches the unstemmed table, ``limit`` caps the
        rows and must be a non-negative integer. Empty list on schemas
        without the required FTS tables or annotation columns (the indexes
        arrived with Calibre 6), or on an empty query.
        """
        _check_limit(limit)
        if not (query or "").strip():
            _reject_boolean_book_id(book_id)
            _checked_book_ids(book_ids)
            return []
        table = "annotations_fts_stemmed" if stemmed else "annotations_fts"
        select = (
            "SELECT a.id, a.book, a.format, a.user_type, a.user,"
            " a.timestamp, a.annot_id, a.annot_type, a.annot_data, rank"
        )
        head_params: list[Any] = []
        if include_snippets:
            if not 1 <= snippet_size <= 64:
                raise ValueError("snippet_size must be from 1 to 64")
            select += f", snippet({table}, 0, ?, ?, '…', ?) AS snippet"
            head_params.extend((highlight_start, highlight_end, snippet_size))
        # Issue #226: the WHERE half is the shared builder, so the row
        # search and the count can never diverge; the row path keeps its
        # projection, ranking, and limit.
        filter_sql, filter_params = _annotation_match_filter(
            table,
            query,
            book_id=book_id,
            book_ids=book_ids,
            user_type=user_type,
            user=user,
            annotation_type=annotation_type,
            ignore_removed=ignore_removed,
        )
        sql = select + filter_sql
        params = head_params + filter_params
        sql += " ORDER BY rank"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        try:
            rows = self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as e:
            if not _missing_annotation_schema(e, self.conn, sql, params):
                raise
            return []
        results = [dict(row) for row in rows]
        if include_snippets:
            for row in results:
                row["snippet"] = (row["snippet"] or "").replace("\x1f", " ")
        return results

    def annotation_search_count(
        self,
        query: str,
        *,
        book_id: int | None = None,
        stemmed: bool = True,
        book_ids: Iterable[int] | None = None,
        user_type: str | None = None,
        user: str | None = None,
        annotation_type: str | None = None,
        ignore_removed: bool = True,
    ) -> int:
        """How many annotations match the FTS5 ``query`` (issue #35) --
        the COUNT half of :meth:`search_annotations` without fetching
        rows or building snippets. The scope keywords mirror the row
        search (``book_ids``/``user_type``/``user``/``annotation_type``/
        ``ignore_removed`` added in 2.18.0, issue #212) and share its
        filter construction, so a scoped count and an unbounded scoped
        row search answer the same request. 0 on schemas without the
        required FTS tables or annotation columns, or on an empty query.
        """
        if not (query or "").strip():
            _reject_boolean_book_id(book_id)
            _checked_book_ids(book_ids)
            return 0
        table = "annotations_fts_stemmed" if stemmed else "annotations_fts"
        # Issue #226: one WHERE builder with the row search; COUNT(*) with
        # no ranking or row materialization.
        sql, params = _annotation_match_filter(
            table,
            query,
            book_id=book_id,
            book_ids=book_ids,
            user_type=user_type,
            user=user,
            annotation_type=annotation_type,
            ignore_removed=ignore_removed,
        )
        sql = "SELECT COUNT(*)" + sql
        try:
            return self.conn.execute(sql, params).fetchone()[0]
        except sqlite3.OperationalError as e:
            if not _missing_annotation_schema(e, self.conn, sql, params):
                raise
            return 0

    def get_annotations_decoded(
        self, book_id: int | None = None
    ) -> list[dict[str, Any]]:
        """The renderer-facing annotation view (1.23): Calibre's raw
        annotations rows projected onto the fields a detail pane shows.

        One dict per annotation carrying ``book``, ``format``, ``kind``
        (the raw ``annot_type``), ``annot_id``, ``timestamp``, and the
        decoded payload's ``text`` (the highlighted passage), ``notes``,
        and ``title`` (bookmarks), each None when the payload lacks it.
        Renders the same content :meth:`get_annotations` returns without
        every consumer re-learning ``annot_data``'s shape. Empty list on
        schemas predating the table.
        """
        out: list[dict[str, Any]] = []
        for row in self.get_annotations(book_id):
            data = row.get("annot_data")
            if not isinstance(data, dict):
                data = {}

            out.append(
                {
                    "book": row.get("book"),
                    "format": row.get("format"),
                    "kind": row.get("annot_type"),
                    "annot_id": row.get("annot_id"),
                    "timestamp": row.get("timestamp"),
                    # Upstream stores a highlight's passage under
                    # `highlighted_text` (annotations.py/backend.py); the old
                    # bare `text` probe read None on every real highlight
                    # (issue #34.1).
                    "text": _text_or_none(data.get("highlighted_text")),
                    "notes": _text_or_none(data.get("notes")),
                    "title": _text_or_none(data.get("title")),
                }
            )
        return out

    def get_annotations_filtered(
        self,
        *,
        book_id: int | None = None,
        book_ids: Iterable[int] | None = None,
        user_type: str | None = None,
        user: str | None = None,
        kind: str | None = None,
        annotation_type: str | None = None,
        style: dict[str, str] | None = None,
        include_removed: bool = False,
        ignore_removed: bool | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """The annotation conveniences in one read (upstream
        ``Cache.all_annotations``): :meth:`get_annotations_decoded`'s rows
        plus ``user_type``/``user``/``removed``, filtered.

        ``user_type``/``user`` scope to one device account (both must match
        when given), ``kind`` filters the annotation type (``highlight``,
        ``bookmark``, ...), and ``style`` keeps only highlights whose stored
        style carries every given key/value (upstream's exact-dict-match
        rule, e.g. ``{"kind": "color", "which": "yellow"}``). Removed
        annotations are tombstones -- Calibre's own deletes rewrite the
        payload to a ``removed: True`` skeleton and blank the searchable
        text -- and are hidden unless ``include_removed`` is set (upstream's
        ``ignore_removed`` default keeps them; the renderer-facing read
        hides them and opts in). Rows order by book, then timestamp, then
        id -- :meth:`get_annotations`' order -- and ``limit`` takes the
        first N of that ordering. Empty list on schemas predating the
        table, like every annotations read.
        """
        _reject_boolean_book_id(book_id)
        book_ids = _checked_book_ids(book_ids, require_int=True)
        if limit is not None and limit <= 0:
            return []
        if annotation_type is not None:
            if kind is not None and kind != annotation_type:
                raise ValueError("kind and annotation_type disagree")
            kind = annotation_type
        if ignore_removed is not None:
            include_removed = not ignore_removed
        rows = (
            self.get_annotations(book_id)
            if book_ids is None
            else self.get_annotations(book_id, book_ids=book_ids)
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            if user_type is not None and row.get("user_type") != user_type:
                continue
            if user is not None and row.get("user") != user:
                continue
            if kind is not None and row.get("annot_type") != kind:
                continue
            data = row.get("annot_data")
            if not isinstance(data, dict):
                data = {}

            removed = bool(data.get("removed"))
            if removed and not include_removed:
                continue
            if style is not None:
                stored = data.get("style")
                if not isinstance(stored, dict) or not all(
                    stored.get(k) == v for k, v in style.items()
                ):
                    continue
            out.append(
                {
                    "book": row.get("book"),
                    "format": row.get("format"),
                    "kind": row.get("annot_type"),
                    "annot_id": row.get("annot_id"),
                    "timestamp": row.get("timestamp"),
                    # Upstream stores a highlight's passage under
                    # `highlighted_text` (issue #34.1, see the decoded read).
                    "text": _text_or_none(data.get("highlighted_text")),
                    "notes": _text_or_none(data.get("notes")),
                    "title": _text_or_none(data.get("title")),
                    "user_type": row.get("user_type"),
                    "user": row.get("user"),
                    "removed": removed,
                }
            )
            if limit is not None and len(out) >= limit:
                break
        return out

    def get_annotation_users(self) -> list[tuple[str, str]]:
        """Every ``(user_type, user)`` account holding annotations, sorted.

        The discovery half of the filtered read (upstream
        ``all_annotation_users``): what a frontend offers as the
        "whose highlights" picker. Empty list on schemas predating the
        table.
        """
        try:
            rows = self.conn.execute(
                "SELECT DISTINCT user_type, user FROM annotations "
                "ORDER BY user_type, user"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        return [(r["user_type"], r["user"]) for r in rows]

    def get_annotation_types(self) -> list[str]:
        """Every annotation type present (upstream
        ``all_annotation_types``): ``highlight``, ``bookmark``, ... sorted.
        Empty list on schemas predating the table.
        """
        try:
            rows = self.conn.execute(
                "SELECT DISTINCT annot_type FROM annotations "
                "WHERE annot_type IS NOT NULL ORDER BY annot_type"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return []
        return [r["annot_type"] for r in rows]

    def get_annotation_styles(self) -> list[dict[str, Any]]:
        """The highlight styles this library actually holds (the DB half of
        upstream ``all_annotation_styles``).

        Each highlight payload can carry a ``style`` dict (``kind`` =
        color/decoration, ``which`` = the viewer's name); since 1.29.9
        (issue #34.3) custom highlight styles (``type`` = ``custom``,
        keyed by ``friendly_name`` or ``which``, upstream's keying) are
        folded in keyed ``kind: "custom"`` with their arbitrary fields
        (``light``/``dark``/``background-color``) preserved, instead of
        being dropped by the old bare kind/which probe; removed
        tombstones are excluded like upstream's ``$.removed IS NULL``
        discovery filter (review pass). The distinct
        values come back sorted, so a frontend can build a legend from
        what is really in the library. Upstream also folds in its
        viewer's builtin style catalog, which is GUI constants, not
        data -- the styles nobody used appear in Calibre's picker and
        not here.
        """
        styles: dict[tuple[str, str], dict[str, Any]] = {}
        for row in self.get_annotations():
            data = row.get("annot_data")
            if isinstance(data, dict):
                if data.get("removed"):
                    # Upstream's discovery filters tombstones
                    # (`$.removed IS NULL`); a deleted highlight's skeleton
                    # contributes no style.
                    continue
                style = data.get("style")
                if isinstance(style, dict):
                    if style.get("type") == "custom":
                        kind = "custom"
                        which = style.get("friendly_name") or style.get("which")
                    else:
                        kind = style.get("kind")
                        which = style.get("which")
                    if isinstance(kind, str) and isinstance(which, str):
                        key = (kind, which)
                        if key not in styles:
                            entry: dict[str, Any] = {"kind": kind, "which": which}
                            for field, value in style.items():
                                if field in ("kind", "type", "which", "friendly_name"):
                                    continue
                                if isinstance(value, (str, int, float, bool)):
                                    entry[field] = value
                            styles[key] = entry
        return sorted(styles.values(), key=lambda e: (e["kind"], e["which"]))
