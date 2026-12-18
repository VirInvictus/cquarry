"""Tests for the per-category hierarchy separator (issue #147, upstream
Calibre 9.21 commit 336434912a): a hierarchical category's values may
split on a configured level separator instead of the default dot, in the
``=.x``/``=..x`` exact forms, the anchored child boundary, and the tag
browser ordering. The engine cases mirror upstream's own pinned search
block from the commit's test hunk."""

import unittest

from cquarry.db import CalibreDB
from cquarry.helpers import (
    DEFAULT_HIERARCHY_SEPARATOR,
    HIERARCHY_SEPARATORS,
    hierarchy_components,
    hierarchy_separators_from_pref,
    tag_rollup,
    tags_to_tree,
)
from cquarry.search import SearchEngine
from cquarry.write import WritableCalibreDB, create_library

TAGS = {
    1: ["Biography/U.S.A.", "A.B"],
    2: ["Biography/U.K.", "Biography a/x"],
    3: ["FICTION / Fantasy / Urban"],
}


class _SepProvider:
    """In-memory provider carrying a configurable separator map."""

    seps: dict[str, str] = {}

    def all_ids(self):
        return set(TAGS)

    def field(self, book_id, location):
        return TAGS.get(book_id) if location == "tags" else None

    def vl_expression(self, name):
        return None

    def saved_search(self, name):
        return None

    def custom_locations(self):
        return {}

    def hierarchy_separators(self):
        return self.seps


def _engine(seps):
    provider = _SepProvider()
    provider.seps = seps
    return SearchEngine(provider)


class TestHierarchySeparatorHelpers(unittest.TestCase):
    def test_vocabulary_and_pref_filter(self):
        self.assertEqual(DEFAULT_HIERARCHY_SEPARATOR, ".")
        self.assertEqual(
            HIERARCHY_SEPARATORS, (".", "/", " / ", ">", " > ", "|", " | ")
        )
        self.assertEqual(
            hierarchy_separators_from_pref(
                {"tags": "/", "series": "x", "authors": "/", "bad": "..", 3: "/"}
            ),
            {"tags": "/", "authors": "/"},
        )
        self.assertEqual(hierarchy_separators_from_pref(None), {})
        self.assertEqual(hierarchy_separators_from_pref(["tags"]), {})

    def test_components_split_and_clean_hierarchy_rule(self):
        self.assertEqual(hierarchy_components("A.B"), ["A", "B"])
        for name in ("U.S.A.", ".A", "A..B", "A. B"):
            self.assertEqual(hierarchy_components(name), [name], name)
        self.assertEqual(
            hierarchy_components("FICTION / Fantasy", " / "), ["FICTION", "Fantasy"]
        )
        self.assertEqual(
            hierarchy_components("FICTION / Fantasy", "/"), ["FICTION / Fantasy"]
        )
        self.assertEqual(
            hierarchy_components("Biography/U.S.A.", "/"), ["Biography", "U.S.A."]
        )

    def test_tree_and_rollup_take_a_separator(self):
        self.assertEqual(
            tags_to_tree(["Bio/U.S.A.", "Bio/U.K."], sep="/"),
            {"Bio": {"U.S.A.": {}, "U.K.": {}}},
        )
        self.assertEqual(
            tag_rollup({"Bio/U.S.A.": 2, "Bio/U.K.": 1}, sep="/"),
            {"Bio": 3, "Bio/U.S.A.": 2, "Bio/U.K.": 1},
        )
        # The default keeps the dot shape every consumer ships.
        self.assertEqual(
            tag_rollup({"Fic.Fantasy": 3, "Fic.Fantasy.Epic": 2}),
            {"Fic": 5, "Fic.Fantasy": 5, "Fic.Fantasy.Epic": 2},
        )


