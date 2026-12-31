"""CalibreDB db_categories tests (split from tests/test_db.py, issue #166; method names kept)."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

import test_db_hydration

from cquarry.db import CalibreDB


class TestFacetCounts(test_db_hydration.TestCalibreDB):
    def test_duplicate_locations_dedupe(self):
        # Review pass on #36: the single-pass shape shares one counts dict
        # per location; a repeated location must dedupe, not double-tally.
        single = self.db.facet_counts_for_ids(None, ["tags"])
        duped = self.db.facet_counts_for_ids(None, ["tags", "tags"])
        self.assertEqual(single, duped)

    """facet_counts / facet_counts_for_ids (1.24, Phase 14): per-value
    counts over a restricted result set, the seam Phase 18's restricted
    tag browser reuses."""

    def setUp(self):
        super().setUp()
        # Book 1: Author / Scifi + Space opera tags / series / rated 5
        # stars; book 2: Author / History tag / no series / unrated.
        self.conn.execute(
            "INSERT INTO tags (id, name) VALUES (1, 'Scifi'), (2, 'Scifi.Space'), (3, 'History')"
        )
        self.conn.execute(
            "INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (1, 2), (2, 3)"
        )
        self.conn.execute("INSERT INTO ratings (id, rating) VALUES (1, 10)")
        self.conn.execute("INSERT INTO books_ratings_link (book, rating) VALUES (1, 1)")
        self.conn.execute(
            "UPDATE books SET series_index = 1.0, path = 'x' WHERE id IN (1, 2)"
        )
        self.conn.execute(
            "INSERT INTO series (id, name, sort) VALUES (1, 'Wing Series', 'Wing')"
        )
        self.conn.execute("INSERT INTO books_series_link (book, series) VALUES (1, 1)")
        self.conn.commit()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def test_counts_are_restricted_to_the_result_set(self):
        facets = self.db.facet_counts("authors:Author")
        self.assertEqual(facets["authors"], [("Author", 2)])
        self.assertEqual(
            facets["tags"], [("History", 1), ("Scifi", 1), ("Scifi.Space", 1)]
        )
        self.assertEqual(facets["series"], [("Wing Series", 1)])
        self.assertEqual(facets["publisher"], [])
        self.assertEqual(facets["rating"], [(5.0, 1)])

    def test_restriction_changes_the_answer(self):
        everything = self.db.facet_counts_for_ids(None)
        self.assertEqual(
            everything["tags"], [("History", 1), ("Scifi", 1), ("Scifi.Space", 1)]
        )
        only_one = self.db.facet_counts_for_ids({1})
        self.assertEqual(only_one["tags"], [("Scifi", 1), ("Scifi.Space", 1)])
        self.assertEqual(only_one["series"], [("Wing Series", 1)])

    def test_locations_restrict_and_unknown_raises(self):
        facets = self.db.facet_counts_for_ids(None, locations=("tags",))
        self.assertEqual(list(facets), ["tags"])
        with self.assertRaises(ValueError):
            self.db.facet_counts_for_ids(None, locations=("title",))
        with self.assertRaises(ValueError):
            self.db.facet_counts_for_ids(None, locations=("#nope",))

    def test_custom_column_facet_by_label(self):
        self.conn.execute(
            "INSERT INTO custom_columns (id, label, name, datatype, is_multiple)"
            " VALUES (1, 'aud', 'Audience', 'text', 0)"
        )
        self.conn.execute(
            "CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, book INTEGER UNIQUE, value TEXT)"
        )
        self.conn.execute(
            "INSERT INTO custom_column_1 (book, value) VALUES (1, 'Adults')"
        )
        self.conn.commit()
        self.db.refresh()
        facets = self.db.facet_counts_for_ids(None, locations=("#aud",))
        self.assertEqual(facets["#aud"], [("Adults", 1)])


class TestPrecedentTags(unittest.TestCase):
    """precedent_tags: the tag-by-precedent suggestion read (1.22).

    Promoted verbatim from CalibreQuarry's run.py phase-3 prompt, which
    had grown the only raw four-table JOIN in a consumer: an engine read
    belongs here. Two deltas from the promoted form, both deliberate:
    results are ORDER BY name (the original relied on SQLite's arbitrary
    DISTINCT order) and the limit is a parameter (was a hardcoded 12).
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY,
                book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY,
                book INTEGER, tag INTEGER);
            INSERT INTO authors VALUES (1, 'Herbert, Frank'),
                (2, 'herbert, frank'), (3, 'Austen, Jane');
            INSERT INTO books VALUES (1), (2), (3);
            INSERT INTO books_authors_link VALUES (1, 1, 1), (2, 2, 2),
                (3, 3, 3);
            INSERT INTO tags VALUES (1, 'Fic.SciFi'), (2, 'Dune'),
                (3, 'Fic.Classic');
            INSERT INTO books_tags_link VALUES (1, 1, 1), (2, 1, 2),
                (3, 2, 2), (4, 3, 3);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_distinct_tags_across_an_authors_books(self):
        self.assertEqual(
            self.db.precedent_tags(["Herbert, Frank"]), ["Dune", "Fic.SciFi"]
        )

    def test_author_match_is_case_insensitive(self):
        # Both spellings link books carrying Dune; NOCASE resolves them
        # to the same author set (the promoted JOIN's COLLATE NOCASE).
        self.assertEqual(
            self.db.precedent_tags(["HERBERT, FRANK"]), ["Dune", "Fic.SciFi"]
        )

    def test_unknown_author_yields_nothing(self):
        self.assertEqual(self.db.precedent_tags(["Nobody, Alice"]), [])

    def test_empty_authors_short_circuits(self):
        self.assertEqual(self.db.precedent_tags([]), [])

    def test_limit_caps_the_result(self):
        self.assertEqual(self.db.precedent_tags(["Herbert, Frank"], limit=1), ["Dune"])


