"""The shared write fixtures keep the v28 constraints, and test classes keep
unique names (issue #337)."""

import ast
import sqlite3
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path

from _write_fixtures import _ADD_BOOK_SCHEMA, _BATCH3_SCHEMA, _WRITE_SCHEMA

from cquarry._write_schema import initialize_schema
from cquarry.write import register_udfs


def _tables(conn):
    names = [
        name
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if not name.startswith(("annotations_fts", "sqlite_"))
    ]
    out = {}
    for table in names:
        columns = {
            row[1]: (bool(row[3]), row[4] is not None)
            for row in conn.execute(f"PRAGMA table_info({table})")
            if not row[5]
        }
        unique = set()
        for index in conn.execute(f"PRAGMA index_list({table})").fetchall():
            if index[2]:
                info = conn.execute(f"PRAGMA index_xinfo({index[1]})")
                unique.add(tuple((row[2], row[4]) for row in info if row[5]))
        out[table] = columns, unique
    return out


class TestFixtureSchema(unittest.TestCase):
    def test_shared_tables_match_v28_constraints(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            register_udfs(conn)
            initialize_schema(conn)
            expected = _tables(conn)
        for label, schema in (
            ("write", _WRITE_SCHEMA),
            ("add_book", _ADD_BOOK_SCHEMA),
            ("batch3", _BATCH3_SCHEMA),
        ):
            with closing(sqlite3.connect(":memory:")) as conn:
                conn.executescript(schema)
                actual = _tables(conn)
            for table in actual.keys() & expected.keys():
                columns, unique = actual[table]
                want, want_unique = expected[table]
                with self.subTest(schema=label, table=table):
                    self.assertEqual(unique, want_unique)
                    self.assertEqual(columns.keys(), want.keys())
                    for name, (not_null, has_default) in columns.items():
                        self.assertEqual(not_null, want[name][0], name)
                        if want[name][0]:
                            self.assertEqual(has_default, want[name][1], name)

    def test_direct_custom_column_is_unique_per_book(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(_WRITE_SCHEMA)
            conn.execute("INSERT INTO custom_column_2(book, value) VALUES (1, 1)")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO custom_column_2(book, value) VALUES (1, 0)")

    def test_class_names_are_unique(self):
        names = Counter(
            node.name
            for path in Path(__file__).parent.glob("test_*.py")
            for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, ast.ClassDef) and node.name.startswith("Test")
        )
        self.assertEqual([name for name, count in names.items() if count > 1], [])


if __name__ == "__main__":
    unittest.main()