class TestHierarchySeparatorSearch(unittest.TestCase):
    """Upstream's pinned block: the separator changes what the =. and =..
    exact forms and the anchored child rule treat as a level boundary."""

    def test_slash_separator(self):
        engine = _engine({"tags": "/"})
        cases = {
            "tags:=.Biography": {1, 2},
            "tags:=.Biography/U.S.A.": {1},
            "tags:=.Biography/U": set(),
            "tags:=..U.S.A.": {1},
            "tags:=.A": set(),
            "tags:=.FICTION": set(),
            "tags:Biography": {1, 2},
        }
        for query, want in cases.items():
            self.assertEqual(engine.search(query), want, query)

    def test_spaced_separator(self):
        engine = _engine({"tags": " / "})
        cases = {
            "tags:=.FICTION": {3},
            "tags:=.fiction / fantasy": {3},
            "tags:=..Fantasy": {3},
            "tags:=.Biography": set(),
        }
        for query, want in cases.items():
            self.assertEqual(engine.search(query), want, query)

    def test_default_dot_is_unchanged(self):
        engine = _engine({})
        cases = {
            "tags:=.A": {1},
            "tags:=..B": {1},
            "tags:=.Biography": set(),
            "tags:Biography": set(),
        }
        for query, want in cases.items():
            self.assertEqual(engine.search(query), want, query)

    def test_explicit_map_overrides_the_hook(self):
        engine = SearchEngine(_SepProvider(), hierarchy_separators={"tags": "/"})
        self.assertEqual(engine.search("tags:=.Biography"), {1, 2})

    def test_separator_accessors(self):
        engine = _engine({"tags": " / "})
        self.assertEqual(engine.hierarchy_separator("tags"), " / ")
        self.assertEqual(engine.hierarchy_separator("series"), ".")

    def test_all_sweep_threads_the_separator(self):
        # The bare-term/all: sweep passes the swept location's separator,
        # exactly like upstream's ub_match loop (reviewer finding).
        engine = _engine({"tags": "/"})
        self.assertEqual(engine.search("all:=.Biography"), {1, 2})
        self.assertEqual(engine.search("all:=..U.S.A."), {1})
        self.assertEqual(engine.search("all:=.A"), set())


