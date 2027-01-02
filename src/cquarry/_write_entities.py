"""Entity CRUD, bulk rename/remove, sort/link writers, and core field setters mixin."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from datetime import date, datetime
from typing import Literal

from cquarry._write_tx import (
    _normalize_pubdate,
    _normalize_ws,
    _reject_boolean_numbers,
    _same_instant,
    _split_names,
)
from cquarry.helpers import _next_series_number, author_to_author_sort, title_sort

# Merge numbering without a preference: one more than the series maximum.
_APPEND_TO_SERIES = object()


def _clean_identifier_type(id_type: str | None) -> str:
    return (id_type or "").lower().replace(":", "").replace(",", "").strip()


def _clean_identifier(id_type: str, value: str | None) -> tuple[str, str | None]:
    id_type = _clean_identifier_type(id_type)
    if not id_type:
        raise ValueError("Identifier type must not be empty")
    if value is None:
        return id_type, None
    if isinstance(value, bool):
        raise TypeError("Identifier value must not be a bool")
    # The column stores TEXT, and the falsy-delete probe treats "" and
    # None as removal (issue #251): a raw 0 used to delete the row
    # instead of storing "0", and a raw 123 never no-opped against the
    # stored "123" because "123" != 123.
    return id_type, str(value).strip().replace(",", "|")


class _EntitiesMixin:
    def update_title(self, book_id: int, new_title: str) -> None:
        """Rename a book, refreshing its sort key and last_modified stamp.

        Re-lays the on-disk layout to match: the ``Author/Title (id)``
        directory and every format file move to the new stems, and
        ``books.path``/``data.name`` follow (the fs half defers to the
        outermost commit inside a :meth:`batch`).
        """
        new_title = new_title.strip()
        if not new_title:
            raise ValueError("Title must not be empty")
        with self._write_tx(flush=True):
            self._require_book(book_id)
            computed_sort = self._computed_title_sort(book_id, new_title)
            now = self._now()
            self.conn.execute(
                "UPDATE books SET title = ?, sort = ?, last_modified = ? WHERE id = ?",
                (new_title, computed_sort, now, book_id),
            )
            # Calibre's books_update_trg fires when OLD.title <> NEW.title and
            # overwrites sort with 1-arg title_sort(NEW.title); re-applying sort
            # alone keeps OLD.title == NEW.title so the language-aware sort sticks.
            if computed_sort != title_sort(new_title):
                self.conn.execute(
                    "UPDATE books SET sort = ?, last_modified = ? WHERE id = ?",
                    (computed_sort, now, book_id),
                )
            self._mark_dirty(book_id)
            first_author = self._first_author_name(book_id)
            self._relayout_book_path(book_id, new_title, first_author)

    def _computed_title_sort(self, book_id: int, title: str) -> str:
        """The sort key ``title`` gets in this book's language."""
        order, articles = self._title_sort_prefs()
        lang = self._book_primary_language(book_id)
        return title_sort(title, order=order, lang=lang, articles=articles)

    def _recompute_books_author_sort(self, book_id: int) -> None:
        """Recompute one book's ``books.author_sort`` from its surviving
        authors' sort keys, link order, the same computation
        :meth:`set_authors` performs (issue #36.3: this loop was pasted
        five times -- here, in set_authors, and in rename/remove/link-map
        paths -- with drift between them)."""
        self.conn.execute(
            "UPDATE books SET author_sort = ? WHERE id = ?",
            (self._computed_author_sort(book_id), book_id),
        )

    def _computed_author_sort(self, book_id: int) -> str:
        """The author sort key of a book's linked authors, in link order."""
        return " & ".join(
            r["s"] if (r["s"] or "").strip() else r["name"]
            for r in self.conn.execute(
                "SELECT a.sort AS s, a.name AS name "
                "FROM books_authors_link bal JOIN authors a "
                "ON a.id = bal.author WHERE bal.book = ? "
                "ORDER BY bal.id",
                (book_id,),
            )
        )

    def _first_author_name(self, book_id: int) -> str:
        """The book's first author (link order) in the DISPLAY form, ''
        when authorless -- the same input ``add_book`` uses for the path
        components. Upstream's path builders take display forms (their
        inputs are unserialized id-map entries, tables.py's authors-only
        pipe flip), so the stored pipe separator is flipped to the comma
        here; before 1.27 a piped first author laid out with the pipe
        mapped to an underscore. Schemas predating the link tables
        degrade to '' (the path's Unknown rule)."""
        try:
            row = self.conn.execute(
                "SELECT a.name FROM books_authors_link bal JOIN authors a "
                "ON a.id = bal.author WHERE bal.book = ? ORDER BY bal.id LIMIT 1",
                (book_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return ""  # schema predates the author link tables
        if row is None:
            return ""
        # Legacy: authors.name stores commas as pipes; the layout shows
        # the display form (authors-only flip, exactly upstream's).
        return row["name"].replace("|", ",")

    def add_tag(self, book_id: int, tag: str) -> bool:
        """Attach a tag to a book. Returns True if stored state changed.

        Follows Calibre's sequence: find-or-INSERT into ``tags``, link via
        ``books_tags_link``, bump ``last_modified``. Since 1.28 the tag row
        resolves NOCASE when the exact spelling is missing, and a
        case-different hit is re-cased to the requested spelling (upstream
        ``change_case``) with every linked book touched -- the old shape
        INSERTed a duplicate case-variant row instead, fragmenting the tag
        exactly like issue #6's publishers. True therefore also covers a
        re-case with the link already present.
        """
        tag = tag.strip()
        if not tag:
            raise ValueError("Tag must not be empty")
        cur = self.conn.cursor()
        with self._write_tx():
            self._require_book(book_id)
            row = self._resolve_entity_row("tags", "name", tag, columns="id, name")
            recased = False
            if row is None:
                cur.execute("INSERT INTO tags(name) VALUES (?)", (tag,))
                tag_id = cur.execute(
                    "SELECT id FROM tags WHERE name = ?", (tag,)
                ).fetchone()["id"]
            else:
                tag_id = row["id"]
                if row["name"] != tag:
                    self.conn.execute(
                        "UPDATE tags SET name = ? WHERE id = ?", (tag, tag_id)
                    )
                    recased = True
                    for r in cur.execute(
                        "SELECT book FROM books_tags_link WHERE tag = ? ORDER BY book",
                        (tag_id,),
                    ).fetchall():
                        self._touch_book(r["book"])
            already = cur.execute(
                "SELECT 1 FROM books_tags_link WHERE book = ? AND tag = ?",
                (book_id, tag_id),
            ).fetchone()
            changed = already is None
            if changed:
                cur.execute(
                    "INSERT INTO books_tags_link(book, tag) VALUES (?, ?)",
                    (book_id, tag_id),
                )
            if changed or recased:
                self._touch_book(book_id)
            return changed or recased

    def set_tags(self, book_id: int, tags: Iterable[str]) -> bool:
        """Replace a book's tags. A case-only change follows add_tag()."""
        if isinstance(tags, (str, bytes)):
            raise TypeError("tags must be an iterable of tag names, not a string")
        wanted: dict[str, str] = {}
        for raw_tag in tags:
            if not isinstance(raw_tag, str):
                raise TypeError(f"Tag must be a string, got {type(raw_tag).__name__}")
            tag = raw_tag.strip()
            if not tag:
                raise ValueError("Tag must not be empty")
            wanted.setdefault(tag.lower(), tag)
        with self.batch():
            self._require_book(book_id)
            changed = False
            for tag in wanted.values():
                changed = self.add_tag(book_id, tag) or changed
            kept = set(wanted.values())
            obsolete = [
                (book_id, row["id"])
                for row in self.conn.execute(
                    "SELECT t.id, t.name FROM tags t JOIN books_tags_link l "
                    "ON l.tag = t.id WHERE l.book = ?",
                    (book_id,),
                ).fetchall()
                if row["name"] not in kept
            ]
            if obsolete:
                self.conn.executemany(
                    "DELETE FROM books_tags_link WHERE book = ? AND tag = ?", obsolete
                )
                self._prune_orphans("tags")
                self._touch_book(book_id)
            return changed or bool(obsolete)

    def remove_tag(self, book_id: int, tag: str) -> bool:
        """Detach a tag from a book. Returns True if a link was removed.

        Cleans the link table first, then prunes an orphaned tag row — the
        order required by the fkc_delete_on_tags trigger. The exact
        spelling resolves first and the NOCASE lowest-id match is the
        fallback (1.28), so removing ``"roc"`` reaches a ``ROC`` row
        instead of failing honestly-but-uselessly against the case.
        """
        tag = tag.strip()
        cur = self.conn.cursor()
        with self._write_tx():
            row = self._resolve_entity_row("tags", "name", tag)
            if row is None:
                return False
            tag_id = row["id"]
            before = self.conn.total_changes
            cur.execute(
                "DELETE FROM books_tags_link WHERE book = ? AND tag = ?",
                (book_id, tag_id),
            )
            changed = self.conn.total_changes > before
            still_used = cur.execute(
                "SELECT 1 FROM books_tags_link WHERE tag = ? LIMIT 1", (tag_id,)
            ).fetchone()
            if still_used is None:
                cur.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
            if changed:
                self._touch_book(book_id)
            return changed

    def clear_tags(self, book_id: int) -> int:
        """Detach every tag from a book. Returns how many links were removed.

        The caller no longer needs to know the tags first (per-name
        ``remove_tag`` does). Cleans the link table first, then prunes
        now-orphaned tag rows; the order the fkc_delete_on_tags trigger
        requires. An already-untagged book is an honest no-op: zero
        returned, no ``last_modified`` bump, nothing queued.
        """
        cur = self.conn.cursor()
        with self._write_tx():
            self._require_book(book_id)
            before = self.conn.total_changes
            cur.execute("DELETE FROM books_tags_link WHERE book = ?", (book_id,))
            removed = self.conn.total_changes - before
            if removed:
                self._prune_orphans("tags")
                self._touch_book(book_id)
            return removed

    def set_identifier(self, book_id: int, id_type: str, val: str | None) -> bool:
        """Upsert one entry in the EAV ``identifiers`` table.

        ``val=None`` (or blank) deletes the pair. The table is UNIQUE(book,
        type), so an existing value of the same type is replaced. Returns
        True when stored state changed. Both halves are cleaned exactly
        like upstream's ``clean_identifier`` (db/write.py:118-121, 1.18):
        the type is stripped, lowercased, and stripped of ``:``/``,``; the
        value is stripped with ``,`` mapped to ``|`` -- Calibre's stored
        shape, since a comma in a value collides with the keypair query
        grammar downstream.
        """
        id_type, clean_val = _clean_identifier(id_type, val)
        with self._write_tx():
            self._require_book(book_id)
            return self._set_clean_identifier(book_id, id_type, clean_val)

    def _set_clean_identifier(
        self, book_id: int, id_type: str, clean_val: str | None
    ) -> bool:
        cur = self.conn.cursor()
        row = cur.execute(
            "SELECT id, val FROM identifiers WHERE book = ? AND type = ?",
            (book_id, id_type),
        ).fetchone()
        changed = False
        if not clean_val:
            if row is not None:
                cur.execute("DELETE FROM identifiers WHERE id = ?", (row["id"],))
                changed = True
        elif row is None:
            cur.execute(
                "INSERT INTO identifiers(book, type, val) VALUES (?, ?, ?)",
                (book_id, id_type, clean_val),
            )
            changed = True
        elif row["val"] != clean_val:
            cur.execute(
                "UPDATE identifiers SET val = ? WHERE id = ?",
                (clean_val, row["id"]),
            )
            changed = True
        if changed:
            self._touch_book(book_id)
        return changed

    def set_identifiers(
        self, book_id: int, pairs: dict[str, str | None], *, replace: bool = False
    ) -> int:
        """Atomically apply identifiers and optionally delete omitted types."""
        cleaned = [_clean_identifier(id_type, val) for id_type, val in pairs.items()]
        with self._write_tx():
            self._require_book(book_id)
            if replace:
                supplied = {id_type for id_type, _ in cleaned}
                cleaned.extend(
                    (row["type"], None)
                    for row in self.conn.execute(
                        "SELECT type FROM identifiers WHERE book = ?", (book_id,)
                    ).fetchall()
                    if row["type"] not in supplied
                )
            return sum(
                self._set_clean_identifier(book_id, id_type, val)
                for id_type, val in cleaned
            )

    def clear_identifier(self, book_id: int, id_type: str) -> bool:
        """Delete one entry from the EAV ``identifiers`` table.

        The type is normalized exactly like :meth:`set_identifier`
        (stripped, lowercased, ``:``/`,` stripped; empty raises). Returns
        True when a row was deleted; a pair that is already absent is an
        honest no-op (False). Deletion queues the book for OPF
        regeneration via ``_touch_book()``.
        """
        id_type, _ = _clean_identifier(id_type, None)
        cur = self.conn.cursor()
        with self._write_tx():
            self._require_book(book_id)
            row = cur.execute(
                "SELECT id FROM identifiers WHERE book = ? AND type = ?",
                (book_id, id_type),
            ).fetchone()
            changed = False
            if row is not None:
                cur.execute("DELETE FROM identifiers WHERE id = ?", (row["id"],))
                self._touch_book(book_id)
                changed = True
            return changed

    _ENTITY_TABLES = {
        "authors": ("books_authors_link", "author"),
        "series": ("books_series_link", "series"),
        "publishers": ("books_publishers_link", "publisher"),
        "tags": ("books_tags_link", "tag"),
        "languages": ("books_languages_link", "lang_code"),
        "ratings": ("books_ratings_link", "rating"),
    }

    def _prune_orphans(self, table: str) -> None:
        """Delete entity rows no longer referenced by their link table.

        The fkc_delete_on_* triggers ABORT if links remain; callers must have
        cleaned the book's links first.
        """
        link_table, fk = self._ENTITY_TABLES[table]
        self._prune_unlinked(table, link_table, fk)

    def _prune_unlinked(
        self, table: str, links: str, fk: str, item_id: int | None = None
    ) -> None:
        """Delete unreferenced value rows: one item, or the whole table."""
        if item_id is None:
            self.conn.execute(
                f"DELETE FROM {table} WHERE id NOT IN (SELECT {fk} FROM {links})"
            )
        else:
            self.conn.execute(
                f"DELETE FROM {table} WHERE id = ? AND NOT EXISTS "
                f"(SELECT 1 FROM {links} WHERE {fk} = ?)",
                (item_id, item_id),
            )

    # Entities whose tables carry a `sort` column (tags/languages do not).
    _HAS_SORT = {
        "authors": True,
        "series": True,
        "publishers": True,
        "tags": False,
        "languages": False,
    }

    def _author_row_for_name(self, name: str) -> sqlite3.Row | None:
        """The authors row an incoming display name resolves to, or None.

        The EXACT match wins before the NOCASE fallback, and the exact
        probes run across BOTH spellings (raw first -- rename_entity
        stores comma forms verbatim -- then the piped form the create
        path stores) before any NOCASE probe: on a doubly-fragmented
        table (a comma case-variant coexisting with the piped exact
        row) a per-candidate order resolved the comma variant's NOCASE
        hit and the re-case UPDATE then collided with the piped row's
        UNIQUE spelling, while the exact piped row is the row to reuse
        with no re-case at all (issue #19; the same exact-first shape
        add_tag, _write_pattern_a, and add_custom_column_values use --
        on Calibre-authored schemas the name columns declare COLLATE
        NOCASE and both probes coincide, so the distinction is real on
        binary-UNIQUE schemas, cquarry's fixtures included). Upstream
        resolves comma-name lookups against display-form keys
        (AuthorsTable unserializes stored pipes back to commas on load),
        so its comma inputs already reuse piped rows; direct SQL sees
        stored spellings, so both forms are tried here to match that for
        comma inputs (issue #5). Pipe-bearing inputs are handled at the
        set_authors/add_book boundary instead, which normalizes them to
        display forms exactly like upstream's authors write adapter
        (1.27).

        The row carries its stored ``name`` so the caller can detect a
        case-only hit (the 1.28 change_case re-case); NOCASE hits resolve
        lowest-id-first so a table holding several case variants (legacy
        fragmentation this library no longer creates) renames
        deterministically.
        """
        for candidate in dict.fromkeys((name, name.replace(",", "|"))):
            row = self.conn.execute(
                "SELECT id, sort, name FROM authors WHERE name = ? COLLATE BINARY",
                (candidate,),
            ).fetchone()
            if row is not None:
                return row
        for candidate in dict.fromkeys((name, name.replace(",", "|"))):
            row = self.conn.execute(
                "SELECT id, sort, name FROM authors WHERE name = ? COLLATE NOCASE "
                "ORDER BY id LIMIT 1",
                (candidate,),
            ).fetchone()
            if row is not None:
                return row
        return None

    def _resolve_entity_row(
        self,
        table: str,
        name_col: str,
        name: str,
        *,
        columns: str = "id",
        author_display: bool = True,
    ) -> sqlite3.Row | None:
        """Resolve exact spelling, then the lowest-ID case-insensitive row.

        Author name-taking verbs also try the piped display spelling after
        those steps. Author creation uses its own precedence rules.
        """
        select = f"SELECT {columns} FROM {table} WHERE {name_col} = ?"
        row = self.conn.execute(select + " COLLATE BINARY", (name,)).fetchone()
        if row is not None:
            return row
        nocase = select + " COLLATE NOCASE ORDER BY id LIMIT 1"
        row = self.conn.execute(nocase, (name,)).fetchone()
        if row is None and table == "authors" and author_display:
            piped = name.replace(",", "|")
            if piped != name:
                row = self.conn.execute(nocase, (piped,)).fetchone()
        return row

    def _resolve_or_create(
        self, table: str, name_col: str, name: str, *, case_change: bool = True
    ) -> tuple[int, list[int]]:
        """Find an entity row by (case-insensitive) name, creating it if new.

        New rows default ``sort`` to the display value on tables that carry
        the column — Calibre's own starting point — leaving manual sort edits
        untouched on existing rows.

        Since 1.28 a NOCASE hit whose stored spelling differs only by case
        is re-cased to the requested spelling before reuse (upstream's
        ``change_case``, db/write.py: the ``allow_case_change=True`` default
        of the new-API write path), and the books linked to the renamed row
        are returned so the caller can touch them — every one of them shows
        the entity under the new spelling now. Resolution is exact-spelling
        first with the NOCASE fallback second (issue #19), and author rows
        are compared in the display form (stored pipes flip to commas)
        while the re-cased name stores in the piped create shape, Calibre's
        serialization invariant on both sides (issue #19); the row's
        ``sort`` is deliberately NOT recomputed, matching upstream's
        persisted shape (``change_case`` writes only the name column -- the
        recomputation it shows lives in session memory and reverts on
        reopen -- so a hand-tuned sort survives a case fix, and
        :meth:`set_author_sort_name` remains the way to re-key a row).
        ``case_change=False`` keeps the old reuse-as-is shape for entities
        whose names are canonical codes (languages), matching upstream's
        exact-keyed lookup for them.
        """
        renamed_books: list[int] = []
        if table == "authors":
            row = self._author_row_for_name(name)
        else:
            row = self._resolve_entity_row(
                table, name_col, name, columns=f"id, {name_col} AS name"
            )
        if row is not None:
            if case_change:
                stored = row["name"]
                if table == "authors":
                    # Compare in the display form (upstream's id_map holds
                    # unserialized names); the new spelling stores in the
                    # piped create shape (issue #19: the UPDATE wrote the
                    # raw comma, breaking the serialization invariant the
                    # INSERT path and upstream's AuthorsTable write keep).
                    stored_display = stored.replace("|", ",")
                    differs = stored_display != name and (
                        stored_display.lower() == name.lower()
                    )
                else:
                    differs = stored != name and stored.lower() == name.lower()
                if differs:
                    # Name only: the sort column is untouched, upstream's
                    # persisted shape (hand-tuned sorts survive; the
                    # asort_map recompute upstream shows is session memory
                    # that reverts on reopen).
                    new_stored = name.replace(",", "|") if table == "authors" else name
                    self.conn.execute(
                        f"UPDATE {table} SET {name_col} = ? WHERE id = ?",
                        (new_stored, row["id"]),
                    )
                    fk = next(
                        fk
                        for _kind, (t, _nc, fk) in self._ENTITY_NAME_TABLES.items()
                        if t == table
                    )
                    renamed_books = [
                        r["book"]
                        for r in self.conn.execute(
                            f"SELECT book FROM books_{table}_link WHERE {fk} = ? "
                            f"ORDER BY book",
                            (row["id"],),
                        )
                    ]
            return row["id"], renamed_books
        if table == "authors":
            # Upstream's creation path (db/write.py get_db_id): the name
            # stores with commas as the legacy | separator and the sort is
            # author_to_author_sort's flip. (1.26; the 1.25-and-earlier
            # verbatim defaults rested on the wrong claim that upstream's
            # flip runs only on GUI edits.)
            cur = self.conn.execute(
                f"INSERT INTO {table} ({name_col}, sort) VALUES (?, ?)",
                (name.replace(",", "|"), author_to_author_sort(name)),
            )
        elif self._HAS_SORT.get(table, False) and "sort" in {
            row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")
        }:
            cur = self.conn.execute(
                f"INSERT INTO {table} ({name_col}, sort) VALUES (?, ?)",
                (name, name),
            )
        else:
            cur = self.conn.execute(
                f"INSERT INTO {table} ({name_col}) VALUES (?)", (name,)
            )
        return cur.lastrowid, []

    def set_authors(self, book_id: int, names: list[str]) -> bool:
        """Replace the book's author list. Returns True when state changed.

        Creates missing author rows (``sort`` defaults to the display name,
        Calibre's starting point), relinks in the given order, recomputes
        ``books.author_sort`` from the authors' sort keys joined with " & "
        (upstream's ``authors_to_sort_string`` behavior) and prunes
        now-orphaned author rows. Since 1.27 incoming names are
        display-normalized first (pipes become commas, upstream's
        authors-only write adapter), so a piped spelling resolves and
        stores exactly like its comma form instead of duplicating rows.
        Since 1.28 a case-different spelling re-cases the shared author
        row (upstream ``change_case``; the row's own ``sort`` is
        untouched, so a hand-tuned sort survives the re-case): every book
        linked to the row is touched and re-laid, its ``author_sort``
        updated only when it matched the string recomputed from the
        stored sorts modulo case (upstream's strcmp rule), and the call
        reports True even when this book's own list did not change.
        """
        if isinstance(names, (str, bytes)):
            raise TypeError("names must be an iterable of author names, not a string")
        cleaned = [n.strip().replace("|", ",") for n in names if n and n.strip()]
        if not cleaned:
            raise ValueError("Author list must not be empty")
        with self._write_tx(flush=True):
            self._require_book(book_id)
            new_ids: list[int] = []
            sorts: list[str] = []
            recased_other_books: list[int] = []
            renamed_any = False
            for name in cleaned:
                aid, recased = self._resolve_or_create("authors", "name", name)
                for other in recased:
                    renamed_any = True
                    if other == book_id:
                        continue
                    recomputed = " & ".join(
                        r["s"] or r["name"]
                        for r in self.conn.execute(
                            "SELECT a.sort AS s, a.name AS name "
                            "FROM books_authors_link bal JOIN authors a "
                            "ON a.id = bal.author WHERE bal.book = ? "
                            "ORDER BY bal.id",
                            (other,),
                        )
                    )
                    cur_sort = self.conn.execute(
                        "SELECT author_sort FROM books WHERE id = ?", (other,)
                    ).fetchone()
                    if (
                        cur_sort is not None
                        and cur_sort["author_sort"] is not None
                        and cur_sort["author_sort"].lower() == recomputed.lower()
                    ):
                        self.conn.execute(
                            "UPDATE books SET author_sort = ? WHERE id = ?",
                            (recomputed, other),
                        )
                    recased_other_books.append(other)
                if aid in new_ids:
                    raise ValueError(f"Duplicate author: {name}")
                new_ids.append(aid)
                srow = self.conn.execute(
                    "SELECT COALESCE(sort, '') AS s FROM authors WHERE id = ?",
                    (aid,),
                ).fetchone()
                sorts.append(srow["s"] or name)
            current = [
                r["author"]
                for r in self.conn.execute(
                    "SELECT author FROM books_authors_link WHERE book = ? ORDER BY id",
                    (book_id,),
                )
            ]
            new_sort = " & ".join(sorts)
            old_sort_row = self.conn.execute(
                "SELECT author_sort FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if (
                current == new_ids
                and old_sort_row is not None
                and old_sort_row["author_sort"] == new_sort
                and not renamed_any
            ):
                return False
            self.conn.execute(
                "DELETE FROM books_authors_link WHERE book = ?", (book_id,)
            )
            for aid in new_ids:
                self.conn.execute(
                    "INSERT INTO books_authors_link (book, author) VALUES (?, ?)",
                    (book_id, aid),
                )
            self.conn.execute(
                "UPDATE books SET author_sort = ?, last_modified = ? WHERE id = ?",
                (new_sort, self._now(), book_id),
            )
            self._prune_orphans("authors")
            self._mark_dirty(book_id)
            # The path's author component follows the new first author.
            title_row = self.conn.execute(
                "SELECT title FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            self._relayout_book_path(
                book_id,
                title_row["title"] or "",
                self._first_author_name(book_id),
            )
            for other in recased_other_books:
                # The re-cased row's other books: same touch + re-lay as
                # this book, riding the same deferred-relayout machinery.
                self._touch_book(other)
                other_title = self.conn.execute(
                    "SELECT title FROM books WHERE id = ?", (other,)
                ).fetchone()
                self._relayout_book_path(
                    other,
                    other_title["title"] or "",
                    self._first_author_name(other),
                )
            return True

    # The many-one/many-many entity kinds a rename/removal can address.
    # Ratings have no name to rename; languages are out of scope (no
    # consumer names them).
    _ENTITY_NAME_TABLES = {
        "authors": ("authors", "name", "author"),
        "series": ("series", "name", "series"),
        "publishers": ("publishers", "name", "publisher"),
        "tags": ("tags", "name", "tag"),
    }
    # Calibre's ui_to_list separators for the multi-valued kinds.
    _ENTITY_SEPARATORS = {"authors": "&", "tags": ","}

    def rename_entity(
        self,
        kind: str,
        old: str,
        new: str,
        *,
        restrict_to_book_ids: Iterable[int] | None = None,
        split_multi: bool = True,
        use_series_preference: bool = False,
    ) -> int:
        """Rename an author, series, publisher, or tag, optionally within a scope.

        The fix-the-misspelled-name verb (upstream ``rename_items``,
        cache.py:2758-2862). ``old`` resolves case-insensitively (authors
        also try the piped display form as a final stage, 1.27); ``new``
        is the row's new spelling. A whole-library rename to an existing
        row moves the links to that row, drops duplicate links, and removes
        the old row. The surviving row keeps its spelling. Every affected
        book is touched and queued for OPF resync. An author renamed in
        place gets a new sort key from the new name, as in Calibre (issue
        #517); a merge keeps the surviving author's key. ``books.author_sort``
        is recomputed from those keys and each affected book's
        on-disk layout re-lays (the directory carries the author name; the
        fs half lands after the commit, riding the batch machinery). For a
        series MERGE, incoming books get the next free series index
        (``max + 1`` over the survivor's books); an in-place series rename
        keeps every index. Returns the number of affected books; renaming
        to the row's current spelling is an honest 0.

        With ``restrict_to_book_ids``, move only the selected books' links.
        If the scope includes every linked book, use the whole-library
        rename or merge. A scope with no matching books returns 0.
        A case-only change that would re-case the shared source row
        requires a whole-library rename.

        A new name for a multi-valued kind is split into several names, as
        in Calibre (issue #511): tags on commas, authors on ampersands.
        Blank parts are dropped. The first name renames the row, which keeps
        its id, notes, and link; the others are added to the same books.
        ``split_multi=False`` stores ``new`` as one literal name. A blank
        ``new`` changes nothing and returns 0.

        Raises ValueError for an unknown kind, an empty ``old``, a ``new``
        that is not a string, an unrepresentable partial rename, or when no
        row matches ``old``.
        """
        kind = (kind or "").strip().lower()
        if not isinstance(new, str):
            raise ValueError("The new entity name must be a string")  # noqa: TRY004
        if kind.startswith("#"):
            return self._edit_custom_item(
                kind, old, new, restrict_to_book_ids, split_multi, use_series_preference
            )
        table, name_col, fk = self._entity_name_table(kind)
        old = old.strip() if isinstance(old, str) else ""
        if not old:
            raise ValueError("Entity names must not be empty")
        new = new.strip()
        names = [new]
        separator = self._ENTITY_SEPARATORS.get(table) if split_multi else None
        if separator is not None and separator in new:
            names = _split_names(new, separator)
            new = names[0] if names else ""
        affected: list[int] = []

        with self.batch():
            row = self._resolve_entity_row(
                table, name_col, old, columns=f"id, {name_col} AS name"
            )
            if row is None:
                raise ValueError(f"No {kind} row matching {old!r}")
            if not new:
                return 0
            if len(names) > 1:
                return self._rename_to_several(
                    kind,
                    (table, name_col, f"books_{table}_link", fk),
                    row["id"],
                    old,
                    names,
                    restrict_to_book_ids,
                )
            if row["name"] == new or (
                table == "authors" and old == new == row["name"].replace("|", ",")
            ):
                return 0
            other = self.conn.execute(
                f"SELECT id FROM {table} WHERE {name_col} = ? COLLATE NOCASE "
                f"AND id != ?",
                (new, row["id"]),
            ).fetchone()
            if other is None and table == "authors":
                # Merge detection by the display form too (1.27, upstream
                # compares id_map display forms): renaming to a comma
                # spelling merges into an existing piped row, and renaming
                # to a piped spelling merges into an existing comma row --
                # either way the survivor keeps its stored name, exactly
                # upstream's replace path. Without the comma-form probe,
                # "Alice" -> "Doe| Jane" beside a stored "Doe, Jane" made
                # two rows with the same display name (#384).
                for alias in (new.replace(",", "|"), new.replace("|", ",")):
                    if alias == new:
                        continue
                    other = self.conn.execute(
                        f"SELECT id FROM {table} WHERE {name_col} = ? COLLATE NOCASE "
                        f"AND id != ?",
                        (alias, row["id"]),
                    ).fetchone()
                    if other is not None:
                        break
            series_policy = (
                self._series_write_preference()
                if table == "series" and other is not None and use_series_preference
                else None
            )
            linked = [
                r["book"]
                for r in self.conn.execute(
                    f"SELECT book FROM books_{table}_link WHERE {fk} = ? ORDER BY book",
                    (row["id"],),
                )
            ]
            affected = linked
            if restrict_to_book_ids is not None:
                scope = set(restrict_to_book_ids)
                affected = [book_id for book_id in linked if book_id in scope]
                if not affected:
                    return 0

            if len(affected) < len(linked):
                target = new.replace("|", ",") if table == "authors" else new
                survivor, _ = self._resolve_or_create(
                    table, name_col, target, case_change=False
                )
                if survivor == row["id"]:
                    if table == "authors" and target == row["name"].replace("|", ","):
                        return 0
                    raise ValueError(
                        "A case-only rename of a shared entity requires all "
                        "linked books. Omit restrict_to_book_ids to rename everywhere."
                    )
                self._move_scoped_entity_links(
                    table,
                    fk,
                    row["id"],
                    survivor,
                    affected,
                    renumber_series=table == "series"
                    and other is not None
                    and not use_series_preference,
                )
                if table == "series" and other is not None and use_series_preference:
                    self._renumber_series_items(
                        "books_series_link", "series", survivor, affected, series_policy
                    )
            elif other is not None:
                survivor = other["id"]
                # Drop links that would collide with the survivor's
                # UNIQUE(book, fk), then move the rest.
                self.conn.execute(
                    f"DELETE FROM books_{table}_link WHERE {fk} = ? AND book IN "
                    f"(SELECT book FROM books_{table}_link WHERE {fk} = ?)",
                    (row["id"], survivor),
                )
                self.conn.execute(
                    f"UPDATE OR IGNORE books_{table}_link SET {fk} = ? WHERE {fk} = ?",
                    (survivor, row["id"]),
                )
                self.conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))
                if table == "series" and use_series_preference:
                    self._renumber_series_items(
                        "books_series_link", "series", survivor, affected, series_policy
                    )
                elif table == "series":
                    self._renumber_series_items(
                        "books_series_link", "series", survivor, affected
                    )
            else:
                self.conn.execute(
                    f"UPDATE {table} SET {name_col} = ? WHERE id = ?",
                    (new, row["id"]),
                )
                if table == "authors":
                    # Upstream re-keys a simple rename only; a merge keeps
                    # the survivor's sort (issue #517).
                    self.conn.execute(
                        "UPDATE authors SET sort = ? WHERE id = ?",
                        (author_to_author_sort(new.replace("|", ",")), row["id"]),
                    )
            for book_id in affected:
                if table == "authors":
                    self._recompute_books_author_sort(book_id)
                self._touch_book(book_id)
            if table == "authors":
                for book_id in affected:
                    title = self.conn.execute(
                        "SELECT title FROM books WHERE id = ?", (book_id,)
                    ).fetchone()
                    self._relayout_book_path(
                        book_id,
                        title["title"] or "",
                        self._first_author_name(book_id),
                    )
        return len(affected)

    def _move_scoped_entity_links(
        self,
        table: str,
        fk: str,
        source: int,
        target: int,
        book_ids: list[int],
        *,
        renumber_series: bool,
    ) -> None:
        links = f"books_{table}_link"
        next_index = None
        if renumber_series:
            next_index = self.conn.execute(
                "SELECT COALESCE(MAX(b.series_index), 0) + 1 "
                "FROM books_series_link l JOIN books b ON b.id = l.book "
                "WHERE l.series = ?",
                (target,),
            ).fetchone()[0]
        for book_id in book_ids:
            # Keep the earliest link when both spellings occur in one
            # book. The author link order determines its primary author.
            self.conn.execute(
                f"DELETE FROM {links} WHERE book = ? AND {fk} IN (?, ?) "
                f"AND id != (SELECT MIN(id) FROM {links} "
                f"WHERE book = ? AND {fk} IN (?, ?))",
                (book_id, source, target, book_id, source, target),
            )
            self.conn.execute(
                f"UPDATE {links} SET {fk} = ? WHERE book = ? AND {fk} = ?",
                (target, book_id, source),
            )
            if next_index is not None:
                self.conn.execute(
                    "UPDATE books SET series_index = ? WHERE id = ?",
                    (next_index, book_id),
                )
                next_index += 1

    def remove_entity_everywhere(
        self, kind: str, name: str, *, restrict_to_book_ids: Iterable[int] | None = None
    ) -> int:
        """Remove an author, series, publisher, or tag from every book.

        Resolves ``name`` case-insensitively (authors also try the piped
        display form, 1.27), deletes the entity's links
        (the fkc_delete_on_* order), then the row itself, and touches +
        queues OPF resync for every affected book. For a series the
        affected books' ``series_index`` is reset to 1.0 too, matching
        :meth:`set_series`'s clear semantics (the column is NOT NULL in
        real libraries; 1.0 is the schema's no-series value); for authors
        the books' ``author_sort`` is recomputed from the remaining
        authors and the on-disk layout re-lays (fs after the commit).
        Pass ``restrict_to_book_ids`` to unlink only the selected books.
        The item row is pruned after its final link is gone. Returns the
        number of affected books.
        """
        kind = (kind or "").strip().lower()
        if kind.startswith("#"):
            return self._edit_custom_item(
                kind, name, None, restrict_to_book_ids, False, False
            )
        scope = set(restrict_to_book_ids) if restrict_to_book_ids is not None else None
        table, name_col, fk = self._entity_name_table(kind)
        name = name.strip() if isinstance(name, str) else ""
        if not name:
            raise ValueError("Entity name must not be empty")
        affected: list[int] = []
        with self.batch():
            row = self._resolve_entity_row(
                table, name_col, name, author_display=kind == "authors"
            )
            if row is None:
                return 0
            affected = [
                r["book"]
                for r in self.conn.execute(
                    f"SELECT book FROM books_{table}_link WHERE {fk} = ? ORDER BY book",
                    (row["id"],),
                )
            ]
            if scope is not None:
                affected = [book_id for book_id in affected if book_id in scope]
                if not affected:
                    return 0
            self.conn.executemany(
                f"DELETE FROM books_{table}_link WHERE {fk} = ? AND book = ?",
                ((row["id"], book_id) for book_id in affected),
            )
            if kind == "series":
                self.conn.executemany(
                    "UPDATE books SET series_index = 1.0 WHERE id = ?",
                    ((book_id,) for book_id in affected),
                )
            self._prune_unlinked(table, f"books_{table}_link", fk, row["id"])
            for book_id in affected:
                if kind == "authors":
                    self._recompute_books_author_sort(book_id)
                self._touch_book(book_id)
            if kind == "authors":
                for book_id in affected:
                    title = self.conn.execute(
                        "SELECT title FROM books WHERE id = ?", (book_id,)
                    ).fetchone()
                    self._relayout_book_path(
                        book_id,
                        title["title"] or "",
                        self._first_author_name(book_id),
                    )
        return len(affected)

    def _rename_to_several(
        self,
        kind: str,
        storage: tuple[str, str, str, str],
        source_id: int,
        old: str,
        names: list[str],
        scope: Iterable[int] | None,
    ) -> int:
        """Rename one item to ``names[0]`` and add the other names to its books.

        ``storage`` is the value table, its name column, the link table, and
        the link column. A partial scope whose first name is only a new case
        of the shared item keeps the shared spelling.
        """
        table, name_col, links, fk = storage
        if table == "authors":
            names = [name.replace("|", ",") for name in names]
        first, *extra = names
        linked = [
            book_id
            for (book_id,) in self.conn.execute(
                f"SELECT book FROM {links} WHERE {fk} = ? ORDER BY book", (source_id,)
            )
        ]
        selected = set(linked if scope is None else scope)
        books = [book_id for book_id in linked if book_id in selected]
        if not books:
            return 0
        if table == "authors":
            hit = self._author_row_for_name(first)
        else:
            hit = self._resolve_entity_row(table, name_col, first)
        renamed = 0
        if len(books) == len(linked) or hit is None or hit["id"] != source_id:
            renamed = self.rename_entity(
                kind, old, first, restrict_to_book_ids=books, split_multi=False
            )
        targets = [
            self._resolve_or_create(table, name_col, name, case_change=False)[0]
            for name in extra
        ]
        changed = 0
        for book_id in books:
            before = self.conn.total_changes
            self.conn.executemany(
                f"INSERT OR IGNORE INTO {links} (book, {fk}) VALUES (?, ?)",
                ((book_id, target) for target in targets),
            )
            if self.conn.total_changes != before:
                if table == "authors":
                    self._recompute_books_author_sort(book_id)
                self._touch_book(book_id)
                changed += 1
        return len(books) if renamed else changed

    def _renumber_series_items(
        self,
        links: str,
        fk: str,
        target: int,
        books: list[int],
        policy: object = _APPEND_TO_SERIES,
    ) -> None:
        """Number books that joined ``target`` in a merge.

        By default each book takes one more than the highest index among the
        series' other books. A ``policy`` applies Calibre's own preference.
        """
        if policy == "no_change":
            return
        changing = set(books)
        if fk == "series":
            index_column = "b.series_index"
            source = f"{links} l JOIN books b ON b.id = l.book"
            update = "UPDATE books SET series_index = ? WHERE id = ?"
            scope: tuple[int, ...] = ()
        else:
            index_column = "l.extra"
            source = f"{links} l"
            update = f"UPDATE {links} SET extra = ? WHERE book = ? AND {fk} = ?"
            scope = (target,)
        # All incoming books have already been relinked but still carry
        # their source indices. Only the original target books count.
        sql = f"SELECT l.book, {index_column} FROM {source} WHERE l.{fk} = ?"
        existing = (
            float(index)
            for book_id, index in self.conn.execute(sql, (target,))
            if book_id not in changing and isinstance(index, (int, float))
        )
        if policy is _APPEND_TO_SERIES:
            index = max(existing, default=0.0)
            for book_id in books:
                index += 1
                self.conn.execute(update, (index, book_id, *scope))
            return
        indices = list(existing)
        for book_id in books:
            index = _next_series_number(indices, policy)
            self.conn.execute(update, (index, book_id, *scope))
            indices.append(index)

    def set_author_sort_name(
        self, name: str, sort: str, *, update_books: bool = True
    ) -> int:
        """Set one author's per-author sort key (upstream
        ``set_sort_for_authors``, the row-level column behind the book-level
        ``author_sort``).

        The author resolves exact-spelling-first with a lowest-id NOCASE
        fallback and, since 1.27, the piped display form as a final stage
        (upstream keys author lookups by the display form, so a comma name
        reaches a piped row), ``authors.sort`` stores ``sort`` with its
        ends stripped, and every book
        of the author recomputes ``books.author_sort`` as its authors' sort
        keys joined " & " in link order -- the same computation
        :meth:`set_authors` performs -- touched and queued for OPF resync.
        ``update_books=False`` (upstream's
        ``set_sort_for_authors(..., update_books=False)`` shape, used by the
        cross-library copy) writes the sort ROW only, leaving every book's
        ``author_sort`` and the queues untouched. An equal stored sort is an
        honest no-op returning 0. Returns the number of books affected.
        Raises ValueError for an empty sort, an unknown author, or a schema
        whose authors table predates the ``sort`` column.
        """
        if not isinstance(sort, str) or not sort.strip():
            raise ValueError("Author sort must not be empty")
        sort = sort.strip()
        name = name.strip() if isinstance(name, str) else ""
        if not name:
            raise ValueError("Author name must not be empty")
        affected: list[int] = []
        with self.batch():
            # One resolution carries both facts the caller needs (#367):
            # the row's id AND its current sort, so the old
            # resolve-then-reSELECT pair collapses into a single lookup.
            row = self._resolve_entity_row("authors", "name", name, columns="id, sort")
            if row is None:
                raise ValueError(f"No author row matching {name!r}")
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(authors)")}
            if "sort" not in cols:
                raise ValueError("Authors table predates the sort column")
            if (row["sort"] or "") == sort:
                # Honest no-op: an equal stored sort must not touch and
                # queue every book of the author. Nothing was written, so
                # no transaction helper runs here (an unpaired _rollback
                # would pop a foreign savepoint once verbs nest).
                return 0
            self.conn.execute(
                "UPDATE authors SET sort = ? WHERE id = ?", (sort, row["id"])
            )
            affected = [
                r["book"]
                for r in self.conn.execute(
                    "SELECT book FROM books_authors_link WHERE author = ? "
                    "ORDER BY book",
                    (row["id"],),
                )
            ]
            if not update_books:
                # Upstream's update_books=False: the sort ROW commits (the
                # batch exit) but no book is touched or queued.
                return len(affected)
            for book_id in affected:
                self._recompute_books_author_sort(book_id)
                self._touch_book(book_id)
        return len(affected)

    def set_link_map(
        self,
        kind: str,
        value_to_link: dict[str, str | None],
        *,
        only_set_if_no_existing_link: bool = False,
    ) -> int:
        """Write link URLs per value (upstream ``set_link_map``):
        ``{value: link}`` over authors/series/publishers/tags, or a custom
        column by ``#label``.

        This is the column cquarry could read but never edit before: the
        ``link`` URL beside author (and publisher/series/tag) rows, and the
        per-value ``link`` column of normalized custom-column value tables.
        Names resolve exact-spelling-first with a NOCASE fallback; author
        names also try the piped display form as a final stage (1.27,
        upstream keys author lookups by the display form); unknown
        values raise (upstream skips them silently -- a link targeted at a
        misspelled name should fail loudly, not vanish). ``None`` clears a
        link; ``only_set_if_no_existing_link`` leaves values that already
        carry one alone (the fill-in-the-blanks mode). Every book linked to
        a changed value is touched and queued for OPF resync. Returns the
        number of books affected. Raises ValueError for an unknown kind,
        unknown values, or a schema whose table predates the ``link``
        column.
        """
        if not isinstance(value_to_link, dict):
            raise TypeError("value_to_link must be a dict of {value: link}")
        kind = (kind or "").strip()
        affected: set[int] = set()
        with self.batch():
            if kind.startswith("#") or kind.lower() in self._custom_by_meta_label():
                changed = self._set_custom_column_links(
                    kind, value_to_link, only_set_if_no_existing_link
                )
                for book_id in changed:
                    self._touch_book(book_id)
                return len(changed)
            table, name_col, fk = self._entity_name_table(kind)
            cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if "link" not in cols:
                raise ValueError(f"{table} predates the link column")
            for value, link in value_to_link.items():
                value = value.strip() if isinstance(value, str) else ""
                if not value:
                    raise ValueError("Entity values must not be empty")
                row = self._resolve_entity_row(
                    table, name_col, value, columns="id, link"
                )
                if row is None:
                    raise ValueError(f"No {kind} row matching {value!r}")
                if only_set_if_no_existing_link and row["link"]:
                    continue
                if (row["link"] or None) == (link or None):
                    continue  # equal link: honest no-op
                self.conn.execute(
                    f"UPDATE {table} SET link = ? WHERE id = ?",
                    ("" if link is None else link, row["id"]),
                )
                affected.update(
                    r["book"]
                    for r in self.conn.execute(
                        f"SELECT book FROM books_{table}_link WHERE {fk} = ?",
                        (row["id"],),
                    )
                )
            for book_id in affected:
                self._touch_book(book_id)
        return len(affected)

    def _custom_by_meta_label(self) -> dict[str, dict]:
        # The write module addresses custom columns by #label (the reader's
        # _custom_by_label is read-side); labels are case-insensitive.
        if not self._table_exists("custom_columns"):
            return {}
        return {
            row["label"].lower(): row
            for row in self.conn.execute(
                "SELECT id, label, name, datatype FROM custom_columns"
            ).fetchall()
        }

    def _set_custom_column_links(
        self,
        kind: str,
        value_to_link: dict[str, str | None],
        only_existing: bool,
    ) -> set[int]:
        """The custom-column arm of :meth:`set_link_map`.

        ``kind`` resolves to a normalized (Pattern A) column; its value
        table's ``link`` column is updated per stored value. Direct-storage
        columns have no per-value link and raise. Returns the affected book
        ids; the caller touches them (inside the caller's batch).
        """
        label = kind.removeprefix("#")
        meta = self._custom_by_meta_label().get(label.lower())
        if meta is None:
            raise ValueError(f"No custom column matching {kind!r}")
        cid = int(meta["id"])
        value_table = f"custom_column_{cid}"
        link_table = f"books_custom_column_{cid}_link"
        has_link_table = self._table_exists(link_table)
        cols = {r[1] for r in self.conn.execute(f"PRAGMA table_info({value_table})")}
        if not has_link_table or "link" not in cols:
            raise ValueError(
                f"{kind!r} is not a normalized column with a value link column"
            )
        affected: set[int] = set()
        for value, link in value_to_link.items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Custom-column values must not be empty")
            row = self.conn.execute(
                f"SELECT id, link FROM {value_table} WHERE value = ? COLLATE BINARY",
                (value,),
            ).fetchone()
            if row is None:
                row = self.conn.execute(
                    f"SELECT id, link FROM {value_table} WHERE value = ? COLLATE NOCASE "
                    "ORDER BY id LIMIT 1",
                    (value,),
                ).fetchone()
            if row is None:
                raise ValueError(
                    f"No {kind} value matching {value!r} (values must already exist)"
                )
            if only_existing and row["link"]:
                continue
            if (row["link"] or None) == (link or None):
                continue
            self.conn.execute(
                f"UPDATE {value_table} SET link = ? WHERE id = ?",
                ("" if link is None else link, row["id"]),
            )
            affected.update(
                r["book"]
                for r in self.conn.execute(
                    f"SELECT book FROM {link_table} WHERE value = ?", (row["id"],)
                )
            )
        return affected

    def _entity_name_table(self, kind: str) -> tuple[str, str, str]:
        kind = (kind or "").strip().lower()
        if kind not in self._ENTITY_NAME_TABLES:
            raise ValueError(
                f"Unknown entity kind {kind!r}. Available: "
                + ", ".join(sorted(self._ENTITY_NAME_TABLES))
            )
        return self._ENTITY_NAME_TABLES[kind]

    def _series_write_preference(self) -> object:
        from cquarry._write_prefs import _read_preference_value

        if not self._table_exists("preferences"):
            return "next"
        _, value = _read_preference_value(
            self.conn, "series_index_auto_increment", mode="plain", fallback="next"
        )
        return value

    def _series_write_index(
        self,
        name: str,
        *,
        exclude_book: int | None = None,
        custom_id: int | None = None,
    ) -> float:
        """Read series numbering from the writer's current transaction."""
        preference = self._series_write_preference()
        if custom_id is None:
            sql = (
                "SELECT l.book, b.series_index FROM books_series_link l "
                "JOIN series s ON s.id = l.series JOIN books b ON b.id = l.book "
                "WHERE s.name = ? COLLATE NOCASE"
            )
        else:
            sql = (
                f"SELECT l.book, l.extra FROM books_custom_column_{custom_id}_link l "
                f"JOIN custom_column_{custom_id} s ON s.id = l.value "
                "WHERE s.value = ? COLLATE NOCASE"
            )
        indices = [
            float(value)
            for book_id, value in self.conn.execute(sql, (name,))
            if book_id != exclude_book and isinstance(value, (float, int))
        ]
        return _next_series_number(indices, preference)

    def set_series(
        self,
        book_id: int,
        name: str | None,
        index: float | Literal["auto"] | None = None,
    ) -> bool:
        """Assign (or clear, with ``name=None`` or an empty/whitespace-only
        string) the book's series.

        Returns True when stored state changed. The name is normalized like
        upstream's ``single_text`` adapter (>= 1.29.2): ends stripped and
        breaking-whitespace runs collapsed (the three non-breaking spaces
        preserved), and an empty result clears -- it used to reach the row
        resolver verbatim and INSERT a ghost row with an empty name.
        ``index`` defaults to 1.0 on a
        fresh assignment; clearing deletes the link and resets
        ``books.series_index`` to 1.0 -- the column is NOT NULL in real
        libraries (``REAL NOT NULL DEFAULT 1.0``) and Calibre's state for a
        book that never had a series is index 1.0 with no link row;
        orphaned series rows are pruned. Since 1.28 a name matching an
        existing row only by case re-cases the shared row (upstream's
        ``allow_case_change=True`` write default) and touches every linked
        book; indexes are untouched by a re-case, exactly like an in-place
        ``rename_entity``.
        """
        _reject_boolean_numbers(index=index)
        name = _normalize_ws(name) if name is not None else None
        if not name:
            name = None
        with self._write_tx():
            self._require_book(book_id)
            old = self.conn.execute(
                "SELECT series FROM books_series_link WHERE book = ?",
                (book_id,),
            ).fetchone()

            def _current_index() -> float | None:
                row = self.conn.execute(
                    "SELECT series_index FROM books WHERE id = ?", (book_id,)
                ).fetchone()
                return (
                    float(row["series_index"])
                    if row["series_index"] is not None
                    else None
                )

            if name is None:
                if old is None:
                    return False
                self.conn.execute(
                    "DELETE FROM books_series_link WHERE book = ?", (book_id,)
                )
                self.conn.execute(
                    "UPDATE books SET series_index = 1.0, last_modified = ? "
                    "WHERE id = ?",
                    (self._now(), book_id),
                )
                self._prune_orphans("series")
                self._mark_dirty(book_id)
                return True

            sid, recased = self._resolve_or_create("series", "name", name.strip())
            for other in recased:
                self._touch_book(other)
            if index is not None:
                new_index = (
                    self._series_write_index(name, exclude_book=book_id)
                    if index == "auto"
                    else float(index)
                )
                if not math.isfinite(new_index):
                    raise ValueError("Series index must be finite")
            elif old is not None and old["series"] == sid:
                new_index = _current_index() if _current_index() is not None else 1.0
            else:
                new_index = 1.0
            if (
                not recased
                and old is not None
                and old["series"] == sid
                and _current_index() == new_index
            ):
                return False
            self.conn.execute(
                "DELETE FROM books_series_link WHERE book = ?", (book_id,)
            )
            self.conn.execute(
                "INSERT INTO books_series_link (book, series) VALUES (?, ?)",
                (book_id, sid),
            )
            self.conn.execute(
                "UPDATE books SET series_index = ?, last_modified = ? WHERE id = ?",
                (new_index, self._now(), book_id),
            )
            self._prune_orphans("series")
            self._mark_dirty(book_id)
            return True

    def set_series_index(self, book_id: int, index: float) -> bool:
        """Set the book's series index verbatim (the bare-setter completion
        of the 1.19 passthrough family; 1.23).

        Unlike re-calling :meth:`set_series` -- which deletes and reinserts
        the link row just to change the number -- this updates
        ``books.series_index`` only. The book must already belong to a
        series (assigning one is :meth:`set_series`'s job, and an index
        without a series is not a correction); ``None`` raises too, since
        clearing the index alone would strand the link (clearing both is
        ``set_series(book_id, None)``). Returns True when stored state
        changed; an equal value is an honest no-op."""
        _reject_boolean_numbers(index=index)
        if index is None:
            raise ValueError(
                "set_series_index(None) is not supported; clearing both the "
                "series and its index is set_series(book_id, None)"
            )
        new = float(index)
        if not math.isfinite(new):
            raise ValueError("Series index must be finite")
        with self._write_tx():
            self._require_book(book_id)
            row = self.conn.execute(
                "SELECT b.series_index AS idx, l.id AS link FROM books b "
                "LEFT JOIN books_series_link l ON l.book = b.id WHERE b.id = ?",
                (book_id,),
            ).fetchone()
            if row["link"] is None:
                raise ValueError(
                    f"Book {book_id} has no series to index; set_series() assigns one"
                )
            if row["idx"] is not None and float(row["idx"]) == new:
                return False
            self.conn.execute(
                "UPDATE books SET series_index = ?, last_modified = ? WHERE id = ?",
                (new, self._now(), book_id),
            )
            self._mark_dirty(book_id)
            return True

    def set_publisher(self, book_id: int, name: str | None) -> bool:
        """Replace (or clear, with ``name=None`` or an empty/whitespace-only
        string) the book's publisher.

        Returns True when stored state changed; the name is normalized like
        upstream's ``single_text`` adapter (>= 1.29.2): ends stripped and
        breaking-whitespace runs collapsed (the three non-breaking spaces
        preserved), and an empty result clears -- it used to reach the row
        resolver verbatim and INSERT a ghost row with an empty name.
        Orphaned publisher rows are
        pruned. Since 1.28 a name matching an existing row only by case
        re-cases the shared row to the requested spelling (upstream's
        ``allow_case_change=True`` write default) and touches every book
        linked to it, so ``set_publisher(id, "DAW Books")`` on a
        ``Daw Books`` row is a real consolidation, not a silent no-op
        (issue #6).
        """
        name = _normalize_ws(name) if name is not None else None
        if not name:
            name = None
        with self._write_tx():
            self._require_book(book_id)
            old = self.conn.execute(
                "SELECT publisher FROM books_publishers_link WHERE book = ?",
                (book_id,),
            ).fetchone()
            if name is None:
                if old is None:
                    return False
                self.conn.execute(
                    "DELETE FROM books_publishers_link WHERE book = ?", (book_id,)
                )
            else:
                pid, recased = self._resolve_or_create(
                    "publishers", "name", name.strip()
                )
                if recased:
                    for other in recased:
                        self._touch_book(other)
                elif old is not None and old["publisher"] == pid:
                    return False
                self.conn.execute(
                    "DELETE FROM books_publishers_link WHERE book = ?", (book_id,)
                )
                self.conn.execute(
                    "INSERT INTO books_publishers_link (book, publisher) VALUES (?, ?)",
                    (book_id, pid),
                )
            self._prune_orphans("publishers")
            self._touch_book(book_id)
            return True

    def set_rating(self, book_id: int, stars: float | None) -> bool:
        """Set the rating in 0-5 stars (Calibre stores ``stars * 2``).

        Returns True when stored state changed. The ratings table is
        UNIQUE(rating): rows are found-or-created accordingly and orphaned
        rows pruned. ``None`` clears the rating.
        """
        _reject_boolean_numbers(stars=stars)
        with self._write_tx():
            self._require_book(book_id)
            old = self.conn.execute(
                "SELECT rating FROM books_ratings_link WHERE book = ?",
                (book_id,),
            ).fetchone()
            if stars is None:
                if old is None:
                    return False
                self.conn.execute(
                    "DELETE FROM books_ratings_link WHERE book = ?", (book_id,)
                )
            else:
                numeric_stars = float(stars)
                if not 0 <= numeric_stars <= 5:
                    raise ValueError(f"Rating must be within 0-5 stars, got {stars}")
                internal = round(numeric_stars * 2)
                if internal == 0:
                    # Calibre maps 0 to unrated: no row (upstream purges
                    # 0-rating rows), so 0 stars clears like None.
                    if old is None:
                        return False
                    self.conn.execute(
                        "DELETE FROM books_ratings_link WHERE book = ?", (book_id,)
                    )
                else:
                    row = self.conn.execute(
                        "SELECT id FROM ratings WHERE rating = ?", (internal,)
                    ).fetchone()
                    rid = (
                        row["id"]
                        if row is not None
                        else self.conn.execute(
                            "INSERT INTO ratings (rating) VALUES (?)", (internal,)
                        ).lastrowid
                    )
                    if old is not None and old["rating"] == rid:
                        return False
                    self.conn.execute(
                        "DELETE FROM books_ratings_link WHERE book = ?", (book_id,)
                    )
                    self.conn.execute(
                        "INSERT INTO books_ratings_link (book, rating) VALUES (?, ?)",
                        (book_id, rid),
                    )
            self._prune_orphans("ratings")
            self._touch_book(book_id)
            return True

    def clear_rating(self, book_id: int) -> bool:
        """Clear the book's rating. Self-documenting alias of
        ``set_rating(book_id, None)`` so an audit trail names the operation.

        Deletes the link and prunes the orphaned rating row; returns True
        when stored state changed, False when the book was already unrated.
        """
        return self.set_rating(book_id, None)

    def set_languages(self, book_id: int, codes: list[str] | str | None) -> bool:
        """Replace the book's languages. Returns True when changed.

        Accepts ISO 639-2 codes or English names - canonicalized through the
        same map the search engine uses (``English`` -> ``eng``). A bare
        comma-separated string is split first; ``None``/empty clears the list.
        Orphaned language rows are pruned.
        """
        from .search import canonical_language

        if isinstance(codes, bytes):
            # A bytes argument would otherwise iterate as integers (#384,
            # matching set_authors' #329 guard); a bare str stays supported.
            raise TypeError("codes must be language names or codes, not bytes")
        if codes is None or codes == "":
            raw_items: list[str] = []
        elif isinstance(codes, str):
            raw_items = [p for p in (x.strip() for x in codes.split(",")) if p]
        else:
            raw_items = []
            for c in codes:
                if c is None:
                    # set_tags() and set_custom_column() skip Nones; a
                    # stringified None inserted a "None" language row (#384).
                    continue
                if not isinstance(c, str):
                    raise TypeError(
                        f"Language must be a string, got {type(c).__name__}"
                    )
                item = c.strip()
                if item:
                    raw_items.append(item)
        cleaned: list[str] = []
        for item in raw_items:
            canon = canonical_language(item)
            if canon and canon not in cleaned:
                cleaned.append(canon)
        with self._write_tx():
            self._require_book(book_id)
            # Match the reader's ordering, including the legacy fallback.
            has_item_order = "item_order" in {
                r[1]
                for r in self.conn.execute("PRAGMA table_info(books_languages_link)")
            }
            order_by = "item_order, id" if has_item_order else "id"
            old_ids = [
                r["lang_code"]
                for r in self.conn.execute(
                    "SELECT lang_code FROM books_languages_link WHERE book=? "
                    f"ORDER BY {order_by}",
                    (book_id,),
                )
            ]
            if not cleaned:
                if not old_ids:
                    return False
                self.conn.execute(
                    "DELETE FROM books_languages_link WHERE book=?", (book_id,)
                )
            else:
                new_ids: list[int] = []
                for code in cleaned:
                    # Language codes are canonical spellings, not display
                    # names: upstream's writer keys them exactly (no case
                    # changes), so an odd-case stored row is reused as-is.
                    lid, _recased = self._resolve_or_create(
                        "languages", "lang_code", code, case_change=False
                    )
                    if lid not in new_ids:
                        new_ids.append(lid)
                if new_ids == old_ids:
                    return False
                self.conn.execute(
                    "DELETE FROM books_languages_link WHERE book=?", (book_id,)
                )
                for pos, lid in enumerate(new_ids):
                    if has_item_order:
                        self.conn.execute(
                            "INSERT INTO books_languages_link "
                            "(book, lang_code, item_order) VALUES (?, ?, ?)",
                            (book_id, lid, pos),
                        )
                    else:
                        self.conn.execute(
                            "INSERT INTO books_languages_link (book, lang_code) "
                            "VALUES (?, ?)",
                            (book_id, lid),
                        )
            self._prune_orphans("languages")
            self._touch_book(book_id)
            return True

    def set_comments(self, book_id: int, text: str | None) -> bool:
        """Upsert (or clear, with ``None``/empty) the book's comments HTML.

        The comments table is UNIQUE(book): a 1:1 upsert. Returns True when
        stored state changed. Raw HTML is stored verbatim - Calibre treats
        this column as HTML; readers sanitize via ``strip_html``.
        """
        with self._write_tx():
            self._require_book(book_id)
            clean = text.strip() if isinstance(text, str) else None
            row = self.conn.execute(
                "SELECT id, text FROM comments WHERE book = ?", (book_id,)
            ).fetchone()
            if not clean:
                if row is None:
                    return False
                self.conn.execute("DELETE FROM comments WHERE book = ?", (book_id,))
                changed = True
            elif row is None:
                self.conn.execute(
                    "INSERT INTO comments (book, text) VALUES (?, ?)",
                    (book_id, clean),
                )
                changed = True
            else:
                changed = row["text"] != clean
                if changed:
                    self.conn.execute(
                        "UPDATE comments SET text = ? WHERE book = ?",
                        (clean, book_id),
                    )
            if changed:
                self._touch_book(book_id)
            return changed

    def set_pubdate(self, book_id: int, value: str | date | datetime | None) -> bool:
        """Set the publication date. Returns True if the stored value changed.

        Accepts ``'YYYY-MM-DD'``, a full ISO datetime string, :class:`date`,
        or :class:`datetime` (naive taken as UTC); ``None`` stores Calibre's
        undefined-date sentinel, which Calibre and the search engine both
        treat as "no pubdate".
        """
        return self._set_book_date_column(book_id, "pubdate", value)

    def set_author_sort(self, book_id: int, value: str) -> bool:
        """Override the book's ``author_sort`` string verbatim.

        The passthrough for hand-tuned corrections: unlike
        :meth:`set_authors`, which recomputes the sort from the authors'
        sort keys, this stores exactly what you pass. Returns True when
        stored state changed. A later ``set_authors``/author rename will
        recompute over the override -- that is their job, not a bug.
        """
        return self._set_book_text_column(book_id, "author_sort", value)

    def set_title_sort(self, book_id: int, value: str) -> bool:
        """Override the book's ``title_sort`` (``books.sort``) verbatim.

        The passthrough for mangled sort keys; unlike
        :meth:`update_title`, which recomputes the sort through
        ``title_sort()``, this stores exactly what you pass. Returns True
        when stored state changed. A later ``update_title`` recomputes
        over the override."""
        return self._set_book_text_column(book_id, "sort", value)

    def set_timestamp(self, book_id: int, value: str | date | datetime | None) -> bool:
        """Set the book's ``timestamp`` (its addition date).

        Normalized exactly like :meth:`set_pubdate` (ISO text in UTC,
        ``None`` writes the undefined-date sentinel, an equal instant is
        an honest no-op). Note the search grammar's bare ``timestamp``
        location reads this column; Calibre sorts "recently added" by it.
        """
        return self._set_book_date_column(book_id, "timestamp", value)

    def _set_book_date_column(
        self, book_id: int, column: str, value: str | date | datetime | None
    ) -> bool:
        new = _normalize_pubdate(value)
        with self._write_tx():
            self._require_book(book_id)
            row = self.conn.execute(
                f"SELECT {column} FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if _same_instant(row[0] if row else None, new):
                return False
            self.conn.execute(
                f"UPDATE books SET {column} = ? WHERE id = ?", (new, book_id)
            )
            self._touch_book(book_id)
            return True

    def _set_book_text_column(self, book_id: int, column: str, value: str) -> bool:
        new = value.strip() if isinstance(value, str) else ""
        if not new:
            raise ValueError(f"{column} must not be empty")
        with self._write_tx():
            self._require_book(book_id)
            row = self.conn.execute(
                f"SELECT {column} AS cur FROM books WHERE id = ?", (book_id,)
            ).fetchone()
            if row is not None and row["cur"] == new:
                return False
            self.conn.execute(
                f"UPDATE books SET {column} = ?, last_modified = ? WHERE id = ?",
                (new, self._now(), book_id),
            )
            self._mark_dirty(book_id)
            return True
