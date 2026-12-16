"""Create the Calibre v28 catalogue schema without importing Calibre."""

from __future__ import annotations

import sqlite3
from uuid import uuid4

_CORE = """
CREATE TABLE books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL COLLATE NOCASE DEFAULT 'Unknown',
    sort TEXT COLLATE NOCASE,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    pubdate TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    series_index REAL NOT NULL DEFAULT 1,
    author_sort TEXT COLLATE NOCASE,
    path TEXT NOT NULL DEFAULT '',
    uuid TEXT,
    has_cover BOOL DEFAULT 0,
    last_modified TIMESTAMP NOT NULL DEFAULT '2000-01-01 00:00:00+00:00'
);
CREATE TABLE library_id (id INTEGER PRIMARY KEY, uuid TEXT UNIQUE NOT NULL);
CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, val TEXT NOT NULL);
CREATE TABLE custom_columns (
    id INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    datatype TEXT NOT NULL, mark_for_delete BOOL NOT NULL DEFAULT 0,
    editable BOOL NOT NULL DEFAULT 1, display TEXT NOT NULL DEFAULT '{}',
    is_multiple BOOL NOT NULL DEFAULT 0, normalized BOOL NOT NULL
);
CREATE TABLE data (
    id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT COLLATE NOCASE NOT NULL,
    uncompressed_size INTEGER NOT NULL, name TEXT NOT NULL, UNIQUE(book, format)
);
CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL UNIQUE);
CREATE TABLE annotations_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL UNIQUE);
CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL UNIQUE, text TEXT NOT NULL);
CREATE TABLE identifiers (
    id INTEGER PRIMARY KEY, book INTEGER NOT NULL, type TEXT NOT NULL COLLATE NOCASE,
    val TEXT NOT NULL, UNIQUE(book, type)
);
CREATE TABLE feeds (id INTEGER PRIMARY KEY, title TEXT NOT NULL, script TEXT NOT NULL);
CREATE TABLE conversion_options (
    id INTEGER PRIMARY KEY, format TEXT NOT NULL COLLATE NOCASE, book INTEGER,
    data BLOB NOT NULL, UNIQUE(format, book)
);
CREATE TABLE books_plugin_data (
    id INTEGER PRIMARY KEY, book INTEGER NOT NULL, name TEXT NOT NULL, val TEXT NOT NULL,
    UNIQUE(book, name)
);
CREATE TABLE books_pages_link (
    book INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    pages INTEGER NOT NULL DEFAULT 0, algorithm INTEGER NOT NULL DEFAULT 0,
    format TEXT NOT NULL COLLATE NOCASE DEFAULT '', format_size INTEGER NOT NULL DEFAULT 0,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP, needs_scan INTEGER NOT NULL DEFAULT 0 CHECK(needs_scan IN (0, 1))
);
CREATE TABLE last_read_positions (
    id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT COLLATE NOCASE NOT NULL,
    user TEXT NOT NULL, device TEXT NOT NULL, cfi TEXT NOT NULL, epoch REAL NOT NULL,
    pos_frac REAL NOT NULL DEFAULT 0, UNIQUE(user, device, book, format)
);
CREATE TABLE book_storage (
    id INTEGER PRIMARY KEY, book INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    format TEXT COLLATE NOCASE NOT NULL, user_type TEXT NOT NULL, user TEXT NOT NULL,
    timestamp REAL NOT NULL, data TEXT NOT NULL, UNIQUE(book, user_type, user, format)
);
CREATE TABLE annotations (
    id INTEGER PRIMARY KEY, book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
    user_type TEXT NOT NULL, user TEXT NOT NULL, timestamp REAL NOT NULL,
    annot_id TEXT NOT NULL, annot_type TEXT NOT NULL, annot_data TEXT NOT NULL,
    searchable_text TEXT NOT NULL DEFAULT '', UNIQUE(book, user_type, user, format, annot_type, annot_id)
);
PRAGMA application_id = 0x63616c69;
PRAGMA user_version = 28;
"""

_ENTITIES = (
    ("authors", "author", "name", "TEXT", True, True),
    ("publishers", "publisher", "name", "TEXT", False, True),
    ("ratings", "rating", "rating", "INTEGER", True, False),
    ("series", "series", "name", "TEXT", False, True),
    ("tags", "tag", "name", "TEXT", True, False),
    ("languages", "lang_code", "lang_code", "TEXT", True, False),
)

