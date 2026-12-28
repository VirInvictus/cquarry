"""Tests for the Phase 9 analytics derivations (cquarry.analytics).

The fixture mirrors test_integrity.py's synthetic library (timestamps,
ratings, tags) plus a preferences table carrying two virtual libraries so
vl_overlap can compose real resolutions.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from cquarry.analytics import (
    addition_timeline,
    author_stats,
    genre_distribution,
    rating_distribution,
    vl_overlap,
)
from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB


class TestAnalytics(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        self.conn = sqlite3.connect(self.db_path)
        c = self.conn
        c.execute(
            "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,"
            " author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,"
            " series_index REAL, path TEXT, has_cover INTEGER)"
        )
        rows = [
            (1, "Alpha", "Alice", "2024-01-15", 1),
            (2, "Beta", "Bob", "2024-01-20", 0),
            (3, "Gamma", "Alice", "2024-03-05", 0),
            (4, "Delta", None, None, 0),  # no author, no timestamp
        ]
        for bid, title, author, ts, cover in rows:
            c.execute(
                "INSERT INTO books (id, title, sort, author_sort, timestamp,"
                " pubdate, last_modified, series_index, path, has_cover)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?)",
                (
                    bid,
                    title,
                    title,
                    author or "Unknown",
                    ts,
                    ts or "",
                    ts or "",
                    f"p{bid}",
                    cover,
                ),
            )
        c.execute("CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute("INSERT INTO authors (id, name) VALUES (1, 'Alice'), (2, 'Bob')")
        c.execute(
            "CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, author INTEGER)"
        )
        c.executemany(
            "INSERT INTO books_authors_link (book, author) VALUES (?, ?)",
            [(1, 1), (2, 2), (3, 1)],
        )
        c.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute("INSERT INTO tags (id, name) VALUES (1, 'Fic')")
        c.executemany(
            "INSERT INTO tags (id, name) VALUES (?, ?)",
            [(2, "Fic.Fantasy"), (3, "Fic.SciFi"), (4, "NonFic.History")],
        )
        c.execute(
            "CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, tag INTEGER)"
        )
        # Book 1 carries two Fic.* siblings (one book, several nodes under
        # the same ancestor); book 3 crosses roots (Fic and NonFic at once).
        c.executemany(
            "INSERT INTO books_tags_link (book, tag) VALUES (?, ?)",
            [(1, 1), (1, 2), (1, 3), (3, 1), (3, 4)],
        )
        c.execute("CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER)")
        c.execute(
            "CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY,"
            " book INTEGER, rating INTEGER)"
        )
        c.executemany(
            "INSERT INTO ratings (id, rating) VALUES (?, ?)", [(1, 8), (2, 6)]
        )
        c.executemany(
            "INSERT INTO books_ratings_link (book, rating) VALUES (?, ?)",
            [(1, 1), (2, 2)],
        )
        c.execute(
            "CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER,"
            " format TEXT, uncompressed_size INTEGER, name TEXT)"
        )
        c.executemany(
            "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, 1, ?)",
            [(1, "EPUB", "One"), (3, "MOBI", "Three")],
        )
        c.execute(
            "CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT)"
        )
        c.execute(
            "INSERT INTO preferences (key, val) VALUES ('virtual_libraries', ?)",
            (json.dumps({"Wing A": "tags:Fic", "Wing B": "rating:>3"}),),
        )
        # The search engine's identifier path queries this directly.
        c.execute("CREATE TABLE identifiers (book INT, type TEXT, val TEXT)")
        # Tables _BOOK_SELECT joins and the enrichment probes expect; empty
        # here, present so get_all_books() works on the synthetic schema.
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
            " book INTEGER, lang_code INTEGER)"
        )
        c.execute(
            "CREATE TABLE comments (id INTEGER PRIMARY KEY, book INTEGER, text TEXT)"
        )
        self.conn.commit()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        self.conn.close()
        shutil.rmtree(self.temp_dir)

    def test_addition_timeline_month(self):
        self.assertEqual(addition_timeline(self.db), {"2024-01": 2, "2024-03": 1})

    def test_addition_timeline_year_skips_untimestamped(self):
        self.assertEqual(addition_timeline(self.db, granularity="year"), {"2024": 3})

    def test_addition_timeline_bad_granularity_raises(self):
        with self.assertRaises(ValueError):
            addition_timeline(self.db, granularity="week")

    def test_author_stats_count_desc_then_name(self):
        stats = author_stats(self.db)
        # Alice: 2 books, rated 8 → 4.0 stars only (book 3 unrated), EPUB+MOBI.
        # Bob: 1 book, 6 → 3.0, no formats. The authorless book 4 is skipped.
        self.assertEqual(
            stats,
            [
                {
                    "author": "Alice",
                    "book_count": 2,
                    "avg_rating": 4.0,
                    "rated_count": 1,
                    "formats": ["EPUB", "MOBI"],
                },
                {
                    "author": "Bob",
                    "book_count": 1,
                    "avg_rating": 3.0,
                    "rated_count": 1,
                    "formats": [],
                },
            ],
        )

    def test_author_stats_unpipes_primary_author_names(self):
        from unittest.mock import patch

        rows = [
            {"authors": ["Leckie| Ann"], "rating": None, "formats": []},
            {"authors": ["Leckie, Ann"], "rating": None, "formats": []},
        ]
        with patch.object(self.db, "get_all_books", return_value=rows):
            result = author_stats(self.db)
        self.assertEqual(
            [(row["author"], row["book_count"]) for row in result], [("Leckie, Ann", 2)]
        )

    def test_authorless_books_are_skipped(self):
        # Book 4 has no author link, so it lands in no author's rollup;
        # Alice(2) + Bob(1) account for every authorable book.
        self.assertEqual(sum(s["book_count"] for s in author_stats(self.db)), 3)

    def test_genre_distribution_rollup_tree_order(self):
        dist = genre_distribution(self.db)
        # 4 books: book 1 → Fic + two Fic.* siblings, book 3 → Fic +
        # NonFic.History, books 2 and 4 untagged. Parents precede children,
        # siblings sort share-descending then name.
        self.assertEqual(
            dist,
            {
                "Fic": 0.5,
                "Fic.Fantasy": 0.25,
                "Fic.SciFi": 0.25,
                "NonFic": 0.25,
                "NonFic.History": 0.25,
            },
        )
        self.assertEqual(list(dist)[-1], "NonFic.History")
        self.assertEqual(dist.untagged, 0.5)

    def test_genre_distribution_counts_a_book_once_per_ancestor(self):
        # Book 1 carries two Fic.* tags: Fic counts one book, not two
        # link rows. 2 of 4 books sit under Fic.
        self.assertEqual(genre_distribution(self.db)["Fic"], 0.5)

    def test_genre_distribution_multi_genre_sums_over_one(self):
        # Book 3 belongs to Fic and NonFic at once, so shares are honest
        # fractions of the library and legitimately exceed 1.0 in total.
        self.assertGreater(sum(genre_distribution(self.db).values()), 1.0)

    def test_genre_distribution_survives_deep_paths(self):
        # L2 polish: a hostile tag with thousands of dot-segments used to
        # overflow the stack (the emission recursed per node); it is
        # iterative now, and the rollup stays correct.
        deep = ".".join(f"Seg{i}" for i in range(5000))
        c = self.conn
        tid = c.execute("INSERT INTO tags (name) VALUES (?)", (deep,)).lastrowid
        c.execute("INSERT INTO books_tags_link (book, tag) VALUES (2, ?)", (tid,))
        self.conn.commit()
        dist = genre_distribution(self.db)
        self.assertEqual(dist["Seg0"], 0.25)
        self.assertEqual(dist["Seg0.Seg1"], 0.25)
        self.assertEqual(dist[deep], 0.25)
        # The order is still tree-ordered: the parent node precedes every
        # descendant in the output.
        keys = list(dist)
        self.assertLess(keys.index("Seg0"), keys.index("Seg0.Seg1"))
        self.assertLess(keys.index("Seg0.Seg1"), keys.index(deep))

    def test_genre_distribution_deep_order_matches_reference(self):
        # The iterative emission must order exactly like the recursive form:
        # depth-first, parents first, siblings share-descending then name.
        dist = genre_distribution(self.db)
        self.assertEqual(
            list(dist)[:5],
            ["Fic", "Fic.Fantasy", "Fic.SciFi", "NonFic", "NonFic.History"],
        )

    def test_rating_distribution_ascending_unrated_last(self):
        dist = rating_distribution(self.db)
        self.assertEqual(dist, {3.0: 1, 4.0: 1, "unrated": 2})
        self.assertEqual(list(dist)[-1], "unrated")

    def test_case_variants_of_one_wing_do_not_self_overlap(self):
        self.assertEqual(vl_overlap(self.db, ["Wing A", "wing a"]), {})

    def test_timeline_skips_calibre_timestamp_sentinels(self):
        self.conn.execute("UPDATE books SET timestamp = '0101-01-01' WHERE id = 1")
        self.conn.execute("UPDATE books SET timestamp = '0100-01-01' WHERE id = 2")
        self.conn.commit()
        self.db.refresh()
        self.assertEqual(addition_timeline(self.db), {"2024-03": 1})

    def test_vl_overlap_multi_wing_only(self):
        # Wing A = tags:Fic → books 1, 3. Wing B = rating:>3 → books 1, 2
        # (8 and 6 on the 0-10 scale). Only book 1 is in both.
        self.assertEqual(vl_overlap(self.db), {("Wing A", "Wing B"): [1]})

    def test_vl_overlap_names_restrict_and_unknown_raises(self):
        self.assertEqual(vl_overlap(self.db, ["Wing A"]), {})
        with self.assertRaises(ValueError):
            vl_overlap(self.db, ["No Such Wing"])


class TestVlOverlapMaxArity(unittest.TestCase):
    """Issue #31: vl_overlap grows 2^W - W - 1 combinations per book;
    max_arity caps the combination size (None stays unbounded)."""

    def test_max_arity_caps_combinations(self):
        from cquarry.analytics import vl_overlap

        class _Db:
            def get_virtual_libraries(self):
                return {f"W{n}": "title:x" for n in range(5)}

            def resolve_vl(self, name):
                return {1}  # book 1 sits in all five wings

        out = vl_overlap(_Db(), max_arity=2)
        self.assertTrue(all(len(k) <= 2 for k in out))
        self.assertIn(("W0", "W1"), out)
        self.assertNotIn(("W0", "W1", "W2"), out)
        # Unbounded keeps the full lattice: 5 choose 2..5 = 26 keys.
        full = vl_overlap(_Db())
        self.assertEqual(len(full), 26)
        self.assertEqual(len(vl_overlap(_Db(), max_arity=3)), 10 + 10)


class TestGenreDistributionShape(unittest.TestCase):
    """Issues #183 and #214: the rollup follows the library's configured
    tags separator, and the synthetic no-tags bucket never overwrites a
    literal tag's share."""

    _SCHEMA = """
    CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
        author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
        series_index REAL, path TEXT, has_cover INTEGER, uuid TEXT);
    CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
    CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
    CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
    CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
    CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INT, lang_code INT);
    CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
    CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INT, publisher INT);
    CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
    CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
    CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT,
        uncompressed_size INT, name TEXT);
    CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INT, type TEXT, val TEXT);
    CREATE TABLE comments (id INTEGER PRIMARY KEY, book INT, text TEXT);
    CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
    """

    def _db(self, tags_separators=None):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "metadata.db")
        c = sqlite3.connect(p)
        c.executescript(self._SCHEMA)
        c.executemany(
            "INSERT INTO books (id, title, sort, author_sort) VALUES (?,?,?,?)",
            [
                (1, "One", "One", "A"),
                (2, "Two", "Two", "A"),
                (3, "Three", "Three", "A"),
            ],
        )
        c.commit()
        c.close()
        if tags_separators:
            with WritableCalibreDB(p) as wdb:
                wdb.set_preference("categories_using_hierarchy", ["tags"])
                wdb.set_preference("categories_hierarchy_separators", tags_separators)
        db = CalibreDB(p)
        self.addCleanup(db.close)
        return db

    def _tag(self, db, name, book_id):
        conn = sqlite3.connect(db.db_path)
        cur = conn.execute("INSERT INTO tags (name) VALUES (?)", (name,))
        tag_id = cur.lastrowid
        conn.execute(
            "INSERT INTO books_tags_link (book, tag) VALUES (?, ?)", (book_id, tag_id)
        )
        conn.commit()
        conn.close()

    def test_separator_threading_preserves_the_tree(self):
        # Issue #183: with a non-dot separator the hierarchy must survive;
        # the old dot-only split reported three unrelated flat tags and
        # lost the Fiction root entirely.
        sep = " / "
        db = self._db({"tags": sep})
        self._tag(db, sep.join(("Fiction", "Fantasy", "Epic")), 1)
        self._tag(db, sep.join(("Fiction", "Fantasy")), 2)
        dist = genre_distribution(db)
        self.assertAlmostEqual(dist["Fiction"], 2 / 3)
        self.assertAlmostEqual(dist[sep.join(("Fiction", "Fantasy"))], 2 / 3)
        self.assertAlmostEqual(dist[sep.join(("Fiction", "Fantasy", "Epic"))], 1 / 3)
        keys = list(dist)
        self.assertLess(
            keys.index("Fiction"), keys.index(sep.join(("Fiction", "Fantasy")))
        )

    def test_literal_untagged_tag_keeps_its_share(self):
        # Issue #214: "untagged" as both a real tag path and the synthetic
        # bucket used to overwrite the real tag's entry.
        db = self._db()
        self._tag(db, "untagged", 1)
        dist = genre_distribution(db)
        self.assertAlmostEqual(dist["untagged"], 1 / 3)  # the real tag's share
        self.assertAlmostEqual(dist.untagged, 2 / 3)  # the synthetic bucket
        self.assertEqual(dist.total, 3)

    def test_no_tags_share_is_not_a_node(self):
        # Issue #228: only real tag paths are keys.
        db = self._db()
        self._tag(db, "Fic", 1)
        dist = genre_distribution(db)
        self.assertEqual(list(dist), ["Fic"])
        self.assertAlmostEqual(dist.untagged, 2 / 3)

    def test_paths_under_a_real_untagged_root_are_kept(self):
        db = self._db()
        self._tag(db, "untagged.later", 1)
        dist = genre_distribution(db)
        self.assertEqual(list(dist), ["untagged", "untagged.later"])
        self.assertAlmostEqual(dist["untagged"], 1 / 3)
        self.assertAlmostEqual(dist.untagged, 2 / 3)


