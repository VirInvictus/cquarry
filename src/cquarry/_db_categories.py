"""Facets, date buckets, series numbering, and restricted tag-browser categories mixin."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from cquarry._db_hydration import _checked_book_ids, _is_schema_error
from cquarry._db_search_provider import _is_names_column
from cquarry.helpers import (
    _next_series_number,
    author_to_author_sort,
    normalize_rating,
    title_sort,
    unpipe_author,
)
from cquarry.search import _exact_author_value, _fold, canonical_language


class _CategoriesMixin:
    # The default facet set: the browse-bar fields a result set is narrowed
    # by. Custom columns join by explicit "#label" location.
    _FACET_LOCATIONS = (
        "authors",
        "tags",
        "series",
        "publisher",
        "languages",
        "formats",
        "rating",
    )

    def facet_counts(
        self, query: str, *, locations: Sequence[str] | None = None
    ) -> dict[str, list[tuple[Any, int]]]:
        """Browse facets over a restricted search result (1.24).

        Per-value counts of every field the RESULT SET carries: search
        first, then count, so the facets answer "what is in here" and not
        "what is in the library" (the distinction
        :meth:`get_tag_browser_counts` cannot make; its views are
        whole-library). The default facet set is the browse-bar fields
        (:data:`_FACET_LOCATIONS`); custom columns join by explicit
        ``#label`` location, values exactly as :meth:`field` yields them
        (ratings in stars). Returns ``{location: [(value, count), ...]}``
        per location, count-descending then value-ascending; empty and
        None values produce no facet entry. Unknown locations raise
        ValueError. The restriction plumbing is
        :meth:`facet_counts_for_ids`, which this composes with
        :meth:`search`.
        """
        return self.facet_counts_for_ids(self.search(query), locations=locations)

    def facet_counts_for_ids(
        self, ids: set[int] | None, locations: Sequence[str] | None = None
    ) -> dict[str, list[tuple[Any, int]]]:
        """Per-value counts over a caller-restricted book-id set (1.24).

        The Phase 18 seam: any id set works (a search result, a virtual
        library, a hand-picked shelf); ``None`` means the whole library.
        See :meth:`facet_counts` for the counting rules.
        """
        ids = _checked_book_ids(ids)
        if locations is None:
            locations = self._FACET_LOCATIONS
        custom_labels = self._custom_by_label()
        for location in locations:
            if location in self._FACET_LOCATIONS:
                continue
            if location.startswith("#") and location[1:].lower() in custom_labels:
                continue
            raise ValueError(
                f"Unknown facet location {location!r}. Builtins: "
                + ", ".join(self._FACET_LOCATIONS)
                + "; custom columns by #label"
            )
        # One O(len(ids)) normalization instead of a list scan per book
        # (issue #200): a set/frozenset passes through as-is.
        wanted = (
            ids
            if isinstance(ids, (set, frozenset))
            else (set(ids) if ids is not None else None)
        )
        # One pass over the rows tallies every requested location at once
        # (1.30.0, issue #36): the old shape walked the whole cache once
        # PER location, L x N row visits on an L-facet shelf. Duplicate
        # locations dedupe (review pass): sharing one counts dict would
        # double-tally a repeated location.
        locations = list(dict.fromkeys(locations))
        out: dict[str, dict[Any, int]] = {location: {} for location in locations}
        for b in self.get_all_books():
            if wanted is not None and b["id"] not in wanted:
                continue
            for location in locations:
                if location.startswith("#"):
                    value: Any = self._custom_value(b["id"], location)
                elif location == "rating":
                    # Stars, exactly as the engine's field() yields them;
                    # the hydrated row stores the internal 0-10 value.
                    value = normalize_rating(b.get("rating"))
                else:
                    value = b.get(location)
                if value is None or value == "":
                    continue
                values = value if isinstance(value, (list, tuple)) else [value]
                if location == "authors":
                    # Display form, matching the search view and
                    # get_categories (issue #23); the rows stay raw.
                    values = [unpipe_author(v) for v in values]
                counts = out[location]
                for one in dict.fromkeys(values):
                    if one is None or (isinstance(one, str) and not one.strip()):
                        continue
                    counts[one] = counts.get(one, 0) + 1
        return {
            location: sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
            for location, counts in out.items()
        }

    def _date_field_values(
        self, field: str, ids: Sequence[int] | None
    ) -> dict[int, Any]:
        """Per-book raw date values for ``books_by_year``/``books_by_month``.

        ``field`` is a builtin date location (``pubdate``, ``timestamp``,
        ``last_modified``) or a date-typed custom column by ``#label``, bare
        label, or display name; anything else raises ValueError. Custom
        columns read through :meth:`load_custom_column` (cached like every
        read); builtin fields off the hydrated rows.
        """
        if field in ("pubdate", "timestamp", "last_modified"):
            rows = self.get_all_books()
            values = {b["id"]: b[field] for b in rows}
        else:
            col = self.find_custom_column(field)
            if col is None:
                raise ValueError(f"Unknown date field: {field!r}")
            if col["datatype"] != "datetime":
                raise ValueError(
                    f"{field!r} is a {col['datatype']} column, not a date field"
                )
            values = self.load_custom_column(col["name"])
        if ids is not None:
            wanted = set(ids)
            values = {k: v for k, v in values.items() if k in wanted}
        return values

    @staticmethod
    def _date_bucket(value: Any, width: int) -> tuple[int, ...] | None:
        """(year[, month]) integers from a stored date, None when undated.

        Accepts the stored ISO text (``YYYY-MM-DD ...``, the schema's shape)
        and real ``datetime`` objects. The 0101/0100 undefined-date sentinels
        and blank values land here as None -- cquarry treats them as no-date
        everywhere (the search engine's rule), and hunting them is
        :func:`cquarry.integrity.find_sentinel_pubdates`' job, not a bucket's.
        """
        if isinstance(value, datetime):
            if value.year in (100, 101):
                return None
            return (value.year, value.month)[:width]
        if not isinstance(value, str) or not value.strip():
            return None
        head = value.strip()[: width * 3 + 1]  # 'YYYY' or 'YYYY-MM'
        parts = head.split("-")
        if len(parts) < width:
            return None
        try:
            bucket = tuple(int(p) for p in parts[:width])
        except ValueError:
            return None
        if bucket[0] in (100, 101):  # the undefined-date sentinels
            return None
        return bucket

    def books_by_year(
        self, field: str = "pubdate", ids: Sequence[int] | None = None
    ) -> dict[int, set[int]]:
        """Books bucketed by year over any date field (upstream
        ``Cache.books_by_year``): ``{year: {book_ids}}``.

        ``field`` is a builtin date location or a date-typed custom column
        (see :meth:`_date_field_values`); ``ids`` restricts the books
        counted (the browse-over-a-search-result shape). Books with no
        value -- including the 0101/0100 sentinel dates -- appear nowhere.
        Years key as plain ints, ascending order not guaranteed (dict over
        insertion; sort keys before display).
        """
        ids = _checked_book_ids(ids)
        out: dict[int, set[int]] = {}
        for book_id, value in self._date_field_values(field, ids).items():
            bucket = self._date_bucket(value, 1)
            if bucket is not None:
                out.setdefault(bucket[0], set()).add(book_id)
        return out

    def books_by_month(
        self, field: str = "pubdate", ids: Sequence[int] | None = None
    ) -> dict[tuple[int, int], set[int]]:
        """Books bucketed by (year, month) over any date field (upstream
        ``Cache.books_by_month``): ``{(year, month): {book_ids}}``.

        Same contract as :meth:`books_by_year`, one level finer; the key is
        the ``(year, month)`` tuple.
        """
        ids = _checked_book_ids(ids)
        out: dict[tuple[int, int], set[int]] = {}
        for book_id, value in self._date_field_values(field, ids).items():
            bucket = self._date_bucket(value, 2)
            if bucket is not None:
                out.setdefault(bucket, set()).add(book_id)
        return out

    def get_next_series_num_for(
        self, series: str, field: str = "series", current_indices: bool = False
    ) -> float | dict[int, float]:
        """The preference-aware next series number (upstream
        ``Cache.get_next_series_num_for``): what Calibre's own "next in
        series" would assign to a new book in ``series``.

        ``field`` is the builtin ``series`` location (default) or a
        series-typed custom column by ``#label``, bare label, or display
        name. The behavior follows the ``series_index_auto_increment``
        setting: a number is returned verbatim (and also for a series with
        no books), ``"next"`` is the highest index plus one,
        ``"first_free"``/``"next_free"``/``"last_free"`` fill the
        smallest/lowest-anchored/largest-anchored gap, and an unknown value
        degrades to 1.0 (upstream's fallback). One boundary named: upstream
        reads this from its tweaks files (``default_tweaks.py`` plus the
        user's ``tweaks.py``), which are process-side state metadata.db
        never carries -- this reads the library's ``preferences`` table
        instead (a consumer can write the row there) and falls back to
        upstream's shipped default ``"next"``; a local tweaks.py override is
        invisible to any database-side reader. Indices are compared as
        floats; ``current_indices=True`` returns the members'
        ``{book_id: index}`` map instead of the next number.
        """
        pref = self.get_preference("series_index_auto_increment", "next")

        if field == "series":
            index_map = {
                b["id"]: b["series_index"]
                for b in self.get_all_books()
                if b["series"]
                and b["series"].lower() == (series or "").lower()
                and isinstance(b["series_index"], (int, float))
            }
        else:
            col = self.find_custom_column(field)
            if col is None:
                raise ValueError(f"Unknown series field: {field!r}")
            if col["datatype"] != "series":
                raise ValueError(
                    f"{field!r} is a {col['datatype']} column, not a series field"
                )
            label = col["label"].lower()
            token = "#" + label
            if token not in self._custom_val_cache:
                self._custom_val_cache[token] = self.load_custom_column(col["name"])
            values = self._custom_val_cache[token]
            index_map = {
                book_id: extra
                for book_id, extra in self._custom_series_indices.get(label, {}).items()
                if values.get(book_id)
                and values[book_id].lower() == (series or "").lower()
                and isinstance(extra, (int, float))
            }
        if current_indices:
            return index_map
        return _next_series_number(list(index_map.values()), pref)

    def get_tag_browser_counts(self) -> dict[str, list[dict[str, Any]]]:
        """Calibre's own tag-browser rollups from the ``tag_browser_*`` views.

        Reads every pure-SQL ``tag_browser_*`` view and returns
        ``{category: [{id, name, count, avg_rating, sort}]}`` — the exact
        per-entity counts (and mean rating over the entity's rated books)
        Calibre's browse sidebar shows. Custom-column categories are rekeyed
        from ``custom_column_N`` to their ``#label`` search location; native
        categories keep their entity names. Two view quirks are worked around
        without touching the database: ``tag_browser_series`` sorts through
        Calibre's ``title_sort()`` UDF, which this supplies from the stdlib
        ``helpers`` implementation for the duration of the read (registered
        on this connection only, then removed); and the ratings/custom views
        name their value column ``rating``/``value`` rather than ``name``.
        The ``tag_browser_filtered_*`` variants are deliberately skipped:
        they call Calibre's GUI-state ``books_list_filter()`` SQL function,
        which only exists inside a running Calibre (as does the
        ``sortconcat()`` aggregate behind the ``meta`` view). Views that
        still cannot be evaluated outside Calibre are silently skipped, so
        the result degrades gracefully on such schemas.
        """
        try:
            names = [
                r[0]
                for r in self.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='view' "
                    "AND name LIKE 'tag_browser_%'"
                )
            ]
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            return {}
        label_by_id: dict[int, str] = {
            col["id"]: col["label"] for col in self.get_custom_columns().values()
        }
        out: dict[str, list[dict[str, Any]]] = {}
        # tag_browser_series calls title_sort() — a UDF that only exists
        # inside Calibre's process. Supply the stdlib equivalent on this
        # connection for the duration of the read, then remove it again; no
        # database state is touched (read-only connection, SELECTs only).
        raw_articles = self.get_preference("per_language_title_sort_articles")
        ts_articles = raw_articles if isinstance(raw_articles, dict) else None
        raw_order = self.get_preference("title_series_sorting")
        ts_order = raw_order if isinstance(raw_order, str) else None
        self.conn.create_function(
            "title_sort",
            1,
            lambda t: title_sort(t, order=ts_order, articles=ts_articles),
        )
        try:
            for name in sorted(names):
                if name.startswith("tag_browser_filtered_"):
                    continue  # books_list_filter() is GUI state, not data
                key = name[len("tag_browser_") :]
                m = re.fullmatch(r"custom_column_(\d+)", key)
                if m:
                    key = "#" + label_by_id.get(int(m.group(1)), key)
                rows = None
                # Defense-in-depth: the name comes from sqlite_master, but
                # it still enters SQL only as a quoted identifier.
                quoted = '"' + name.replace('"', '""') + '"'
                for select in (
                    f"SELECT id, name, count, avg_rating, sort FROM {quoted} ",
                    f"SELECT id, value AS name, count, avg_rating, sort FROM {quoted} ",
                    f"SELECT id, CAST(rating AS TEXT) AS name, count, avg_rating, sort FROM {quoted} ",
                ):
                    try:
                        # ORDER BY lives outside the attempted SQL so a
                        # missing name column can fall through to the next
                        # value-column form.
                        rows = self.conn.execute(
                            select + "ORDER BY 2 COLLATE NOCASE"
                        ).fetchall()
                        break
                    except sqlite3.OperationalError as exc:
                        if not _is_schema_error(exc):
                            raise
                        continue  # depends on a Calibre-process function
                if rows is None:
                    continue
                out[key] = [dict(r) for r in rows]
        finally:
            self.conn.create_function("title_sort", 1, None)
        return out

    def get_categories(
        self,
        book_ids: Sequence[int] | None = None,
        sort: str = "name",
        *,
        include_composites: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """The tag browser over a restricted result set (upstream
        ``Cache.get_categories`` -> ``categories.get_categories``, the
        portable subset the roadmap scoped): ``{category: [node, ...]}``
        where every node carries its book-id set and a reproducing search
        expression.

        Node shape: ``{id, name, sort, count, avg_rating, id_set,
        search_expression}`` -- ``count`` is ``len(id_set)`` (only books
        from the restriction land in a node, so a value no restricted book
        holds appears nowhere, upstream's zero-count rule),
        ``avg_rating`` is the mean over the node's rated books in stars
        (None with no rated books, the ``tag_browser_*`` views' AVG-over-
        nonzero rule), and ``search_expression`` is the exact-match query
        reproducing the node against the engine.

        Categories: the builtin browse fields (authors, series, publisher,
        tags, languages, formats, rating), the ``identifiers`` category
        (one node per identifier key, upstream's own shape), and custom
        columns keyed ``#label`` under upstream's rule -- only NORMALIZED
        columns (text, enumeration, series, rating) are categories; the
        direct-storage datatypes (int, float, bool, datetime, comments)
        are not categories upstream and are not here either (1.25
        over-included them; the 1.26 audit corrected the boundary).
        Composite columns stay gated by the §7 GPM boundary; user
        categories, ``search``, and ``news`` are upstream GUI
        synthesizations outside the portable subset. Expression values are
        escaped (backslash and quote), so nodes with quotes in their names
        still round-trip. Text-bucketed nodes carry an empty expression
        (issue #227, the #192 convention) when no supported syntax can
        reproduce exactly their books: names starting with the hierarchy
        operator dots, and names sharing an accent/case fold with a
        different stored spelling of the same category (the engine's
        exact match folds, so both spellings would answer). Where results overlap
        :meth:`get_tag_browser_counts`, counts and average ratings agree
        (same data, same rule); two documented naming differences remain:
        rating nodes surface STARS -- the node name is the ``:g``-format
        star float, ``"4"`` for four stars and ``"4.5"`` for half stars
        (``field()`` returns the float ``4.0``; compare through
        ``float(node["name"])`` or ``f"{field(...):g}"``, issue #203) --
        where the views name the internal 0-10 text,
        and unlinked entity rows (the views' zero-count entries) appear
        here only when a book actually holds them, upstream's
        ``get_categories`` behavior. ``book_ids=None`` means the whole
        library; an empty restriction answers empty categories, like
        upstream. ``sort`` accepts ``'name'`` (default; name-ascending
        case-insensitive with hierarchical ``.`` -> ``\\t`` ordering for
        categories listed in ``categories_using_hierarchy``, rating
        descending), ``'popularity'`` (count descending, then sort), or
        ``'rating'`` (average rating descending, then sort); unknown
        values raise ValueError. Custom ``series`` columns compute
        language-aware ``title_sort`` keys and ``display.is_names``
        columns compute ``author_to_author_sort`` keys (issue #35).
        """
        book_ids = _checked_book_ids(book_ids)
        if sort not in ("name", "popularity", "rating"):
            raise ValueError(
                f"sort {sort!r} is not a valid value (expected 'name', 'popularity', or 'rating')"
            )
        rows = self.get_all_books()
        if book_ids is None:
            restricted = rows
        else:
            wanted = set(book_ids)
            restricted = [b for b in rows if b["id"] in wanted]
        rating_map = {b["id"]: b["rating"] for b in restricted if b["rating"]}
        book_lang_map = {
            b["id"]: b["languages"][0] for b in restricted if b.get("languages")
        }
        raw_hier = self.get_preference("categories_using_hierarchy")
        hierarchical_categories = (
            frozenset(str(x) for x in raw_hier)
            if isinstance(raw_hier, (list, tuple, set, frozenset))
            else frozenset()
        )
        # Upstream's filtered map (issue #147): vocabulary separators only,
        # keyed by the categories actually listed as hierarchical.
        hier_separators = self.get_hierarchy_separators()
        raw_articles = self.get_preference("per_language_title_sort_articles")
        ts_articles = raw_articles if isinstance(raw_articles, dict) else None
        raw_order = self.get_preference("title_series_sorting")
        ts_order = raw_order if isinstance(raw_order, str) else None

        def _majority_lang(ids: set[int]) -> str | None:
            counts = Counter(book_lang_map[b] for b in ids if b in book_lang_map)
            return counts.most_common(1)[0][0] if counts else None

        def _avg(ids: set[int]) -> float | None:
            vals = [rating_map[b] for b in ids if b in rating_map]
            return (sum(vals) / len(vals)) / 2.0 if vals else None

        def _escape(value: str) -> str:
            # Backslash first, then the quote: the lexer's escape pairs.
            return value.replace("\\", "\\\\").replace('"', '\\"')

        def _expressible_key(key: str, fold_counts: Counter[str]) -> bool:
            # True when the unquoted ``identifiers:=<key>:true`` form can
            # express the key (issue #192, extended by issue #246): no
            # whitespace, quote, backslash, parenthesis, or colon (the
            # lexer splits on all of these), no leading dot (the engine
            # reads operator dots before the comparison), and no OTHER
            # identifier key in the library sharing this key's accent/
            # case fold (the exact-keypair form matches on the fold, so
            # "ISBN"/"isbn" would each answer for both books -- the same
            # whole-library collision rule _text_node_expression applies
            # under issue #227). Upstream's identifier cleaning strips
            # colons and commas but not these, so such keys are ordinary
            # data the grammar has no form for; the node keeps its id_set
            # and carries an empty expression instead. An empty key has no
            # form either: "=" alone reads as a literal (issue #330).
            if not key or any(ch.isspace() or ch in '"\\():' for ch in key):
                return False
            if key.startswith("."):
                return False
            return fold_counts[_fold(key)] == 1

        def _text_fold(location: str, value: str) -> str:
            # Author queries also ignore padding around commas (issue #330).
            return _fold(_exact_author_value(value) if location == "authors" else value)

        def _text_node_expression(
            location: str, name: str, fold_counts: Counter[str]
        ) -> str:
            # Issue #227 (the #192 empty-expression convention for text
            # nodes): the engine folds accents case-insensitively under
            # exact match and gives leading dots their hierarchy meaning
            # before the comparison, so a name sharing a fold with a
            # DIFFERENT stored spelling of the same category -- or one
            # starting with the operator dots -- has no query that
            # reproduces exactly its own books. The bucket stays per
            # spelling; only the expression yields.
            if name.startswith("."):
                return ""
            if fold_counts[_text_fold(location, name)] > 1:
                return ""
            return f'{location}:="{_escape(name)}"'

        def _node(
            node_id: int | None,
            name: str,
            sort_val: str,
            ids: set[int],
            expression: str,
        ) -> dict[str, Any]:
            return {
                "id": node_id,
                "name": name,
                "sort": sort_val,
                "count": len(ids),
                "avg_rating": _avg(ids),
                "id_set": frozenset(ids),
                "search_expression": expression,
            }

        def _sort_nodes(
            category: str,
            nodes: list[dict[str, Any]],
            *,
            is_rating: bool = False,
        ) -> list[dict[str, Any]]:
            if sort == "popularity":
                nodes.sort(
                    key=lambda n: (-n["count"], (n["sort"] or n["name"]).lower())
                )
            elif sort == "rating":
                nodes.sort(
                    key=lambda n: (
                        -(n["avg_rating"] or 0.0),
                        (n["sort"] or n["name"]).lower(),
                    )
                )
            elif is_rating:
                nodes.sort(key=lambda n: -float(n["name"]))
            elif category in hierarchical_categories:
                # Upstream categories.py:216-237: treat the category's
                # hierarchy separator (default '.') as '\t' so 'foo.bar' sorts
                # ahead of 'foo a.bar' ('\t' < ' ' < '.').
                sep = hier_separators.get(category, ".")
                nodes.sort(
                    key=lambda n: (n["sort"] or n["name"]).replace(sep, "\t").lower()
                )
            else:
                nodes.sort(key=lambda n: (n["sort"] or n["name"]).lower())
            return nodes

        def _from_rows(
            field: str,
            location: str,
            entity_kind: str | None = None,
            display: Callable[[str], str] | None = None,
        ) -> list[dict[str, Any]]:
            meta: dict[str, dict[str, Any]] = {}
            if entity_kind is not None:
                # Same display transform as the bucket keys, so the node
                # metadata (entity id, sort) still resolves for authors.
                meta = {
                    (display(e["name"]) if display else e["name"]): e
                    for e in self.get_entities(entity_kind)
                }
            buckets: dict[str, set[int]] = {}
            # Issue #227: the fold-collision set is the category's stored
            # spellings across the WHOLE library, not just the restricted
            # books -- the engine matches stored values wherever they live.
            spellings: set[str] = set()
            for b in restricted if book_ids is None else rows:
                value = b[field]
                # List fields bucket per element; scalar fields (series,
                # publisher) are one value, never iterated as a string.
                for one in value if isinstance(value, (list, tuple)) else [value]:
                    if not one:
                        continue
                    key = display(one) if display else str(one)
                    if location == "languages":
                        # Bucket by the CANONICAL code (issue #193): the
                        # engine canonicalizes language queries (#60), so a
                        # node named after a non-canonical stored code
                        # ("en", "English") would carry an id_set its own
                        # expression cannot reproduce.
                        key = canonical_language(key)
                    spellings.add(key)
                    if book_ids is None or b["id"] in wanted:
                        buckets.setdefault(key, set()).add(b["id"])
            fold_counts = Counter(_text_fold(location, name) for name in spellings)
            nodes: list[dict[str, Any]] = []
            for name, ids in buckets.items():
                stored_sort = (meta.get(name, {}) or {}).get("sort")
                if not stored_sort and field == "series":
                    stored_sort = title_sort(
                        name,
                        order=ts_order,
                        lang=_majority_lang(ids),
                        articles=ts_articles,
                    )
                nodes.append(
                    _node(
                        meta.get(name, {}).get("id"),
                        name,
                        stored_sort or name,
                        ids,
                        _text_node_expression(location, name, fold_counts),
                    )
                )
            return _sort_nodes(location, nodes)

        out: dict[str, list[dict[str, Any]]] = {
            # Authors bucket in display form (issue #23): the search view is
            # unpiped now, so a piped node expression would answer empty.
            "authors": _from_rows(
                "authors", "authors", "authors", display=unpipe_author
            ),
            "series": _from_rows("series", "series", "series"),
            "publisher": _from_rows("publisher", "publisher", "publishers"),
            "tags": _from_rows("tags", "tags", "tags"),
            "languages": _from_rows("languages", "languages", "languages"),
            "formats": _from_rows("formats", "formats"),
        }

        # Identifiers: one node per identifier KEY (upstream
        # IdentifiersField.get_categories), id=None like formats; the
        # expression is the keypair presence form, exact on the key.
        ident_buckets: dict[str, set[int]] = {}
        for b in restricted:
            # The hydrated rows already carry identifiers; the per-book
            # get_identifiers() probe was an N+1 over the whole restriction
            # (issue #21).
            for key in b.get("identifiers") or {}:
                ident_buckets.setdefault(key, set()).add(b["id"])
        identifier_spellings = {
            key for book in rows for key in (book.get("identifiers") or {})
        }
        identifier_folds = Counter(_fold(key) for key in identifier_spellings)
        ident_nodes = [
            _node(
                None,
                key,
                key,
                ids,
                # Exact-key presence form. The key cannot contain a colon
                # (upstream's identifier cleaning strips them), so the
                # unquoted keypair is unambiguous; the = prefix makes the
                # key match exact, so isbn13 never answers for isbn.
                # A key the unquoted keypair cannot express (whitespace,
                # a quote, a backslash, a parenthesis, a colon, a leading
                # dot, or a fold collision with another key -- issue #246
                # extends #192's list) gets an EMPTY expression instead
                # of one that answers empty, answers over-broad, or
                # raises: the node contract promises the expression
                # reproduces the node, or the node carries none.
                f"identifiers:={key}:true"
                if _expressible_key(key, identifier_folds)
                else "",
            )
            for key, ids in ident_buckets.items()
        ]
        out["identifiers"] = _sort_nodes("identifiers", ident_nodes)

        # Rating: star nodes merged across legacy duplicate rating rows
        # (upstream merges same-star tags too), descending.
        star_buckets: dict[float, set[int]] = {}
        for b in restricted:
            stars = normalize_rating(b["rating"])
            if stars is not None:
                star_buckets.setdefault(stars, set()).add(b["id"])
        rating_nodes = [
            _node(None, f"{stars:g}", f"{stars:g}", ids, f"rating:={stars:g}")
            for stars, ids in star_buckets.items()
        ]
        out["rating"] = _sort_nodes("rating", rating_nodes, is_rating=True)

        # Custom columns, keyed #label, under upstream's is_category rule:
        # NORMALIZED columns only (text, enumeration, series, rating).
        # Direct-storage datatypes (int, float, bool, datetime, comments)
        # are not categories upstream -- 1.25 over-included them, and their
        # raw stored values made engine-unparseable node expressions.
        for col in self.get_custom_columns().values():
            datatype = col["datatype"]
            if datatype == "composite":
                if not include_composites:
                    continue
                display = col.get("display") or {}
                if not display.get("make_category"):
                    continue
                tpl = display.get("composite_template") or ""
                if (
                    not isinstance(tpl, str)
                    or not tpl.strip()
                    or tpl.lstrip().lower().startswith(("program:", "python:"))
                ):
                    continue
                location = "#" + col["label"]
                is_names = bool(display.get("is_names"))
                buckets: dict[str, set[int]] = {}
                spellings: set[str] = set()
                for b in restricted if book_ids is None else rows:
                    value = self._custom_value(b["id"], location)
                    if not value:
                        continue
                    for one in value if isinstance(value, (list, tuple)) else [value]:
                        sval = str(one).strip()
                        if sval:
                            spellings.add(sval)
                            if book_ids is None or b["id"] in wanted:
                                buckets.setdefault(sval, set()).add(b["id"])
                fold_counts = Counter(_text_fold(location, name) for name in spellings)
                nodes = [
                    _node(
                        None,
                        sval,
                        author_to_author_sort(sval) if is_names else sval,
                        ids,
                        _text_node_expression(location, sval, fold_counts),
                    )
                    for sval, ids in buckets.items()
                ]
                out[location] = _sort_nodes(location, nodes)
                continue
            if not col["normalized"]:
                continue
            location = "#" + col["label"]
            try:
                values = self.load_custom_column(col["name"])
            except ValueError:
                continue
            cid = int(col["id"])
            try:
                value_ids = {
                    r["value"]: r["id"]
                    for r in self.conn.execute(
                        f"SELECT id, value FROM custom_column_{cid}"
                    )
                }
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                value_ids = {}
            is_names = _is_names_column(col)
            buckets: dict[Any, set[int]] = {}
            for b in restricted:
                value = values.get(b["id"])
                if value is None:
                    continue
                for one in value if isinstance(value, (list, tuple)) else [value]:
                    if one is None or (isinstance(one, str) and not one.strip()):
                        continue
                    buckets.setdefault(one, set()).add(b["id"])
            if datatype == "rating":
                converted: dict[float, set[int]] = {}
                for value, ids in buckets.items():
                    stars = normalize_rating(int(value))
                    if stars is not None:
                        converted.setdefault(stars, set()).update(ids)
                nodes = [
                    _node(
                        None, f"{stars:g}", f"{stars:g}", ids, f"{location}:={stars:g}"
                    )
                    for stars, ids in converted.items()
                ]
                out[location] = _sort_nodes(location, nodes, is_rating=True)
            else:
                # Issue #227: stored spellings across the whole library feed
                # the fold-collision check; load_custom_column already
                # reads every book's value.
                spellings = {
                    sval
                    for stored in values.values()
                    for one in (
                        stored if isinstance(stored, (list, tuple)) else [stored]
                    )
                    if one is not None
                    for sval in (str(one),)
                    if sval.strip()
                }
                fold_counts = Counter(_text_fold(location, name) for name in spellings)
                nodes = []
                for value, ids in buckets.items():
                    sval = str(value)
                    if datatype == "series":
                        sort_val = title_sort(
                            sval,
                            order=ts_order,
                            lang=_majority_lang(ids),
                            articles=ts_articles,
                        )
                    elif is_names:
                        sort_val = author_to_author_sort(sval)
                    else:
                        sort_val = sval
                    nodes.append(
                        _node(
                            value_ids.get(value),
                            sval,
                            sort_val,
                            ids,
                            _text_node_expression(location, sval, fold_counts),
                        )
                    )
                out[location] = _sort_nodes(location, nodes)
        return out
