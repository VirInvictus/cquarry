"""Shared write-side fixtures and schema constants (issue #166): the
split test files import these instead of redefining them. Not a test
module; nothing here is collected."""

import os
import shutil
import sqlite3
import tempfile

from cquarry.write import WritableCalibreDB


def _make_simple_db(db_path: str, *, with_dirtied: bool = False) -> None:
    """The minimal books/tags/identifiers fixture plus the insert trigger.

    Shared by the simple write fixtures (was pasted per class)."""
    conn = sqlite3.connect(db_path)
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
        + (
            """
        CREATE TABLE metadata_dirtied (
            id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
            UNIQUE(book)
        );
        """
            if with_dirtied
            else ""
        )
        + """
        CREATE TRIGGER books_insert_trg AFTER INSERT ON books
        BEGIN
            UPDATE books SET sort = title_sort(NEW.title),
                last_modified = uuid4() WHERE id = NEW.id;
        END;
        """
    )
    conn.commit()
    conn.close()


_WRITE_SCHEMA = """
CREATE TABLE books (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL COLLATE NOCASE DEFAULT 'Unknown',
    sort TEXT COLLATE NOCASE, author_sort TEXT COLLATE NOCASE,
    timestamp TEXT, pubdate TEXT, series_index REAL NOT NULL DEFAULT 1,
    has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT NOT NULL DEFAULT '',
    last_modified TIMESTAMP NOT NULL DEFAULT '2000-01-01 00:00:00+00:00'
);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL UNIQUE, sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, author INTEGER NOT NULL, UNIQUE(book, author));
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, tag INTEGER NOT NULL, UNIQUE(book, tag));
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL UNIQUE, sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, series INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL UNIQUE, sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, publisher INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER NOT NULL UNIQUE CHECK(rating BETWEEN 0 AND 10), link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, rating INTEGER NOT NULL, UNIQUE(book, rating));
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT COLLATE NOCASE NOT NULL UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, lang_code INTEGER NOT NULL, item_order INTEGER NOT NULL DEFAULT 0, UNIQUE(book, lang_code));
CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL UNIQUE, text TEXT NOT NULL);
CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT COLLATE NOCASE NOT NULL, uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL, UNIQUE(book, format));
CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, type TEXT NOT NULL COLLATE NOCASE, val TEXT NOT NULL, UNIQUE(book, type));
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT NOT NULL, val TEXT NOT NULL, UNIQUE(key));
CREATE TABLE custom_columns (
    id INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE, name TEXT NOT NULL, datatype TEXT NOT NULL,
    mark_for_delete BOOL NOT NULL DEFAULT 0, editable BOOL NOT NULL DEFAULT 1,
    display TEXT NOT NULL DEFAULT '{}', is_multiple BOOL NOT NULL DEFAULT 0,
    normalized BOOL NOT NULL
);
CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT NOT NULL COLLATE NOCASE UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_custom_column_1_link (book INTEGER NOT NULL, value INTEGER NOT NULL, UNIQUE(book, value));
CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, value BOOL NOT NULL, UNIQUE(book));
CREATE TABLE custom_column_3 (id INTEGER PRIMARY KEY, value TEXT NOT NULL COLLATE NOCASE UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_custom_column_3_link (book INTEGER NOT NULL, value INTEGER NOT NULL, UNIQUE(book, value));
CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL UNIQUE);
CREATE TRIGGER books_delete_trg AFTER DELETE ON books BEGIN
    DELETE FROM books_authors_link WHERE book = OLD.id;
    DELETE FROM books_tags_link WHERE book = OLD.id;
    DELETE FROM books_series_link WHERE book = OLD.id;
    DELETE FROM books_publishers_link WHERE book = OLD.id;
    DELETE FROM books_ratings_link WHERE book = OLD.id;
    DELETE FROM books_languages_link WHERE book = OLD.id;
    DELETE FROM data WHERE book = OLD.id;
    DELETE FROM comments WHERE book = OLD.id;
    DELETE FROM identifiers WHERE book = OLD.id;
    DELETE FROM metadata_dirtied WHERE book = OLD.id;
END;
CREATE TRIGGER books_update_trg AFTER UPDATE OF title ON books
WHEN OLD.title <> NEW.title BEGIN
    UPDATE books SET sort = title_sort(NEW.title) WHERE id = NEW.id;
END;
CREATE TRIGGER series_update_trg AFTER UPDATE OF name ON series
WHEN NEW.name <> OLD.name BEGIN
    UPDATE series SET sort = title_sort(NEW.name) WHERE id = NEW.id;
END;
CREATE TRIGGER fkc_insert_books_authors_link BEFORE INSERT ON books_authors_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM authors WHERE id = NEW.author) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: author not in authors')
    END;
END;
CREATE TRIGGER fkc_insert_books_tags_link BEFORE INSERT ON books_tags_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM tags WHERE id = NEW.tag) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: tag not in tags')
    END;
END;
CREATE TRIGGER fkc_insert_books_series_link BEFORE INSERT ON books_series_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM series WHERE id = NEW.series) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: series not in series')
    END;
END;
CREATE TRIGGER fkc_insert_books_publishers_link BEFORE INSERT ON books_publishers_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM publishers WHERE id = NEW.publisher) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: publisher not in publishers')
    END;
END;
CREATE TRIGGER fkc_insert_books_ratings_link BEFORE INSERT ON books_ratings_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM ratings WHERE id = NEW.rating) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: rating not in ratings')
    END;
END;
CREATE TRIGGER fkc_insert_books_languages_link BEFORE INSERT ON books_languages_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
        WHEN (SELECT id FROM languages WHERE id = NEW.lang_code) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: language not in languages')
    END;
END;
CREATE TRIGGER fkc_update_books_authors_link_a BEFORE UPDATE OF book ON books_authors_link
BEGIN
    SELECT CASE
        WHEN (SELECT id FROM books WHERE id = NEW.book) IS NULL
        THEN RAISE(ABORT, 'Foreign key violation: book not in books')
    END;
END;
CREATE TRIGGER fkc_delete_on_authors BEFORE DELETE ON authors
WHEN EXISTS (SELECT id FROM books_authors_link WHERE author = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_delete_on_tags BEFORE DELETE ON tags
WHEN EXISTS (SELECT id FROM books_tags_link WHERE tag = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
"""