class TestFractionalRatings(unittest.TestCase):
    def test_fractional_rating_categories(self):
        from pathlib import Path

        from cquarry.write import WritableCalibreDB, create_library

        with tempfile.TemporaryDirectory() as td:
            lib = create_library(Path(td) / "lib")
            with WritableCalibreDB(lib) as writer:
                book = writer.add_book("Dune", ["Herbert, Frank"])
                writer.set_rating(book, 4.5)
                writer.create_custom_column("stars", "Stars", "rating")
                writer.set_custom_column(book, "stars", 3.5)
                writer.set_preference(
                    "user_categories", {"Rated": [["4.5", "rating", 0]]}
                )

            with CalibreDB(lib) as db:
                for query in ("rating:4.5", "rating:=4.5", "#stars:3.5", "@Rated:true"):
                    with self.subTest(query=query):
                        self.assertEqual(db.search(query), {book})
                categories = db.get_categories()
                for field in ("rating", "#stars"):
                    (node,) = categories[field]
                    self.assertEqual(
                        db.search(node["search_expression"]), node["id_set"]
                    )


class TestGetCategories(unittest.TestCase):
    """get_categories: the restricted tag browser (1.25, Phase 18)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            INSERT INTO books (id, title, sort, path, has_cover) VALUES
                (1, 'Alpha', 'Alpha', 'a/1', 0), (2, 'Beta', 'Beta', 'a/2', 0),
                (3, 'Gamma', 'Gamma', 'a/3', 0);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            INSERT INTO authors (id, name, sort) VALUES (1, 'Ann Leckie', 'Leckie, Ann'), (2, 'Zed Writer', 'Writer, Zed');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (2, 1), (3, 2);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            INSERT INTO tags (id, name) VALUES (1, 'Fic.Fantasy'), (2, 'Fic.SciFi'), (3, 'NonFic');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 2), (2, 3), (3, 2);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            INSERT INTO series (id, name, sort) VALUES (1, 'Radch', 'Radch');
            INSERT INTO books_series_link (book, series) VALUES (1, 1), (2, 1);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            INSERT INTO publishers (id, name, sort) VALUES (1, 'Orbit', 'Orbit');
            INSERT INTO books_publishers_link (book, publisher) VALUES (1, 1);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            INSERT INTO ratings (id, rating) VALUES (1, 8), (2, 4);
            INSERT INTO books_ratings_link (book, rating) VALUES (1, 1), (3, 2);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            INSERT INTO languages (id, lang_code) VALUES (1, 'eng');
            INSERT INTO books_languages_link (book, lang_code) VALUES (1, 1), (2, 1);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            INSERT INTO data (book, format, name, uncompressed_size) VALUES
                (1, 'EPUB', 'alpha', 10), (2, 'EPUB', 'beta', 10), (3, 'PDF', 'gamma', 10);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1, display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 0);
            INSERT INTO custom_columns (id, label, name, datatype, is_multiple, normalized) VALUES
                (1, 'status', 'Status', 'enumeration', 0, 1),
                (2, 'pages', 'Pages', 'int', 0, 0),
                (3, 'comp', 'Composite', 'composite', 0, 0);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '');
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
            INSERT INTO custom_column_1 (id, value) VALUES (1, 'Read'), (2, 'To Read');
            INSERT INTO books_custom_column_1_link (book, value) VALUES (1, 1), (2, 1), (3, 2);
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, book INTEGER, value INT, link TEXT DEFAULT '');
            INSERT INTO custom_column_2 (book, value) VALUES (1, 321), (3, 55);
            CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INTEGER, type TEXT, val TEXT);
            """
        )
        # The real views, verbatim shapes, so the agreement test has teeth.
        con.executescript(
            """
            CREATE VIEW tag_browser_authors AS SELECT
                id, name,
                (SELECT COUNT(id) FROM books_authors_link WHERE author=authors.id) count,
                (SELECT AVG(ratings.rating) FROM books_authors_link AS tl,
                      books_ratings_link AS bl, ratings
                 WHERE tl.author=authors.id AND bl.book=tl.book AND
                 ratings.id = bl.rating AND ratings.rating <> 0) avg_rating,
                sort AS sort FROM authors;
            CREATE VIEW tag_browser_tags AS SELECT
                id, name,
                (SELECT COUNT(id) FROM books_tags_link WHERE tag=tags.id) count,
                (SELECT AVG(ratings.rating) FROM books_tags_link AS tl,
                      books_ratings_link AS bl, ratings
                 WHERE tl.tag=tags.id AND bl.book=tl.book AND
                 ratings.id = bl.rating AND ratings.rating <> 0) avg_rating,
                name AS sort FROM tags;
            CREATE VIEW tag_browser_ratings AS SELECT
                id, rating,
                (SELECT COUNT(id) FROM books_ratings_link WHERE rating=ratings.id) count,
                (SELECT AVG(ratings.rating) FROM books_ratings_link AS tl,
                      books_ratings_link AS bl, ratings
                 WHERE tl.rating=ratings.id AND bl.book=tl.book AND
                 ratings.id = bl.rating AND ratings.rating <> 0) avg_rating,
                rating AS sort FROM ratings;
            """
        )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_categories_and_counts_agree_with_the_views(self):
        cats = self.db.get_categories()
        views = self.db.get_tag_browser_counts()
        # The views key the ratings category 'ratings' (the entity table's
        # name); nodes there name the internal 0-10 text.
        for key, view_key in (
            ("authors", "authors"),
            ("tags", "tags"),
            ("rating", "ratings"),
        ):
            by_name = {n["name"]: n for n in cats[key]}
            for row in views[view_key]:
                name = row["name"]
                if view_key == "ratings":
                    # The views name the internal 0-10 text; nodes surface
                    # stars, the documented naming difference.
                    name = f"{int(name) / 2:g}"
                self.assertIn(name, by_name, f"{key}:{name} missing from categories")
                self.assertEqual(by_name[name]["count"], row["count"], f"{key}:{name}")
                if view_key == "ratings":
                    # Upstream's ratings view averages over an uncorrelated
                    # cross join: every row carries the same value (verified
                    # identical on the live library). Its avg column is an
                    # artifact, so only the counts are held to agreement.
                    continue
                if row["avg_rating"] is None:
                    self.assertIsNone(by_name[name]["avg_rating"])
                else:
                    self.assertAlmostEqual(
                        by_name[name]["avg_rating"], row["avg_rating"] / 2.0
                    )

    def test_whole_library_nodes(self):
        cats = self.db.get_categories()
        self.assertEqual(
            [n["name"] for n in cats["authors"]], ["Ann Leckie", "Zed Writer"]
        )  # sort column order
        tag_names = {n["name"]: n for n in cats["tags"]}
        self.assertEqual(tag_names["Fic.SciFi"]["count"], 2)
        self.assertEqual(tag_names["Fic.Fantasy"]["count"], 1)
        # Descending by stars, Calibre's default rating-category order.
        self.assertEqual([n["name"] for n in cats["rating"]], ["4", "2"])
        self.assertEqual({n["name"] for n in cats["formats"]}, {"EPUB", "PDF"})
        self.assertEqual(cats["#status"][0]["name"], "Read")
        self.assertEqual(cats["#status"][1]["name"], "To Read")
        # Direct-storage customs (int/float/bool/datetime/comments) are NOT
        # categories -- upstream's is_category rule is `normalized` (the
        # 1.25 boundary error the 1.26 audit corrected).
        self.assertNotIn("#pages", cats)
        # The identifiers category: one node per identifier key.
        self.assertIn("identifiers", cats)

    def test_node_shape_and_expression_roundtrip(self):
        cats = self.db.get_categories()
        fantasy = next(n for n in cats["tags"] if n["name"] == "Fic.Fantasy")
        self.assertEqual(fantasy["id_set"], {1})
        self.assertEqual(fantasy["search_expression"], 'tags:="Fic.Fantasy"')
        self.assertEqual(self.db.search(fantasy["search_expression"]), {1})
        leckie = next(n for n in cats["authors"] if n["name"] == "Ann Leckie")
        self.assertEqual(leckie["id_set"], {1, 2})
        self.assertEqual(self.db.search(leckie["search_expression"]), {1, 2})
        self.assertEqual(leckie["sort"], "Leckie, Ann")
        # avg_rating in stars: author 1's books are rated 4 stars (book 1)
        # and unrated (book 2), so the mean is 4.0.
        self.assertEqual(leckie["avg_rating"], 4.0)
        stars = cats["rating"][0]  # descending: 4 stars first
        self.assertEqual(stars["name"], "4")
        self.assertEqual(stars["id_set"], {1})
        self.assertEqual(stars["search_expression"], "rating:=4")

    def test_restriction_narrows_and_drops_unheld_values(self):
        cats = self.db.get_categories(book_ids=[1])
        self.assertEqual([n["name"] for n in cats["authors"]], ["Ann Leckie"])
        self.assertEqual([n["name"] for n in cats["tags"]], ["Fic.Fantasy"])
        self.assertEqual([n["name"] for n in cats["formats"]], ["EPUB"])
        self.assertEqual([n["name"] for n in cats["rating"]], ["4"])

    def test_empty_restriction_answers_empty_categories(self):
        cats = self.db.get_categories(book_ids=[])
        self.assertTrue(all(nodes == [] for nodes in cats.values()))

    def test_composite_and_comments_columns_stay_out(self):
        cats = self.db.get_categories()
        self.assertNotIn("#comp", cats)
        self.assertNotIn("#nothere", cats)

    def test_custom_enum_ids_and_agreement_with_facet_counts(self):
        cats = self.db.get_categories()
        read_node = next(n for n in cats["#status"] if n["name"] == "Read")
        self.assertEqual(read_node["id"], 1)  # the value-table id
        self.assertEqual(read_node["id_set"], {1, 2})
        # facet_counts over the same restriction agrees node-for-node.
        facets = self.db.facet_counts_for_ids([1, 2], locations=["#status"])
        facet_counts = dict(facets["#status"])
        for node in cats["#status"]:
            if node["id_set"] <= {1, 2}:
                self.assertEqual(facet_counts.get(node["name"]), node["count"])

    def test_identifier_category_nodes_roundtrip(self):
        # 1.26: the identifiers category (upstream IdentifiersField's
        # shape) -- one node per identifier key, id None, the keypair
        # presence form as its expression.
        con = sqlite3.connect(self.db_path)
        con.executemany(
            "INSERT INTO identifiers (book, type, val) VALUES (?, ?, ?)",
            [
                (1, "isbn", "9781841499789"),
                (2, "isbn", "9780345453748"),
                (3, "goodreads", "5"),
            ],
        )
        con.commit()
        con.close()
        self.db.refresh()
        cats = self.db.get_categories()
        idents = {n["name"]: n for n in cats["identifiers"]}
        self.assertEqual(set(idents), {"isbn", "goodreads"})
        self.assertEqual(idents["isbn"]["id_set"], {1, 2})
        self.assertEqual(idents["goodreads"]["id_set"], {3})
        self.assertIsNone(idents["isbn"]["id"])
        self.assertEqual(idents["isbn"]["search_expression"], "identifiers:=isbn:true")
        self.assertEqual(self.db.search(idents["isbn"]["search_expression"]), {1, 2})

    def test_expression_values_escape_quotes_and_backslashes(self):
        # The audit's P0: values containing quotes/backslashes produced
        # mis-lexing expressions. The builder now escapes both.
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO tags (id, name) VALUES (9, 'He said \"hi\"')")
        con.execute("INSERT INTO books_tags_link (book, tag) VALUES (1, 9)")
        con.commit()
        con.close()
        self.db.refresh()
        node = next(n for n in self.db.get_categories()["tags"] if "hi" in n["name"])
        self.assertEqual(node["search_expression"], 'tags:="He said \\"hi\\""')
        self.assertEqual(self.db.search(node["search_expression"]), {1})

    def test_search_expression_agrees_for_every_node(self):
        # The construction guarantee, swept across every node of the
        # whole-library browser: searching a node's expression returns
        # exactly that node's id set.
        for key, nodes in self.db.get_categories().items():
            for node in nodes:
                self.assertEqual(
                    self.db.search(node["search_expression"]),
                    set(node["id_set"]),
                    f"{key}:{node['name']}",
                )

    def test_fold_and_dot_names_carry_empty_expressions(self):
        # Issue #227: the exact match folds accents case-insensitively and
        # reads leading dots as hierarchy operators, so "Résumé" answered
        # for both spellings and ".Draft" selected the plain child. Such
        # nodes now carry the #192 empty expression instead of one that
        # reproduces a different book set; ordinary spellings keep theirs.
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO tags (id, name) VALUES (4, 'Résumé'), (5, 'Resume'), "
            "(6, '.Draft'), (7, 'Draft')"
        )
        con.execute(
            "INSERT INTO books_tags_link (book, tag) VALUES (1, 4), (1, 6), "
            "(2, 5), (2, 7)"
        )
        con.execute(
            "INSERT INTO custom_columns (id, label, name, datatype, is_multiple, "
            "normalized) VALUES (4, 'shelf', 'Shelf', 'text', 0, 1)"
        )
        con.execute(
            "CREATE TABLE custom_column_4 "
            "(id INTEGER PRIMARY KEY, value TEXT, link TEXT DEFAULT '')"
        )
        con.execute(
            "CREATE TABLE books_custom_column_4_link "
            "(id INTEGER PRIMARY KEY, book INTEGER, value INTEGER)"
        )
        con.execute(
            "INSERT INTO custom_column_4 (id, value) VALUES (1, 'Café'), (2, 'Cafe')"
        )
        con.execute(
            "INSERT INTO books_custom_column_4_link (book, value) VALUES (1, 1), (2, 2)"
        )
        con.commit()
        con.close()
        self.db.refresh()
        cats = self.db.get_categories()
        by_name = {n["name"]: n for n in cats["tags"]}
        self.assertEqual(by_name["Résumé"]["id_set"], {1})
        self.assertEqual(by_name["Résumé"]["search_expression"], "")
        self.assertEqual(by_name["Resume"]["search_expression"], "")
        self.assertEqual(by_name[".Draft"]["search_expression"], "")
        # The plain spelling keeps a real expression: no fold sibling.
        self.assertEqual(by_name["Draft"]["search_expression"], 'tags:="Draft"')
        self.assertEqual(self.db.search(by_name["Draft"]["search_expression"]), {2})
        # Every surviving expression still reproduces exactly its own ids.
        for key, nodes in cats.items():
            for node in nodes:
                expr = node["search_expression"]
                if expr:
                    self.assertEqual(
                        self.db.search(expr),
                        set(node["id_set"]),
                        f"{key}:{node['name']}",
                    )
        # The normalized text column folds the same way (issue #227's
        # custom-column case).
        shelf = {n["name"]: n for n in cats["#shelf"]}
        self.assertEqual(shelf["Café"]["search_expression"], "")
        self.assertEqual(shelf["Cafe"]["search_expression"], "")
        # The composite site folds the same way (the review pass's
        # missing case): a make_category composite whose values collide
        # under the fold carries empty expressions on both spellings,
        # and the unrestricted spelling keeps its own.
        con = sqlite3.connect(self.db_path)
        con.execute("UPDATE books SET title = 'Café' WHERE id = 1")
        con.execute("UPDATE books SET title = 'Cafe' WHERE id = 2")
        con.execute(
            "INSERT INTO custom_columns (id, label, name, datatype, is_multiple, "
            "display, normalized) VALUES (5, 'tagc', 'TagC', 'composite', 0, ?, 0)",
            ('{"make_category": true, "composite_template": "{title}"}',),
        )
        con.commit()
        con.close()
        self.db.refresh()
        tagc = {
            n["name"]: n
            for n in self.db.get_categories(include_composites=True)["#tagc"]
        }
        self.assertEqual(tagc["Café"]["id_set"], {1})
        self.assertEqual(tagc["Café"]["search_expression"], "")
        self.assertEqual(tagc["Cafe"]["search_expression"], "")
        self.assertEqual(tagc["Gamma"]["search_expression"], '#tagc:="Gamma"')