class TestGenreDistributionHierarchySurvivors(unittest.TestCase):
    """Issue #245: parents come from hierarchy_components, so non-clean
    tags are opaque ROOT nodes in the distribution instead of silently
    dropped (the raw-rpartition parent key "A." existed nowhere, and the
    DFS never visited the node)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        from cquarry.write import WritableCalibreDB, create_library

        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_book("B1", ["Author"], tags=["A..B"])
            wdb.add_book("B2", ["Author"], tags=[".foo.bar"])
            wdb.add_book("B3", ["Author"], tags=["Valid.Sub"])

    def test_non_clean_tags_surface_as_roots(self):
        with CalibreDB(self.db_path) as db:
            dist = genre_distribution(db)
            self.assertAlmostEqual(dist["A..B"], 1 / 3)
            self.assertAlmostEqual(dist[".foo.bar"], 1 / 3)
            # The opaque node contributes nothing to a non-existent "A."
            # or ".foo" parent: the only parent nodes present are real.
            self.assertNotIn("A.", dist)
            self.assertNotIn(".foo", dist)
            self.assertNotIn("A", dist)
            self.assertAlmostEqual(dist["Valid"], 1 / 3)
            self.assertAlmostEqual(dist["Valid.Sub"], 1 / 3)
            self.assertIsNone(dist.untagged)

    def test_clean_rollup_unchanged(self):
        from cquarry.write import WritableCalibreDB

        with WritableCalibreDB(self.db_path) as wdb:
            wdb.add_book("B4", ["Author"], tags=["Valid.Sub.Deep"])
        with CalibreDB(self.db_path) as db:
            dist = genre_distribution(db)
            self.assertAlmostEqual(dist["Valid"], 2 / 4)
            self.assertAlmostEqual(dist["Valid.Sub"], 2 / 4)
            self.assertAlmostEqual(dist["Valid.Sub.Deep"], 1 / 4)


if __name__ == "__main__":
    unittest.main()


class TestVlOverlapArityGuard386(unittest.TestCase):
    """Issue #386: max_arity values that can never overlap refuse instead
    of silently answering an empty dict."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        from cquarry.write import create_library

        self.db_path = create_library(os.path.join(temp.name, "lib"))

    def test_max_arity_below_two_or_bool_refuses(self):
        from cquarry.analytics import vl_overlap

        with CalibreDB(self.db_path) as db:
            for bad in (True, 0, 1, -3):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    vl_overlap(db, max_arity=bad)


if __name__ == "__main__":
    unittest.main()
