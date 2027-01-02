"""The shared write fixtures keep the v28 constraints, and test classes keep
unique names (issue #337)."""

import ast
import re
import sqlite3
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path

from _write_fixtures import _ADD_BOOK_SCHEMA, _BATCH3_SCHEMA, _WRITE_SCHEMA

from cquarry._write_schema import initialize_schema
from cquarry.write import register_udfs


def _triggers(conn):
    return {
        name: (table, " ".join(sql.split()))
        for name, table, sql in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'trigger'"
        )
        if name.startswith("fkc_")
    }


def _collations(conn, table, columns):
    """Each column's own collation, which only an index on it reveals."""
    found = {}
    for column in columns:
        conn.execute(f"CREATE INDEX probe ON {table}({column})")
        found[column] = conn.execute("PRAGMA index_xinfo(probe)").fetchone()[4]
        conn.execute("DROP INDEX probe")
    return found


def _checks(conn, table):
    (sql,) = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return ["".join(check.split()) for check in re.findall(r"CHECK\s*\([^)]*\)+", sql)]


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
        out[table] = (
            columns,
            unique,
            _collations(conn, table, columns),
            _checks(conn, table),
        )
    return out


class TestFixtureSchema(unittest.TestCase):
    def test_shared_tables_match_v28_constraints(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            register_udfs(conn)
            initialize_schema(conn)
            expected = _tables(conn)
            triggers = _triggers(conn)
        for label, schema in (
            ("write", _WRITE_SCHEMA),
            ("add_book", _ADD_BOOK_SCHEMA),
            ("batch3", _BATCH3_SCHEMA),
        ):
            with closing(sqlite3.connect(":memory:")) as conn:
                conn.executescript(schema)
                actual = _tables(conn)
                actual_triggers = _triggers(conn)
            for table in actual.keys() & expected.keys():
                columns, unique, collations, checks = actual[table]
                want, want_unique, want_collations, want_checks = expected[table]
                with self.subTest(schema=label, table=table):
                    self.assertEqual(unique, want_unique)
                    self.assertEqual(collations, want_collations)
                    self.assertEqual(checks, want_checks)
                    self.assertEqual(
                        {n: t for n, t in actual_triggers.items() if t[0] == table},
                        {n: t for n, t in triggers.items() if t[0] == table},
                    )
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