_ADD_BOOK_SCHEMA = (
    _WRITE_SCHEMA.replace(
        "id INTEGER PRIMARY KEY, title TEXT",
        "id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT",
        1,
    )
    + """
CREATE TABLE books_pages_link (
    book INTEGER PRIMARY KEY,
    pages INTEGER DEFAULT 0 NOT NULL,
    algorithm INTEGER DEFAULT 0 NOT NULL,
    format TEXT COLLATE NOCASE DEFAULT '' NOT NULL,
    format_size INTEGER DEFAULT 0 NOT NULL,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    needs_scan INTEGER NOT NULL DEFAULT 0 CHECK(needs_scan IN (0, 1))
);
CREATE TRIGGER books_insert_trg AFTER INSERT ON books
BEGIN
    UPDATE books SET sort = title_sort(NEW.title), uuid = uuid4() WHERE id = NEW.id;
END;
CREATE TRIGGER series_insert_trg AFTER INSERT ON series
BEGIN
    UPDATE series SET sort = title_sort(NEW.name) WHERE id = NEW.id;
END;
CREATE TRIGGER books_pages_link_create_trigger AFTER INSERT ON books FOR EACH ROW
BEGIN
    INSERT OR IGNORE INTO books_pages_link(book) VALUES (NEW.id);
END;
"""
)