class TestHierarchySeparatorProviderAndWriter(unittest.TestCase):
    def setUp(self):
        import os
        import tempfile

        self.root = os.path.join(tempfile.mkdtemp(), "lib")
        create_library(self.root)

    def test_provider_map_filters_and_defaults(self):
        with WritableCalibreDB(self.root + "/metadata.db") as wdb:
            wdb.set_preference(
                "categories_using_hierarchy", ["tags", "series", "#story"]
            )
            wdb.set_preference(
                "categories_hierarchy_separators", {"tags": "/", "authors": "/"}
            )
            # A hand-edited pref holding a non-vocabulary separator (the
            # strict writer refuses one) is dropped on read, and
            # unlisted hierarchical categories default to the dot.
            wdb._write_pref_json(
                "categories_hierarchy_separators",
                {"tags": "/", "series": "x", "nope": ".."},
            )
        with CalibreDB(self.root + "/metadata.db") as db:
            self.assertEqual(
                db.get_hierarchy_separators(),
                {"tags": "/", "series": ".", "#story": "."},
            )
            self.assertEqual(db.hierarchy_separators(), db.get_hierarchy_separators())

    def test_writer_validates_separator_vocabulary(self):
        with WritableCalibreDB(self.root + "/metadata.db") as wdb:
            wdb.set_preference(
                "categories_hierarchy_separators", {"tags": " > ", "story": "|"}
            )
            for bad in ({"tags": ".."}, {"tags": 5}, ["tags"]):
                with self.assertRaises(ValueError):
                    wdb.set_preference("categories_hierarchy_separators", bad)
            with self.assertRaises(ValueError):
                wdb.set_preference("categories_using_hierarchy", "tags")
            with self.assertRaises(ValueError):
                wdb.set_preference("categories_using_hierarchy", ["tags", 3])

    def test_provider_gates_on_categories_using_hierarchy(self):
        # A separator is used only while its category is hierarchical:
        # with the gate empty the map is empty (upstream's commented
        # engine case).
        with WritableCalibreDB(self.root + "/metadata.db") as wdb:
            wdb.set_preference("categories_hierarchy_separators", {"tags": "/"})
            wdb.set_preference("categories_using_hierarchy", [])
        with CalibreDB(self.root + "/metadata.db") as db:
            self.assertEqual(db.get_hierarchy_separators(), {})

    def test_search_and_categories_read_the_stored_map(self):
        with WritableCalibreDB(self.root + "/metadata.db") as wdb:
            wdb.add_book("Bio Book", ["A"])
            wdb.set_tags(1, ["Biography/U.S.A.", "A.B"])
            wdb.set_preference("categories_using_hierarchy", ["tags", "series"])
            wdb.set_preference("categories_hierarchy_separators", {"tags": "/"})
        with CalibreDB(self.root + "/metadata.db") as db:
            self.assertEqual(db.search("tags:=.Biography"), {1})
            self.assertEqual(db.search("tags:=..U.S.A."), {1})
            self.assertEqual(db.search("tags:=.A"), set())
            self.assertEqual(db.search("tags:=.Biography/U.S.A."), {1})
            nodes = {n["name"]: n for n in db.get_categories()["tags"]}
            self.assertIn("Biography/U.S.A.", nodes)
            self.assertIn("A.B", nodes)
            # The entity id resolver agrees with the anchored search rule
            # (reviewer finding: it used to hardcode the dot).
            self.assertEqual(db.get_entity_book_ids("tags", "Biography"), {1})
            self.assertEqual(db.get_entity_book_ids("tags", "U.S.A."), set())

    def test_tag_rollup_ids_takes_the_separator(self):
        # The DB-level id-set twin builds implied nodes under the same
        # separator (2.12.1, completing #147's rollup half).
        db_path = self.root + "/metadata.db"
        with WritableCalibreDB(db_path) as wdb:
            wdb.add_book("One", ["A"])
            wdb.set_tags(1, ["Biography/U.S.A.", "Biography/U.K."])
            wdb.set_preference("categories_using_hierarchy", ["tags"])
            wdb.set_preference("categories_hierarchy_separators", {"tags": "/"})
        with CalibreDB(db_path) as db:
            slash_rollup = db.tag_rollup_ids(sep="/")
            dot_rollup = db.tag_rollup_ids()
        self.assertIn("Biography", slash_rollup)
        self.assertEqual(slash_rollup["Biography"], frozenset({1}))
        self.assertNotIn("Biography", dot_rollup)
        # Dot mode splits the whole slash string on dots (the trailing
        # dot folds into the last implied prefix).
        self.assertIn("Biography/U.S.A", dot_rollup)
        self.assertIn("Biography/U.K", dot_rollup)

    def test_long_lived_reader_follows_refresh_for_separators(self):
        # The engine snapshots the separator map at first search. The
        # coherence boundary for a long-lived reader is refresh()
        # (programmer contracts), exactly like every other preference
        # hook: after an external pref write the old engine still
        # answers, refresh() drops it, and the next search rebuilds with
        # the fresh map.
        db_path = self.root + "/metadata.db"
        with WritableCalibreDB(db_path) as wdb:
            wdb.add_book("Bio Book", ["A"])
            wdb.set_tags(1, ["Biography/U.S.A.", "A.B"])
        with CalibreDB(db_path) as db:
            self.assertEqual(db.search("tags:=.Biography"), set())
            self.assertEqual(db.search("tags:=.A"), {1})
            with WritableCalibreDB(db_path) as wdb:
                wdb.set_preference("categories_using_hierarchy", ["tags"])
                wdb.set_preference("categories_hierarchy_separators", {"tags": "/"})
            # Stale until the documented boundary, fresh after it.
            self.assertEqual(db.search("tags:=.Biography"), set())
            db.refresh()
            self.assertEqual(db.search("tags:=.Biography"), {1})
            self.assertEqual(db.search("tags:=.A"), set())
