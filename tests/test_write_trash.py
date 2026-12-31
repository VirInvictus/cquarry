"""WritableCalibreDB write_trash tests (split from tests/test_write.py, issue #166; method names kept)."""

"""Tests for the opt-in write module (cquarry.write).

The fixture recreates the trigger hazards that make blind writes fail against
a real Calibre library: books_insert_trg calls the title_sort() and uuid4()
SQL functions, which only exist after register_udfs().
"""

import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from cquarry._write_paths import _QueuedCallback
from cquarry._write_trash import _read_trash_opf
from cquarry.write import (
    WritableCalibreDB,
    create_library,
    register_udfs,
)


class TestTrashLifecycle(unittest.TestCase):
    """C.5: list_trash / empty_trash / expire_trash (1.20)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        self.trash = os.path.join(self.temp_dir, ".caltrash")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _entry(self, category, book_id, files=("x.epub",), age_seconds=0.0):
        path = os.path.join(self.trash, category, str(book_id))
        os.makedirs(path, exist_ok=True)
        for name in files:
            with open(os.path.join(path, name), "wb") as f:
                f.write(b"D")
        old = time.time() - age_seconds
        os.utime(path, (old, old))

    def _wdb(self):
        return WritableCalibreDB(self.db_path)

    def test_empty_trash_removes_everything_and_recreates(self):
        self._entry("b", 3)
        self._entry("b", 4, files=("a.epub", "cover.jpg"))
        self._entry("f", 2, files=("EPUB",))
        with self._wdb() as wdb:
            n = wdb.empty_trash()
        self.assertEqual(n, 3)
        self.assertEqual(wdb.list_trash(), [])
        self.assertTrue(os.path.isdir(os.path.join(self.trash, "b")))
        self.assertTrue(os.path.isdir(os.path.join(self.trash, "f")))

    def test_list_trash_inventories_both_categories(self):
        self._entry("b", 7, files=("One - X.epub", "cover.jpg"))
        self._entry("f", 3, files=("EPUB", "MOBI"))
        with self._wdb() as wdb:
            entries = wdb.list_trash()
        by = {(e["category"], e["book_id"]): e for e in entries}
        self.assertEqual(by[("book", 7)]["files"], ["One - X.epub", "cover.jpg"])
        self.assertEqual(by[("format", 3)]["files"], ["EPUB", "MOBI"])

    def test_expire_trash_honors_age(self):
        self._entry("b", 1, age_seconds=40 * 86400)  # older than 14 days
        self._entry("b", 2, age_seconds=1 * 86400)  # fresh enough
        with self._wdb() as wdb:
            n = wdb.expire_trash()  # upstream's 14-day default
        self.assertEqual(n, 1)
        self.assertEqual([e["book_id"] for e in wdb.list_trash()], [2])

    def test_expire_trash_timedelta_and_zero_meaning(self):
        self._entry("b", 1, age_seconds=3600)
        with self._wdb() as wdb:
            n = wdb.expire_trash(timedelta(days=30))
        self.assertEqual(n, 0)  # an hour old is far under 30 days
        n = wdb.expire_trash(0)  # <= 0 expires everything, like upstream
        self.assertEqual(n, 1)

    def test_expire_trash_counts_only_actual_removals(self):
        # The six-lens-audit LOW: an entry whose removal fails (here: a
        # read-only entry directory, unwritable for the runner user) used
        # to be counted as removed.
        self._entry("b", 1, age_seconds=40 * 86400)
        self._entry("b", 2, age_seconds=40 * 86400)
        stuck = os.path.join(self.trash, "b", "2")
        os.chmod(stuck, 0o500)  # no write bit: rmtree cannot unlink inside
        try:
            with self._wdb() as wdb:
                self.assertEqual(wdb.expire_trash(), 1)
                self.assertEqual([e["book_id"] for e in wdb.list_trash()], [2])
        finally:
            os.chmod(stuck, 0o700)  # let tearDown's rmtree work

    def test_missing_trash_is_an_honest_zero(self):
        with self._wdb() as wdb:
            self.assertEqual(wdb.empty_trash(), 0)
            self.assertEqual(wdb.expire_trash(), 0)
            self.assertEqual(wdb.list_trash(), [])


class TestTrashNeverMaterializes(unittest.TestCase):
    """L2 polish: empty/expire on a library with no trash must not
    materialize a .caltrash tree."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        self.trash = os.path.join(self.temp_dir, ".caltrash")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_empty_operations_never_materialize_trash(self):
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertEqual(wdb.empty_trash(), 0)
            self.assertEqual(wdb.expire_trash(), 0)
        self.assertFalse(os.path.isdir(self.trash))