class TestInverseLibraryMaps(unittest.TestCase):
    """virtual_libraries_for_books: the inverse VL map (1.25, Phase 16)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        con = sqlite3.connect(self.db_path)
        con.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, last_modified TEXT,
                series_index REAL, path TEXT, has_cover INTEGER);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT, link TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT, datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1, display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 0);
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT, val TEXT);
            INSERT INTO books (id, title, sort, path, has_cover) VALUES
                (1, 'Alpha Book', 'Alpha Book', 'A/Alpha (1)', 0),
                (2, 'Beta Book', 'Beta Book', 'A/Beta (2)', 0),
                (3, 'Gamma Book', 'Gamma Book', 'A/Gamma (3)', 0);
            INSERT INTO authors (id, name, sort) VALUES (1, 'Ann Alpha', 'Alpha, Ann');
            INSERT INTO books_authors_link (book, author) VALUES (1, 1), (2, 1);
            INSERT INTO tags (id, name) VALUES (1, 'Alpha'), (2, 'Beta');
            INSERT INTO books_tags_link (book, tag) VALUES (1, 1), (2, 1), (2, 2);
            INSERT INTO preferences (key, val) VALUES ('virtual_libraries', ?), ('virtual_libraries2', NULL);
            """
        )
        # Three wings: two healthy, one whose expression references a missing
        # target (the per-name fault-isolation case).
        vl_json = '{"Alpha Wing": "tags:Alpha", "Beta Wing": "tags:Beta", "Broken": "vl:\\"Missing\\""}'
        con.execute(
            "UPDATE preferences SET val = ? WHERE key = 'virtual_libraries'",
            (vl_json,),
        )
        con.execute("DELETE FROM preferences WHERE key = 'virtual_libraries2'")
        # A composite custom column (no storage) so the inverse user-category
        # map can prove composite members fall out as no match, not an error.
        con.execute(
            "INSERT INTO custom_columns (id,label,name,datatype,is_multiple) "
            "VALUES (1,'comp','Composite','composite',0)"
        )
        uc_json = (
            '{"Favorites": [["Alpha", "tags"], ["Ann Alpha", "authors"]], '
            '"Comp Cat": [["x", "#comp"]], '
            '"Nowhere": [["Ghost", "publisher"]]}'
        )
        con.execute(
            "INSERT INTO preferences (key, val) VALUES ('user_categories', ?)",
            (uc_json,),
        )
        con.commit()
        con.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_map_names_the_wings_per_book(self):
        result = self.db.virtual_libraries_for_books()
        self.assertEqual(result[1], ("Alpha Wing",))
        self.assertEqual(result[2], ("Alpha Wing", "Beta Wing"))
        self.assertEqual(result[3], ())

    def test_restriction_answers_only_the_asked_ids(self):
        result = self.db.virtual_libraries_for_books([3, 999])
        self.assertEqual(result, {3: (), 999: ()})

    def test_broken_wing_is_skipped_with_a_warning(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = self.db.virtual_libraries_for_books()
        self.assertNotIn("Broken", result[1])
        self.assertIn("Broken", err.getvalue())

    def test_refresh_picks_up_preference_changes(self):
        self.assertEqual(self.db.virtual_libraries_for_books()[1], ("Alpha Wing",))
        self.assertFalse(self.db.external_changes_detected())  # prime the baseline
        con = sqlite3.connect(self.db_path)
        con.execute(
            "UPDATE preferences SET val = ? WHERE key = 'virtual_libraries'",
            ('{"Gamma Wing": "title:Gamma"}',),
        )
        con.commit()
        con.close()
        self.assertTrue(self.db.external_changes_detected())
        self.db.refresh()
        result = self.db.virtual_libraries_for_books()
        self.assertEqual(result[3], ("Gamma Wing",))
        self.assertEqual(result[1], ())


class TestInverseUserCategories(TestInverseLibraryMaps):
    """user_categories_for_books: the inverse @Name map (1.25, Phase 16).

    Rides TestInverseLibraryMaps' fixture (books 1/2 tagged+authored, book 3
    bare; a composite column and three user categories defined)."""

    def test_members_list_what_each_book_holds(self):
        result = self.db.user_categories_for_books()
        self.assertEqual(
            result[1]["Favorites"], [["Alpha", "tags"], ["Ann Alpha", "authors"]]
        )
        self.assertEqual(
            result[2]["Favorites"], [["Alpha", "tags"], ["Ann Alpha", "authors"]]
        )
        # Book 3 holds nothing anywhere, but every category key is present.
        self.assertEqual(result[3], {"Favorites": [], "Comp Cat": [], "Nowhere": []})

    def test_restriction_answers_only_the_asked_ids(self):
        result = self.db.user_categories_for_books([3])
        self.assertEqual(list(result), [3])
        self.assertEqual(result[3]["Favorites"], [])

    def test_composite_member_matches_nothing_without_erroring(self):
        result = self.db.user_categories_for_books([1, 2])
        self.assertEqual(result[1]["Comp Cat"], [])
        self.assertEqual(result[2]["Comp Cat"], [])

    def test_unknown_member_location_matches_nothing(self):
        result = self.db.user_categories_for_books([1])
        self.assertEqual(result[1]["Nowhere"], [])

    def test_agrees_with_the_name_search_location(self):
        # The documented construction guarantee: the members this inverse map
        # lists are exactly the books @Name:<category> matches.
        for book_id in (1, 2, 3):
            for ucat in ("Favorites", "Nowhere"):
                listed = {
                    name
                    for name, _loc in self.db.user_categories_for_books([book_id])[
                        book_id
                    ][ucat]
                }
                if listed:
                    self.assertIn(book_id, self.db.search(f"@{ucat}:true"))
                else:
                    self.assertNotIn(book_id, self.db.search(f"@{ucat}:true"))


class TestIsNamesAndCategoriesParity(unittest.TestCase):
    """Issue #35 items 5 & 6: display.is_names custom columns (& splitting +
    author_to_author_sort) and get_categories parity (sort modes, custom
    series title_sort, categories_using_hierarchy)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "metadata.db")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, sort TEXT,
                author_sort TEXT, timestamp TEXT, pubdate TEXT, series_index REAL,
                has_cover INTEGER DEFAULT 0, last_modified TEXT, path TEXT);
            CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER);
            CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INTEGER, tag INTEGER);
            CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INTEGER);
            CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INTEGER, rating INTEGER);
            CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INTEGER, series INTEGER);
            CREATE TABLE publishers (id INTEGER PRIMARY KEY, name TEXT, sort TEXT);
            CREATE TABLE books_publishers_link (id INTEGER PRIMARY KEY, book INTEGER, publisher INTEGER);
            CREATE TABLE languages (id INTEGER PRIMARY KEY, lang_code TEXT);
            CREATE TABLE books_languages_link (id INTEGER PRIMARY KEY, book INTEGER, lang_code INTEGER, item_order INTEGER DEFAULT 0);
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT,
                uncompressed_size INTEGER, name TEXT);
            CREATE TABLE preferences (id INTEGER PRIMARY KEY, key TEXT UNIQUE, val TEXT);
            CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT, name TEXT,
                datatype TEXT, is_multiple INTEGER, editable INTEGER DEFAULT 1,
                display TEXT DEFAULT '{}', normalized INTEGER DEFAULT 1);
            CREATE TABLE custom_column_1 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_1_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
            CREATE TABLE custom_column_2 (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE books_custom_column_2_link (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER, extra REAL DEFAULT 1.0);

            INSERT INTO books (id, title, sort, series_index, path) VALUES
                (1, 'Book One', 'Book One', 1.0, 'A/1'),
                (2, 'Book Two', 'Book Two', 2.0, 'A/2'),
                (3, 'Livre Trois', 'Livre Trois', 1.0, 'A/3');
            INSERT INTO ratings (id, rating) VALUES (1, 10), (2, 4);
            INSERT INTO books_ratings_link (book, rating) VALUES (1, 2), (2, 2), (3, 1);
            INSERT INTO languages (id, lang_code) VALUES (1, 'eng'), (2, 'fra');
            INSERT INTO books_languages_link (book, lang_code) VALUES (1, 1), (2, 1), (3, 2);

            -- Hierarchical tags to test '.' vs ' ' ordering under categories_using_hierarchy
            INSERT INTO tags (id, name) VALUES
                (1, 'Foo.Bar'),
                (2, 'Foo A.Bar'),
                (3, 'Zeta');
            INSERT INTO books_tags_link (book, tag) VALUES
                (1, 1), (2, 1), (3, 2), (3, 3);

            INSERT INTO custom_columns (id, label, name, datatype, is_multiple, display, normalized) VALUES
                (1, 'narrators', 'Narrators', 'text', 1, '{"is_names": true}', 1),
                (2, 'subseries', 'Subseries', 'series', 0, '{}', 1);

            -- Row 1 carries an &-joined raw entry; row 2 has comma-bearing author name.
            INSERT INTO custom_column_1 (id, value) VALUES
                (1, 'Zed Alpha & Ann Beta'),
                (2, 'Leckie, Ann');
            INSERT INTO books_custom_column_1_link (book, value) VALUES
                (1, 1), (2, 2);

            INSERT INTO custom_column_2 (id, value) VALUES
                (1, 'The Expanse'),
                (2, 'Alpha Saga'),
                (3, 'Le Cycle');
            INSERT INTO books_custom_column_2_link (book, value, extra) VALUES
                (1, 1, 1.0), (2, 2, 1.0), (3, 3, 1.0);
            """
        )
        conn.commit()
        conn.close()
        self.db = CalibreDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.temp_dir)

    def test_is_names_splits_on_ampersand_and_preserves_commas(self):
        self.assertEqual(self.db.field(1, "#narrators"), ["Zed Alpha", "Ann Beta"])
        self.assertEqual(self.db.field(2, "#narrators"), ["Leckie, Ann"])
        self.assertEqual(self.db.search('#narrators:="Ann Beta"'), {1})
        self.assertEqual(self.db.search('#narrators:="Leckie, Ann"'), {2})
        self.assertEqual(self.db.search("#narrators:#=2"), {1})
        self.assertEqual(self.db.search("Beta"), {1})

    def test_is_names_categories_use_author_to_author_sort_and_roundtrip(self):
        cats = self.db.get_categories()
        narrators = cats["#narrators"]
        # Sort keys: "Alpha, Zed", "Beta, Ann", "Leckie, Ann"
        self.assertEqual(
            [(n["name"], n["sort"]) for n in narrators],
            [
                ("Zed Alpha", "Alpha, Zed"),
                ("Ann Beta", "Beta, Ann"),
                ("Leckie, Ann", "Leckie, Ann"),
            ],
        )
        for node in narrators:
            self.assertEqual(
                self.db.search(node["search_expression"]), set(node["id_set"])
            )

    def test_custom_series_uses_language_aware_title_sort(self):
        cats = self.db.get_categories()
        subseries = cats["#subseries"]
        # Alpha Saga -> "Alpha Saga", Le Cycle (French book 3) -> "Cycle, Le",
        # The Expanse (English book 1) -> "Expanse, The".
        self.assertEqual(
            [(n["name"], n["sort"]) for n in subseries],
            [
                ("Alpha Saga", "Alpha Saga"),
                ("Le Cycle", "Cycle, Le"),
                ("The Expanse", "Expanse, The"),
            ],
        )

    def test_get_categories_sort_modes_and_validation(self):
        pop = self.db.get_categories(sort="popularity")
        # Foo.Bar has count 2; Foo A.Bar and Zeta have count 1.
        self.assertEqual(
            [n["name"] for n in pop["tags"]], ["Foo.Bar", "Foo A.Bar", "Zeta"]
        )
        by_rating = self.db.get_categories(sort="rating")
        # Book 3 has rating 10 (5.0 stars, tags Foo A.Bar & Zeta); books 1 & 2 have rating 4 (2.0 stars, tag Foo.Bar).
        self.assertEqual(by_rating["tags"][-1]["name"], "Foo.Bar")
        self.assertEqual(by_rating["tags"][0]["avg_rating"], 5.0)
        with self.assertRaises(ValueError):
            self.db.get_categories(sort="bogus")

    def test_hierarchical_dot_sorting_honors_preference(self):
        # Without categories_using_hierarchy: ' ' (32) < '.' (46), so "Foo A.Bar" < "Foo.Bar".
        plain = self.db.get_categories()["tags"]
        self.assertEqual([n["name"] for n in plain], ["Foo A.Bar", "Foo.Bar", "Zeta"])
        # With tags listed in categories_using_hierarchy: '.' maps to '\t' (9) < ' ',
        # so "Foo.Bar" sorts ahead of "Foo A.Bar".
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO preferences (key, val) VALUES ('categories_using_hierarchy', ?)",
            (json.dumps(["tags"]),),
        )
        con.commit()
        con.close()
        self.db.refresh()
        hier = self.db.get_categories()["tags"]
        self.assertEqual([n["name"] for n in hier], ["Foo.Bar", "Foo A.Bar", "Zeta"])