class _WriteSideFixture:
    """The phase-6 write-side fixture plumbing (schema, seeds, helpers).
    Never collected and carries no tests of its own."""

    SCHEMA = _WRITE_SCHEMA

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(self.SCHEMA)
        conn.execute(
            "INSERT INTO books (id, title, sort, author_sort) "
            "VALUES (1, 'Old Title', 'Old Title', 'Writer, Zed A.')"
        )
        conn.execute("INSERT INTO books (id, title, sort) VALUES (2, 'Other', 'Other')")
        # Existing author with a hand-tuned sort key; shared with book 2.
        conn.execute(
            "INSERT INTO authors VALUES (1, 'Zed A. Writer', 'Writer, Zed A.', '')"
        )
        conn.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, 1)", [(1,), (2,)]
        )
        # Enumeration column (Read/Reading/To Read) + bool column.
        # Named columns: the v28-shaped fixture carries mark_for_delete
        # too (issue #255), so positional inserts would misalign.
        conn.execute(
            "INSERT INTO custom_columns "
            "(id, label, name, datatype, editable, display, is_multiple, normalized) "
            "VALUES (1,'status','Status','enumeration',1,?,0,1)",
            ('{"enum_values": ["Read", "Reading", "To Read"]}',),
        )
        conn.execute(
            "INSERT INTO custom_columns "
            "(id, label, name, datatype, editable, display, is_multiple, normalized) "
            "VALUES (2,'liked','Liked','bool',1,'{}',0,0)"
        )
        # Multi-valued text column (the #audience shape CalibreQuarry's
        # set-write verbs consume).
        conn.execute(
            "INSERT INTO custom_columns "
            "(id, label, name, datatype, editable, display, is_multiple, normalized) "
            "VALUES (3,'audience','Audience','text',1,'{}',1,1)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def _sql2(self, query, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query, params).fetchall()]
        finally:
            conn.close()


_JPEG_1295 = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")


_BATCH3_SCHEMA = """
CREATE TABLE books (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL COLLATE NOCASE DEFAULT 'Unknown',
    sort TEXT COLLATE NOCASE, author_sort TEXT COLLATE NOCASE,
    timestamp TEXT, pubdate TEXT, series_index REAL NOT NULL DEFAULT 1,
    has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT NOT NULL DEFAULT '',
    last_modified TIMESTAMP NOT NULL DEFAULT '2000-01-01 00:00:00+00:00'
);
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL UNIQUE, sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, author INTEGER NOT NULL, UNIQUE(book, author));
CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, tag INTEGER NOT NULL, UNIQUE(book, tag));
CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL UNIQUE, sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, publisher INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL UNIQUE, sort TEXT COLLATE NOCASE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, series INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER NOT NULL UNIQUE CHECK(rating BETWEEN 0 AND 10), link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, rating INTEGER NOT NULL, UNIQUE(book, rating));
CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT COLLATE NOCASE NOT NULL UNIQUE, link TEXT NOT NULL DEFAULT '');
CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, lang_code INTEGER NOT NULL, item_order INTEGER NOT NULL DEFAULT 0, UNIQUE(book, lang_code));
CREATE TABLE custom_columns (
    id INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE, name TEXT NOT NULL, datatype TEXT NOT NULL,
    mark_for_delete BOOL NOT NULL DEFAULT 0, editable BOOL NOT NULL DEFAULT 1,
    display TEXT NOT NULL DEFAULT '{}', is_multiple BOOL NOT NULL DEFAULT 0,
    normalized BOOL NOT NULL
);
CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY,
    book INTEGER NOT NULL, UNIQUE(book));
CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER NOT NULL,
    format TEXT COLLATE NOCASE NOT NULL, uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL,
    UNIQUE(book, format));
CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL UNIQUE, text TEXT NOT NULL);
CREATE TRIGGER books_delete_trg AFTER DELETE ON books
BEGIN
    DELETE FROM books_authors_link WHERE book = OLD.id;
    DELETE FROM books_tags_link WHERE book = OLD.id;
    DELETE FROM books_publishers_link WHERE book = OLD.id;
    DELETE FROM books_series_link WHERE book = OLD.id;
    DELETE FROM books_ratings_link WHERE book = OLD.id;
    DELETE FROM books_languages_link WHERE book = OLD.id;
    DELETE FROM data WHERE book = OLD.id;
    DELETE FROM comments WHERE book = OLD.id;
    DELETE FROM metadata_dirtied WHERE book = OLD.id;
END;
CREATE TRIGGER fkc_insert_books_authors_link BEFORE INSERT ON books_authors_link
WHEN NOT EXISTS (SELECT id FROM books WHERE id = NEW.book)
    OR NOT EXISTS (SELECT id FROM authors WHERE id = NEW.author)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_delete_on_authors BEFORE DELETE ON authors
WHEN EXISTS (SELECT id FROM books_authors_link WHERE author = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_insert_books_tags_link BEFORE INSERT ON books_tags_link
WHEN NOT EXISTS (SELECT id FROM books WHERE id = NEW.book)
    OR NOT EXISTS (SELECT id FROM tags WHERE id = NEW.tag)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_delete_on_tags BEFORE DELETE ON tags
WHEN EXISTS (SELECT id FROM books_tags_link WHERE tag = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_insert_books_series_link BEFORE INSERT ON books_series_link
WHEN NOT EXISTS (SELECT id FROM books WHERE id = NEW.book)
    OR NOT EXISTS (SELECT id FROM series WHERE id = NEW.series)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_delete_on_series BEFORE DELETE ON series
WHEN EXISTS (SELECT id FROM books_series_link WHERE series = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_insert_books_publishers_link BEFORE INSERT ON books_publishers_link
WHEN NOT EXISTS (SELECT id FROM books WHERE id = NEW.book)
    OR NOT EXISTS (SELECT id FROM publishers WHERE id = NEW.publisher)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_delete_on_publishers BEFORE DELETE ON publishers
WHEN EXISTS (SELECT id FROM books_publishers_link WHERE publisher = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_insert_books_ratings_link BEFORE INSERT ON books_ratings_link
WHEN NOT EXISTS (SELECT id FROM books WHERE id = NEW.book)
    OR NOT EXISTS (SELECT id FROM ratings WHERE id = NEW.rating)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_delete_on_ratings BEFORE DELETE ON ratings
WHEN EXISTS (SELECT id FROM books_ratings_link WHERE rating = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_insert_books_languages_link BEFORE INSERT ON books_languages_link
WHEN NOT EXISTS (SELECT id FROM books WHERE id = NEW.book)
    OR NOT EXISTS (SELECT id FROM languages WHERE id = NEW.lang_code)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
CREATE TRIGGER fkc_delete_on_languages BEFORE DELETE ON languages
WHEN EXISTS (SELECT id FROM books_languages_link WHERE lang_code = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid catalogue reference');
END;
"""
