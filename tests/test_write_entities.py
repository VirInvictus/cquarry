"""WritableCalibreDB write_entities tests (split from tests/test_write.py, issue #166; method names kept)."""

from _write_fixtures import (
    _ADD_BOOK_SCHEMA,
    _WRITE_SCHEMA,
    _make_simple_db,
    _WriteSideFixture,
)

"""Tests for the opt-in write module (cquarry.write).

The fixture recreates the trigger hazards that make blind writes fail against
a real Calibre library: books_insert_trg calls the title_sort() and uuid4()
SQL functions, which only exist after register_udfs().
"""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from cquarry.db import CalibreDB
from cquarry.write import (
    WritableCalibreDB,
    create_library,
    register_udfs,
)


class TestMetadataDirtied(unittest.TestCase):
    """Every mutation must queue OPF regeneration via ``metadata_dirtied``.

    Calibre regenerates a book's sidecar .opf only for ids present in that
    table (backend.py ``dirtied_books()``), so a write path that skips the
    insert leaves external edits invisible to Calibre's sync machinery.
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        _make_simple_db(self.db_path, with_dirtied=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _dirtied(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT book FROM metadata_dirtied ORDER BY book"
                ).fetchall()
            ]
        finally:
            conn.close()

    def _seed_books(self, wdb, *ids):
        for i in ids:
            wdb.conn.execute(
                "INSERT INTO books (id, title) VALUES (?, ?)", (i, f"T{i}")
            )
        wdb.conn.commit()

    def test_update_title_marks_dirty(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1, 2)
            wdb.update_title(1, "Renamed")
        self.assertEqual(self._dirtied(), [1])

    def test_tag_mutations_mark_dirty_only_on_change(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 1, 2)
            self.assertTrue(wdb.add_tag(1, "Audited"))
            # No-op re-add must not queue anything new.
            self.assertFalse(wdb.add_tag(1, "Audited"))
            self.assertTrue(wdb.add_tag(2, "Audited"))
            self.assertTrue(wdb.remove_tag(1, "Audited"))
            # No-op remove of an absent link.
            self.assertFalse(wdb.remove_tag(1, "Audited"))
        self.assertEqual(self._dirtied(), [1, 2])

    def test_identifier_upserts_mark_dirty(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 3)
            wdb.set_identifiers(3, {"isbn": "9780000000000", "goodreads": None})
        self.assertEqual(self._dirtied(), [3])

    def test_clear_identifier_marks_dirty(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 3)
            wdb.set_identifier(3, "mobi-asin", "B000123456")
            wdb.clear_identifier(3, "mobi-asin")
            # An honest no-op clear queues nothing new.
            self.assertFalse(wdb.clear_identifier(3, "mobi-asin"))
        self.assertEqual(self._dirtied(), [3])

    def test_repeated_mutations_do_not_duplicate_rows(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self._seed_books(wdb, 5)
            wdb.update_title(5, "One")
            wdb.update_title(5, "Two")
            wdb.add_tag(5, "X")
        # INSERT OR IGNORE semantics: one queued entry per book.
        self.assertEqual(self._dirtied(), [5])

    def test_schema_without_table_still_writes(self):
        # Databases predating metadata_dirtied keep working: the existence
        # check degrades to a no-op instead of raising OperationalError.
        legacy = os.path.join(self.temp_dir, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                timestamp TEXT, last_modified TEXT, path TEXT
            );
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_tags_link (
                id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER,
                UNIQUE(book, tag)
            );
            CREATE TABLE identifiers (
                id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT,
                UNIQUE(book, type)
            );
            """
        )
        conn.commit()
        conn.close()
        with WritableCalibreDB(legacy) as wdb:
            wdb.conn.execute("INSERT INTO books (id, title) VALUES (1, 'T')")
            wdb.conn.commit()
            self.assertTrue(wdb.add_tag(1, "Audited"))
            wdb.update_title(1, "Renamed")