class TestRestoreFromTrash(unittest.TestCase):
    """The Phase 14 restore-from-trash verbs (1.24): a trashed book or
    format is not a dead end. The book half rebuilds the row from the
    sidecar metadata.opf Calibre keeps in every book directory."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        register_udfs(conn)  # the seed INSERT fires books_insert_trg
        conn.executescript(
            """
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, title TEXT, sort TEXT, author_sort TEXT,
                timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, uuid TEXT, path TEXT,
                last_modified TEXT
            );
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER UNIQUE);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT UNIQUE);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE custom_columns (
                id INTEGER PRIMARY KEY, label TEXT UNIQUE, name TEXT, datatype TEXT,
                editable BOOL DEFAULT 1, display TEXT DEFAULT '{}',
                is_multiple BOOL DEFAULT 0, normalized BOOL DEFAULT 0
            );
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT, UNIQUE(book, type));
            CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, text TEXT, UNIQUE(book));
            CREATE TABLE metadata_dirtied (id INTEGER PRIMARY KEY, book INTEGER NOT NULL, UNIQUE(book));
            CREATE TRIGGER books_insert_trg AFTER INSERT ON books
            BEGIN
                UPDATE books SET sort = title_sort(NEW.title),
                    uuid = uuid4() WHERE id = NEW.id;
            END;
            CREATE TRIGGER books_delete_trg AFTER DELETE ON books
            BEGIN
                DELETE FROM books_authors_link WHERE book = OLD.id;
                DELETE FROM books_tags_link WHERE book = OLD.id;
                DELETE FROM books_publishers_link WHERE book = OLD.id;
                DELETE FROM books_series_link WHERE book = OLD.id;
                DELETE FROM books_ratings_link WHERE book = OLD.id;
                DELETE FROM books_languages_link WHERE book = OLD.id;
                DELETE FROM data WHERE book = OLD.id;
            END;
            INSERT INTO books (id, title, path) VALUES (1, 'Keeper', 'Keeper, A (1)');
            INSERT INTO authors VALUES (1, 'Alive Author', 'Author, Alive');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1);
            """
        )
        conn.commit()
        conn.close()
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        fts.executescript(
            """
            CREATE TABLE dirtied_formats (id INTEGER PRIMARY KEY,
                book INTEGER NOT NULL, format TEXT NOT NULL COLLATE NOCASE,
                in_progress INTEGER NOT NULL DEFAULT FALSE, UNIQUE(book, format));
            """
        )
        fts.commit()
        fts.close()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _sql(self, query):
        conn = sqlite3.connect(self.db_path)
        try:
            return [tuple(r) for r in conn.execute(query).fetchall()]
        finally:
            conn.close()

    def _write_opf(self, book_dir, title="The Doomed Title"):
        # A Calibre-shaped sidecar OPF (namespaced, like the real backups).
        opf = f"""<?xml version='1.0' encoding='utf-8'?>
<package version="2.0" xmlns="http://www.idpf.org/2007/opf" unique-identifier="uuid_id">
    <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
        <dc:title>{title}</dc:title>
        <dc:creator opf:role="aut" opf:file-as="Author, Doomed">Doomed Author</dc:creator>
        <dc:subject>Doomed Tag</dc:subject>
        <dc:identifier opf:scheme="uuid">doomed-uuid-123</dc:identifier>
        <dc:identifier opf:scheme="ISBN">9780123456789</dc:identifier>
        <dc:description>&lt;p&gt;Doomed comments.&lt;/p&gt;</dc:description>
        <dc:publisher>Doomed Pub</dc:publisher>
        <dc:language>eng</dc:language>
        <dc:date>2020-05-01T00:00:00+00:00</dc:date>
        <meta name="calibre:title_sort" content="Doomed Title, The"/>
        <meta name="calibre:author_sort" content="Author, Doomed"/>
        <meta name="calibre:timestamp" content="2021-06-01T12:00:00+00:00"/>
        <meta name="calibre:series" content="Doomed Series"/>
        <meta name="calibre:series_index" content="2.0"/>
        <meta name="calibre:rating" content="8"/>
    </metadata>
    <guide/>
