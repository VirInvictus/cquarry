"""Tests for the Phase 9 integrity predicates (cquarry.integrity).

Pure functions over the cached rows; the fixture below is the same synthetic
library style test_db.py uses, extended with cover files on disk (minimal
PNGs, which get_image_size can sniff) and a gapped series.
"""

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import uuid
from unittest import mock

from cquarry.db import CalibreDB
from cquarry.integrity import (
    INTEGRITY_CHECKS,
    LibraryListing,
    check_library_disk,
    find_authorless,
    find_bad_language_codes,
    find_coverless,
    find_deprecated_formats,
    find_duplicate_books,
    find_failed_text_extraction,
    find_formatless,
    find_identifierless,
    find_invalid_uuids,
    find_low_res_covers,
    find_missing_cover_files,
    find_missing_format_files,
    find_sentinel_pubdates,
    find_series_gaps,
    find_unrated,
    find_untagged,
    run_integrity_checks,
)
from cquarry.write import WritableCalibreDB, create_library


def _png(width: int, height: int) -> bytes:
    """A minimal PNG good enough for get_png_size (sig + IHDR)."""
    import struct

    ihdr = struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr
        + struct.pack(">I", 0)
    )


class TestIntegrity(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        self.conn = sqlite3.connect(self.db_path)
        c = self.conn
        c.execute(
            "CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER,"
            " type TEXT, val TEXT)"
        )
        c.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        # 1: fully clean, shares title+author with 4 and 5 (duplicate group),
        #    gapped series member (index 1 of 1..3).
        # 2: untagged, unrated, authorless (Unknown), MOBI-only (deprecated),
        #    coverless.
        # 3: formatless, has_cover set but no cover file on disk, unrated.
        # 4: low-res cover (100x100), duplicate member (index 3 of 1..3).
        # 5: duplicate member with no series.
        rows = [
            (1, "Shared Title", "Alice", "2024-01-15", "p1", 1),
            (2, "Other", "Unknown", "2024-02-01", "p2", 0),
            (3, "Third", "Bob", "2024-03-05", "p3", 1),
            (4, "shared title", "Alice", "2024-04-01", "p4", 1),
            (5, "Shared Title", "Alice", "2024-05-01", "p5", 1),
        ]
        for i, (bid, title, author, ts, path, cover) in enumerate(rows):
            c.execute(
                "INSERT INTO books (id, title, sort, author_sort, timestamp,"
                " pubdate, last_modified, series_index, path, has_cover)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bid, title, title, author, ts, ts, ts, float(i + 1), path, cover),
            )
        c.execute("CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute(
            "INSERT INTO authors (id, name) VALUES (1, 'Alice'), (2, 'Unknown'),"
            " (3, 'Bob')"
        )
        c.execute(
            "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, author INTEGER)"
        )
        c.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, ?)",
            [(1, 1), (2, 2), (3, 3), (4, 1), (5, 1)],
        )
        c.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute("INSERT INTO tags (id, name) VALUES (1, 'Fic')")
        c.execute(
            "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, tag INTEGER)"
        )
        c.executemany(
            "INSERT INTO books_tags_link (book, tag) VALUES (?, 1)", [(1,), (3,), (4,)]
        )
        c.execute("CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)")
        c.execute(
            "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, rating INTEGER)"
        )
        # Alice's two books: 8 and 6 → stars 4.0 and 3.0.
        c.executemany(
            "INSERT INTO ratings (id, rating) VALUES (?, ?)", [(1, 8), (2, 6)]
        )
        c.executemany(
            "INSERT INTO books_ratings_link (book, rating) VALUES (?, ?)",
            [(1, 1), (4, 2)],
        )
        c.execute(
            "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT, uncompressed_size INTEGER, name TEXT)"
        )
        c.executemany(
            "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, 1, ?)",
            [(1, "EPUB", "One"), (2, "MOBI", "Two"), (4, "EPUB", "Four")],
        )
        c.execute("CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)")
        c.execute("INSERT INTO series (id, name) VALUES (1, 'Gap Series')")
        c.execute(
            "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, series INTEGER)"
        )
        c.executemany(
            "INSERT INTO books_series_link (book, series, id) VALUES (?, 1, ?)",
            [(1, 1), (4, 2)],
        )
        c.execute(
            "CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)"
        )
        c.execute(
            "CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, publisher INTEGER)"
        )
        c.execute("CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT)")
        c.execute(
            "CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, lang_code INTEGER)"
        )
        # Series index lives on the books row: book 1 idx 1, book 4 idx 3
        # (gap at 2). Books 2/3/5 keep their default float indices above.
        c.execute("UPDATE books SET series_index = 1 WHERE id = 1")
        c.execute("UPDATE books SET series_index = 3 WHERE id = 4")
        c.execute("UPDATE books SET series_index = 1.5 WHERE id = 5")
        # Identifiers on books 1 and 4 only: 2/3/5 are identifierless.
        c.execute(
            "INSERT INTO identifiers (book, type, val) VALUES (1, 'isbn', '9780000000000')"
        )
        c.execute(
            "INSERT INTO identifiers (book, type, val) VALUES (4, 'goodreads', '42')"
        )
        for path, blob in [("p1", _png(600, 800)), ("p4", _png(100, 100))]:
            os.makedirs(os.path.join(self.temp_dir, path), exist_ok=True)
            with open(os.path.join(self.temp_dir, path, "cover.jpg"), "wb") as f:
                f.write(blob)
        self.conn.commit()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.conn.close()
        import shutil

        shutil.rmtree(self.temp_dir)

    def test_find_untagged(self):
        # Book 5 carries no tags either; the duplicate group shares a title,
        # not a taxonomy.
        self.assertEqual(find_untagged(self.db), [2, 5])

    def test_find_unrated(self):
        # Book 3 has no ratings row; book 2 has none either ( unrated=0/None).
        self.assertEqual(find_unrated(self.db), [2, 3, 5])

    def test_find_authorless(self):
        self.assertEqual(find_authorless(self.db), [2])

    def test_find_formatless(self):
        self.assertEqual(find_formatless(self.db), [3, 5])

    def test_find_coverless(self):
        # Catalogued flag only: book 3's flag is set, so it is not here.
        self.assertEqual(find_coverless(self.db), [2])

    def test_find_missing_cover_files(self):
        # Book 3: flag set, file absent. Books 1/4: files exist. Book 5:
        # flag set but no path guard issue (path p5, file absent → flagged).
        self.assertEqual(find_missing_cover_files(self.db), [3, 5])

    def test_find_missing_format_files(self):
        # Books 1, 2, 4 carry catalogued data rows but no files on disk.
        # Placing book 1's file clears it; book 5 is formatless and book 3
        # has no data rows, so neither was ever a candidate.
        book_dir = os.path.join(self.temp_dir, "p1")
        format_file = os.path.join(book_dir, "One.epub")
        with open(format_file, "wb") as f:
            f.write(b"EPUB")
        try:
            self.assertEqual(find_missing_format_files(self.db), [2, 4])
        finally:
            os.unlink(format_file)
        self.assertEqual(find_missing_format_files(self.db), [1, 2, 4])

    def test_deprecated_formats_rejects_bare_strings_and_bytes(self):
        for formats in ("EPUB", b"EPUB"):
            with self.subTest(formats=formats), self.assertRaises(TypeError):
                find_deprecated_formats(self.db, formats)
        self.assertEqual(find_deprecated_formats(self.db, ["EPUB"]), [1, 4])

    def test_find_deprecated_formats(self):
        self.assertEqual(find_deprecated_formats(self.db, {"MOBI", "LIT", "LRF"}), [2])
        # EPUB-only books are deprecated-only when the caller says so.
        self.assertEqual(find_deprecated_formats(self.db, {"EPUB"}), [1, 4])
        # Case-insensitive on the caller's set.
        self.assertEqual(find_deprecated_formats(self.db, {"mobi"}), [2])

    def test_find_low_res_covers(self):
        self.assertEqual(find_low_res_covers(self.db), {4: (100, 100)})

    def test_cover_scans_parse_shared_directory_once_per_scan(self):
        from cquarry.helpers import _book_path_parts

        rows = [
            {"id": 1, "path": "p4", "has_cover": True},
            {"id": 2, "path": "p4", "has_cover": True},
        ]
        with (
            mock.patch.object(self.db, "get_all_books", return_value=rows),
            mock.patch(
                "cquarry.integrity._book_path_parts", wraps=_book_path_parts
            ) as directory,
        ):
            self.assertEqual(find_missing_cover_files(self.db), [])
            self.assertEqual(directory.call_count, 1)
            self.assertEqual(
                find_low_res_covers(self.db), {1: (100, 100), 2: (100, 100)}
            )
            self.assertEqual(directory.call_count, 2)

    def test_find_duplicate_books_resolves_piped_primary_author(self):
        from unittest.mock import patch

        rows = [
            {"id": 1, "title": "Book", "authors": ["Leckie| Ann"]},
            {"id": 2, "title": "Book", "authors": ["Leckie, Ann"]},
        ]
        with patch.object(self.db, "get_all_books", return_value=rows):
            self.assertEqual(
                find_duplicate_books(self.db), {("book", "leckie, ann"): [1, 2]}
            )

    def test_find_duplicate_books(self):
        self.assertEqual(
            find_duplicate_books(self.db), {("shared title", "alice"): [1, 4, 5]}
        )

    def test_find_identifierless(self):
        # Books 1 and 4 carry identifiers; 2/3/5 carry none.
        self.assertEqual(find_identifierless(self.db), [2, 3, 5])

    def test_find_series_gaps(self):
        self.assertEqual(find_series_gaps(self.db), {"Gap Series": [2]})