class TestEntityRename(_WriteSideFixture, unittest.TestCase):
    """C.2: rename_entity / remove_entity_everywhere (1.19), against the
    trigger-hazard schema (the insert/update triggers call title_sort and
    uuid4, so setUp must register the UDFs before seeding)."""

    SCHEMA = _ADD_BOOK_SCHEMA

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)
        conn.executescript(self.SCHEMA)
        conn.execute(
            "INSERT INTO books (id, title, sort, author_sort) "
            "VALUES (1, 'Old Title', 'Old Title', 'Writer, Zed A.')"
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (2, 'Other', 'Other')")
        conn.execute(
            "INSERT INTO authors VALUES (1, 'Zed A. Writer', 'Writer, Zed A.', '')"
        )
        conn.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", [(1,), (2,)]
        )
        conn.commit()
        conn.close()

    def test_normalized_kind_runs_remove_and_split_side_effects(self):
        with self._wdb() as wdb:
            book = wdb.add_book("Staged", ["Rivera, Sam", "Second Author"])
            wdb.set_series(book, "Story", 7.0)
            self.assertEqual(wdb.remove_entity_everywhere(" SERIES ", "Story"), 1)
            series_index = wdb.conn.execute(
                "SELECT series_index FROM books WHERE id = ?", (book,)
            ).fetchone()[0]
            self.assertEqual(series_index, 1.0)
            old_path = wdb.book_dir_path(book)
            self.assertEqual(wdb.remove_entity_everywhere("AUTHORS", "Rivera, Sam"), 1)
            self.assertFalse(os.path.exists(old_path))
            self.assertTrue(os.path.isdir(wdb.book_dir_path(book)))
            self.assertEqual(
                "Author, Second",
                wdb.conn.execute(
                    "SELECT author_sort FROM books WHERE id = ?", (book,)
                ).fetchone()[0],
            )
            wdb.add_tag(book, "Original")
            self.assertEqual(
                wdb.rename_entity(" TAGS ", "Original", "One, Two", split_multi=True), 1
            )
        with CalibreDB(self.db_path) as db:
            self.assertEqual(set(db.get_book(book)["tags"]), {"One", "Two"})

    def _exec(self, sql, params=()):
        # Seed helper: commit + trigger UDFs (series_insert_trg calls
        # title_sort), unlike the read-only _sql2.
        conn = sqlite3.connect(self.db_path)
        try:
            register_udfs(conn)
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _link(self, book, table, col, item_id):
        self._exec(
            f"INSERT INTO books_{table}_link (book, {col}) VALUES (?, ?)",
            (book, item_id),
        )

    def _dirtied(self):
        return sorted(r[0] for r in self._sql2("SELECT book FROM metadata_dirtied"))

    def test_rename_author_in_place_recomputes_and_relays(self):
        self._exec(
            "INSERT INTO authors (id, name, sort) VALUES (2, 'Ann Leckie', 'Leckie, Ann')"
        )
        self._exec("INSERT INTO books_authors_link (book, author) VALUES (1, 2)")
        self._exec("UPDATE books SET path = 'Zed A. Writer/Old Title (1)' WHERE id = 1")
        book_dir = os.path.join(self.temp_dir, "Zed A. Writer", "Old Title (1)")
        os.makedirs(book_dir)
        with open(os.path.join(book_dir, "cover.jpg"), "wb") as f:
            f.write(b"C")
        with self._wdb() as wdb:
            n = wdb.rename_entity("authors", "Zed A. Writer", "Zed A. Writer Junior")
        self.assertEqual(n, 2)  # both seeded books carry the author
        self.assertEqual(
            self._sql2("SELECT name, sort FROM authors WHERE id = 1"),
            [("Zed A. Writer Junior", "Writer, Zed A. Junior")],
        )
        # author_sort recomputed from the per-author sort keys.
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 1")[0][0],
            "Writer, Zed A. Junior & Leckie, Ann",
        )
        self.assertEqual(self._dirtied(), [1, 2])
        # The on-disk layout re-laid to the new author name.
        self.assertFalse(os.path.exists(book_dir))
        self.assertTrue(
            os.path.isdir(
                os.path.join(self.temp_dir, "Zed A. Writer Junior", "Old Title (1)")
            )
        )

    def _author_sorts(self):
        return dict(self._sql2("SELECT name, sort FROM authors"))

    def test_rename_author_rekeys_a_hand_set_sort(self):
        # Calibre's AuthorsTable.rename_item re-keys every simple rename,
        # a case-only one included (issue #517).
        with self._wdb() as wdb:
            wdb.set_author_sort_name("Zed A. Writer", "By Hand")
            wdb.rename_entity("authors", "Zed A. Writer", "zed a. writer")
            self.assertEqual(self._author_sorts(), {"zed a. writer": "writer, zed a."})
            wdb.rename_entity("authors", "zed a. writer", "Bee, Bob")
        self.assertEqual(self._author_sorts(), {"Bee, Bob": "Bee, Bob"})
        self.assertEqual(
            self._sql2("SELECT DISTINCT author_sort FROM books"), [("Bee, Bob",)]
        )

    def test_rename_author_piped_spelling_keys_from_the_display_form(self):
        with self._wdb() as wdb:
            wdb.rename_entity("authors", "Zed A. Writer", "Bee| Bob")
        self.assertEqual(self._author_sorts(), {"Bee| Bob": "Bee, Bob"})

    def test_rename_author_to_the_same_name_keeps_the_sort(self):
        with self._wdb() as wdb:
            wdb.set_author_sort_name("Zed A. Writer", "By Hand")
            self.assertEqual(
                wdb.rename_entity("authors", "Zed A. Writer", "Zed A. Writer"), 0
            )
        self.assertEqual(self._author_sorts(), {"Zed A. Writer": "By Hand"})

    def test_rename_author_merge_keeps_the_survivors_sort(self):
        self._exec("INSERT INTO authors (id, name, sort) VALUES (2, 'Eve', 'By Hand')")
        with self._wdb() as wdb:
            wdb.rename_entity("authors", "Zed A. Writer", "Eve")
        self.assertEqual(self._author_sorts(), {"Eve": "By Hand"})
        self.assertEqual(
            self._sql2("SELECT DISTINCT author_sort FROM books"), [("By Hand",)]
        )

    def test_scoped_author_rename_leaves_the_shared_sort(self):
        with self._wdb() as wdb:
            wdb.set_author_sort_name("Zed A. Writer", "By Hand")
            wdb.rename_entity(
                "authors", "Zed A. Writer", "Bob Bee", restrict_to_book_ids=[1]
            )
        self.assertEqual(
            self._author_sorts(), {"Zed A. Writer": "By Hand", "Bob Bee": "Bee, Bob"}
        )

    def test_rename_author_case_merge_drops_duplicate_links(self):
        # Repair-schema scenario (issue #255): the shared fixture is
        # v28 strict, where COLLATE NOCASE UNIQUE makes case-variant
        # duplicates impossible to create; a pre-v28 or hand-edited
        # library can still carry them, and this merge exists to fix
        # exactly that, so the case-sensitive shape is built locally.
        self._exec("DROP TABLE authors")
        self._exec(
            "CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,"
            " sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '')"
        )
        # The rebuild discards the base seed, but the survivor row the
        # merge needs stays behind: the base links (book -> author 1)
        # survive the drop in books_authors_link.
        self._exec(
            "INSERT INTO authors (id, name, sort) VALUES (1, 'Zed A. Writer', 'Writer, Zed A.')"
        )
        self._exec(
            "INSERT INTO authors (id, name, sort) VALUES (2, 'zed a. writer', '')"
        )
        self._link(2, "authors", "author", 2)  # book 2 carries BOTH spellings
        with self._wdb() as wdb:
            n = wdb.rename_entity("authors", "zed a. writer", "Zed A. Writer")
        self.assertEqual(n, 1)  # book 2 changed: its duplicate-spelling
        # link (the one that would collide with the survivor's UNIQUE) was
        # dropped, leaving the book linked to the single surviving row.
        self.assertEqual(
            self._sql2("SELECT COUNT(*) FROM authors WHERE id = 2")[0][0], 0
        )
        self.assertEqual(
            self._sql2("SELECT author FROM books_authors_link WHERE book = 2"),
            [(1,)],
        )

    def test_rename_series_merge_renumbers_incoming_books(self):
        # Same repair-schema scenario as the author case-merge above
        # (issue #255): case-variant duplicates need a case-sensitive
        # UNIQUE, which v28's COLLATE NOCASE forbids.
        self._exec("DROP TABLE series")
        self._exec(
            "CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,"
            " sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '')"
        )
        self._exec(
            "INSERT INTO series (id, name) VALUES (1, 'Dune Saga'), (2, 'dune saga')"
        )
        self._exec("UPDATE books SET series_index = 1 WHERE id = 1")
        self._exec("UPDATE books SET series_index = 5 WHERE id = 2")
        self._link(1, "series", "series", 1)
        self._link(2, "series", "series", 2)
        with self._wdb() as wdb:
            n = wdb.rename_entity("series", "dune saga", "Dune Saga")
        self.assertEqual(n, 1)  # book 2 moved onto the survivor
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM series")[0][0], 1)
        # Incoming book renumbers to max + 1 over the survivor's books.
        self.assertEqual(
            self._sql2("SELECT series_index FROM books WHERE id = 2")[0][0], 2.0
        )
        self.assertEqual(self._dirtied(), [2])

    def test_series_merge_ignores_all_incoming_indices(self):
        with self._wdb() as wdb:
            wdb.set_series(1, "Source", 10.0)
            wdb.set_series(2, "Source", 20.0)
            survivor = wdb.add_book("Third", ["Alice"])
            wdb.set_series(survivor, "Target", 1.0)
            self.assertEqual(wdb.rename_entity("series", "Source", "Target"), 2)
        self.assertEqual(
            self._sql2("SELECT series_index FROM books ORDER BY id"),
            [(2.0,), (3.0,), (1.0,)],
        )

    def test_series_merge_into_empty_target_starts_at_one(self):
        with self._wdb() as wdb, wdb.batch():
            wdb.set_series(1, "Source", 10.0)
            wdb.set_series(2, "Source", 20.0)
            wdb.conn.execute("INSERT INTO series (name) VALUES ('Target')")
            wdb.rename_entity("series", "Source", "Target")
        self.assertEqual(
            self._sql2("SELECT series_index FROM books ORDER BY id"), [(1.0,), (2.0,)]
        )

    def test_remove_entity_everywhere_author_relays_and_recomputes(self):
        self._exec("UPDATE books SET path = 'Zed A. Writer/Old Title (1)' WHERE id = 1")
        book_dir = os.path.join(self.temp_dir, "Zed A. Writer", "Old Title (1)")
        os.makedirs(book_dir)
        with self._wdb() as wdb:
            n = wdb.remove_entity_everywhere("authors", "Zed A. Writer")
        self.assertEqual(n, 2)
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM authors")[0][0], 0)
        self.assertEqual(self._sql2("SELECT COUNT(*) FROM books_authors_link")[0][0], 0)
        self.assertEqual(
            self._sql2("SELECT author_sort FROM books WHERE id = 1")[0][0], ""
        )
        self.assertEqual(self._dirtied(), [1, 2])
        # Authorless path component falls back to Unknown.
        self.assertTrue(
            os.path.isdir(os.path.join(self.temp_dir, "Unknown", "Old Title (1)"))
        )

    def test_remove_entity_everywhere_series_resets_indices(self):
        self._exec("INSERT INTO series (id, name) VALUES (1, 'Dune Saga')")
        self._exec("UPDATE books SET series_index = 3 WHERE id = 1")
        self._link(1, "series", "series", 1)
        self._link(2, "series", "series", 1)
        with self._wdb() as wdb:
            n = wdb.remove_entity_everywhere("series", "Dune Saga")
        self.assertEqual(n, 2)
        self.assertEqual(
            self._sql2("SELECT series_index FROM books WHERE id IN (1, 2)"),
            [(1.0,), (1.0,)],
        )
        self.assertEqual(self._dirtied(), [1, 2])

    def test_honest_noops_and_validation(self):
        with self._wdb() as wdb:
            self.assertEqual(
                wdb.rename_entity("authors", "Zed A. Writer", "Zed A. Writer"), 0
            )
            self.assertEqual(wdb.remove_entity_everywhere("tags", "Nobody"), 0)
            with self.assertRaises(ValueError):
                wdb.rename_entity("ratings", "a", "b")  # not a name table
            with self.assertRaises(ValueError):
                wdb.rename_entity("authors", "Missing", "Whatever")
            with self.assertRaises(ValueError):
                wdb.remove_entity_everywhere("authors", "  ")


