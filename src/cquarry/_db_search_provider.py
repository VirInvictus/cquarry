"""Custom columns, preferences, virtual libraries, and MetadataProvider mixin."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime
from typing import Any
from warnings import deprecated

from cquarry._db_hydration import _is_schema_error
from cquarry.helpers import (
    DEFAULT_HIERARCHY_SEPARATOR,
    hierarchy_separators_from_pref,
    normalize_rating,
    unpipe_author,
)
from cquarry.search import (
    DT_BOOL,
    DT_DATE,
    DT_FLOAT,
    DT_INT,
    DT_RATING,
    DT_TEXT,
    DT_TEXT_MULTI,
    CompiledQuery,
    ParseException,
    SearchEngine,
)

# Sentinel distinguishing "cache not populated" from a cached None result.
_UNSET = object()


# Single-book composite reads allowed before a handle hydrates in bulk.
_COMPOSITE_SINGLE_LIMIT = 2

_COMPOSITE_CUSTOM_REF_RE = re.compile(r"#[A-Za-z0-9_]+")


def _hierarchy_separators(categories: Any, separators: Any) -> dict[str, str]:
    """Join the two hierarchy preferences into ``{category: separator}``."""
    if not isinstance(categories, (list, tuple, set, frozenset)):
        return {}
    seps = hierarchy_separators_from_pref(separators)
    return {
        name: seps.get(name, DEFAULT_HIERARCHY_SEPARATOR)
        for name in categories
        if isinstance(name, str)
    }


def _is_names_column(col: dict[str, Any]) -> bool:
    """True for Calibre's author-like multi-valued text custom columns
    (``datatype == 'text' and is_multiple and display.get('is_names')``)."""
    return (
        col.get("datatype") == "text"
        and bool(col.get("is_multiple"))
        and bool((col.get("display") or {}).get("is_names"))
    )


def _split_names(values: Any) -> list[str]:
    """Split author-like custom-column values on ``&`` (upstream
    ``ui_to_list = '&'``), preserving commas inside individual names."""
    items = values if isinstance(values, (list, tuple)) else [values]
    out: list[str] = []
    for item in items:
        if item is None:
            continue
        for part in str(item).split("&"):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out


def _decode_calibre_json(obj: dict) -> Any:
    """json.load's object_hook reviving Calibre's ``__class__``-tagged
    pref values (issue #35): ``set``, ``datetime.datetime`` (its ISO form,
    assumed UTC), and ``bytearray`` (base64) -- upstream ``from_json``
    (config_base.py:84). Anything else falls through unchanged, like
    upstream's hook."""
    custom = obj.get("__class__")
    value = obj.get("__value__")
    try:
        if custom == "set" and isinstance(value, list):
            return set(value)
        if custom == "datetime.datetime" and isinstance(value, str):
            return datetime.fromisoformat(value)
        if custom == "bytearray" and isinstance(value, str):
            import base64

            return bytearray(base64.b64decode(value, validate=True))
    except TypeError, ValueError:
        pass
    return obj


def _canonical_pref_name(name: str, names) -> str | None:
    """Match a preference name (VL or saved search) to its stored spelling.

    Case-, padding-, and surrounding-quote-insensitive: the same
    normalization :meth:`vl_expression` and :meth:`saved_search` apply, so
    ``" My VL "`` and ``'"My VL"'`` resolve to a KNOWN ``My VL`` instead of
    raising as unknown after the guard already blessed them.
    """
    low = name.strip().strip('"').strip().lower()
    for n in names:
        if n.strip().strip('"').strip().lower() == low:
            return n
    return None


# The ONE Calibre-column -> search-location translation (issue #210):
# datatype map, multi-value promotion for text/composite, and the guard
# letting a real #label_index column suppress the synthetic series index.
# Pure: the reader adapter feeds it from the cached schema, the writer's
# adapter from its own in-transaction rows.
_CUSTOM_DT_MAP = {
    "text": DT_TEXT,  # promoted to DT_TEXT_MULTI when is_multiple
    "comments": DT_TEXT,
    "enumeration": DT_TEXT,
    "series": DT_TEXT,
    "composite": DT_TEXT,  # promoted to DT_TEXT_MULTI when is_multiple
    "int": DT_INT,
    "float": DT_FLOAT,
    "rating": DT_RATING,
    "bool": DT_BOOL,
    "datetime": DT_DATE,
}


def _custom_locations_from_columns(
    columns: dict[str, tuple[str, bool]],
) -> dict[str, str]:
    """`{label_lower: (datatype, is_multiple)}` -> `{"#label": engine_dt}`
    plus the synthetic `#<series>_index` locations."""
    out: dict[str, str] = {}
    for label, (dt, is_multi) in columns.items():
        engine_dt = _CUSTOM_DT_MAP.get(dt)
        if engine_dt is None:
            continue
        if dt in ("text", "composite") and is_multi:
            engine_dt = DT_TEXT_MULTI
        out["#" + label] = engine_dt
        if dt == "series" and label + "_index" not in columns:
            out["#" + label + "_index"] = DT_FLOAT
    return out