_INDICES = (
    ("annot_idx", "annotations", "book"),
    ("books_idx", "books", "sort"),
    ("books_pages_link_pidx", "books_pages_link", "needs_scan"),
    ("comments_idx", "comments", "book"),
    ("conversion_options_idx_a", "conversion_options", "format"),
    ("conversion_options_idx_b", "conversion_options", "book"),
    ("custom_columns_idx", "custom_columns", "label"),
    ("data_idx", "data", "book"),
    ("formats_idx", "data", "format"),
    ("lrp_idx", "last_read_positions", "book"),
)


def _guard(conn, name, table, event, predicate):
    conn.execute(f"""
        CREATE TRIGGER {name} BEFORE {event} ON {table}
        WHEN {predicate} BEGIN SELECT RAISE(ABORT, 'Invalid catalogue reference'); END
    """)


def _entity_tables(conn):
    for table, fk, value, datatype, multiple, sortable in _ENTITIES:
        links = f"books_{table}_link"
        sort = ", sort TEXT COLLATE NOCASE" if sortable else ""
        collate = "COLLATE NOCASE" if datatype == "TEXT" else ""
        limit = "CHECK(rating BETWEEN 0 AND 10)" if table == "ratings" else ""
        extra = (
            ", item_order INTEGER NOT NULL DEFAULT 0" if table == "languages" else ""
        )
        unique = f"book, {fk}" if multiple else "book"
        conn.executescript(f"""
            CREATE TABLE {table} (
                id INTEGER PRIMARY KEY, {value} {datatype} {collate} NOT NULL UNIQUE {limit},
                link TEXT NOT NULL DEFAULT '' {sort}
            );
            CREATE TABLE {links} (
                id INTEGER PRIMARY KEY, book INTEGER NOT NULL, {fk} INTEGER NOT NULL
                {extra}, UNIQUE({unique})
            );
            CREATE INDEX {table}_idx ON {table}({value});
            CREATE INDEX {links}_aidx ON {links}(book);
            CREATE INDEX {links}_bidx ON {links}({fk});
        """)
        _guard(
            conn,
            f"fkc_insert_{links}"
            if table != "languages"
            else "fkc_delete_on_languages_link",
            links,
            "INSERT",
            f"NOT EXISTS (SELECT id FROM books WHERE id = NEW.book) OR "
            f"NOT EXISTS (SELECT id FROM {table} WHERE id = NEW.{fk})",
        )
        _guard(
            conn,
            f"fkc_update_{links}_a",
            links,
            "UPDATE OF book",
            "NOT EXISTS (SELECT id FROM books WHERE id = NEW.book)",
        )
        _guard(
            conn,
            f"fkc_update_{links}_b",
            links,
            f"UPDATE OF {fk}",
            f"NOT EXISTS (SELECT id FROM {table} WHERE id = NEW.{fk})",
        )
        _guard(
            conn,
            f"fkc_delete_on_{table}",
            table,
            "DELETE",
            f"EXISTS (SELECT id FROM {links} WHERE {fk} = OLD.id)",
        )
        if table == "languages":
            continue
        display_sort = "entity.sort" if table == "authors" else f"entity.{value}"
        if table == "series":
            display_sort = "title_sort(entity.name)"
        for filtered in (False, True):
            suffix = "filtered_" if filtered else ""
            filter_books = "AND books_list_filter(membership.book)" if filtered else ""
            conn.execute(f"""
                CREATE VIEW tag_browser_{suffix}{table} AS
                SELECT entity.id, entity.{value},
                       (SELECT COUNT(*) FROM {links} AS membership
                        WHERE membership.{fk} = entity.id {filter_books}) AS count,
                       (SELECT AVG(score.rating) FROM {links} AS membership
                        JOIN books_ratings_link AS link ON link.book = membership.book
                        JOIN ratings AS score ON score.id = link.rating
                        WHERE membership.{fk} = entity.id AND score.rating <> 0 {filter_books}) AS avg_rating,
                       {display_sort} AS sort
                FROM {table} AS entity
            """)