class TestVLScopedRename(unittest.TestCase):
    """A partial rename changes links only for the chosen books."""

    def setUp(self):

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = str(self.root / "metadata.db")
        self._script(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, last_modified TEXT, path TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER,
                UNIQUE(book, author));
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER UNIQUE, series INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER,
                UNIQUE(book, tag));
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE UNIQUE, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER UNIQUE, publisher INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                uncompressed_size INTEGER, name TEXT);
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, UNIQUE(book));
            INSERT INTO books (id, title, sort, author_sort, path, last_modified) VALUES
                (1, 'Scoped', 'Scoped', 'Author, A.', 'A. Author/Scoped (1)', '2024-01-01'),
                (2, 'Unscoped', 'Unscoped', 'Author, A.', 'A. Author/Unscoped (2)', '2024-01-01');
            INSERT INTO authors (id, name, sort) VALUES (1, 'A. Author', 'Author, A.');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (2, 1);
            """
        )
        for name in ("Scoped (1)", "Unscoped (2)"):
            directory = self.root / "A. Author" / name
            directory.mkdir(parents=True)
            (directory / "keep.txt").write_text(name)

    def _script(self, sql):

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executescript(sql)

    def _rows(self, sql):

        with closing(sqlite3.connect(self.db_path)) as conn:
            return conn.execute(sql).fetchall()

    def test_partial_author_rename_creates_target_and_preserves_unscoped_book(self):
        with WritableCalibreDB(self.db_path) as wdb:
            count = wdb.rename_entity(
                "authors", "A. Author", "B. Author", restrict_to_book_ids=[1]
            )
        self.assertEqual(count, 1)
        self.assertEqual(
            self._rows("SELECT name FROM authors ORDER BY id"),
            [("A. Author",), ("B. Author",)],
        )
        self.assertEqual(
            self._rows("SELECT author_sort, path FROM books ORDER BY id"),
            [
                ("Author, B.", "B. Author/Scoped (1)"),
                ("Author, A.", "A. Author/Unscoped (2)"),
            ],
        )
        self.assertEqual(
            self._rows("SELECT book, author FROM books_authors_link ORDER BY book"),
            [(1, 2), (2, 1)],
        )
        self.assertEqual(self._rows("SELECT book FROM metadata_dirtied"), [(1,)])
        self.assertEqual(
            self._rows("SELECT last_modified FROM books WHERE id = 2"),
            [("2024-01-01",)],
        )
        self.assertEqual(
            (self.root / "B. Author/Scoped (1)/keep.txt").read_text(), "Scoped (1)"
        )
        self.assertEqual(
            (self.root / "A. Author/Unscoped (2)/keep.txt").read_text(), "Unscoped (2)"
        )

    def test_partial_author_merge_reuses_target_and_keeps_first_link_order(self):
        self._script(
            """
            INSERT INTO authors VALUES (2, 'B. Author', 'Target Sort'), (3, 'C. Writer', 'Later');
            INSERT INTO books_authors_link (book, author) VALUES (1, 3), (1, 2);
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "authors", "A. Author", "B. Author", restrict_to_book_ids=[1]
                ),
                1,
            )
        self.assertEqual(
            self._rows("SELECT book, author FROM books_authors_link ORDER BY id"),
            [(1, 2), (2, 1), (1, 3)],
        )
        self.assertEqual(
            self._rows("SELECT author_sort FROM books ORDER BY id"),
            [("Target Sort & Later",), ("Author, A.",)],
        )
        self.assertTrue((self.root / "B. Author/Scoped (1)/keep.txt").is_file())

    def test_partial_series_merge_appends_to_target_without_changing_unscoped_indices(
        self,
    ):
        self._script(
            """
            INSERT INTO books (id, series_index) VALUES (3, 99), (4, 7);
            UPDATE books SET series_index = 50 WHERE id IN (1, 2);
            INSERT INTO series VALUES (1, 'Before', 'Before'), (2, 'After', 'After');
            INSERT INTO books_series_link (book, series) VALUES (1, 1), (2, 1), (3, 1), (4, 2);
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "series", "Before", "After", restrict_to_book_ids=[3, 1]
                ),
                2,
            )
        self.assertEqual(
            self._rows(
                "SELECT b.id, l.series, b.series_index FROM books b JOIN books_series_link l ON l.book = b.id ORDER BY b.id"
            ),
            [(1, 2, 8.0), (2, 1, 50.0), (3, 2, 9.0), (4, 2, 7.0)],
        )
        self.assertEqual(
            self._rows("SELECT book FROM metadata_dirtied ORDER BY book"), [(1,), (3,)]
        )

    def test_partial_tag_and_publisher_renames_preserve_other_links(self):
        self._script(
            """
            INSERT INTO tags VALUES (1, 'Old Tag');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 1);
            INSERT INTO publishers VALUES (1, 'Old Publisher', 'Old Publisher');
            INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1), (2, 1);
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "tags", "Old Tag", "New Tag", restrict_to_book_ids=[1]
                ),
                1,
            )
            self.assertEqual(
                wdb.rename_entity(
                    "publishers",
                    "Old Publisher",
                    "New Publisher",
                    restrict_to_book_ids=[2],
                ),
                1,
            )
        self.assertEqual(
            self._rows(
                "SELECT name FROM tags JOIN books_tags_link ON tags.id = tag ORDER BY book"
            ),
            [("New Tag",), ("Old Tag",)],
        )
        self.assertEqual(
            self._rows(
                "SELECT name FROM publishers JOIN books_publishers_link ON publishers.id = publisher ORDER BY book"
            ),
            [("Old Publisher",), ("New Publisher",)],
        )

    def test_partial_merge_prefers_exact_spelling_in_legacy_tag_table(self):
        self._script(
            """
            DROP TABLE tags;
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            INSERT INTO tags VALUES (1, 'Source'), (2, 'Beta'), (3, 'beta');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 1);
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity("tags", "Source", "beta", restrict_to_book_ids=[1]), 1
            )
        self.assertEqual(
            self._rows("SELECT book, tag FROM books_tags_link ORDER BY book"),
            [(1, 3), (2, 1)],
        )

    def test_partial_author_merge_prefers_exact_piped_spelling(self):
        self._script(
            """
            DROP TABLE authors;
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            INSERT INTO authors VALUES
                (1, 'A. Author', 'Author, A.'),
                (2, 'ALPHA, J.', 'Legacy Sort'),
                (3, 'Alpha| J.', 'Piped Sort');
            """
        )
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "authors", "A. Author", "Alpha, J.", restrict_to_book_ids=[1]
                ),
                1,
            )
        self.assertEqual(
            self._rows("SELECT book, author FROM books_authors_link ORDER BY book"),
            [(1, 3), (2, 1)],
        )

    def test_empty_subset_does_not_change_shared_row(self):
        with WritableCalibreDB(self.db_path) as wdb:
            for scope in ([], [99]):
                self.assertEqual(
                    wdb.rename_entity(
                        "authors", "A. Author", "B. Author", restrict_to_book_ids=scope
                    ),
                    0,
                )
        self.assertEqual(self._rows("SELECT name FROM authors"), [("A. Author",)])
        self.assertEqual(self._rows("SELECT book FROM metadata_dirtied"), [])

    def test_subset_covering_all_links_renames_in_place(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(
                wdb.rename_entity(
                    "authors", "A. Author", "B. Author", restrict_to_book_ids=[2, 1]
                ),
                2,
            )
        self.assertEqual(self._rows("SELECT id, name FROM authors"), [(1, "B. Author")])
        self.assertEqual(
            self._rows("SELECT book FROM metadata_dirtied ORDER BY book"), [(1,), (2,)]
        )

    def test_case_only_partial_rename_refuses_to_change_shared_spelling(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaisesRegex(ValueError, "case-only"),
        ):
            wdb.rename_entity(
                "authors", "A. Author", "a. author", restrict_to_book_ids=[1]
            )
        self.assertEqual(self._rows("SELECT name FROM authors"), [("A. Author",)])
        self.assertEqual(self._rows("SELECT book FROM metadata_dirtied"), [])


class TestVirtualLibraryCrudAndValidation(unittest.TestCase):
    """Issues #113 & #119: single-entry VL CRUD, startup/UI pref sync,
    *-prefix guard, and opt-in preference validation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(_WRITE_SCHEMA)
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _pref(self, key: str):
        con = sqlite3.connect(self.db_path)
        row = con.execute(
            "SELECT val FROM preferences WHERE key = ?", (key,)
        ).fetchone()
        con.close()
        return json.loads(row[0]) if row else None

    def test_virtual_library_add_guards_validation_and_replace(self):
        from cquarry.search import ParseException

        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.virtual_library_add("", "tags:SciFi")
            with self.assertRaises(ValueError):
                wdb.virtual_library_add("*Temp", "tags:SciFi")
            with self.assertRaises(ValueError):
                wdb.virtual_library_add("SciFi", "   ")
            with self.assertRaises(ParseException):
                wdb.virtual_library_add("Broken", "rating:notanumber")
            with self.assertRaises(ParseException):
                wdb.virtual_library_add("Loop", 'vl:"Loop"')

            self.assertTrue(wdb.virtual_library_add("SciFi", " tags:SciFi "))
            self.assertEqual(self._pref("virtual_libraries"), {"SciFi": "tags:SciFi"})

            with self.assertRaises(ValueError):
                wdb.virtual_library_add("SciFi", "tags:Other")
            with self.assertRaises(ValueError):
                wdb.virtual_library_add("scifi", "tags:Other")

            self.assertFalse(
                wdb.virtual_library_add("SciFi", "tags:SciFi", replace=True)
            )
            self.assertTrue(
                wdb.virtual_library_add(
                    "SciFi", "tags:SciFi and rating:>=4", replace=True
                )
            )
            # Mutual cycle caught before commit.
            self.assertTrue(wdb.virtual_library_add("Sub", 'vl:"SciFi"'))
            with self.assertRaises(ParseException):
                wdb.virtual_library_add("SciFi", 'vl:"Sub"', replace=True)
            # validate=False permits legacy/unsupported expressions.
            self.assertTrue(
                wdb.virtual_library_add("Legacy", "template:{title}", validate=False)
            )

    def test_virtual_library_rename_and_delete_sync_ui_prefs(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.virtual_library_add("Alpha", "tags:A")
            wdb.virtual_library_add("Beta", "tags:B")
            wdb.virtual_library_add("Gamma", "tags:C")
            wdb.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("virtual_lib_on_startup", json.dumps("Beta")),
            )
            wdb.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("virt_libs_order", json.dumps({"Alpha": 0, "Beta": 1, "Gamma": 2})),
            )
            wdb.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("virt_libs_hidden", json.dumps(["Beta", "Gamma"])),
            )
            wdb.conn.commit()

            with self.assertRaises(ValueError):
                wdb.virtual_library_rename("Beta", "*Bad")
            with self.assertRaises(ValueError):
                wdb.virtual_library_rename("Beta", "alpha")
            with self.assertRaises(ValueError):
                wdb.virtual_library_rename("Missing", "Delta")
            self.assertFalse(wdb.virtual_library_rename("beta", "Beta"))

            self.assertTrue(wdb.virtual_library_rename("beta", "Beta Renamed"))
            vls = self._pref("virtual_libraries")
            self.assertEqual(list(vls.keys()), ["Alpha", "Beta Renamed", "Gamma"])
            self.assertEqual(self._pref("virtual_lib_on_startup"), "Beta Renamed")
            self.assertEqual(
                list(self._pref("virt_libs_order").keys()),
                ["Alpha", "Beta Renamed", "Gamma"],
            )
            self.assertEqual(self._pref("virt_libs_hidden"), ["Beta Renamed", "Gamma"])

            # Single delete: honest False when missing, cleans prefs when found.
            self.assertFalse(wdb.virtual_library_delete("NoSuch"))
            self.assertTrue(wdb.virtual_library_delete("beta renamed"))
            self.assertEqual(self._pref("virtual_lib_on_startup"), "")
            self.assertNotIn("Beta Renamed", self._pref("virt_libs_order"))
            self.assertEqual(self._pref("virt_libs_hidden"), ["Gamma"])

            # Multi-delete: fails loudly if any name is absent, leaving DB intact.
            with self.assertRaises(ValueError):
                wdb.virtual_libraries_delete(["Alpha", "Missing"])
            self.assertEqual(
                list(self._pref("virtual_libraries").keys()), ["Alpha", "Gamma"]
            )
            self.assertEqual(wdb.virtual_libraries_delete(["alpha", "Gamma"]), 2)
            self.assertEqual(self._pref("virtual_libraries"), {})
            self.assertEqual(self._pref("virt_libs_order"), {})
            self.assertEqual(self._pref("virt_libs_hidden"), [])

    def test_virtual_library_list_order_sync_and_batch_rollback(self):
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.virtual_library_add("One", "tags:One")
            wdb.conn.execute(
                "INSERT OR REPLACE INTO preferences(key, val) VALUES (?, ?)",
                ("virt_libs_order", json.dumps(["One"])),
            )
            wdb.conn.commit()
            wdb.virtual_library_rename("One", "First")
            self.assertEqual(self._pref("virt_libs_order"), ["First"])

            with self.assertRaises(RuntimeError), wdb.batch():
                wdb.virtual_library_add("Temp", "tags:Temp")
                wdb.virtual_library_delete("First")
                raise RuntimeError("abort")
            self.assertEqual(self._pref("virtual_libraries"), {"First": "tags:One"})
            self.assertEqual(self._pref("virt_libs_order"), ["First"])

    def test_preference_validation_opt_in_on_set_preference_and_saved_search_add(self):
        from cquarry.search import ParseException

        with WritableCalibreDB(self.db_path) as wdb:
            # Default validate=False preserves legacy tolerance.
            self.assertTrue(
                wdb.set_preference("virtual_libraries", {"Legacy": "template:{title}"})
            )
            self.assertTrue(wdb.saved_search_add("LegacySS", "template:{title}"))

            # validate=True rejects broken syntax and cycles without mutating.
            with self.assertRaises(ParseException):
                wdb.set_preference(
                    "virtual_libraries",
                    {"A": 'vl:"B"', "B": 'vl:"A"'},
                    validate=True,
                )
            with self.assertRaises(ParseException):
                wdb.set_preference(
                    "saved_searches",
                    {"Bad": "rating:nope"},
                    validate=True,
                )
            with self.assertRaises(ParseException):
                wdb.saved_search_add("SelfLoop", 'search:"SelfLoop"', validate=True)

            self.assertTrue(
                wdb.saved_search_add(
                    "GoodSS", "tags:SciFi and rating:>=4", validate=True
                )
            )
            self.assertTrue(
                wdb.set_preference(
                    "virtual_libraries",
                    {"Base": "tags:SciFi", "Top": 'vl:"Base" and rating:>=4'},
                    validate=True,
                )
            )


