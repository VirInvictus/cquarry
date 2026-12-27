"""Exact metadata links and bounded traversal (issue #307)."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing

from cquarry.db import CalibreDB
from cquarry.graph import NodeRef, find_entities, linked_nodes, metadata_graph
from cquarry.write import WritableCalibreDB, create_library


class TestGraph(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = create_library(os.path.join(root, "lib"))
        with WritableCalibreDB(self.path) as wdb:
            wdb.create_custom_column("saga", "Saga", "series")
            self.a = wdb.add_book("Alpha", ["Zed, Ann", "Bo"])
            self.b = wdb.add_book("Beta", ["Bo"])
            self.c = wdb.add_book("Gamma", ["García"])
            self.d = wdb.add_book("Delta", ["Garcia"])
            wdb.set_tags(self.a, ["Fiction", "Fiction.Space"])
            wdb.set_tags(self.b, ["Fiction.Space"])
            wdb.set_series(self.a, "Run", 2.5)
            wdb.set_custom_column(self.b, "#saga", "Arc", series_index=3)
        db = self.db = self.enterContext(CalibreDB(self.path))
        self.author = {
            e["name"].replace("|", ","): e["id"] for e in db.get_entities("authors")
        }

    def test_one_hop_from_a_book_keeps_order_and_row_ids(self):
        graph = metadata_graph(self.db, [NodeRef("book", self.a)])
        authors = [e for e in graph.edges if e.target.kind == "authors"]
        self.assertEqual(
            [(e.target.id, e.position) for e in authors],
            [(self.author["Zed, Ann"], 1), (self.author["Bo"], 2)],
        )
        labels = {n.ref: n.label for n in graph.nodes}
        self.assertEqual(labels[authors[0].target], "Zed, Ann")
        (series,) = [e for e in graph.edges if e.target.kind == "series"]
        self.assertEqual(series.index, 2.5)
        self.assertEqual(graph.library_uuid, self.db.get_library_uuid())
        self.assertTrue(graph.complete)
        (book,) = [n for n in graph.nodes if n.ref.kind == "book"]
        self.assertEqual(book.uuid, self.db.get_book(self.a)["uuid"])

    def test_dotted_tags_and_namesakes_stay_separate(self):
        graph = metadata_graph(self.db, [NodeRef("book", self.a)], fields=["tags"])
        self.assertEqual(
            sorted(n.label for n in graph.nodes if n.ref.kind == "tags"),
            ["Fiction", "Fiction.Space"],
        )
        found = find_entities(self.db, "authors", "garcia")
        self.assertEqual({n.label for n in found}, {"Garcia", "García"})
        self.assertEqual(find_entities(self.db, "authors", "García")[0].label, "García")
        graph = metadata_graph(self.db, [found[0].ref])
        self.assertEqual(len([n for n in graph.nodes if n.ref.kind == "book"]), 1)

    def test_hops_cycles_and_custom_series(self):
        seed = [NodeRef("book", self.a)]
        two = metadata_graph(self.db, seed, hops=2)
        self.assertIn(NodeRef("book", self.b), {n.ref for n in two.nodes})
        many = metadata_graph(self.db, seed, hops=9)
        (arc,) = [e for e in many.edges if e.target.kind == "#saga"]
        self.assertEqual((arc.book_id, arc.index), (self.b, 3.0))
        self.assertEqual(len({e.id for e in many.edges}), len(many.edges))
        self.assertNotIn(NodeRef("book", self.c), {n.ref for n in many.nodes})
        self.assertEqual(metadata_graph(self.db, seed, hops=0).edges, ())

    def test_scope_is_a_boundary(self):
        graph = metadata_graph(
            self.db, [NodeRef("book", self.a)], hops=3, book_ids=[self.a]
        )
        self.assertEqual(
            [n.ref.id for n in graph.nodes if n.ref.kind == "book"], [self.a]
        )
        bo = NodeRef("authors", self.author["Bo"])
        self.assertEqual(linked_nodes(self.db, bo).total, 2)
        self.assertEqual(linked_nodes(self.db, bo, book_ids=[self.b]).total, 1)

    def test_limits_are_reported(self):
        bo = NodeRef("authors", self.author["Bo"])
        graph = metadata_graph(self.db, [bo], max_links=1)
        (cut,) = graph.truncated
        self.assertEqual((cut.ref, cut.shown, cut.total), (bo, 1, 2))
        self.assertFalse(graph.complete)
        graph = metadata_graph(self.db, [NodeRef("book", self.a)], max_nodes=2)
        self.assertEqual((len(graph.nodes), graph.limits), (2, ("max_nodes",)))
        graph = metadata_graph(self.db, [bo], max_seconds=0)
        self.assertEqual((graph.edges, graph.limits), ((), ("max_seconds",)))

    def test_pages_are_stable(self):
        bo = NodeRef("authors", self.author["Bo"])
        pages = [linked_nodes(self.db, bo, offset=n, limit=1) for n in range(3)]
        self.assertEqual(
            [[n.ref.id for n in p.nodes] for p in pages], [[self.a], [self.b], []]
        )
        self.assertEqual([p.total for p in pages], [2, 2, 2])
        page = linked_nodes(self.db, NodeRef("book", self.a), "authors", offset=1)
        self.assertEqual(
            [
                (n.label, e.position)
                for n, e in zip(page.nodes, page.edges, strict=True)
            ],
            [("Bo", 2)],
        )

    def test_bad_references_are_refused(self):
        book = NodeRef("book", self.a)
        for call in (
            lambda: metadata_graph(self.db, []),
            lambda: metadata_graph(self.db, [NodeRef("book", 999)]),
            lambda: metadata_graph(self.db, [NodeRef("tags", 999)]),
            lambda: metadata_graph(self.db, [NodeRef("people", 1)]),
            lambda: metadata_graph(self.db, [book], fields=["people"]),
            lambda: metadata_graph(self.db, [book], book_ids=[]),
            lambda: metadata_graph(self.db, [book], book_ids=[self.b]),
            lambda: metadata_graph(self.db, [book], hops=-1),
            lambda: linked_nodes(self.db, book),
            lambda: linked_nodes(self.db, NodeRef("authors", 1), "tags"),
        ):
            with self.assertRaises(ValueError):
                call()

    def test_missing_tables_are_reported_as_absent(self):
        with WritableCalibreDB(self.path) as wdb:
            wdb.conn.execute("ALTER TABLE books_languages_link RENAME TO gone")
            wdb.conn.commit()
        with CalibreDB(self.path) as db:
            graph = metadata_graph(db, [NodeRef("book", self.a)])
        coverage = dict(graph.coverage)
        self.assertEqual(
            (coverage["languages"], coverage["authors"]), ("absent", "read")
        )
        self.assertFalse(graph.complete)

    def test_reopened_library_gives_the_same_json(self):
        seeds = [NodeRef("book", self.b), NodeRef("book", self.a)]
        first = json.dumps(metadata_graph(self.db, seeds, hops=3).to_dict())
        with CalibreDB(self.path) as db:
            second = json.dumps(metadata_graph(db, reversed(seeds), hops=3).to_dict())
        self.assertEqual(first, second)

    def test_query_count_does_not_grow_with_the_frontier(self):
        with WritableCalibreDB(self.path) as wdb, wdb.batch():
            ids = [wdb.add_book(f"Book {n}", [f"Author {n}"]) for n in range(80)]
        counts = []
        for seeds in (ids[:1], ids):
            with CalibreDB(self.path) as db:
                statements = []
                db.conn.set_trace_callback(statements.append)
                metadata_graph(db, [NodeRef("book", i) for i in seeds])
                db.conn.set_trace_callback(None)
                counts.append(len(statements))
        self.assertEqual(counts[0], counts[1])

    def test_bool_seeds_and_broken_budgets_are_refused(self):
        with self.assertRaises(ValueError):
            NodeRef("book", True)
        with self.assertRaises(TypeError):
            metadata_graph(self.db, [NodeRef("book", self.a)], max_seconds=True)
        with self.assertRaises(ValueError):
            metadata_graph(self.db, [NodeRef("book", self.a)], max_seconds=float("nan"))
        # Zero stays legal: the pinned cut-immediately value.
        graph = metadata_graph(self.db, [NodeRef("book", self.a)], max_seconds=0)
        self.assertEqual(graph.limits, ("max_seconds",))

    def test_languages_follow_item_order(self):
        # The contract (programmer-contracts.md): languages order by
        # item_order, not the link id. Reversed link ids must not flip
        # the positions (#363).
        with WritableCalibreDB(self.path) as wdb:
            book = wdb.add_book("Langs", ["Poly"])
            wdb.conn.execute("INSERT INTO languages (lang_code) VALUES ('eng')")
            eng = wdb.conn.execute(
                "SELECT id FROM languages WHERE lang_code = 'eng'"
            ).fetchone()["id"]
            wdb.conn.execute("INSERT INTO languages (lang_code) VALUES ('deu')")
            deu = wdb.conn.execute(
                "SELECT id FROM languages WHERE lang_code = 'deu'"
            ).fetchone()["id"]
            # Insert deu (position 1) AFTER eng (position 2): the link
            # ids run opposite to the item order.
            wdb.conn.execute(
                "INSERT INTO books_languages_link (book, lang_code,"
                " item_order) VALUES (?, ?, 2)",
                (book, eng),
            )
            wdb.conn.execute(
                "INSERT INTO books_languages_link (book, lang_code,"
                " item_order) VALUES (?, ?, 1)",
                (book, deu),
            )
            wdb.conn.commit()
        with CalibreDB(self.path) as db:
            graph = metadata_graph(db, [NodeRef("book", book)], fields=["languages"])
            langs = [e.target.id for e in graph.edges if e.target.kind == "languages"]
            positions = db.get_book(book)["languages"]
        self.assertEqual([langs.index(eng), langs.index(deu)], [1, 0])
        self.assertEqual(positions[0], "deu")

    def test_a_custom_column_without_its_tables_is_absent_not_an_error(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            for table in ("books_custom_column_1_link", "custom_column_1"):
                conn.execute(f"DROP TABLE {table}")
        graph = metadata_graph(self.db, [NodeRef("book", self.b)])
        # The gated field simply never enters the traversal: no error,
        # no coverage claim about a surface that does not exist (#363).
        self.assertNotIn("#saga", dict(graph.coverage))


if __name__ == "__main__":
    unittest.main()