def _annotation_index(conn):
    tables = {
        "annotations_fts": "unicode61",
        "annotations_fts_stemmed": "porter unicode61",
    }
    for table, tokenizer in tables.items():
        conn.execute(f"""
            CREATE VIRTUAL TABLE {table} USING fts5(
                searchable_text, content='annotations', content_rowid='id',
                tokenize='{tokenizer} remove_diacritics 2'
            )
        """)
    for event in ("INSERT", "DELETE", "UPDATE"):
        actions = []
        for table in tables:
            if event != "INSERT":
                actions.append(
                    f"INSERT INTO {table}({table}, rowid, searchable_text) "
                    "VALUES ('delete', OLD.id, OLD.searchable_text);"
                )
            if event != "DELETE":
                actions.append(
                    f"INSERT INTO {table}(rowid, searchable_text) VALUES (NEW.id, NEW.searchable_text);"
                )
        conn.execute(
            f"CREATE TRIGGER annotations_fts_{event.lower()}_trg AFTER {event} ON annotations "
            f"BEGIN {' '.join(actions)} END"
        )


def initialize_schema(conn: sqlite3.Connection) -> None:
    """Build the catalogue and create a fresh library identity."""
    conn.executescript(_CORE)
    _entity_tables(conn)
    _annotation_index(conn)
    for name, table, field in _INDICES:
        conn.execute(f"CREATE INDEX {name} ON {table}({field})")
    tables = [
        *(f"books_{entity[0]}_link" for entity in _ENTITIES),
        "data",
        "last_read_positions",
        "annotations",
        "comments",
        "conversion_options",
        "books_plugin_data",
        "identifiers",
    ]
    deletes = " ".join(f"DELETE FROM {table} WHERE book = OLD.id;" for table in tables)
    conn.executescript(f"""
        CREATE TRIGGER books_delete_trg AFTER DELETE ON books BEGIN {deletes} END;
        CREATE TRIGGER books_insert_trg AFTER INSERT ON books BEGIN
            UPDATE books SET sort = title_sort(NEW.title), uuid = uuid4() WHERE id = NEW.id;
        END;
        CREATE TRIGGER books_update_trg AFTER UPDATE OF title ON books
        WHEN OLD.title <> NEW.title BEGIN
            UPDATE books SET sort = title_sort(NEW.title) WHERE id = NEW.id;
        END;
        CREATE TRIGGER books_pages_link_create_trigger AFTER INSERT ON books BEGIN
            INSERT OR IGNORE INTO books_pages_link(book) VALUES (NEW.id);
        END;
        CREATE TRIGGER series_insert_trg AFTER INSERT ON series BEGIN
            UPDATE series SET sort = title_sort(NEW.name) WHERE id = NEW.id;
        END;
        CREATE TRIGGER series_update_trg AFTER UPDATE OF name ON series
        WHEN NEW.name <> OLD.name BEGIN
            UPDATE series SET sort = title_sort(NEW.name) WHERE id = NEW.id;
        END;
        CREATE VIEW meta AS
        SELECT b.id, b.title,
               (SELECT sortconcat(l.id, a.name) FROM books_authors_link l
                JOIN authors a ON a.id = l.author WHERE l.book = b.id) AS authors,
               p.name AS publisher, b.timestamp,
               (SELECT MAX(uncompressed_size) FROM data WHERE book = b.id) AS size,
               r.rating, (SELECT group_concat(t.name) FROM books_tags_link l
                         JOIN tags t ON t.id = l.tag WHERE l.book = b.id) AS tags,
               c.text AS comments, s.name AS series, b.series_index, b.sort, b.author_sort,
               (SELECT group_concat(format) FROM data WHERE book = b.id) AS formats,
               b.path, b.pubdate, b.uuid, b.has_cover, b.last_modified
        FROM books b
        LEFT JOIN books_publishers_link pl ON pl.book = b.id LEFT JOIN publishers p ON p.id = pl.publisher
        LEFT JOIN books_ratings_link rl ON rl.book = b.id LEFT JOIN ratings r ON r.id = rl.rating
        LEFT JOIN books_series_link sl ON sl.book = b.id LEFT JOIN series s ON s.id = sl.series
        LEFT JOIN comments c ON c.book = b.id;
    """)
    for table, label in (
        ("comments", "comments"),
        ("data", "data"),
        ("last_read_positions", "lrp"),
        ("annotations", "annot"),
    ):
        for suffix, action in (("insert", "INSERT"), ("update", "UPDATE OF book")):
            _guard(
                conn,
                f"fkc_{label}_{suffix}",
                table,
                action,
                "NOT EXISTS (SELECT id FROM books WHERE id = NEW.book)",
            )
    conn.execute("INSERT INTO library_id (uuid) VALUES (?)", (str(uuid4()),))
    conn.commit()