class TestIdentifierValueNormalization(unittest.TestCase):
    """Issue #251: the identifiers column stores TEXT, so a raw 0 stores
    "0" instead of tripping the falsy-delete probe, a repeated raw 123
    is an honest no-op, and a bool is refused outright."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        from cquarry.write import create_library

        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")

    def test_zero_stores_and_repeat_int_no_ops(self):
        from cquarry.db import CalibreDB
        from cquarry.write import WritableCalibreDB

        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Book 1", ["Alice"])
            wdb.set_identifier(bid, "goodreads", "42")
            self.assertTrue(wdb.set_identifier(bid, "goodreads", 0))
            self.assertTrue(wdb.set_identifier(bid, "num", 123))
            self.assertFalse(wdb.set_identifier(bid, "num", 123))
            with self.assertRaises(TypeError):
                wdb.set_identifier(bid, "flag", True)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_identifiers(bid), {"goodreads": "0", "num": "123"})


class TestAuthorInputGuards(unittest.TestCase):
    """Issue #329: a bare string is not an author list, and per-author
    sort keys store without padding."""

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = create_library(os.path.join(root, "lib"))
        self.wdb = self.enterContext(WritableCalibreDB(self.db_path))
        self.book = self.wdb.add_book("Book", ["Alice"])

    def test_bare_author_strings_are_refused(self):
        before = self.wdb.book_dir_path(self.book)
        for names in ("Alice", b"Alice"):
            with self.assertRaisesRegex(TypeError, "not a string"):
                self.wdb.set_authors(self.book, names)
            with self.assertRaisesRegex(TypeError, "not a string"):
                self.wdb.add_book("Other", names)
        self.assertEqual(self.wdb.book_dir_path(self.book), before)
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_book(self.book)["authors"], ["Alice"])
            self.assertEqual(len(db.get_all_books()), 1)

    def test_author_sort_name_is_stripped(self):
        self.assertEqual(self.wdb.set_author_sort_name("Alice", "  Alice Sort  "), 1)
        self.assertEqual(self.wdb.set_author_sort_name("Alice", "Alice Sort "), 0)
        self.assertEqual(
            self.wdb.conn.execute("SELECT sort FROM authors").fetchone()[0],
            "Alice Sort",
        )


class TestAudit384EntityParity(unittest.TestCase):
    """Issue #384: split re-casing, author merge detection, and the
    set_tags/set_languages input guards, on a real v28 library."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.db_path = create_library(os.path.join(self.temp_dir, "lib"))

    def _names(self, table, column):
        with closing(sqlite3.connect(self.db_path)) as conn:
            return sorted(r[0] for r in conn.execute(f"SELECT {column} FROM {table}"))

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def test_author_exact_piped_spelling_wins_over_nocase_comma(self):
        with self._wdb() as wdb:
            old = wdb.add_book("First", ["Doe, Jane"])
            wdb.conn.execute(
                "INSERT INTO authors(name, sort) VALUES ('doe, jane', 'other')"
            )
            wdb.conn.commit()
            new = wdb.add_book("Second", ["Doe, Jane"])
            linked = wdb.conn.execute(
                "SELECT book, name FROM books_authors_link JOIN authors ON authors.id = author ORDER BY book"
            ).fetchall()
            self.assertEqual(
                [tuple(row) for row in linked], [(old, "Doe| Jane"), (new, "Doe| Jane")]
            )

    def test_split_tag_whole_library_recases_source_row(self):
        with self._wdb() as wdb:
            b1 = wdb.add_book("Alpha", ["A"])
            b2 = wdb.add_book("Beta", ["B"])
            wdb.add_tag(b1, "sci-fi")
            wdb.add_tag(b2, "sci-fi")
            wdb.rename_entity("tags", "sci-fi", "Sci-Fi, Fantasy", split_multi=True)
        self.assertEqual(self._names("tags", "name"), ["Fantasy", "Sci-Fi"])

    def test_split_tag_partial_scope_keeps_shared_spelling(self):
        with self._wdb() as wdb:
            b1 = wdb.add_book("Alpha", ["A"])
            b2 = wdb.add_book("Beta", ["B"])
            wdb.add_tag(b1, "sci-fi")
            wdb.add_tag(b2, "sci-fi")
            wdb.rename_entity(
                "tags",
                "sci-fi",
                "Sci-Fi, Fantasy",
                restrict_to_book_ids=[b1],
                split_multi=True,
            )
        # b2 still links the shared row, so its stored spelling stays.
        self.assertEqual(self._names("tags", "name"), ["Fantasy", "sci-fi"])

    def test_author_rename_to_piped_form_merges_into_comma_row(self):
        with self._wdb() as wdb:
            wdb.add_book("Alpha", ["Jane"])
            wdb.add_book("Beta", ["Alice"])
            wdb.rename_entity("authors", "Jane", "Doe, Jane")
            wdb.rename_entity("authors", "Alice", "Doe| Jane")
        # The piped spelling nocase-matches the stored comma row through
        # its display form; two rows with one display name used to
        # result, and the comma-form survivor keeps its spelling (#384).
        self.assertEqual(self._names("authors", "name"), ["Doe, Jane"])

    def test_set_tags_rejects_bytes_and_non_string_elements(self):
        with self._wdb() as wdb:
            book = wdb.add_book("Alpha", ["A"])
            with self.assertRaises(TypeError):
                wdb.set_tags(book, b"abc")
            with self.assertRaises(TypeError):
                wdb.set_tags(book, ["ok", 7])

    def test_set_languages_skips_none_and_rejects_bytes(self):
        with self._wdb() as wdb:
            book = wdb.add_book("Alpha", ["A"])
            self.assertTrue(wdb.set_languages(book, [None, "English"]))
            self.assertEqual(self._names("languages", "lang_code"), ["eng"])
            self.assertFalse(wdb.set_languages(book, ["eng"]))
            with self.assertRaises(TypeError):
                wdb.set_languages(book, b"eng")
            with self.assertRaises(TypeError):
                wdb.set_languages(book, ["eng", b"fre"])
            # A None element alone is no change, not a "None" row (#384).
            self.assertFalse(wdb.set_languages(book, [None, "eng"]))