class TestFailedTextExtraction(unittest.TestCase):
    """find_failed_text_extraction: the FTS sidecar's err_msg rows (1.18)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        conn.executemany(
            "INSERT INTO books (id, title, sort) VALUES (?,?,?)",
            [(1, "One", "One"), (2, "Two", "Two")],
        )
        conn.commit()
        conn.close()
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.execute(
            "CREATE TABLE books_text ("
            " id INTEGER PRIMARY KEY, book INTEGER NOT NULL,"
            " timestamp REAL NOT NULL, format TEXT NOT NULL COLLATE NOCASE,"
            " format_hash TEXT NOT NULL COLLATE NOCASE,"
            " format_size INTEGER NOT NULL DEFAULT 0,"
            " searchable_text TEXT NOT NULL DEFAULT '',"
            " text_size INTEGER NOT NULL DEFAULT 0,"
            " text_hash TEXT NOT NULL COLLATE NOCASE DEFAULT '',"
            " err_msg TEXT DEFAULT '', UNIQUE(book, format))"
        )
        fts.executemany(
            "INSERT INTO books_text (book, timestamp, format, format_hash,"
            " searchable_text, err_msg) VALUES (?,?,?,?,?,?)",
            [
                (1, 1700000000.0, "EPUB", "h1", "clean text", ""),
                (1, 1700000001.0, "MOBI", "h2", "", "This book has DRM"),
                (2, 1700000002.0, "EPUB", "h3", "other text", ""),
                (2, 1700000003.0, "PDF", "h4", "", "scan produced no text"),
            ],
        )
        fts.commit()
        fts.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        import shutil

        shutil.rmtree(self.temp_dir)

    def test_only_failed_rows_are_reported(self):
        self.assertEqual(
            find_failed_text_extraction(self.db),
            {1: {"MOBI": "This book has DRM"}, 2: {"PDF": "scan produced no text"}},
        )

    def test_absent_sidecar_is_empty_not_an_error(self):
        other = os.path.join(self.temp_dir, "lib2")
        os.makedirs(other)
        os.link(self.db_path, os.path.join(other, "metadata.db"))
        with CalibreDB(os.path.join(other, "metadata.db")) as db:
            self.assertEqual(find_failed_text_extraction(db), {})


class TestMetadataQuality(unittest.TestCase):
    """The 1.21 metadata-quality trio (find_invalid_uuids,
    find_sentinel_pubdates, find_bad_language_codes): the routed bindery
    OPF-085 item, promoted to the shared predicate family."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        self.conn = sqlite3.connect(self.db_path)
        c = self.conn
        c.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER, uuid TEXT)"
        )
        rows = [
            (1, "Clean", "2001-01-01"),
            (2, "Sentinel", "0101-01-01 00:00:00+00:00"),
            (3, "Ancient", "0100-01-01 00:00:00+00:00"),
            (4, "Real", "1998-06-01"),
        ]
        for bid, title, pub in rows:
            c.execute(
                "INSERT INTO books (id, title, sort, pubdate, path, has_cover)"
                " VALUES (?, ?, ?, ?, ?, 0)",
                (bid, title, title, pub, f"p{bid}"),
            )
        c.execute("CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute(
            "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, author INTEGER)"
        )
        c.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute(
            "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, tag INTEGER)"
        )
        c.execute("CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)")
        c.execute(
            "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, rating INTEGER)"
        )
        c.execute(
            "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT, uncompressed_size INTEGER, name TEXT)"
        )
        c.execute("CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute(
            "CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, publisher INTEGER)"
        )
        c.execute("CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute(
            "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, series INTEGER)"
        )
        c.execute("CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT)")
        c.executemany(
            "INSERT INTO languages (id, lang_code) VALUES (?, ?)",
            [(1, "eng"), (2, "English"), (3, "ja"), (4, ""), (5, "fra")],
        )
        c.execute(
            "CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0)"
        )
        c.executemany(
            "INSERT INTO books_languages_link (book, lang_code, item_order)"
            " VALUES (?, ?, ?)",
            [(1, 1, 0), (2, 2, 0), (3, 3, 0), (3, 5, 1), (4, 4, 0)],
        )
        c.execute(
            "CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER,"
            " type TEXT, val TEXT)"
        )
        c.commit()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.conn.close()
        import shutil

        shutil.rmtree(self.temp_dir)

    def _add_uuids(self):
        self.conn.executemany(
            "UPDATE books SET uuid = ? WHERE id = ?",
            [
                (str(uuid.uuid4()), 1),
                ("", 2),  # pre-uuid-column degrade spelling
                ("not-a-uuid", 3),  # garbage
                (None, 4),  # NULL
            ],
        )
        self.conn.commit()
        self.db.refresh()  # the documented coherence boundary

    def test_find_invalid_uuids(self):
        self._add_uuids()
        self.assertEqual(find_invalid_uuids(self.db), [2, 3, 4])

    def test_find_sentinel_pubdates(self):
        self.assertEqual(find_sentinel_pubdates(self.db), [2, 3])

    def test_find_bad_language_codes(self):
        # Book 1 = eng (good), book 2 = the bare NAME 'English', book 3 =
        # a two-letter code beside a good fra link (one bad code flags the
        # book), book 4 = the empty string.
        self.assertEqual(find_bad_language_codes(self.db), [2, 3, 4])