class _SearchProviderMixin:
    def _custom_columns_schema(self) -> dict[str, bool]:
        """Which optional columns the custom_columns table has (cached).

        ``editable``/``display``/``normalized`` arrived after the earliest
        schemas; consumers on ancient databases get documented defaults
        instead of an OperationalError.
        """
        if self._cc_schema_cache is None:
            cols = {
                row[1] for row in self.conn.execute("PRAGMA table_info(custom_columns)")
            }
            self._cc_schema_cache = {
                "editable": "editable" in cols,
                "display": "display" in cols,
                "normalized": "normalized" in cols,
                "mark_for_delete": "mark_for_delete" in cols,
            }
        return self._cc_schema_cache

    def get_custom_columns(self) -> dict[str, dict[str, Any]]:
        """Return metadata for all custom columns, keyed by display name.

        Each value carries ``id``, ``label``, ``name``, ``datatype`` and
        ``is_multiple``, plus the display-config fields (cquarry >= 1.4):
        ``editable`` (bool), ``normalized`` (bool) and ``display`` — the
        decoded JSON blob holding ``enum_values``/``enum_colors``/
        ``composite_template`` etc. Schemas predating a column get the
        documented defaults (editable=True, normalized=False, display={}).

        The mapping stays keyed by display name (the historical key); column
        lookup that accepts ``#label`` or a bare label goes through
        :meth:`find_custom_column` / :meth:`load_custom_column`. The schema
        read is cached (one query per connection lifetime): every custom
        read path funnels through this mapping, and the old uncached probe
        inside per-book loops was an N+1 (issue #21). :meth:`refresh`
        clears the cache like every other.
        """
        if self._custom_cols_cache is None:
            self._custom_cols_cache = self._load_custom_columns()
        return self._custom_cols_cache

    def _load_custom_columns(self) -> dict[str, dict[str, Any]]:
        """The uncached schema probe behind :meth:`get_custom_columns`."""
        cur = self.conn.cursor()
        schema = self._custom_columns_schema()
        extra = []
        if schema["editable"]:
            extra.append("editable")
        if schema["normalized"]:
            extra.append("normalized")
        if schema["display"]:
            extra.append("display")
        if schema["mark_for_delete"]:
            extra.append("mark_for_delete")
        select = "SELECT id, label, name, datatype, is_multiple"
        if extra:
            select += ", " + ", ".join(extra)
        try:
            cur.execute(select + " FROM custom_columns")
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}
        out: dict[str, dict[str, Any]] = {}
        for row in cur.fetchall():
            rec = dict(row)
            rec.setdefault("editable", True)
            rec.setdefault("normalized", False)
            rec["mark_for_delete"] = bool(rec.get("mark_for_delete", False))
            raw_display = rec.pop("display", None) if schema["display"] else None
            decoded: Any = None
            if isinstance(raw_display, str) and raw_display.strip():
                try:
                    decoded = json.loads(raw_display)
                except json.JSONDecodeError:
                    decoded = None
            rec["display"] = decoded if isinstance(decoded, dict) else {}
            out[rec["name"]] = rec
        return out

    def find_custom_column(self, key: str) -> dict[str, Any] | None:
        """One custom-columns record by ``#label``, bare label, or display name.

        A leading ``#`` matches the ``label`` only (labels are unique, so that
        is never ambiguous). Otherwise an exact display-name match wins — the
        historical key, so existing callers keep working — and a bare label is
        the graceful fallback. Label matching is case-insensitive, mirroring
        the write module's ``_custom_column_meta``. Returns None when nothing
        matches.
        """
        cols = self.get_custom_columns()
        key = key.strip()
        if key.startswith("#"):
            want = key[1:].lower()
            return next((c for c in cols.values() if c["label"].lower() == want), None)
        if key in cols:
            return cols[key]
        return next(
            (c for c in cols.values() if c["label"].lower() == key.lower()), None
        )

    def load_custom_column(self, col_name: str) -> dict[int, Any]:
        """Load values for one custom column, addressed by ``#label``, bare
        label, or display name (see :meth:`find_custom_column`). Returns
        {book_id: value(s)}."""
        col = self.find_custom_column(col_name)
        if col is None:
            cols = self.get_custom_columns()
            raise ValueError(
                f"Custom column '{col_name}' not found. Available (name → #label): "
                + ", ".join(f"{c['name']} (#{c['label']})" for c in cols.values())
            )
        if col["datatype"] == "composite":
            # The documented answer instead of a stderr warning from a
            # failed value-table probe: composite columns are computed by
            # Calibre's template engine and have no storage to read.
            return {}

        # int() before any f-string SQL: a corrupt store's TEXT id must hit
        # the table names as a number, never as raw SQL text.
        cid = int(col["id"])
        cur = self.conn.cursor()

        # Calibre normalizes text/enumeration/series columns into a value table
        # plus a books_custom_column_N_link table (regardless of is_multiple);
        # int/float/bool/datetime/comments are stored directly with a `book`
        # column. Detect which by whether the link table exists, rather than
        # keying off is_multiple (a single-valued enumeration is still
        # normalized, and SELECT book FROM its value table would error).
        link_table = f"books_custom_column_{cid}_link"
        has_link = bool(
            cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (link_table,),
            ).fetchone()
        )

        results: dict[int, Any] = {}
        try:
            if has_link:
                # Series custom columns carry the book's index in the link
                # table's `extra` float (optional on old schemas; PRAGMA-probed
                # so ancient layouts degrade to NULLs instead of erroring).
                link_cols = {
                    r[1] for r in self.conn.execute(f"PRAGMA table_info({link_table})")
                }
                extra_expr = "l.extra" if "extra" in link_cols else "NULL"
                cur.execute(f"""
                    SELECT l.book, c.value, {extra_expr} AS extra
                    FROM {link_table} l
                    JOIN custom_column_{cid} c ON c.id = l.value
                """)
                grouped: dict[int, list] = {}
                index_map: dict[int, Any] = {}
                for row in cur.fetchall():
                    grouped.setdefault(row["book"], []).append(row["value"])
                    if row["extra"] is not None:
                        index_map[row["book"]] = row["extra"]
                if col["datatype"] == "series":
                    self._custom_series_indices[col["label"].lower()] = index_map
                if col["is_multiple"]:
                    # Native lists, never a comma-joined string: a stored
                    # value like "Doe, John" is ONE value, and re-splitting
                    # on commas used to turn it into phantom values.
                    # Author-like columns (`display.is_names`) use `&` as
                    # their separator (upstream ui_to_list='&'), so split
                    # any `&`-joined entry while keeping commas intact.
                    if _is_names_column(col):
                        return {k: _split_names(vals) for k, vals in grouped.items()}
                    return {k: list(vals) for k, vals in grouped.items()}
                # Single-valued normalized column (text, enumeration): one value.
                return {k: vals[0] for k, vals in grouped.items()}
            # Stored directly (int, float, bool, datetime, comments).
            cur.execute(f"SELECT book, value FROM custom_column_{cid}")
            for row in cur.fetchall():
                results[row["book"]] = row["value"]
            return results
        except sqlite3.OperationalError as e:
            if not _is_schema_error(e):
                raise
            print(
                f"Warning: could not read custom column '{col_name}': {e}",
                file=sys.stderr,
            )
            return {}

    def get_virtual_libraries(self) -> dict[str, str]:
        """Return {name: search_expression} from Calibre preferences.

        A corrupt or non-dict stored payload degrades to ``{}`` (the same
        treatment ``_preferences`` and ``get_vl_ui_state`` apply); it used
        to crash every read that touched virtual libraries.
        """
        if self._vl_cache is not None:
            return self._vl_cache
        cur = self.conn.cursor()
        try:
            cur.execute("SELECT val FROM preferences WHERE key = 'virtual_libraries'")
            row = cur.fetchone()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            row = None  # schema predates the table
        decoded: Any = None
        if row and isinstance(row["val"], str) and row["val"].strip():
            try:
                decoded = json.loads(row["val"])
            except json.JSONDecodeError:
                decoded = None
        self._vl_cache = decoded if isinstance(decoded, dict) else {}
        return self._vl_cache

    def get_saved_searches(self) -> dict[str, str]:
        """Return {name: search_expression} from Calibre preferences.

        Saved searches can reference other saved searches via ``search:"name"``
        and are interpolated by the search engine with cycle detection.
        """
        cur = self.conn.cursor()
        try:
            cur.execute("SELECT val FROM preferences WHERE key = 'saved_searches'")
            row = cur.fetchone()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}  # schema predates the table
        decoded: Any = None
        if row and isinstance(row["val"], str) and row["val"].strip():
            try:
                decoded = json.loads(row["val"])
            except json.JSONDecodeError:
                decoded = None
        return decoded if isinstance(decoded, dict) else {}

    def get_vl_ui_state(self) -> dict[str, Any]:
        """Return Calibre's virtual-library sidebar layout state.

        Mirrors what the Calibre GUI stores so consumers can reproduce its tab
        layout exactly:

        - ``hidden``: list of virtual library names hidden in the browser.
        - ``order``: raw decoded ``virt_libs_order`` payload (Calibre's stored
          ordering/sort metadata for the VL tabs).
        """
        out: dict[str, Any] = {"hidden": [], "order": {}}
        cur = self.conn.cursor()

        def _pref(key: str) -> Any:
            try:
                cur.execute("SELECT val FROM preferences WHERE key = ?", (key,))
                row = cur.fetchone()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                return None
            if not row:
                return None
            try:
                return json.loads(row["val"])
            except json.JSONDecodeError, TypeError:
                return None

        hidden = _pref("virt_libs_hidden")
        if isinstance(hidden, list):
            out["hidden"] = [str(h) for h in hidden]
        order = _pref("virt_libs_order")
        if isinstance(order, dict):
            out["order"] = order
        elif isinstance(order, list):
            # Older Calibre builds stored a plain ordered list of names.
            out["order"] = {str(name): i for i, name in enumerate(order)}
        return out

    def ordered_virtual_library_names(
        self, *, include_hidden: bool = False
    ) -> list[str]:
        """Virtual library names in Calibre's own sidebar order.

        The promoted helper (1.25; near-identical copies lived in Carrel's
        wings resolver and Hermitage's sidebar): the stored tab position
        from :meth:`get_vl_ui_state` orders first, unknown names follow
        alphabetically, and a position that will not parse as a float ranks
        with the unknowns rather than crashing the sort (both consumers'
        defensive branch, now in one place). Libraries hidden in the GUI
        are dropped unless ``include_hidden`` is set.
        """
        ui = self.get_vl_ui_state()
        hidden = {str(h).lower() for h in ui.get("hidden", [])}
        order = ui.get("order") or {}

        def _sort_key(name: str) -> tuple[int, float, str]:
            for key, pos in order.items():
                if str(key).lower() == name.lower():
                    try:
                        return (0, float(pos), name.lower())
                    except TypeError, ValueError:
                        break
            return (1, 0.0, name.lower())

        names = self.get_virtual_libraries()
        return sorted(
            (n for n in names if include_hidden or n.lower() not in hidden),
            key=_sort_key,
        )

    def list_virtual_libraries_with_counts(
        self, *, include_hidden: bool = True
    ) -> dict[str, tuple[str, int | None]]:
        """Return ``{name: (expression, count_or_None)}`` in sidebar order.

        Mirrors ``calibredb virtual_libraries list``: an unparseable or cyclic
        virtual library expression reports ``count=None`` instead of aborting
        the listing. Hidden libraries are included by default; pass
        ``include_hidden=False`` to filter them out.
        """
        vls = self.get_virtual_libraries()
        out: dict[str, tuple[str, int | None]] = {}
        for name in self.ordered_virtual_library_names(include_hidden=include_hidden):
            expr = vls[name]
            try:
                count: int | None = len(self.resolve_vl(name))
            except ParseException, ValueError:
                count = None
            out[name] = (expr, count)
        return out

    def _composite_row(self, book_id: int) -> dict[str, Any] | None:
        if self._composite_rows_cache is None:
            # A hydrated library makes the bulk rows the composite map
            # for free (issue #260): get_all_books() / get_categories()
            # already paid the 6-JOIN, so per-book get_book() calls are
            # pure O(N) overhead here.
            if self._books_cache is not None:
                self._composite_rows_cache = {
                    row["id"]: row for row in self._books_cache
                }
                return self._composite_rows_cache.get(book_id)
            # Single-book path (issue #202): a one-book composite read
            # must not hydrate the whole library and leave the whole-
            # library cache behind. The memo is checked BEFORE the
            # ~7-query get_book() walk (issue #260: it was write-only,
            # paying the queries on every repeat), and it is its OWN
            # dict -- a later get_all_books() sweep replaces the real
            # cache wholesale and never aliases these entries.
            if self._composite_single_cache is not None:
                cached = self._composite_single_cache.get(book_id)
                if cached is not None:
                    return cached
                if len(self._composite_single_cache) >= _COMPOSITE_SINGLE_LIMIT:
                    # Several books on one handle is a sweep: hydrate once
                    # instead of paying get_book() per candidate (#333).
                    self._composite_single_cache = None
                    self._composite_rows_cache = {
                        row["id"]: row for row in self.get_all_books()
                    }
                    return self._composite_rows_cache.get(book_id)
            row = self.get_book(book_id)
            if row is None:
                return None
            if self._composite_single_cache is None:
                self._composite_single_cache = {}
            return self._composite_single_cache.setdefault(book_id, row)
        return self._composite_rows_cache.get(book_id)

    @contextlib.contextmanager
    def _composite_seed(self, book: dict[str, Any]) -> Iterator[None]:
        """Lend an already fetched row to composite evaluation (issue #333).

        The row belongs to the caller, so it leaves the memo on exit.
        """
        memo = self._composite_single_cache
        if self._books_cache is not None or (memo and book["id"] in memo):
            yield
            return
        self._composite_single_cache = {**(memo or {}), book["id"]: book}
        try:
            yield
        finally:
            if self._composite_single_cache is not None:
                self._composite_single_cache.pop(book["id"], None)

    def _resolve_template_custom(self, book_id: int, template: str) -> dict[str, Any]:
        custom: dict[str, Any] = {}
        by_label = self._custom_by_label()
        for ref in dict.fromkeys(_COMPOSITE_CUSTOM_REF_RE.findall(template)):
            low = ref.lower()
            bare = low[1:]
            if bare in by_label or (
                bare.endswith("_index") and bare[: -len("_index")] in by_label
            ):
                val = self.field(book_id, low)
                custom[ref] = val
                if low != ref:
                    custom[low] = val
        return custom

    def composite_value(
        self, book_id: int, template: str, *, custom: dict[str, Any] | None = None
    ) -> str:
        """Evaluate one composite/template expression against a book
        (issue #35; Brandon's recorded 2026-12-01 reversal of §7's
        blanket GPM decline -- the boundary moves to the SCOPED evaluator
        in :mod:`cquarry.template`, whose docstring lists the supported
        grammar; no Python expressions, no nested functions). ``custom``
        is ``{#label: value}``; when omitted, any ``#label`` references
        in ``template`` are resolved automatically through :meth:`field`.
        Raises :class:`cquarry.template.TemplateError` for unbalanced
        braces; unknown fields render empty like upstream.
        """
        from cquarry.template import evaluate_template

        row = self._composite_row(book_id)
        if row is None:
            return ""
        resolved = (
            custom
            if custom is not None
            else self._resolve_template_custom(book_id, template)
        )
        return evaluate_template(template, row, resolved)

    def metadata_db_prefs_backup(self) -> dict[str, Any] | None:
        """Read the library's ``metadata_db_prefs_backup.json`` (Calibre's
        own backup, written on every GUI close; issue #35). Returns the
        decoded dict or None when the file is absent/unreadable. The
        same ``__class__`` decode as :meth:`_preferences` applies
        (``set``/``datetime.datetime``/``bytearray`` revived).
        """
        path = os.path.join(
            os.path.dirname(self.db_path), "metadata_db_prefs_backup.json"
        )
        if not os.path.exists(path):
            return None
        try:
            with open(path, "rb") as f:
                decoded = json.load(f, object_hook=_decode_calibre_json)
        except ValueError, OSError:
            return None
        return decoded if isinstance(decoded, dict) else None

    def _preferences(self) -> dict[str, Any]:
        """Every row of the ``preferences`` table, JSON-decoded where it parses.

        Calibre stores nearly everything as JSON; a handful of keys are plain
        strings and survive as strings. Cached — preferences are GUI state,
        not something a short-lived read connection should poll.
        """
        if self._prefs_cache is None:
            prefs: dict[str, Any] = {}
            try:
                cur = self.conn.cursor()
                cur.execute("SELECT key, val FROM preferences")
                for row in cur.fetchall():
                    raw = row["val"]
                    if isinstance(raw, str) and raw.strip():
                        try:
                            prefs[row["key"]] = json.loads(
                                raw, object_hook=_decode_calibre_json
                            )
                            continue
                        except json.JSONDecodeError:
                            pass
                    prefs[row["key"]] = raw
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                # schema predates the table
            self._prefs_cache = prefs
        return self._prefs_cache

    def get_preference(self, key: str, default: Any = None) -> Any:
        """Typed read of one Calibre preference (JSON decoded when possible).

        Returns ``default`` when the key is absent or the schema predates the
        ``preferences`` table. See also :meth:`get_field_metadata`,
        :meth:`get_grouped_search_terms`, :meth:`get_user_categories` and
        :meth:`get_tag_browser_state` for the high-traffic keys.
        """
        return self._preferences().get(key, default)

    def get_field_metadata(self) -> dict[str, Any]:
        """Calibre's rich ``field_metadata`` preference, decoded.

        Maps custom-column label -> {column, datatype, display, category_sort,
        ...}. The ``custom_columns`` table stays authoritative for existence;
        this carries the GUI-side richness (e.g. ``display`` even on schemas
        whose table column is missing).
        """
        fm = self.get_preference("field_metadata", {})
        return fm if isinstance(fm, dict) else {}

    def get_grouped_search_terms(self) -> dict[str, list[str]]:
        """Grouped search terms: group name -> member search locations.

        Mirrors Calibre's preferences key of the same name; drives
        ``GroupName:query`` expansion in the search engine (see spec §3.2).
        """
        gst = self.get_preference("grouped_search_terms", {})
        return gst if isinstance(gst, dict) else {}

    def get_user_categories(self) -> dict[str, list[dict[str, Any]]]:
        """User-defined tag-browser categories: name -> [{name, label, ...}]."""
        uc = self.get_preference("user_categories", {})
        return uc if isinstance(uc, dict) else {}

    def get_tag_browser_state(self) -> dict[str, Any]:
        """Tag-browser layout state: {"order": [...], "hidden": [...]}.

        Reads ``tag_browser_category_order`` and
        ``tag_browser_hidden_categories`` so frontends can mirror Calibre's
        own browse-sidebar layout, the same way :meth:`get_vl_ui_state` does
        for virtual libraries.
        """
        order = self.get_preference("tag_browser_category_order", [])
        hidden = self.get_preference("tag_browser_hidden_categories", [])
        return {
            "order": order if isinstance(order, list) else [],
            "hidden": hidden if isinstance(hidden, list) else [],
        }

    def get_hierarchy_separators(self) -> dict[str, str]:
        """Hierarchical categories mapped to their level separator.

        Mirrors upstream's ``cache.hierarchy_separators()`` (Calibre
        9.21, 336434912a, issue #147): only the categories listed in
        ``categories_using_hierarchy`` appear, their separator taken from
        the vocabulary-filtered ``categories_hierarchy_separators``
        preference and defaulting to ``.``. Feeds hierarchical search
        matching (the ``=.x``/``=..x`` forms and the anchored child
        boundary) and :meth:`get_categories`' hierarchy ordering.
        """
        return _hierarchy_separators(
            self.get_preference("categories_using_hierarchy"),
            self.get_preference("categories_hierarchy_separators"),
        )

    def hierarchy_separators(self) -> dict[str, str]:
        """MetadataProvider hook: hierarchy separators for the engine."""
        return self.get_hierarchy_separators()

    def grouped_search_terms(self) -> dict[str, list[str]]:
        """MetadataProvider hook: grouped search terms for the engine."""
        return self.get_grouped_search_terms()

    def user_categories(self) -> dict[str, list]:
        """MetadataProvider hook: user-defined tag-browser categories.

        Feeds the ``@Name`` search location (see spec §4); each category maps
        to its raw member list of ``[value, location, ...]`` entries.
        """
        return self.get_user_categories()

    def lazy_locations(self) -> frozenset[str]:
        """MetadataProvider hook: locations requiring lazy table/template reads."""
        lazy = {"comments", "annotations"}
        for label, col in self._custom_by_label().items():
            if col["datatype"] in ("comments", "composite"):
                lazy.add("#" + label)
        return frozenset(lazy)

    def _engine(self, safe_regex: bool = False) -> SearchEngine:
        # One cached engine per screen posture (issue #169): the flag is
        # per-call, so both postures coexist without rebuilding.
        if safe_regex:
            if self._search_engine_safe is None:
                self._search_engine_safe = SearchEngine(self, safe_regex=True)
            return self._search_engine_safe
        if self._search_engine is None:
            self._search_engine = SearchEngine(self)
        return self._search_engine

    def compile_search(self, query: str, *, safe_regex: bool = False) -> CompiledQuery:
        """Compile and statically validate a search expression without
        hydrating books. ``safe_regex=True`` (issue #169) refuses the
        catastrophic nested-quantifier shapes with
        :class:`ParseException`."""
        return self._engine(safe_regex).compile(query)

    def search(
        self,
        query: str,
        *,
        candidates: Iterable[int] | None = None,
        safe_regex: bool = False,
    ) -> set[int]:
        """Resolve an arbitrary Calibre search expression to a set of book
        IDs. ``safe_regex=True`` (issue #169) refuses the catastrophic
        nested-quantifier regex shapes with :class:`ParseException`; the
        default keeps exact parity with Calibre's own unguarded regex."""
        return self._engine(safe_regex).search(query, candidates=candidates)

    def resolve_vl(self, vl_name: str) -> set[int]:
        """Resolve a virtual library name to a set of book IDs.

        Parses Calibre's VL search expressions (tags, vl cross-references,
        boolean operators, and all other field locations the engine supports).
        Name matching is case-insensitive, with surrounding padding and
        quotes stripped (cquarry >= 1.16, matching the lookup
        :meth:`vl_expression` already did); unknown names raise ValueError.
        """
        vls = self.get_virtual_libraries()
        canonical = _canonical_pref_name(vl_name, vls)
        if canonical is None:
            raise ValueError(
                f"Unknown virtual library: '{vl_name}'. "
                f"Available: {', '.join(sorted(vls.keys()))}"
            )
        return self._engine()._match_vl(canonical, self.all_ids(), set())

    def resolve_saved_search(self, name: str) -> set[int]:
        """Resolve a saved search name to a set of book IDs.

        Name matching is case-insensitive, with surrounding padding and
        quotes stripped (cquarry >= 1.16, matching the lookup
        :meth:`saved_search` already did); unknown names raise ValueError.
        """
        sss = self.get_saved_searches()
        canonical = _canonical_pref_name(name, sss)
        if canonical is None:
            raise ValueError(
                f"Unknown saved search: '{name}'. "
                f"Available: {', '.join(sorted(sss.keys()))}"
            )
        return self._engine()._match_saved_search(canonical, self.all_ids(), set())

    def virtual_libraries_for_books(
        self, book_ids: Sequence[int] | None = None
    ) -> dict[int, tuple[str, ...]]:
        """The inverse virtual-library map (upstream ``Cache.
        virtual_libraries_for_books``): every requested book id -> the sorted
        names of the virtual libraries containing it.

        Each library resolves through the same engine path
        :meth:`resolve_vl` uses, so the answers agree by construction. A
        library whose expression fails to evaluate (a ``vl:`` target renamed
        or deleted in Calibre, a corrupt preference) is skipped with a
        warning rather than failing the map -- upstream splices an error
        string into the name tuple there, which would pollute every set
        algebra a consumer does with the values. ``book_ids=None`` means
        every book; ids absent from the library come back as empty tuples
        exactly like members of no library.
        """
        if self._vl_for_books_cache is None:
            owners: dict[int, list[str]] = {}
            for name in self.get_virtual_libraries():
                try:
                    members = self.resolve_vl(name)
                except ParseException as e:
                    print(
                        f"Warning: virtual library {name!r} failed to evaluate, "
                        f"skipped in the inverse map: {e}",
                        file=sys.stderr,
                    )
                    continue
                for book_id in members:
                    owners.setdefault(book_id, []).append(name)
            self._vl_for_books_cache = {
                book: tuple(sorted(names)) for book, names in owners.items()
            }
        cache = self._vl_for_books_cache
        ids = self._get_all_book_ids() if book_ids is None else book_ids
        return {book_id: cache.get(book_id, ()) for book_id in ids}

    def user_categories_for_books(
        self, book_ids: Sequence[int] | None = None
    ) -> dict[int, dict[str, list[list[str]]]]:
        """The inverse user-category map (upstream
        ``Cache.user_categories_for_books``): every requested book id ->
        ``{category: [[value, location], ...]}`` naming only the members the
        book actually holds.

        Location aliases and exact text comparisons use the search engine's
        rules, including supported composite columns. Unknown and invalid
        member lookups yield no matches.
        ``book_ids=None`` means every book.
        """
        categories = self.get_user_categories()
        ids = set(self._get_all_book_ids() if book_ids is None else book_ids)
        if not ids:
            return {}
        output = {book_id: {name: [] for name in categories} for book_id in ids}
        if not categories:
            return output
        engine = SearchEngine(self)
        matches_by_member: dict[tuple[str, str], set[int]] = {}
        for name, members in categories.items():
            if not isinstance(members, list):
                continue
            for member in members:
                if (
                    not isinstance(member, (list, tuple))
                    or len(member) < 2
                    or not isinstance(member[1], str)
                ):
                    continue
                value, location = str(member[0]), member[1]
                canonical = engine._canonical(location)
                if engine._datatype(canonical) is None:
                    continue
                key = (value, canonical)
                if key not in matches_by_member:
                    try:
                        matches_by_member[key] = engine._get_matches(
                            canonical, "=" + value, ids, set()
                        )
                    except ParseException:
                        matches_by_member[key] = set()
                for book_id in matches_by_member[key]:
                    output[book_id][name].append([member[0], location])
        return output

    def all_ids(self) -> set[int]:
        """MetadataProvider hook: every book id in the library."""
        return set(self._get_all_book_ids())

    def vl_expression(self, name: str) -> str | None:
        """Case-insensitive lookup of a virtual library's search expression."""
        entries = self.get_virtual_libraries()
        key = _canonical_pref_name(name, entries)
        return entries[key] if key is not None else None

    def saved_search(self, name: str) -> str | None:
        """Case-insensitive lookup of a saved search expression."""
        entries = self.get_saved_searches()
        key = _canonical_pref_name(name, entries)
        return entries[key] if key is not None else None

    def custom_locations(self) -> dict[str, str]:
        """MetadataProvider hook: ``{#label: engine datatype}`` per custom column."""
        cache = self._custom_loc_cache
        if cache is None:
            cache = self._custom_loc_cache = self._build_custom_locations()
        return cache

    def field(self, book_id: int, location: str) -> Any:
        """One book's value for a canonical location (MetadataProvider hook).

        Custom columns are addressed by ``#label``; comments, pages, and
        annotations have dedicated lazy paths; everything else reads the
        search view."""
        if location.startswith("#"):
            return self._custom_value(book_id, location)

        if location == "comments":
            # The whole table in ONE query (the _annotations_text shape):
            # a bare search term sweeps this location for every candidate
            # book, and the old per-book probe was an N+1 (issue #21).
            # Single-book fetches keep the lazy path via get_comments().
            if self._comments_cache is None:
                try:
                    self._comments_cache = {
                        row["book"]: row["text"] or ""
                        for row in self.conn.execute("SELECT book, text FROM comments")
                    }
                except sqlite3.OperationalError as exc:
                    if not _is_schema_error(exc):
                        raise
                    self._comments_cache = {}  # schema predates the table
            return self._comments_cache.get(book_id, "")

        if location == "pages":
            # Native books_pages_link first (upstream-managed); an int custom
            # column labelled 'pages' remains the fallback on older schemas.
            val = self._page_counts().get(book_id)
            return int(val) if isinstance(val, (int, float)) else None

        if location == "annotations":
            # Annotation highlights/bookmarks text (cquarry >= 1.4). Grammar-
            # consistent substring/exact/regex matching over the concatenated
            # searchable_text; `true`/`false` test presence naturally.
            return self._annotations_text(book_id)

        rec = self._build_search_view().get(book_id)
        return rec.get(location) if rec else None

    def _pages_column(self) -> dict[str, Any] | None:
        """Find an int/float custom column labelled 'pages', cached.

        Uses a module-level sentinel so a negative lookup (no such column) is
        also cached and never re-scanned.
        """
        if self._pages_col_cache is _UNSET:
            self._pages_col_cache = next(
                (
                    c
                    for c in self.get_custom_columns().values()
                    if c["label"].lower() == "pages"
                    and c["datatype"] in ("int", "float")
                ),
                None,
            )
        return self._pages_col_cache

    def _get_all_book_ids(self) -> set[int]:
        """Return all book IDs, cached."""
        if self._all_ids_cache is None:
            self._all_ids_cache = {
                row["id"]
                for row in self.conn.execute("SELECT id FROM books").fetchall()
            }
        return self._all_ids_cache

    def _build_search_view(self) -> dict[int, dict[str, Any]]:
        """Build a per-book, normalized field view for the search engine."""
        if self._search_view is not None:
            return self._search_view

        all_rows = self.get_all_books()
        # The sweep hydrates every row anyway: fill the composite cache
        # here (issue #202, review pass) so library-wide composite
        # evaluation -- the bare-term sweep and #composite queries -- rides
        # this bulk hydration instead of one get_book() per book.
        if any(
            col["datatype"] == "composite" for col in self._custom_by_label().values()
        ):
            self._composite_rows_cache = {b["id"]: b for b in all_rows}
        view: dict[int, dict[str, Any]] = {}
        for b in all_rows:
            series = b["series"]
            index = b["series_index"]
            view[b["id"]] = {
                "title": b["title"] or "",
                "title_sort": b["title_sort"] or "",
                # Display form: upstream's AuthorsTable unserializes the
                # stored pipe separator on load, so `authors:="Leckie, Ann"`
                # matches a comma-bearing author (issue #23). The hydrated
                # rows keep the raw piped storage (compat); the search view
                # is the grammar's boundary and shows what Calibre's bar sees.
                "authors": [unpipe_author(a) for a in b["authors"]],
                "author_sort": b["author_sort"] or "",
                "series": series or "",
                "series_sort": (
                    f"{series} [{index:g}]" if series and index is not None else ""
                ),
                "publisher": b["publisher"] or "",
                "tags": b["tags"],
                "formats": b["formats"],
                "languages": b["languages"],
                "rating": normalize_rating(b["rating"]),
                "series_index": index,
                "size": b.get("size"),
                "id": b["id"],
                "pubdate": b["pubdate"],
                "timestamp": b["timestamp"],
                "last_modified": b["last_modified"],
                "cover": bool(b["has_cover"]),
                "identifiers": dict(b["identifiers"]),
                "comments": "",
                "uuid": b["uuid"],
            }

        self._search_view = view
        return view

    # Calibre custom-column datatype -> search-engine datatype (the pure
    # translation lives in the module-level _custom_locations_from_columns,
    # shared with the writer's adapter since 2.18.0, issue #210).

    def _build_custom_locations(self) -> dict[str, str]:
        return _custom_locations_from_columns(
            {
                label: (col["datatype"], bool(col["is_multiple"]))
                for label, col in self._custom_by_label().items()
            }
        )

    def _custom_by_label(self) -> dict[str, dict[str, Any]]:
        if self._custom_label_cache is None:
            self._custom_label_cache = {
                c["label"].lower(): c for c in self.get_custom_columns().values()
            }
        return self._custom_label_cache

    @deprecated(
        "CalibreDB.custom_column_links() is deprecated. Use get_all_link_maps_for_book()."
    )
    def custom_column_links(self, col_name: str) -> dict[int, str]:
        """Deprecated: the normalized value table's ``link`` column as ``{book_id: url}``.

        Lossy for multi-valued columns (retains one arbitrary URL per book).
        Use :meth:`get_all_link_maps_for_book` for accurate per-value links.
        """
        col = self.find_custom_column(col_name)
        if col is None or col["datatype"] == "composite":
            return {}
        cid = int(col["id"])
        link_table = f"books_custom_column_{cid}_link"
        cur = self.conn.cursor()
        try:
            has_link = bool(
                cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (link_table,),
                ).fetchone()
            )
            if not has_link:
                return {}
            value_cols = {
                r[1]
                for r in self.conn.execute(f"PRAGMA table_info(custom_column_{cid})")
            }
            if "link" not in value_cols:
                return {}
            cur.execute(
                f"SELECT l.book, c.link AS clink "
                f"FROM {link_table} l "
                f"JOIN custom_column_{cid} c ON c.id = l.value"
            )
            out: dict[int, str] = {}
            for row in cur.fetchall():
                if row["clink"]:
                    out[row["book"]] = row["clink"]
            return out
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}

    def _custom_comments_value_one(self, book_id: int, col: dict[str, Any]) -> Any:
        """One book's comments-column value WITHOUT the sweep-shape bulk
        load: the dossier's single-book path (``field()`` bulk-loads the
        column's whole table for the search sweeps). ``None`` when the
        book has no value or the storage predates the column."""
        cid = int(col["id"])  # f-string SQL below; never interpolate raw ids
        try:
            row = self.conn.execute(
                f"SELECT value FROM custom_column_{cid} WHERE book = ?", (book_id,)
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return None
        return row["value"] if row else None

    def _custom_value(self, book_id: int, location: str) -> Any:
        location = location.lower()
        label = location[1:]
        # The derived series-index location (`#myseries_index`): a float the
        # link table's `extra` column feeds (load_custom_column stashes it
        # alongside the base values). A real column literally labeled
        # `<x>_index` keeps the token; exact labels always win.
        if label.endswith("_index") and label not in self._custom_by_label():
            base = self._custom_by_label().get(label[: -len("_index")])
            if base is not None and base["datatype"] == "series":
                base_label = base["label"].lower()
                base_token = "#" + base_label
                # Cache the load: load_custom_column RETURNS the value map,
                # it never stores it, so an unchecked call here re-ran the
                # full-table JOIN once per candidate book (issue #20).
                if base_token not in self._custom_val_cache:
                    try:
                        self._custom_val_cache[base_token] = self.load_custom_column(
                            base["name"]
                        )
                    except ValueError:
                        self._custom_val_cache[base_token] = {}
                return self._custom_series_indices.get(base_label, {}).get(book_id)
        col = self._custom_by_label().get(label)
        if not col:
            return None

        if col["datatype"] == "composite":
            # Scoped minimal GPM evaluator wired into search/field() (issue #35;
            # spec §7 scoped commitment). Cached per book under
            # _custom_val_cache[location] and cleared by refresh().
            cache = self._custom_val_cache.setdefault(location, {})
            if book_id in cache:
                return cache[book_id]
            is_multi = bool(col["is_multiple"])
            empty: Any = [] if is_multi else ""
            tpl = (col.get("display") or {}).get("composite_template") or ""
            if not isinstance(tpl, str) or not tpl.strip():
                cache[book_id] = empty
                return empty
            if tpl.lstrip().lower().startswith(("program:", "python:")):
                cache[book_id] = empty
                return empty
            guard_key = (book_id, location)
            if guard_key in self._composite_eval_stack:
                return empty
            self._composite_eval_stack.add(guard_key)
            try:
                from cquarry.template import TemplateError, evaluate_template

                row = self._composite_row(book_id)
                if row is None:
                    rendered = ""
                else:
                    custom = self._resolve_template_custom(book_id, tpl)
                    try:
                        rendered = evaluate_template(tpl, row, custom).strip()
                    except TemplateError:
                        rendered = ""
            finally:
                self._composite_eval_stack.discard(guard_key)
            if is_multi:
                sep = "&" if (col.get("display") or {}).get("is_names") else ","
                val: Any = [p.strip() for p in rendered.split(sep) if p.strip()]
            else:
                val = rendered
            cache[book_id] = val
            return val

        if col["datatype"] == "comments":
            # The whole column in ONE query (the _annotations_text shape):
            # bare search terms sweep comments-typed columns per book, and
            # the old per-book probe was an N+1 (issue #21).
            if location not in self._custom_val_cache:
                cid = int(col["id"])  # f-string SQL below; never interpolate raw ids
                try:
                    self._custom_val_cache[location] = {
                        row["book"]: row["value"]
                        for row in self.conn.execute(
                            f"SELECT book, value FROM custom_column_{cid}"
                        )
                    }
                except sqlite3.OperationalError as exc:
                    if not _is_schema_error(exc):
                        raise
                    self._custom_val_cache[location] = {}  # storage predates it
            return self._custom_val_cache[location].get(book_id)

        if location not in self._custom_val_cache:
            try:
                self._custom_val_cache[location] = self.load_custom_column(col["name"])
            except ValueError:
                self._custom_val_cache[location] = {}
        val = self._custom_val_cache[location].get(book_id)
        if val is None:
            return None
        if col["datatype"] == "rating":
            # Calibre stores custom ratings on the same 0-10 internal scale
            # as the builtin rating; surface stars so both compare alike in
            # the engine (the writer's star input mirrors set_rating).
            return normalize_rating(int(val))
        return val