class TestRenameToSeveralNames(unittest.TestCase):
    """Issue #511: blank and multi-part new names follow Calibre 9.22's
    test_rename_items_ignore_empty_parts."""

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = create_library(os.path.join(root, "lib"))
        self.wdb = self.enterContext(WritableCalibreDB(self.db_path))
        for label, display in (("genre", None), ("people", {"is_names": True})):
            self.wdb.create_custom_column(
                label, label.title(), "text", is_multiple=True, display=display
            )
        self.wdb.create_custom_column("arc", "Arc", "series")
        self.one = self.wdb.add_book(
            "One", ["Ann Author"], tags=["Fiction", "Short"], series="Saga"
        )
        self.two = self.wdb.add_book(
            "Two", ["Ann Author"], tags=["Fiction"], publisher="Press"
        )

    def _ids(self, table, column="name"):
        return {
            name: item_id
            for item_id, name in self.wdb.conn.execute(
                f"SELECT id, {column} FROM {table}"
            )
        }

    def _tags(self, book):
        return [
            name
            for (name,) in self.wdb.conn.execute(
                "SELECT t.name FROM books_tags_link l JOIN tags t ON t.id = l.tag "
                "WHERE l.book = ? ORDER BY l.id",
                (book,),
            )
        ]

    def _authors(self, book):
        return [
            name
            for (name,) in self.wdb.conn.execute(
                "SELECT a.name FROM books_authors_link l "
                "JOIN authors a ON a.id = l.author WHERE l.book = ? ORDER BY l.id",
                (book,),
            )
        ]

    def _clear_dirty(self):
        self.wdb.conn.execute("DELETE FROM metadata_dirtied")
        self.wdb.conn.commit()

    def _dirty(self):
        return sorted(
            book
            for (book,) in self.wdb.conn.execute("SELECT book FROM metadata_dirtied")
        )

    def test_tag_split_drops_blanks_and_keeps_the_original_row(self):
        source = self._ids("tags")["Fiction"]
        self.wdb.set_link_map("tags", {"Fiction": "https://example.org/fiction"})
        changed = self.wdb.rename_entity("tags", "Fiction", " , Modern  Art, , New, ")
        self.assertEqual(changed, 2)
        self.assertEqual(self._ids("tags")["Modern Art"], source)
        self.assertEqual(
            self.wdb.conn.execute(
                "SELECT link FROM tags WHERE id = ?", (source,)
            ).fetchone()[0],
            "https://example.org/fiction",
        )
        self.assertEqual(self._tags(self.one), ["Modern Art", "Short", "New"])
        self.assertEqual(self._tags(self.two), ["Modern Art", "New"])

    def test_scoped_tag_split_changes_only_selected_books(self):
        source = self._ids("tags")["Fiction"]
        self._clear_dirty()
        changed = self.wdb.rename_entity(
            "tags", "Fiction", ", Winter  Art, New", restrict_to_book_ids=[self.one]
        )
        self.assertEqual(changed, 1)
        self.assertEqual(self._ids("tags")["Fiction"], source)
        self.assertEqual(sorted(self._tags(self.one)), ["New", "Short", "Winter Art"])
        self.assertEqual(self._tags(self.two), ["Fiction"])
        self.assertEqual(self._dirty(), [self.one])

    def test_split_may_reuse_the_old_name_in_a_later_part(self):
        source = self._ids("tags")["Fiction"]
        self.assertEqual(self.wdb.rename_entity("tags", "Fiction", "Art, fiction"), 2)
        ids = self._ids("tags")
        self.assertEqual(ids["Art"], source)
        self.assertEqual(self._tags(self.two), ["Art", "fiction"])

    def test_split_first_part_merges_into_an_existing_row(self):
        short = self._ids("tags")["Short"]
        self.assertEqual(self.wdb.rename_entity("tags", "Fiction", "short, New"), 2)
        ids = self._ids("tags")
        self.assertEqual(ids["Short"], short)
        self.assertEqual(sorted(ids), ["New", "Short"])
        self.assertEqual(self._tags(self.one), ["Short", "New"])

    def test_split_that_changes_nothing_reports_zero(self):
        self._clear_dirty()
        self.assertEqual(
            self.wdb.rename_entity(
                "tags", "Fiction", "Fiction, Short", restrict_to_book_ids=[self.one]
            ),
            0,
        )
        self.assertEqual(self._dirty(), [])
        # Only the book without the extra tag changes.
        self.assertEqual(self.wdb.rename_entity("tags", "Fiction", "Fiction, Short"), 1)
        self.assertEqual(self._dirty(), [self.two])

    def test_author_split_uses_ampersands(self):
        source = self._ids("authors")["Ann Author"]
        changed = self.wdb.rename_entity("authors", "Ann Author", "Bob Bee & & Doe, Cy")
        self.assertEqual(changed, 2)
        self.assertEqual(self._ids("authors")["Bob Bee"], source)
        # A created author row stores its comma in Calibre's piped form.
        self.assertEqual(self._authors(self.one), ["Bob Bee", "Doe| Cy"])
        row = self.wdb.conn.execute(
            "SELECT author_sort, path FROM books WHERE id = ?", (self.one,)
        ).fetchone()
        self.assertTrue(row["author_sort"].endswith(" & Doe, Cy"))
        self.assertEqual(row["path"], f"Bob Bee/One ({self.one})")
        self.assertTrue(os.path.isdir(self.wdb.book_dir_path(self.one)))

    def test_scoped_author_split_leaves_other_books_alone(self):
        changed = self.wdb.rename_entity(
            "authors", "Ann Author", "Bob Bee & Cy Dee", restrict_to_book_ids=[self.two]
        )
        self.assertEqual(changed, 1)
        self.assertEqual(self._authors(self.one), ["Ann Author"])
        self.assertEqual(self._authors(self.two), ["Bob Bee", "Cy Dee"])
        self.assertEqual(
            self.wdb.conn.execute(
                "SELECT author_sort FROM books WHERE id = ?", (self.two,)
            ).fetchone()[0],
            "Bee, Bob & Dee, Cy",
        )

    def test_custom_split_keeps_the_original_row(self):
        self.wdb.set_custom_column(self.one, "#genre", ["Old", "Other"])
        self.wdb.set_custom_column(self.two, "#people", ["Ann, A"])
        genre = int(self.wdb._custom_column_meta("genre")["id"])
        people = int(self.wdb._custom_column_meta("people")["id"])
        for column, label, old, new, expected in (
            (genre, "#genre", "Old", ", New  One, Two", {"New One", "Two", "Other"}),
            (people, "#people", "Ann, A", "Bee, B & Cee, C", {"Bee, B", "Cee, C"}),
        ):
            with self.subTest(label=label):
                table = f"custom_column_{column}"
                source = self._ids(table, "value")[old]
                self.assertEqual(self.wdb.rename_entity(label, old, new), 1)
                ids = self._ids(table, "value")
                self.assertEqual(set(ids), expected)
                self.assertIn(
                    source, {ids["New One"]} if label == "#genre" else {ids["Bee, B"]}
                )

    def test_single_value_fields_are_never_split(self):
        self.wdb.set_custom_column(self.one, "#arc", "Arc", series_index=1.0)
        self.wdb.rename_entity("series", "Saga", "Saga, the & More")
        self.wdb.rename_entity("publishers", "Press", "Press, Inc & Co")
        self.wdb.rename_entity("#arc", "Arc", "Arc, One")
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.get_book(self.one)["series"], "Saga, the & More")
            self.assertEqual(db.get_book(self.two)["publisher"], "Press, Inc & Co")
            self.assertEqual(db.field(self.one, "#arc"), "Arc, One")

    def test_split_multi_false_keeps_the_literal_name(self):
        self.wdb.rename_entity("tags", "Fiction", "Modern Art, New", split_multi=False)
        self.wdb.rename_entity("authors", "Ann Author", "Bob & Cy", split_multi=False)
        self.assertEqual(self._tags(self.two), ["Modern Art, New"])
        self.assertEqual(self._authors(self.two), ["Bob & Cy"])

    def test_blank_new_name_changes_nothing(self):
        self.wdb.set_custom_column(self.one, "#genre", ["Old"])
        self._clear_dirty()
        before = list(self.wdb.conn.iterdump())
        for kind, old, blanks in (
            ("tags", "Fiction", ("", "  ", " , , ")),
            ("authors", "Ann Author", ("  ", " & ")),
            ("series", "Saga", ("  ",)),
            ("publishers", "Press", ("  ",)),
            ("#genre", "Old", ("  ", ",")),
        ):
            for blank in blanks:
                for scope in (None, [self.one], [self.two]):
                    with self.subTest(kind=kind, new=blank, scope=scope):
                        self.assertEqual(
                            self.wdb.rename_entity(
                                kind, old, blank, restrict_to_book_ids=scope
                            ),
                            0,
                        )
        self.assertEqual(list(self.wdb.conn.iterdump()), before)
        # A missing source or a non-string name is still an error.
        for kind in ("tags", "#genre"):
            with self.assertRaisesRegex(ValueError, "row matching"):
                self.wdb.rename_entity(kind, "Missing", "  ")
            with self.assertRaises(ValueError):
                self.wdb.rename_entity(kind, "Old", None)

    def test_single_rename_keeps_whitespace_variants_apart(self):
        ids = self._ids("tags")
        self.wdb.rename_entity("tags", "Fiction", "Modern Art")
        self.wdb.rename_entity("tags", "Short", "Modern  Art")
        self.assertEqual(
            self._ids("tags"),
            {"Modern Art": ids["Fiction"], "Modern  Art": ids["Short"]},
        )