</package>
"""
        with open(os.path.join(book_dir, "metadata.opf"), "w") as f:
            f.write(opf)

    def _seed_book_dir(self, book_id, title="The Doomed Title", *, opf=True):
        rel = f"Doomed Author/{title} ({book_id})"
        book_dir = os.path.join(self.temp_dir, *rel.split("/"))
        os.makedirs(book_dir, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE books SET path = ?, uuid = ? WHERE id = ?",
            (rel, "doomed-uuid-123", book_id),
        )
        conn.commit()
        conn.close()
        with open(os.path.join(book_dir, f"{title} - Doomed Author.epub"), "w") as f:
            f.write("xxxxx")
        with open(os.path.join(book_dir, "cover.jpg"), "w") as f:
            f.write("cover")
        if opf:
            self._write_opf(book_dir, title)
        return rel, book_dir

    def test_trash_verbs_validate_ids_and_format_codes(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaisesRegex(ValueError, "book ID"):
                wdb.delete_trash_entry(-1, "b")
            with self.assertRaisesRegex(ValueError, "book ID"):
                wdb.copy_book_from_trash(True, self.temp_dir)
            with self.assertRaisesRegex(ValueError, "format code"):
                wdb.copy_format_from_trash(1, "bad format", self.temp_dir)
            with self.assertRaisesRegex(ValueError, "format code"):
                wdb.move_format_from_trash(1, "bad format")

    def test_copy_trashed_book_skips_directory_junctions(self):
        from unittest.mock import patch

        root = Path(self.temp_dir)
        trash = root / ".caltrash/b/3"
        (trash / "directory").mkdir(parents=True)
        (trash / "metadata.opf").write_bytes(b"metadata")
        dest = root / "rescued"
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch(
                "os.path.isjunction",
                side_effect=lambda path: Path(path).name == "directory",
            ),
        ):
            wdb.copy_book_from_trash(3, dest)
        self.assertFalse((dest / "directory").exists())
        self.assertEqual((dest / "metadata.opf").read_bytes(), b"metadata")

    def test_restore_keeps_bookkeeping_and_collision_files_out_of_catalog(self):

        trashed = Path(self.temp_dir) / ".caltrash/b/3"
        trashed.mkdir(parents=True)
        self._write_opf(trashed)
        stem = "The Doomed Title - Doomed Author"
        (trashed / f"{stem}.epub").write_bytes(b"primary")
        (trashed / f"{stem}.collision-1.epub").write_bytes(b"secondary")
        (trashed / "metadata.json").write_text("{}")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(3)
        self.assertEqual(self._sql("SELECT format, name FROM data"), [("EPUB", stem)])
        book_path = self._sql("SELECT path FROM books WHERE id = 3")[0][0]
        restored = Path(self.temp_dir) / book_path
        self.assertEqual((restored / f"{stem}.epub").read_bytes(), b"primary")
        self.assertEqual(
            (restored / f"{stem}.collision-1.epub").read_bytes(), b"secondary"
        )
        self.assertTrue((restored / "metadata.json").is_file())

    def test_restore_defaults_timestamp_and_leaves_png_only_cover_uncatalogued(self):
        from unittest.mock import patch

        trashed = Path(self.temp_dir) / ".caltrash/b/3"
        trashed.mkdir(parents=True)
        (trashed / "metadata.opf").write_text(
            "<package><metadata><title>Restored</title></metadata></package>"
        )
        (trashed / "cover.png").write_bytes(b"legacy cover")
        now = "2026-12-10 17:00:00+00:00"
        with (
            WritableCalibreDB(self.db_path) as wdb,
            patch.object(wdb, "_now", return_value=now),
        ):
            wdb.move_book_from_trash(3)
        self.assertEqual(
            self._sql("SELECT timestamp, has_cover FROM books WHERE id = 3"), [(now, 0)]
        )

    def test_move_book_round_trip(self):
        rel, book_dir = self._seed_book_dir(3)
        with WritableCalibreDB(self.db_path) as wdb:
            # A live row with the satellites, like a real doomed book.
            wdb.conn.execute(
                "INSERT INTO books (id, title, series_index, author_sort, path, "
                "pubdate, timestamp) VALUES (3, 'The Doomed Title', 2.0, "
                "'Author, Doomed', ?, '2020-05-01 00:00:00+00:00', "
                "'2021-06-01 12:00:00+00:00')",
                (rel,),
            )
            wdb.conn.commit()  # the raw INSERT opened an implicit transaction
            wdb.set_authors(3, ["Doomed Author"])
            wdb.set_author_sort(3, "Author, Doomed")
            with wdb.batch():
                wdb.conn.execute(
                    "UPDATE books SET uuid = ? WHERE id = 3", ("doomed-uuid-123",)
                )
            wdb.add_tag(3, "Doomed Tag")
            wdb.set_publisher(3, "Doomed Pub")
            wdb.set_series(3, "Doomed Series", 2.0)
            wdb.set_rating(3, 4.0)
            wdb.set_languages(3, ["eng"])
            wdb.set_identifier(3, "isbn", "9780123456789")
            wdb.set_comments(3, "<p>Doomed comments.</p>")
            wdb.add_format(3, "EPUB", "The Doomed Title - Doomed Author", 5)
            wdb.remove_book(3, delete_files="trash")
        # The trash half: rows gone, directory parked in .caltrash/b/3.
        self.assertEqual(self._sql("SELECT id FROM books"), [(1,)])
        self.assertFalse(os.path.isdir(book_dir))
        trashed = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        self.assertTrue(os.path.isfile(os.path.join(trashed, "metadata.opf")))
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(3)
        # The row is back with the OPF's values, original id and uuid.
        row = self._sql(
            "SELECT title, sort, author_sort, uuid, path, series_index, "
            "has_cover, pubdate, timestamp FROM books WHERE id = 3"
        )[0]
        self.assertEqual(row[0], "The Doomed Title")
        self.assertEqual(row[1], "Doomed Title, The")
        self.assertEqual(row[2], "Author, Doomed")
        self.assertEqual(row[3], "doomed-uuid-123")
        self.assertEqual(row[4], rel)
        self.assertEqual(row[5], 2.0)
        self.assertEqual(row[6], 1)
        self.assertEqual(row[7], "2020-05-01 00:00:00+00:00")
        self.assertEqual(row[8], "2021-06-01 12:00:00+00:00")
        # Links rebuilt; the fresh author row defaults sort to the display
        # name while the book's author_sort keeps the OPF's file-as.
        self.assertEqual(
            self._sql("SELECT name FROM authors WHERE id > 1"), [("Doomed Author",)]
        )
        self.assertEqual(self._sql("SELECT name FROM tags"), [("Doomed Tag",)])
        self.assertEqual(self._sql("SELECT name FROM publishers"), [("Doomed Pub",)])
        self.assertEqual(self._sql("SELECT name FROM series"), [("Doomed Series",)])
        self.assertEqual(self._sql("SELECT rating FROM ratings"), [(8,)])
        self.assertEqual(self._sql("SELECT lang_code FROM languages"), [("eng",)])
        self.assertEqual(
            self._sql("SELECT type, val FROM identifiers WHERE book = 3"),
            [("isbn", "9780123456789")],
        )
        self.assertEqual(
            self._sql("SELECT text FROM comments WHERE book = 3"),
            [("<p>Doomed comments.</p>",)],
        )
        # The format row and the files came home; the trash entry is gone.
        self.assertEqual(
            self._sql(
                "SELECT format, uncompressed_size, name FROM data WHERE book = 3"
            ),
            [("EPUB", 5, "The Doomed Title - Doomed Author")],
        )
        self.assertTrue(
            os.path.isfile(
                os.path.join(book_dir, "The Doomed Title - Doomed Author.epub")
            )
        )
        self.assertTrue(os.path.isfile(os.path.join(book_dir, "cover.jpg")))
        self.assertFalse(os.path.exists(trashed))
        # OPF resync queued (Calibre regenerates the sidecar) and the
        # restored format queued for FTS re-extraction.
        self.assertEqual(self._sql("SELECT book FROM metadata_dirtied"), [(3,)])
        fts = sqlite3.connect(os.path.join(self.temp_dir, "full-text-search.db"))
        try:
            queued = sorted(fts.execute("SELECT book, format FROM dirtied_formats"))
        finally:
            fts.close()
        self.assertIn((3, "EPUB"), queued)

    def test_move_book_refuses_a_live_id_and_keeps_the_entry(self):
        _rel, book_dir = self._seed_book_dir(3)
        trashed = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        os.makedirs(os.path.dirname(trashed), exist_ok=True)
        shutil.move(book_dir, trashed)
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.move_book_from_trash(1)
        self.assertTrue(os.path.isdir(trashed))

    def test_move_book_missing_entry_and_missing_opf_raise(self):
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.move_book_from_trash(9)  # no entry at all
        # An entry without the sidecar OPF cannot rebuild a row.
        entry = os.path.join(self.temp_dir, ".caltrash", "b", "9")
        os.makedirs(entry)
        with open(os.path.join(entry, "x.epub"), "w") as f:
            f.write("x")
        with (
            WritableCalibreDB(self.db_path) as wdb,
            self.assertRaises(ValueError),
        ):
            wdb.move_book_from_trash(9)
        self.assertEqual(self._sql("SELECT COUNT(*) FROM books WHERE id = 9"), [(0,)])

    # ------------------------------------------------------------------
    # Issue #17: real Calibre sidecars qualify the creator role in the
    # OPF namespace (opf:role="edt"); reading only the bare attribute
    # defaulted every creator to "aut" and promoted editors and
    # translators to authors on restore.
    # ------------------------------------------------------------------

    _NAMESPACED_OPF = (
        "<?xml version='1.0' encoding='utf-8'?>\n"
        '<package xmlns="http://www.idpf.org/2007/opf"'
        ' unique-identifier="uuid_id" version="2.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:opf="http://www.idpf.org/2007/opf">\n'
        "    <dc:title>Role Test</dc:title>\n"
        '    <dc:creator opf:role="aut">Real Author</dc:creator>\n'
        '    <dc:creator opf:role="edt">Some Editor</dc:creator>\n'
        '    <dc:creator opf:role="trl">Some Translator</dc:creator>\n'
        '    <dc:identifier opf:scheme="UUID">role-test-uuid</dc:identifier>\n'
        "  </metadata>\n"
        "</package>"
    )

    def test_read_trash_opf_namespaced_creator_roles(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "metadata.opf")
            with open(path, "w", encoding="utf-8") as f:
                f.write(self._NAMESPACED_OPF)
            parsed = _read_trash_opf(path)
        self.assertEqual(parsed["authors"], ["Real Author"])
        self.assertEqual(parsed["uuid"], "role-test-uuid")

    def test_read_trash_opf_bare_roles_still_parse(self):
        # The unprefixed spellings keep working for bare fixtures.
        bare = self._NAMESPACED_OPF.replace('opf:role="', 'role="').replace(
            'opf:scheme="', 'scheme="'
        )
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "metadata.opf")
            with open(path, "w", encoding="utf-8") as f:
                f.write(bare)
            parsed = _read_trash_opf(path)
        self.assertEqual(parsed["authors"], ["Real Author"])

    def test_restore_reads_namespaced_creator_roles(self):
        rel, _book_dir = self._seed_book_dir(3)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO books (id, title, series_index, author_sort, path) "
                "VALUES (3, 'Role Test', 1.0, 'Author, Real', ?)",
                (rel,),
            )
            wdb.conn.commit()  # the raw INSERT opened an implicit transaction
            wdb.set_authors(3, ["Real Author"])
            wdb.remove_book(3, delete_files="trash")
        # Overwrite the sidecar with the real Calibre shape (namespaced
        # roles, one editor and one translator along for the ride).
        opf_path = os.path.join(self.temp_dir, ".caltrash", "b", "3", "metadata.opf")
        with open(opf_path, "w", encoding="utf-8") as f:
            f.write(self._NAMESPACED_OPF)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(3)
        # Only the aut creator becomes an author row.
        self.assertEqual(
            self._sql("SELECT name FROM authors WHERE id > 1"),
            [("Real Author",)],
        )

    def test_restore_with_piped_creator_lands_at_committed_path(self):
        # Issue #16, path C: a piped OPF creator makes set_authors'
        # display normalization re-lay books.path; the restore's
        # directory move must land at the committed path, not the
        # pre-setter raw-creator guess.
        rel, _book_dir = self._seed_book_dir(3)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO books (id, title, series_index, author_sort, path) "
                "VALUES (3, 'Pipe Test', 1.0, 'Leckie, Ann', ?)",
                (rel,),
            )
            wdb.conn.commit()  # the raw INSERT opened an implicit transaction
            wdb.set_authors(3, ["Leckie, Ann"])
            wdb.remove_book(3, delete_files="trash")
        opf_path = os.path.join(self.temp_dir, ".caltrash", "b", "3", "metadata.opf")
        with open(opf_path, "w", encoding="utf-8") as f:
            f.write(
                "<?xml version='1.0' encoding='utf-8'?>\n"
                '<package xmlns="http://www.idpf.org/2007/opf"'
                ' unique-identifier="uuid_id" version="2.0">\n'
                '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"'
                ' xmlns:opf="http://www.idpf.org/2007/opf">\n'
                "    <dc:title>Pipe Test</dc:title>\n"
                '    <dc:creator opf:role="aut">Leckie| Ann</dc:creator>\n'
                '    <dc:identifier opf:scheme="UUID">pipe-test-uuid</dc:identifier>\n'
                "  </metadata>\n"
                "</package>"
            )
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(3)
        final_path = self._sql("SELECT path FROM books WHERE id = 3")[0][0]
        # The committed path is the display form (set_authors normalized
        # the pipe); the directory sits exactly there.
        self.assertEqual(final_path, "Leckie, Ann/Pipe Test (3)")
        self.assertTrue(os.path.isdir(os.path.join(self.temp_dir, final_path)))
        self.assertFalse(
            os.path.exists(os.path.join(self.temp_dir, "Leckie| Ann", "Pipe Test (3)"))
        )

    def test_move_back_retry_skips_consumed_source(self):
        # Issue #16 review: the restore's move re-runs on a retried flush
        # (a stale queue survives a failed flush by design), and without a
        # source guard the retry rmtree'd the restored, committed book's
        # directory -- data loss one flush failure away.
        rel, book_dir = self._seed_book_dir(3)
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.conn.execute(
                "INSERT INTO books (id, title, series_index, author_sort, path) "
                "VALUES (3, 'Retry Test', 1.0, 'Author, Real', ?)",
                (rel,),
            )
            wdb.conn.commit()  # the raw INSERT opened an implicit transaction
            wdb.set_authors(3, ["Real Author"])
            book_dir = wdb._book_dir_path(3)
            wdb.remove_book(3, delete_files="trash")
        wdb = WritableCalibreDB(self.db_path)
        with self.assertRaises(OSError), wdb.batch():
            wdb.move_book_from_trash(3)

            def boom():
                raise OSError("transient")

            wdb._pending_post_commit.append(_QueuedCallback(boom))
        # The exit flush ran the restore's move and retained the failing entry.
        trash_dir = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        self.assertFalse(os.path.isdir(trash_dir))  # moved out
        self.assertTrue(os.path.isdir(book_dir))  # and landed
        # The retry leaves the restored directory intact.
        with self.assertRaises(OSError):
            wdb._flush_pending_post_commit()
        self.assertTrue(os.path.isdir(book_dir))
        wdb._pending_post_commit.clear()
        wdb.close()

    def test_move_book_inside_failed_batch_rolls_back(self):
        _rel, book_dir = self._seed_book_dir(3)
        trashed = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        os.makedirs(os.path.dirname(trashed), exist_ok=True)
        shutil.move(book_dir, trashed)
        with (
            self.assertRaises(ValueError),
            WritableCalibreDB(self.db_path) as wdb,
            wdb.batch(),
        ):
            wdb.move_book_from_trash(3)
            wdb.remove_book(999)  # fails the pass
        self.assertEqual(self._sql("SELECT id FROM books"), [(1,)])
        self.assertTrue(os.path.isdir(trashed))

    def test_move_format_from_trash_round_trip(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) "
            "VALUES (1, 'MOBI', 3, 'Keeper - Alive Author')"
        )
        conn.commit()
        conn.close()
        entry = os.path.join(self.temp_dir, ".caltrash", "f", "1")
        os.makedirs(entry)
        with open(os.path.join(entry, "epub"), "w") as f:
            f.write("xxxxxxxxx")  # 9 bytes
        with open(os.path.join(entry, "metadata.json"), "w") as f:
            f.write("{}")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.move_format_from_trash(1, "epub"))
        # The row uses the book's surviving stem; the file sits beside the
        # MOBI; the entry (only metadata.json left) is cleaned up.
        self.assertEqual(
            self._sql(
                "SELECT format, uncompressed_size, name FROM data "
                "WHERE book = 1 AND format = 'EPUB'"
            ),
            [("EPUB", 9, "Keeper - Alive Author")],
        )
        self.assertTrue(
            os.path.isfile(
                os.path.join(
                    self.temp_dir, "Keeper, A (1)", "Keeper - Alive Author.epub"
                )
            )
        )
        self.assertFalse(os.path.exists(entry))

    def test_restoring_one_legacy_format_keeps_the_other_format_in_trash(self):

        trash = Path(self.temp_dir) / ".caltrash/f/1"
        trash.mkdir(parents=True)
        (trash / "epub").write_bytes(b"restored")
        (trash / "pdf").write_bytes(b"keep")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.move_format_from_trash(1, "epub"))
        self.assertFalse((trash / "epub").exists())
        self.assertEqual((trash / "pdf").read_bytes(), b"keep")

    def test_move_format_from_trash_missing_targets_raise(self):
        with WritableCalibreDB(self.db_path) as wdb:
            with self.assertRaises(ValueError):
                wdb.move_format_from_trash(99, "epub")  # unknown book
            with self.assertRaises(ValueError):
                wdb.move_format_from_trash(1, "epub")  # no trash entry

    def test_copy_verbs_leave_the_database_alone(self):
        _rel, book_dir = self._seed_book_dir(3)
        book_entry = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        os.makedirs(os.path.dirname(book_entry), exist_ok=True)
        shutil.move(book_dir, book_entry)
        entry = os.path.join(self.temp_dir, ".caltrash", "f", "3")
        os.makedirs(entry)
        with open(os.path.join(entry, "epub"), "w") as f:
            f.write("epubbytes")
        with WritableCalibreDB(self.db_path) as wdb:
            dest_fmt = wdb.copy_format_from_trash(
                3, "EPUB", os.path.join(self.temp_dir, "rescued.epub")
            )
            dest_book = wdb.copy_book_from_trash(
                3, os.path.join(self.temp_dir, "rescued-book")
            )
        self.assertTrue(os.path.isfile(dest_fmt))
        self.assertTrue(os.path.isfile(os.path.join(dest_book, "metadata.opf")))
        self.assertEqual(self._sql("SELECT COUNT(*) FROM data"), [(0,)])
        # Both entries are still in the trash.
        self.assertTrue(os.path.isdir(book_entry))
        self.assertTrue(os.path.isfile(os.path.join(entry, "epub")))

    def test_delete_trash_entry(self):
        entry = os.path.join(self.temp_dir, ".caltrash", "b", "3")
        os.makedirs(entry)
        with open(os.path.join(entry, "x.epub"), "w") as f:
            f.write("x")
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertTrue(wdb.delete_trash_entry(3, "b"))
            self.assertFalse(wdb.delete_trash_entry(3, "b"))  # already gone
            with self.assertRaises(ValueError):
                wdb.delete_trash_entry(3, "z")  # invalid category
        self.assertFalse(os.path.exists(entry))

    def test_trash_verbs_do_not_materialize_a_trash_tree(self):
        # The 1.20.1 LOW rule holds for the restore family too: a library
        # that never trashed gains no .caltrash directories.
        with WritableCalibreDB(self.db_path) as wdb:
            self.assertFalse(wdb.delete_trash_entry(1, "b"))
            with self.assertRaises(ValueError):
                wdb.copy_book_from_trash(1, os.path.join(self.temp_dir, "x"))
        self.assertFalse(os.path.exists(os.path.join(self.temp_dir, ".caltrash")))


class TestTrashEntryGuards(unittest.TestCase):
    """Issues #244/#248: the fresh trash OPF follows a pending path
    repair, and a trash entry carrying a symlink anywhere beneath it is
    refused instead of promoted into the live library."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        self.lib = lib

    def test_update_path_then_trash_keeps_the_fresh_opf(self):
        from cquarry.write import WritableCalibreDB

        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Old Title", ["Alice"])
            wrong = os.path.join(self.lib, "Alice", "Wrong Dir (1)")
            os.rename(os.path.join(self.lib, "Alice", "Old Title (1)"), wrong)
            wdb.conn.execute(
                "UPDATE books SET path = 'Alice/Wrong Dir (1)' WHERE id = ?", (bid,)
            )
            wdb.conn.commit()
            with wdb.batch():
                wdb.update_path(bid)
                wdb.remove_book(bid, delete_files="trash")
        self.assertTrue(
            os.path.isfile(
                os.path.join(self.lib, ".caltrash", "b", "1", "metadata.opf")
            )
        )
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.move_book_from_trash(1)
        self.assertTrue(
            os.path.isfile(
                os.path.join(self.lib, "Alice", "Old Title (1)", "metadata.opf")
            )
        )

    def test_unreadable_trash_tree_refuses_before_restoring(self):
        with WritableCalibreDB(self.db_path) as wdb:
            book = wdb.add_book("Book", ["Alice"])
            wdb.remove_book(book, delete_files="trash")
            entry = Path(self.lib) / ".caltrash" / "b" / str(book)

            def inaccessible(directory, *, onerror=None):
                if onerror is not None:
                    onerror(
                        PermissionError(13, "Access denied", str(entry / "unreadable"))
                    )
                return iter(())

            with (
                patch("cquarry._write_trash.os.walk", side_effect=inaccessible),
                self.assertRaisesRegex(ValueError, "cannot inspect"),
            ):
                wdb.move_book_from_trash(book)
            self.assertTrue(entry.is_dir())
            self.assertIsNone(
                wdb.conn.execute(
                    "SELECT id FROM books WHERE id = ?", (book,)
                ).fetchone()
            )

    def test_move_from_trash_refuses_a_symlink_entry(self):
        from cquarry.write import WritableCalibreDB

        outside = os.path.join(self.temp_dir, "secret.txt")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("secret")
        with WritableCalibreDB(self.db_path) as wdb:
            bid = wdb.add_book("Book", ["Alice"])
            wdb.remove_book(bid, delete_files="trash")
            os.symlink(
                outside, os.path.join(self.lib, ".caltrash", "b", str(bid), "sneaky")
            )
        with WritableCalibreDB(self.db_path) as wdb, self.assertRaises(ValueError):
            wdb.move_book_from_trash(bid)
        self.assertFalse(
            os.path.islink(os.path.join(self.lib, "Alice", "Book (1)", "sneaky"))
        )