class TestIdentifierNodeExpressions(unittest.TestCase):
    """Issue #246: an identifier node carries ``identifiers:=<key>:true``
    only when the grammar can reproduce its id_set exactly -- no parens,
    colons, leading dots, or fold collisions with another key; everything
    else carries the empty expression (#192's convention)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        lib = os.path.join(self.temp_dir, "lib")
        os.makedirs(lib)
        from cquarry.write import WritableCalibreDB, create_library

        create_library(lib)
        self.db_path = os.path.join(lib, "metadata.db")
        with WritableCalibreDB(self.db_path) as wdb:
            b1 = wdb.add_book("B1", ["Author"])
            b2 = wdb.add_book("B2", ["Author"])
            # Raw rows: upstream's identifier cleaning strips several of
            # these shapes, so they only reach the library through a
            # damaged or hand-edited database -- exactly the rows the
            # node contract still has to answer for honestly.
            for key, val, book in (
                ("foo(bar)", "1", b1),
                ("foo(", "2", b1),
                (".isbn", "3", b1),
                ("a:b", "4", b1),
                ("ISBN", "5", b1),
                ("isbn", "6", b2),
                ("goodreads", "7", b2),
            ):
                wdb.conn.execute(
                    "INSERT INTO identifiers (book, type, val) VALUES (?, ?, ?)",
                    (book, key, val),
                )
            wdb.conn.commit()

    def _nodes(self, db):
        return {n["name"]: n for n in db.get_categories()["identifiers"]}

    def test_grammar_breaking_keys_carry_empty_expressions(self):
        with CalibreDB(self.db_path) as db:
            nodes = self._nodes(db)
            for key in ("foo(bar)", "foo(", ".isbn", "a:b", "ISBN", "isbn"):
                self.assertEqual(nodes[key]["search_expression"], "", key)
                # The node keeps its own id_set even without an expression.
                self.assertTrue(nodes[key]["id_set"], key)

    def test_fold_collision_yields_on_both_spellings(self):
        with CalibreDB(self.db_path) as db:
            nodes = self._nodes(db)
            # "ISBN" and "isbn" collide on the fold: either keypair form
            # would answer for both books, so both yield.
            self.assertEqual(nodes["ISBN"]["search_expression"], "")
            self.assertEqual(nodes["isbn"]["search_expression"], "")
            self.assertEqual(set(nodes["ISBN"]["id_set"]), {1})
            self.assertEqual(set(nodes["isbn"]["id_set"]), {2})

    def test_ordinary_keys_keep_expressions_that_reproduce(self):
        with CalibreDB(self.db_path) as db:
            nodes = self._nodes(db)
            expr = nodes["goodreads"]["search_expression"]
            self.assertEqual(expr, "identifiers:=goodreads:true")
            self.assertEqual(db.search(expr), set(nodes["goodreads"]["id_set"]))


class TestNodeExpressionHonesty(unittest.TestCase):
    """Issue #330: a node's expression reproduces its books or is empty,
    and the user-category map agrees with ``@Name`` on composites."""

    def setUp(self):
        from cquarry.write import WritableCalibreDB, create_library

        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = create_library(os.path.join(root, "lib"))
        with WritableCalibreDB(self.db_path) as wdb:
            self.one = wdb.add_book("B1", ["Rivera,Sam", "Solo, Ann"])
            self.two = wdb.add_book("B2", ["Rivera, Sam"])
            wdb.conn.executemany(
                "INSERT INTO identifiers (book, type, val) VALUES (?, ?, ?)",
                [(self.one, "", "123"), (self.two, "a=b", "456")],
            )
            wdb.conn.commit()
            wdb.create_custom_column(
                "comp", "Comp", "composite", display={"composite_template": "{title}"}
            )
            wdb.set_preference("user_categories", {"CompCat": [["B1", "#comp"]]})

    def test_unique_tag_spellings_take_linear_folds(self):
        from unittest.mock import patch

        from cquarry.search import _fold
        from cquarry.write import WritableCalibreDB

        names = [f"Tag {n}" for n in range(180)]
        with WritableCalibreDB(self.db_path) as writer:
            writer.set_tags(self.one, names)
        with (
            CalibreDB(self.db_path) as db,
            patch("cquarry._db_categories._fold", wraps=_fold) as fold,
        ):
            tags = db.get_categories()["tags"]
        self.assertEqual({node["name"] for node in tags}, set(names))
        self.assertLess(fold.call_count, 4 * len(names))

    def test_expressions_reproduce_their_nodes_or_are_empty(self):
        with CalibreDB(self.db_path) as db:
            categories = db.get_categories()
            for category, nodes in categories.items():
                for node in nodes:
                    if node["search_expression"]:
                        with self.subTest(category=category, node=node["name"]):
                            self.assertEqual(
                                db.search(node["search_expression"]), node["id_set"]
                            )
            authors = {n["name"]: n["search_expression"] for n in categories["authors"]}
            self.assertEqual(authors["Rivera,Sam"], "")
            self.assertEqual(authors["Rivera, Sam"], "")
            self.assertEqual(authors["Solo, Ann"], 'authors:="Solo, Ann"')
            identifiers = {
                n["name"]: n["search_expression"] for n in categories["identifiers"]
            }
            self.assertEqual(identifiers[""], "")
            self.assertEqual(identifiers["a=b"], "identifiers:=a=b:true")

    def test_composite_user_category_members_agree_with_search(self):
        with CalibreDB(self.db_path) as db:
            self.assertEqual(db.search("@CompCat:true"), {self.one})
            membership = db.user_categories_for_books()
            self.assertEqual(membership[self.one]["CompCat"], [["B1", "#comp"]])
            self.assertEqual(membership[self.two]["CompCat"], [])