class TestCheckLibraryDisk(unittest.TestCase):
    """check_library_disk (1.24, Phase 15): the extra side of the disk
    story, upstream check_library's walk shape."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, path TEXT, last_modified TEXT
            );
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,
                format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            INSERT INTO books (id, title, path, has_cover) VALUES
                (1, 'Kept', 'Kept Author/Kept (1)', 1),
                (2, 'Bare', 'Bare Author/Bare (2)', 0),
                (3, 'Moved', 'Moved Author/Moved (3)', 0);
            INSERT INTO data (book, format, uncompressed_size, name) VALUES
                (1, 'EPUB', 10, 'Kept - Kept Author');
            """
        )
        conn.commit()
        conn.close()

        def mk(rel, files=()):
            path = os.path.join(self.temp_dir, *rel.split("/"))
            os.makedirs(path, exist_ok=True)
            for name in files:
                with open(os.path.join(path, name), "w") as f:
                    f.write("x")
            return path

        # Book 1: catalogued file + cover + an unknown txt.
        mk(
            "Kept Author/Kept (1)",
            ["Kept - Kept Author.epub", "cover.jpg", "notes.txt", "README"],
        )
        # Book 2: no files at all, but a cover on disk with the flag down.
        mk("Bare Author/Bare (2)", ["cover.jpg"])
        # Book 3: db says 'Moved (3)' but the dir spells it 'Muved (3)'.
        mk("Moved Author/Muved (3)", ["Moved - Moved Author.epub"])
        # A stale directory for an id nobody owns, and an author dir with
        # no recognized titles.
        mk("Kept Author/Ghost (99)", ["ghost.epub"])
        mk("Empty Author", [])
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()

        import shutil

        shutil.rmtree(self.temp_dir)

    def test_live_book_with_an_empty_path_is_reported_as_malformed(self):
        from contextlib import closing

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE books SET path = '' WHERE id = 2")
        self.db.refresh()
        out = check_library_disk(self.db)
        self.assertIn(2, [entry["book_id"] for entry in out["malformed_paths"]])
        self.assertNotIn(2, [entry["book_id"] for entry in out["extra_titles"]])

    def test_relation_sidecar_is_not_an_author_or_title(self):
        before = [check_library_disk(self.db, parity=p) for p in (False, True)]
        sidecar = os.path.join(self.temp_dir, ".calrelations")
        os.mkdir(sidecar)
        with open(os.path.join(sidecar, "relations.db"), "wb"):
            pass
        for parity, expected in zip((False, True), before, strict=True):
            with self.subTest(parity=parity):
                self.assertEqual(check_library_disk(self.db, parity=parity), expected)

    def test_the_write_journal_directory_is_not_a_false_positive(self):
        # Issue #352: every library cquarry has written into carries
        # .cquarry-journal/ (v3.5.0 leaves it behind after add_book, and
        # acknowledged records persist there); the walk must ignore it.
        os.makedirs(os.path.join(self.temp_dir, ".cquarry-journal"), exist_ok=True)
        with open(
            os.path.join(self.temp_dir, ".cquarry-journal", "t1.0.acknowledged"), "w"
        ) as f:
            f.write("{}")
        out = check_library_disk(self.db)
        # The fixture's one legitimate stray (Empty Author) still reports;
        # the journal directory does not.
        self.assertEqual(
            [entry["path"] for entry in out["extra_authors"]], ["Empty Author"]
        )
        self.assertFalse(
            any(".cquarry-journal" in entry["path"] for entry in out["extra_titles"])
        )
        out = check_library_disk(self.db, parity=True)
        self.assertFalse(
            any(".cquarry-journal" in entry["path"] for entry in out["invalid_titles"])
        )
        # Control: an unrecognized top-level directory still reports.
        os.makedirs(os.path.join(self.temp_dir, "Stray Author"), exist_ok=True)
        out = check_library_disk(self.db)
        self.assertIn("Stray Author", [entry["path"] for entry in out["extra_authors"]])

    def test_parity_missing_formats_respect_the_catalogue_view(self):
        from contextlib import closing
        from unittest.mock import patch

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute(
                "INSERT INTO data (book, format, uncompressed_size, name)"
                " VALUES (2, 'EPUB', 10, 'Bare - Bare Author')"
            )
        os.unlink(
            os.path.join(self.temp_dir, "Kept Author/Kept (1)/Kept - Kept Author.epub")
        )
        rows = [row for row in self.db.get_all_books() if row["id"] == 1]
        with patch.object(self.db, "get_all_books", return_value=rows):
            out = check_library_disk(self.db, parity=True)
        self.assertEqual([entry["book_id"] for entry in out["missing_formats"]], [1])

    def test_unreadable_root_reports_the_os_error(self):
        from unittest.mock import patch

        with patch(
            "cquarry.integrity.os.listdir", side_effect=PermissionError("access denied")
        ):
            self.assertEqual(
                check_library_disk(self.db)["failed_folders"][0]["error"],
                "access denied",
            )

    def test_the_extra_side_is_categorized(self):
        out = check_library_disk(self.db)
        # Book 1: the extensionless file is an extra file; the txt is a
        # format candidate here exactly as upstream (txt is in Calibre's
        # own BOOK_EXTENSIONS).
        self.assertEqual(
            [e["path"] for e in out["extra_files"]],
            ["Kept Author/Kept (1)/README"],
        )
        # notes.txt is a format candidate (upstream's txt rule), and the
        # mis-spelled book 3's epub is uncatalogued because no data row
        # exists for it yet.
        self.assertEqual(
            [e["path"] for e in out["extra_formats"]],
            [
                "Kept Author/Kept (1)/notes.txt",
                "Moved Author/Muved (3)/Moved - Moved Author.epub",
            ],
        )
        # Book 2: cover on disk, flag down.
        self.assertEqual(
            [(e["book_id"], e["path"]) for e in out["extra_covers"]],
            [(2, "Bare Author/Bare (2)/cover.jpg")],
        )
        # Book 3: live id under the wrong spelling, canonical dir absent.
        self.assertEqual(
            [(e["book_id"], e["path"]) for e in out["malformed_paths"]],
            [(3, "Moved Author/Muved (3)")],
        )
        # The ghost directory: live-wrong-dir rules put an unknown id in
        # extra_titles; the empty author dir in extra_authors.
        self.assertEqual(
            [(e["book_id"], e["path"]) for e in out["extra_titles"]],
            [(99, "Kept Author/Ghost (99)")],
        )
        self.assertEqual([e["path"] for e in out["extra_authors"]], ["Empty Author"])
        self.assertEqual(out["malformed_formats"], [])
        self.assertEqual(out["failed_folders"], [])

    def test_extra_and_malformed_formats(self):
        # An uncatalogued format file, and a catalogued row whose disk
        # spelling differs only in case.
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name)"
            " VALUES (2, 'EPUB', 10, 'Bare - Bare Author')"
        )
        conn.commit()
        conn.close()
        self.db.refresh()
        with open(
            os.path.join(self.temp_dir, "Bare Author", "Bare (2)", "stray.epub"), "w"
        ) as f:
            f.write("x")
        with open(
            os.path.join(
                self.temp_dir, "Bare Author", "Bare (2)", "bare - bare author.EPUB"
            ),
            "w",
        ) as f:
            f.write("x")
        out = check_library_disk(self.db)
        # The walk order is author-sorted; the standing fixture findings
        # (the txt candidate and the mis-spelled book's epub) ride along.
        self.assertEqual(
            [e["path"] for e in out["extra_formats"]],
            [
                "Bare Author/Bare (2)/stray.epub",
                "Kept Author/Kept (1)/notes.txt",
                "Moved Author/Muved (3)/Moved - Moved Author.epub",
            ],
        )
        self.assertEqual(
            [e["path"] for e in out["malformed_formats"]],
            ["Bare Author/Bare (2)/bare - bare author.EPUB"],
        )

    def test_ignores_are_honored(self):
        out = check_library_disk(
            self.db,
            name_ignores={
                "README",
                "Ghost (99)",
                "Empty Author",
                "Moved Author",  # ignoring the only title empties the dir
            },
        )
        self.assertEqual(out["extra_files"], [])
        self.assertEqual(out["extra_titles"], [])
        self.assertEqual(out["extra_authors"], [])
        self.assertEqual(out["malformed_paths"], [])
        # Extension ignores drop the txt format candidate too (the
        # mis-spelled book's epub remains: epub is not ignored).
        out = check_library_disk(self.db, extension_ignores={"txt"})
        self.assertEqual(
            [e["path"] for e in out["extra_formats"]],
            ["Moved Author/Muved (3)/Moved - Moved Author.epub"],
        )

    def test_ignored_extension_does_not_hide_a_dotless_file(self):
        path = "Kept Author/Kept (1)/txt"
        with open(os.path.join(self.temp_dir, path), "w") as f:
            f.write("dotless")
        out = check_library_disk(self.db, extension_ignores={"txt"})
        self.assertIn(path, [entry["path"] for entry in out["extra_files"]])
        self.assertNotIn(
            "Kept Author/Kept (1)/notes.txt",
            [entry["path"] for entry in out["extra_formats"]],
        )

    def test_epub_quality_directories_do_not_change_disk_findings(self):
        os.mkdir(os.path.join(self.temp_dir, ".cq-quality-cache-copy"))
        os.mkdir(os.path.join(self.temp_dir, "Kept Author", ".cq-quality-work"))
        before = [check_library_disk(self.db, parity=p) for p in (False, True)]
        for name in (".cq-quality-cache", ".cq-quality-work"):
            os.mkdir(os.path.join(self.temp_dir, name))
            for parity, expected in zip((False, True), before, strict=True):
                with self.subTest(name=name, parity=parity):
                    self.assertEqual(
                        check_library_disk(self.db, parity=parity), expected
                    )
        paths = {e["path"] for entries in before[0].values() for e in entries}
        self.assertIn(".cq-quality-cache-copy", paths)
        self.assertIn("Kept Author/.cq-quality-work", paths)

    def test_top_level_sidecars_are_never_findings(self):
        # .caltrash, full-text-search.db etc. are not books; a walk over a
        # library that uses them reports nothing about them.
        os.makedirs(os.path.join(self.temp_dir, ".caltrash", "b", "1"))
        with open(os.path.join(self.temp_dir, "full-text-search.db"), "w") as f:
            f.write("x")
        out = check_library_disk(self.db)
        paths = [e["path"] for entries in out.values() for e in entries]
        self.assertFalse(
            any(".caltrash" in p or "full-text-search" in p for p in paths)
        )
        # Empty Author remains a genuine extra author; the sidecars do not.
        self.assertEqual([e["path"] for e in out["extra_authors"]], ["Empty Author"])

    def test_a_shared_listing_gives_the_same_findings(self):
        # Issue #504: the default reads the folders itself; the findings
        # must not depend on who listed them.
        ignores = {"name_ignores": {"README"}, "extension_ignores": {"txt"}}
        for parity in (False, True):
            for options in ({}, ignores):
                with self.subTest(parity=parity, options=options):
                    self.assertEqual(
                        check_library_disk(
                            self.db,
                            parity=parity,
                            listing=LibraryListing(self.db),
                            **options,
                        ),
                        check_library_disk(self.db, parity=parity, **options),
                    )

    def test_a_shared_listing_reads_each_folder_once(self):
        listing = LibraryListing(self.db)
        scandir = os.scandir
        with (
            mock.patch("cquarry.integrity.os.scandir", side_effect=scandir) as scans,
            mock.patch("cquarry.integrity.os.listdir") as listdir,
        ):
            names = [entry.name for entry in listing.entries("Kept Author/Kept (1)")]
            check_library_disk(self.db, parity=True, listing=listing)
            check_library_disk(self.db, listing=listing)
        self.assertEqual(
            names, ["Kept - Kept Author.epub", "README", "cover.jpg", "notes.txt"]
        )
        listdir.assert_not_called()
        scanned = [call.args[0] for call in scans.call_args_list]
        self.assertEqual(len(scanned), len(set(scanned)))
        self.assertIn(self.temp_dir, scanned)

    def test_a_shared_listing_repeats_a_failed_read(self):
        broken = os.path.join(self.temp_dir, "Kept Author")
        real = {"listdir": os.listdir, "scandir": os.scandir}

        def refusing(name):
            def read(path):
                if path == broken:
                    raise PermissionError(13, "Permission denied", path)
                return real[name](path)

            return read

        with (
            mock.patch("cquarry.integrity.os.listdir", side_effect=refusing("listdir")),
            mock.patch(
                "cquarry.integrity.os.scandir", side_effect=refusing("scandir")
            ) as scans,
        ):
            listing = LibraryListing(self.db)
            for _ in range(2):
                with self.assertRaises(PermissionError) as caught:
                    listing.entries("Kept Author")
                self.assertEqual(caught.exception.filename, broken)
            shared = check_library_disk(self.db, listing=listing)
            self.assertEqual([c.args[0] for c in scans.call_args_list].count(broken), 1)
            self.assertEqual(shared, check_library_disk(self.db))
        self.assertEqual(
            [(e["path"], e["error"]) for e in shared["failed_folders"]],
            [("Kept Author", f"[Errno 13] Permission denied: {broken!r}")],
        )

    def test_a_shared_listing_reports_an_unreadable_root(self):
        with mock.patch(
            "cquarry.integrity.os.scandir", side_effect=PermissionError("access denied")
        ):
            out = check_library_disk(self.db, listing=LibraryListing(self.db))
        self.assertEqual(out["failed_folders"][0]["error"], "access denied")

    def test_a_shared_listing_does_not_bypass_the_link_check(self):
        with tempfile.TemporaryDirectory() as outside:
            os.mkdir(os.path.join(outside, "Away (1)"))
            os.symlink(outside, os.path.join(self.temp_dir, "Linked Author"))
            listing = LibraryListing(self.db)
            listing.entries("Linked Author")
            out = check_library_disk(self.db, listing=listing)
        self.assertEqual(
            [entry["path"] for entry in out["failed_folders"]], ["Linked Author"]
        )

    def test_listing_refuses_unsafe_paths_and_other_libraries(self):
        listing = LibraryListing(self.db)
        for path in ("..", "Kept Author/../..", "/etc", "Kept Author//Kept (1)"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                listing.entries(path)
        with tempfile.TemporaryDirectory() as other:
            shutil.copy(self.db_path, other)
            with (
                CalibreDB(os.path.join(other, "metadata.db")) as db,
                self.assertRaisesRegex(ValueError, "different library"),
            ):
                check_library_disk(db, listing=listing)


class TestBulkQueryShape(unittest.TestCase):
    """Issue #31: the disk predicates resolve paths in O(1) queries --
    a trace callback counts the SELECT statements a whole-library audit
    issues, so the N+1 shapes cannot creep back in."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        # The proven hydration schema (mirrors TestIntegrity's fixture so
        # get_all_books' 6-JOIN works).
        c = conn
        c.execute(
            "CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER,"
            " type TEXT, val TEXT)"
        )
        c.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        c.executemany(
            "INSERT INTO books (id, title, sort, author_sort, timestamp,"
            " pubdate, last_modified, series_index, path, has_cover)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    "One",
                    "One",
                    "A",
                    "2024-01-01",
                    "2024-01-01",
                    "2024-01-01",
                    1.0,
                    "A/One (1)",
                    1,
                ),
                (
                    2,
                    "Two",
                    "Two",
                    "A",
                    "2024-01-02",
                    "2024-01-02",
                    "2024-01-02",
                    2.0,
                    "A/Two (2)",
                    1,
                ),
                (
                    3,
                    "Three",
                    "Three",
                    "A",
                    "2024-01-03",
                    "2024-01-03",
                    "2024-01-03",
                    3.0,
                    "B/Three (3)",
                    0,
                ),
            ],
        )
        c.execute("CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute("INSERT INTO authors (id, name) VALUES (1, 'A')")
        c.execute(
            "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, author INTEGER)"
        )
        c.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, ?)",
            [(1, 1), (2, 1), (3, 1)],
        )
        c.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute(
            "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, tag INTEGER)"
        )
        c.execute("CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)")
        c.execute(
            "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, rating INTEGER)"
        )
        c.execute("CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)")
        c.execute(
            "CREATE TABLE books_series_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, series INTEGER)"
        )
        c.execute(
            "CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT)"
        )
        c.execute(
            "CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, publisher INTEGER)"
        )
        c.execute("CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT)")
        c.execute(
            "CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0)"
        )
        c.execute(
            "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT, uncompressed_size INTEGER, name TEXT)"
        )
        c.executemany(
            "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, 1, ?)",
            [(1, "EPUB", "One - A"), (2, "EPUB", "Two - A"), (3, "EPUB", "Three - B")],
        )
        conn.commit()
        conn.close()
        for rel, stem in (
            ("A/One (1)", "One - A"),
            ("A/Two (2)", "Two - A"),
            ("B/Three (3)", "Three - B"),
        ):
            book_dir = os.path.join(self.temp_dir, rel)
            os.makedirs(book_dir)
            with open(os.path.join(book_dir, "cover.jpg"), "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 24)
            with open(os.path.join(book_dir, stem + ".epub"), "wb") as f:
                f.write(b"EPUB bytes")
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def _select_count(self, fn, *args):
        # Warm the row cache first: the audit's own bulk queries are what
        # we count, not the one-time hydration (the N+1 claim was about
        # PER-FORMAT queries on top of the cached rows).
        fn(*args)
        statements: list[str] = []
        self.db.conn.set_trace_callback(statements.append)
        try:
            fn(*args)
        finally:
            self.db.conn.set_trace_callback(None)
        return sum(1 for s in statements if s.lstrip().upper().startswith("SELECT"))

    def test_missing_format_files_is_one_query(self):
        # 1 when the path index is cold, 0 once cached; either is O(1).
        selects = self._select_count(find_missing_format_files, self.db)
        self.assertLessEqual(selects, 1)

    def test_missing_cover_files_is_zero_queries(self):
        selects = self._select_count(find_missing_cover_files, self.db)
        self.assertEqual(selects, 0)

    def test_low_res_covers_is_zero_queries(self):
        selects = self._select_count(find_low_res_covers, self.db)
        self.assertEqual(selects, 0)

    def test_check_library_disk_is_one_query_for_formats(self):
        # The walk itself touches the disk; the catalogued-format side
        # must come from ONE bulk query (0 once cached), not two per book.
        selects = self._select_count(check_library_disk, self.db)
        self.assertLessEqual(selects, 1)

    def test_answers_unchanged_by_the_bulk_shape(self):
        # The books' format files exist, covers exist: no missing rows,
        # and the disk walk reports nothing in the format categories.
        self.assertEqual(find_missing_format_files(self.db), [])
        self.assertEqual(find_missing_cover_files(self.db), [])
        report = check_library_disk(self.db)
        self.assertEqual(report["malformed_formats"], [])
        self.assertEqual(report["extra_formats"], [])


class TestFindDuplicateGroups(unittest.TestCase):
    """Issue #115: multi-key and size-prefiltered format-hash duplicate grouping
    with deterministic canonical survivor ranking."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.db_path = os.path.join(self.root, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL DEFAULT 1.0,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT, last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER, link TEXT DEFAULT '');
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT);

            INSERT INTO books VALUES
                (1, 'The Hobbit', 'Hobbit, The', 'Tolkien, J.R.R.', '2024-01-01', '1937-09-21', 1.0, 0, 'u1', 'a/b1', '2024-01-01'),
                (2, 'Hobbit: There and Back Again', 'Hobbit', 'Tolkien, J.R.R.', '2024-02-01', '1937-09-21', 1.0, 1, 'u2', 'a/b2', '2024-02-01'),
                (3, 'Different Title', 'Different Title', 'Other, A.', '2024-03-01', '2020-01-01', 1.0, 0, 'u3', 'a/b3', '2024-03-01'),
                (4, 'Orphaned Title', 'Orphaned Title', '', '2024-04-01', '0101-01-01', 1.0, 0, 'u4', 'a/b4', '2024-04-01'),
                (5, 'Orphaned Title', 'Orphaned Title', '', '2024-05-01', '0101-01-01', 1.0, 1, 'u5', 'a/b5', '2024-05-01');
            INSERT INTO authors VALUES (1, 'Tolkien| J.R.R.', 'Tolkien, J.R.R.', ''), (2, 'Other, A.', 'Other, A.', '');
            INSERT INTO books_authors_link VALUES (1, 1, 1), (2, 2, 1), (3, 3, 2);
            INSERT INTO tags VALUES (1, 'Fantasy', '');
            INSERT INTO books_tags_link VALUES (1, 2, 1);
            INSERT INTO ratings VALUES (1, 10, '');
            INSERT INTO books_ratings_link VALUES (1, 2, 1);
            INSERT INTO identifiers VALUES
                (1, 1, 'isbn', '978-0-547-92822-7'),
                (2, 2, 'isbn', '9780547928227');
            """
        )
        # Create format files: books 1 & 3 share identical EPUB bytes; book 2 has unique size.
        same_bytes = b"identical-epub-payload-123456"
        unique_bytes = b"unique-size-payload"
        for bid, fname, payload in (
            (1, "b1", same_bytes),
            (2, "b2", unique_bytes),
            (3, "b3", same_bytes),
        ):
            d = os.path.join(self.root, "a", f"b{bid}")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, f"{fname}.epub"), "wb") as f:
                f.write(payload)
            con.execute(
                "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, 'EPUB', ?, ?)",
                (bid, len(payload), fname),
            )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_fuzzy_title_author_and_isbn_rank_richer_copy_canonical(self):
        from cquarry.integrity import DuplicateGroup, find_duplicate_groups

        groups = find_duplicate_groups(self.db, keys=("fuzzy_title_author", "isbn"))
        self.assertEqual(len(groups), 2)
        for g in groups:
            self.assertIsInstance(g, DuplicateGroup)
            self.assertEqual(g.canonical_id, 2)
            self.assertEqual(g.book_ids, (2, 1))

    def test_strict_controls_partial_title_author_keys(self):
        from cquarry.integrity import find_duplicate_groups

        self.assertEqual(
            find_duplicate_groups(self.db, keys=("title_author",), strict=True),
            [],
        )
        relaxed = find_duplicate_groups(self.db, keys=("title_author",), strict=False)
        self.assertEqual(len(relaxed), 1)
        self.assertEqual(relaxed[0].key, ("orphaned title", ""))
        self.assertEqual(relaxed[0].canonical_id, 5)
        self.assertEqual(relaxed[0].book_ids, (5, 4))

    def test_format_hash_prefilters_by_size_and_supports_tiebreak(self):
        from unittest import mock

        from cquarry.integrity import find_duplicate_groups

        hashed: list[tuple[int, str]] = []
        orig = self.db.format_hash

        def spy(book_id, fmt):
            hashed.append((book_id, fmt))
            return orig(book_id, fmt)

        with mock.patch.object(self.db, "format_hash", side_effect=spy):
            groups = find_duplicate_groups(
                self.db, keys=("format_hash",), tiebreak=("-id",)
            )
        # Book 2 has a unique format size so it must never be hashed.
        self.assertEqual(sorted(hashed), [(1, "EPUB"), (3, "EPUB")])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].rule, "format_hash")
        self.assertEqual(groups[0].canonical_id, 3)
        self.assertEqual(groups[0].book_ids, (3, 1))

    def test_invalid_rule_or_tiebreak_raises(self):
        from cquarry.integrity import find_duplicate_groups

        with self.assertRaises(ValueError):
            find_duplicate_groups(self.db, keys=())
        with self.assertRaises(ValueError):
            find_duplicate_groups(self.db, keys=("bogus",))
        with self.assertRaises(ValueError):
            find_duplicate_groups(self.db, tiebreak=("nope",))


class TestIntegrityRunner(unittest.TestCase):
    """Issue #339: one runner, one finding shape."""

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(root, "lib"))
        with WritableCalibreDB(self.path) as wdb:
            self.first = wdb.add_book("Twin", ["A"])
            self.second = wdb.add_book("Twin", ["A"])
            self.tagged = wdb.add_book("Solo", ["B"])
            wdb.set_tags(self.tagged, ["T"])
            wdb.set_series(self.first, "Saga", 1)
            wdb.set_series(self.tagged, "Saga", 4)

    def _run(self, **kwargs):
        with CalibreDB(self.path) as db:
            return run_integrity_checks(db, **kwargs)

    def test_defaults_match_the_predicates_and_skip_the_disk(self):
        report = self._run()
        names = [r.check for r in report.results]
        self.assertEqual(names, [c.name for c in INTEGRITY_CHECKS if c.default])
        self.assertNotIn("disk", {r.category for r in report.results})
        by_name = {r.check: r for r in report.results}
        with CalibreDB(self.path) as db:
            self.assertEqual(list(by_name["untagged"].book_ids), find_untagged(db))
        (gap,) = by_name["series_gaps"].findings
        self.assertEqual(gap.book_ids, (self.first, self.tagged))
        self.assertEqual(gap.detail, (("missing", (2, 3)), ("series", "Saga")))
        (twins,) = by_name["duplicate_books"].findings
        self.assertEqual(twins.book_ids, (self.first, self.second))

    def test_every_registered_check_runs_and_serializes(self):
        report = self._run(
            checks=[c.name for c in INTEGRITY_CHECKS], deprecated_formats=["LIT"]
        )
        self.assertEqual(len(report.results), len(INTEGRITY_CHECKS))
        payload = report.to_dict()
        self.assertEqual(json.loads(json.dumps(payload)), payload)
        self.assertEqual(
            report,
            self._run(
                checks=[c.name for c in reversed(INTEGRITY_CHECKS)],
                deprecated_formats=["LIT"],
            ),
        )

    def test_scope_limits_books_but_keeps_group_members(self):
        report = self._run(
            checks=["untagged", "duplicate_books", "series_gaps"],
            book_ids=[self.second],
        )
        self.assertEqual(report.scope, (self.second,))
        untagged, twins, gaps = report.results
        self.assertEqual(untagged.book_ids, (self.second,))
        self.assertEqual(twins.book_ids, (self.first, self.second))
        self.assertEqual(gaps.findings, ())

    def test_scoped_disk_checks_look_only_at_selected_books(self):
        root = os.path.dirname(self.path)
        with WritableCalibreDB(self.path) as wdb:
            for book in (self.first, self.second):
                wdb.set_cover(book, _png(10, 10))
        sniffed = []

        def size(path):
            sniffed.append(path)
            return (10, 10)

        with mock.patch("cquarry.integrity.get_image_size", side_effect=size):
            report = self._run(checks="low_res_covers", book_ids=[self.first])
        self.assertEqual(len(sniffed), 1)
        (finding,) = report.results[0].findings
        self.assertEqual(finding.detail, (("height", 10), ("width", 10)))
        os.makedirs(os.path.join(root, "Stray"))
        self.assertTrue(self._run(checks=["library_disk"]).results[0].findings)
        report = self._run(checks=["library_disk"], book_ids=[self.first])
        self.assertEqual(report.results[0].findings, ())

    def test_bad_requests_are_refused(self):
        with self.assertRaisesRegex(ValueError, "'nope'.*Available: untagged"):
            self._run(checks=["untagged", "nope"])
        with self.assertRaisesRegex(ValueError, "deprecated_formats argument"):
            self._run(checks=["deprecated_formats"])
        with self.assertRaisesRegex(ValueError, "No such book IDs"):
            self._run(book_ids=[999])
        with self.assertRaises(TypeError):
            self._run(deprecated_formats="LIT")
        report = self._run(deprecated_formats=["LIT"])
        self.assertIn("deprecated_formats", [r.check for r in report.results])

    def test_detail_gives_the_stored_values(self):
        """Issue #558: a finding says which value caused it."""
        root = os.path.dirname(self.path)
        source = os.path.join(root, "source.epub")
        with open(source, "wb") as handle:
            handle.write(b"epub")
        with WritableCalibreDB(self.path) as wdb:
            wdb.add_format_file(self.first, "EPUB", source)
            wdb.set_languages(self.tagged, ["fra"])
            lost = wdb.catalogued_format_path(self.first, "EPUB")
        os.unlink(lost)
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            conn.create_function("title_sort", 1, lambda value: value)
            conn.execute("UPDATE books SET uuid = '' WHERE id = ?", (self.first,))
            conn.execute("UPDATE books SET uuid = 'nope' WHERE id = ?", (self.second,))
            conn.execute(
                "UPDATE books SET pubdate = '0101-01-01 00:00:00+00:00' WHERE id = ?",
                (self.first,),
            )
            conn.execute(
                "UPDATE books SET pubdate = '2001-01-01 00:00:00+00:00' WHERE id != ?",
                (self.first,),
            )
            codes = ("English", "de", "xq", "ENG", " fra ", " xyz ", "=english", "")
            for number, code in enumerate(codes, 900):
                conn.execute("INSERT INTO languages VALUES (?, ?, '')", (number, code))
                conn.execute(
                    "INSERT INTO books_languages_link (book, lang_code) VALUES (?, ?)",
                    (self.tagged, number),
                )
        names = [
            "invalid_uuids",
            "sentinel_pubdates",
            "bad_language_codes",
            "missing_format_files",
        ]
        report = self._run(checks=names)
        details = {
            (finding.check, finding.book_ids): dict(finding.detail)
            for result in report.results
            for finding in result.findings
        }
        languages = details.pop(("bad_language_codes", (self.tagged,)))
        self.assertEqual(
            dict(zip(languages["codes"], languages["suggested"], strict=True)),
            {
                "English": "eng",
                "de": "deu",
                "xq": None,
                "ENG": "eng",
                " fra ": "fra",
                # Unknown names and search terms get no suggestion (#590).
                " xyz ": None,
                "=english": None,
                "": None,
            },
        )
        relative = os.path.relpath(lost, root).replace(os.sep, "/")
        self.assertEqual(
            details,
            {
                ("invalid_uuids", (self.first,)): {"reason": "empty", "uuid": ""},
                ("invalid_uuids", (self.second,)): {
                    "reason": "malformed",
                    "uuid": "nope",
                },
                ("sentinel_pubdates", (self.first,)): {
                    "pubdate": "0101-01-01 00:00:00+00:00"
                },
                ("missing_format_files", (self.first,)): {
                    "formats": ("EPUB",),
                    "paths": (os.path.normcase(relative).replace(os.sep, "/"),),
                },
            },
        )
        scoped = self._run(checks=names, book_ids=[self.first])
        self.assertEqual(
            [f for r in scoped.results for f in r.findings],
            [
                f
                for r in report.results
                for f in r.findings
                if f.book_ids == (self.first,)
            ],
        )
        self.assertEqual(json.loads(json.dumps(report.to_dict())), report.to_dict())

    def test_detail_lists_every_missing_format_and_repeated_code(self):
        root = os.path.dirname(self.path)
        lost = []
        with WritableCalibreDB(self.path) as wdb:
            for fmt in ("EPUB", "PDF"):
                source = os.path.join(root, f"source.{fmt.lower()}")
                with open(source, "wb") as handle:
                    handle.write(b"book")
                wdb.add_format_file(self.first, fmt, source)
            wdb.save_original_format(self.first, "EPUB")
            for fmt in ("EPUB", "ORIGINAL_EPUB"):
                lost.append(wdb.catalogued_format_path(self.first, fmt))
        for path in lost:
            os.unlink(path)
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            conn.create_function("title_sort", 1, lambda value: value)
            conn.execute(
                "UPDATE books SET pubdate = '0100-01-01 00:00:00+00:00' WHERE id = ?",
                (self.first,),
            )
            # The link table takes one language once, but two codes for it.
            for number, code in ((900, "English"), (901, " english ")):
                conn.execute("INSERT INTO languages VALUES (?, ?, '')", (number, code))
                conn.execute(
                    "INSERT INTO books_languages_link (book, lang_code) VALUES (?, ?)",
                    (self.first, number),
                )
        report = self._run(
            checks=["missing_format_files", "sentinel_pubdates", "bad_language_codes"],
            book_ids=[self.first],
        )
        details = {r.check: dict(f.detail) for r in report.results for f in r.findings}
        self.assertEqual(
            details,
            {
                "missing_format_files": {
                    "formats": ("EPUB", "ORIGINAL_EPUB"),
                    "paths": tuple(
                        os.path.normcase(os.path.relpath(path, root)).replace(
                            os.sep, "/"
                        )
                        for path in lost
                    ),
                },
                "sentinel_pubdates": {"pubdate": "0100-01-01 00:00:00+00:00"},
                "bad_language_codes": {
                    "codes": ("English", " english "),
                    "suggested": ("eng", "eng"),
                },
            },
        )

    def test_a_scoped_run_filters_the_library_once(self):
        """Issue #592: every per-book check used to filter it again."""
        from cquarry import integrity

        with CalibreDB(self.path) as db:
            names = [*integrity._FLAG_CHECKS, "missing_format_files"]
            want = run_integrity_checks(db, checks=names, book_ids=[self.first])
            rows = integrity._ScopedRows(db, frozenset({self.first}))
            with (
                mock.patch.object(db, "get_all_books", wraps=db.get_all_books) as books,
                mock.patch.object(
                    db, "format_path_index", wraps=db.format_path_index
                ) as paths,
                mock.patch.object(integrity, "_ScopedRows", return_value=rows),
            ):
                again = run_integrity_checks(db, checks=names, book_ids=[self.first])
        self.assertEqual(again.results, want.results)
        # Once for the scope itself, once for the filtered rows.
        self.assertLessEqual(books.call_count, 2)
        self.assertLessEqual(paths.call_count, 1)

    def test_detail_survives_damaged_values(self):
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            conn.create_function("title_sort", 1, lambda value: value)
            conn.execute("UPDATE books SET uuid = x'41' WHERE id = ?", (self.first,))
            conn.execute("INSERT INTO languages VALUES (900, x'656e67', '')")
            conn.execute(
                "INSERT INTO books_languages_link (book, lang_code) VALUES (?, 900)",
                (self.first,),
            )
        report = self._run(checks=["invalid_uuids", "bad_language_codes"])
        json.dumps(report.to_dict())
        uuids, languages = (dict(r.findings[0].detail) for r in report.results)
        self.assertEqual(uuids, {"reason": "malformed", "uuid": "b'A'"})
        self.assertEqual(languages, {"codes": ("b'eng'",), "suggested": (None,)})

    def test_remediation_names_real_write_methods(self):
        for check in INTEGRITY_CHECKS:
            with self.subTest(check=check.name):
                self.assertIsInstance(check.remediation, tuple)
                for name in check.remediation:
                    self.assertTrue(callable(getattr(WritableCalibreDB, name)))
        unfixable = [c.name for c in INTEGRITY_CHECKS if not c.remediation]
        self.assertEqual(unfixable, ["invalid_uuids"])

    def test_registry_covers_every_predicate(self):
        from cquarry import integrity

        predicates = {
            name.removeprefix("find_").removeprefix("check_")
            for name in integrity.__all__
            if name.startswith(("find_", "check_"))
        }
        self.assertEqual({c.name for c in INTEGRITY_CHECKS}, predicates)


class TestIntegrity363Regressions(unittest.TestCase):
    """Issue #363: validation and the empty-scope short circuit."""

    def test_arguments_are_validated(self):
        import tempfile

        from cquarry.db import CalibreDB
        from cquarry.integrity import run_integrity_checks
        from cquarry.write import create_library

        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, True)
        path = create_library(root + "/lib")
        with CalibreDB(path) as db:
            for bad in (True, 0, -5):
                with self.assertRaises(ValueError):
                    run_integrity_checks(db, min_cover_dimension=bad)
            with self.assertRaises(ValueError):
                run_integrity_checks(
                    db, checks="deprecated_formats", deprecated_formats=["   "]
                )
            # An empty selection names no books: nothing runs, nothing finds.
            report = run_integrity_checks(db, book_ids=[])
            self.assertEqual(report.scope, ())
            self.assertTrue(all(r.findings == () for r in report.results))


if __name__ == "__main__":
    unittest.main()