class TestDeferredTrashConflicts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db_path = create_library(self.root / "library")
        self.writer = self.enterContext(WritableCalibreDB(self.db_path))
        fixture = self.root / "fixture.epub"
        fixture.write_bytes(b"fixture")
        self.book = self.writer.add_book("Book", ["Author"], formats=[fixture])

    def test_duplicate_format_restore_refuses_and_can_be_retried(self):
        wdb = self.writer
        wdb.remove_format(self.book, "EPUB", delete_files="trash")
        with self.assertRaisesRegex(ValueError, "separate batch"), wdb.batch():
            wdb.move_format_from_trash(self.book, "EPUB")
            wdb.move_format_from_trash(self.book, "EPUB")
        self.assertEqual(wdb.pending_file_operations(), ())
        self.assertTrue(wdb.move_format_from_trash(self.book, "EPUB"))
        self.assertEqual(
            Path(wdb.catalogued_format_path(self.book, "EPUB")).read_bytes(), b"fixture"
        )

    def test_late_trash_directory_collision_preserves_both_directories(self):
        wdb = self.writer
        source = Path(wdb.book_dir_path(self.book))
        target = Path(self.db_path).parent / ".caltrash" / "b" / str(self.book)
        with self.assertRaisesRegex(ValueError, "already occupied"), wdb.batch():
            wdb.remove_book(self.book, delete_files="trash")
            target.mkdir(parents=True)
            (target / "extra.txt").write_bytes(b"keep")
        self.assertTrue(source.is_dir())
        self.assertEqual({p.name for p in target.iterdir()}, {"extra.txt"})
        self.assertEqual((target / "extra.txt").read_bytes(), b"keep")
        self.assertEqual(
            [op.action for op in wdb.pending_file_operations()], ["removal"]
        )
        (target / "extra.txt").unlink()
        target.rmdir()
        self.assertEqual(wdb.flush_pending_file_operations(), 1)
        self.assertTrue((target / "metadata.opf").is_file())

    def test_book_restore_refuses_an_occupied_destination(self):
        # Issue #326: the restore used to rmtree whatever held the path.
        wdb = self.writer
        target = Path(wdb.book_dir_path(self.book))
        trash = Path(self.db_path).parent / ".caltrash" / "b" / str(self.book)
        outside = self.root / "outside"
        outside.mkdir()

        def marker_directory():
            target.mkdir()
            (target / "precious.txt").write_text("keep")

        cases = {
            "directory with files": marker_directory,
            "empty directory": target.mkdir,
            "regular file": lambda: target.write_text("keep"),
            "symlink": lambda: target.symlink_to(outside),
            "dangling symlink": lambda: target.symlink_to(self.root / "gone"),
        }
        wdb.remove_book(self.book, delete_files="trash")
        trashed = sorted(p.name for p in trash.iterdir())
        for name, occupy in cases.items():
            with self.subTest(name):
                target.parent.mkdir(exist_ok=True)
                occupy()
                before = target.lstat()
                with self.assertRaises(ValueError):
                    wdb.move_book_from_trash(self.book)
                self.assertTrue(os.path.samestat(before, target.lstat()))
                self.assertEqual(wdb.pending_file_operations(), ())
                self.assertIsNone(
                    wdb.conn.execute(
                        "SELECT 1 FROM books WHERE id = ?", (self.book,)
                    ).fetchone()
                )
                self.assertEqual(sorted(p.name for p in trash.iterdir()), trashed)
                if target.is_symlink() or target.is_file():
                    target.unlink()
                else:
                    if name == "directory with files":
                        self.assertEqual((target / "precious.txt").read_text(), "keep")
                    shutil.rmtree(target)
        wdb.move_book_from_trash(self.book)
        self.assertTrue((target / "metadata.opf").is_file())

    def test_book_restore_refuses_a_path_another_book_claims(self):
        wdb = self.writer
        rel = wdb.conn.execute(
            "SELECT path FROM books WHERE id = ?", (self.book,)
        ).fetchone()[0]
        wdb.remove_book(self.book, delete_files="trash")
        other = wdb.add_book("Other", ["Author"])
        wdb.conn.execute("UPDATE books SET path = ? WHERE id = ?", (rel, other))
        wdb.conn.commit()
        with self.assertRaisesRegex(ValueError, "already occupied"):
            wdb.move_book_from_trash(self.book)
        self.assertEqual(
            [r[0] for r in wdb.conn.execute("SELECT id FROM books")], [other]
        )

    def test_late_restore_collision_keeps_both_and_stays_queued(self):
        wdb = self.writer
        target = Path(wdb.book_dir_path(self.book))
        trash = Path(self.db_path).parent / ".caltrash" / "b" / str(self.book)
        wdb.remove_book(self.book, delete_files="trash")
        with self.assertRaisesRegex(ValueError, "already occupied"), wdb.batch():
            wdb.move_book_from_trash(self.book)
            target.mkdir(parents=True)
            (target / "precious.txt").write_text("keep")
        self.assertEqual((target / "precious.txt").read_text(), "keep")
        self.assertTrue((trash / "metadata.opf").is_file())
        self.assertEqual(
            [op.action for op in wdb.pending_file_operations()], ["restore_book"]
        )
        shutil.rmtree(target)
        self.assertEqual(wdb.flush_pending_file_operations(), 1)
        self.assertTrue((target / "metadata.opf").is_file())
        self.assertFalse(trash.exists())

    def test_retry_reports_format_and_book_restore_paths(self):
        wdb = self.writer
        target = Path(wdb.catalogued_format_path(self.book, "EPUB"))
        trash_root = Path(self.db_path).parent / ".caltrash"
        wdb.remove_format(self.book, "EPUB", delete_files="trash")
        with (
            patch("cquarry._write_paths._place_stream", side_effect=OSError("busy")),
            self.assertRaisesRegex(OSError, "busy"),
        ):
            wdb.move_format_from_trash(self.book, "EPUB")
        restore, consume = wdb.pending_file_operations()
        trash_format = trash_root / "f" / str(self.book) / "epub"
        self.assertEqual(
            (
                restore.action,
                restore.book_id,
                restore.source,
                restore.destination,
                restore.format,
            ),
            ("restore_format", self.book, str(trash_format), str(target), "EPUB"),
        )
        self.assertEqual(
            (consume.action, consume.book_id, consume.source),
            ("consume_format_trash", self.book, str(trash_format)),
        )
        self.assertEqual(wdb.flush_pending_file_operations(), 2)
        self.assertEqual(target.read_bytes(), b"fixture")
        wdb.remove_book(self.book, delete_files="trash")
        with (
            patch(
                "cquarry._write_paths._move_book_directory",
                side_effect=OSError("busy"),
            ),
            self.assertRaisesRegex(OSError, "busy"),
        ):
            wdb.move_book_from_trash(self.book)
        (restore,) = wdb.pending_file_operations()
        trash_book = trash_root / "b" / str(self.book)
        self.assertEqual(
            (restore.action, restore.book_id, restore.source, restore.destination),
            ("restore_book", self.book, str(trash_book), str(target.parent)),
        )
        self.assertEqual(wdb.flush_pending_file_operations(), 1)
        self.assertEqual(target.read_bytes(), b"fixture")
