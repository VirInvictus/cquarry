"""Read-only logical evidence for comparing Calibre catalogues."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from cquarry._db_hydration import _is_schema_error
from cquarry._db_snapshot import _close_ro_handle, _open_ro_with_snapshot
from cquarry._internal import canonical_json
from cquarry.helpers import _contained_path

if TYPE_CHECKING:
    from cquarry.db import CalibreDB


__all__ = [
    "BookChange",
    "BookEvidence",
    "CatalogueDiff",
    "CatalogueDiffPolicy",
    "CatalogueEvidenceError",
    "CatalogueSnapshot",
    "FieldChange",
    "FieldEvidence",
    "capture_catalogue",
    "catalogue_field",
    "diff_catalogues",
]


class CatalogueEvidenceError(ValueError):
    """The evidence cannot be captured or compared under the requested contract."""


@dataclass(frozen=True)
class FieldEvidence:
    field: str
    digest: str
    detail_json: str | None = None


@dataclass(frozen=True)
class BookEvidence:
    book_id: int
    fields: tuple[FieldEvidence, ...]


@dataclass(frozen=True)
class CatalogueSnapshot:
    schema_version: int
    library_id: str
    scope: tuple[int, ...] | None
    coverage: tuple[str, ...]
    book_fields: tuple[str, ...]
    books: tuple[BookEvidence, ...]
    catalogue: tuple[FieldEvidence, ...]
    digest: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible baseline artifact."""

        def fields(entries):
            return [
                {"field": item.field, "digest": item.digest}
                | (
                    {"detail_json": item.detail_json}
                    if item.detail_json is not None
                    else {}
                )
                for item in entries
            ]

        return {
            "schema_version": self.schema_version,
            "library_id": self.library_id,
            "scope": list(self.scope) if self.scope is not None else None,
            "coverage": list(self.coverage),
            "book_fields": list(self.book_fields),
            "books": [
                {"book_id": row.book_id, "fields": fields(row.fields)}
                for row in self.books
            ],
            "catalogue": fields(self.catalogue),
            "digest": self.digest,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CatalogueSnapshot:
        """Read and verify an artifact's structure and logical digest."""

        def digest(value):
            if (
                not isinstance(value, str)
                or len(value) != 64
                or any(char not in "0123456789abcdef" for char in value)
            ):
                raise CatalogueEvidenceError("Invalid snapshot digest")
            return value

        def list_of(row, key, predicate):
            values = row[key]
            if not isinstance(values, list) or not all(
                predicate(value) for value in values
            ):
                raise CatalogueEvidenceError(f"Invalid snapshot {key}")
            return tuple(values)

        def fields(entries):
            out = []
            for item in entries:
                name = item["field"]
                claimed = digest(item["digest"])
                detail = item.get("detail_json")
                if not isinstance(name, str) or not name:
                    raise CatalogueEvidenceError("Invalid field name")
                if detail is not None and (
                    not isinstance(detail, str)
                    or _encode(json.loads(detail)) != detail
                    or sha256(detail.encode("ascii")).hexdigest() != claimed
                ):
                    raise CatalogueEvidenceError("Snapshot detail digest mismatch")
                out.append(FieldEvidence(name, claimed, detail))
            _require_sorted_unique([item.field for item in out])
            return tuple(out)

        try:
            if (
                type(payload["schema_version"]) is not int
                or payload["schema_version"] != 1
            ):
                raise CatalogueEvidenceError("Unsupported catalogue artifact schema")
            library_id = digest(payload["library_id"])
            scope = (
                None
                if payload["scope"] is None
                else list_of(payload, "scope", _valid_id)
            )
            coverage = list_of(
                payload, "coverage", lambda item: isinstance(item, str) and bool(item)
            )
            book_fields = list_of(
                payload,
                "book_fields",
                lambda item: isinstance(item, str) and bool(item),
            )
            rows = list_of(payload, "books", lambda item: isinstance(item, Mapping))
            books = tuple(
                BookEvidence(
                    row["book_id"],
                    fields(
                        list_of(row, "fields", lambda item: isinstance(item, Mapping))
                    ),
                )
                for row in rows
            )
            if any(
                not _valid_id(row.book_id)
                or tuple(item.field for item in row.fields) != book_fields
                for row in books
            ):
                raise CatalogueEvidenceError("Invalid book evidence")
            _require_sorted_unique([row.book_id for row in books])
            _require_sorted_unique(coverage)
            _require_sorted_unique(book_fields)
            if scope is not None:
                _require_sorted_unique(scope)
                if not {row.book_id for row in books}.issubset(scope):
                    raise CatalogueEvidenceError("Book lies outside snapshot scope")
            catalogue = fields(
                list_of(payload, "catalogue", lambda item: isinstance(item, Mapping))
            )
            result = _snapshot(
                library_id, scope, coverage, book_fields, books, catalogue
            )
            if result.digest != digest(payload["digest"]):
                raise CatalogueEvidenceError("Snapshot digest mismatch")
            return result
        except (
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            UnicodeError,
            OverflowError,
        ) as exc:
            if isinstance(exc, CatalogueEvidenceError):
                raise
            raise CatalogueEvidenceError("Invalid catalogue artifact") from exc


@dataclass(frozen=True)
class CatalogueDiffPolicy:
    added: frozenset[int] = frozenset()
    removed: frozenset[int] = frozenset()
    updates: tuple[tuple[int, frozenset[str]], ...] = ()
    catalogue_fields: frozenset[str] = frozenset()
    queue_changes: Literal["report", "ignore", "forbid"] = "report"


@dataclass(frozen=True)
class FieldChange:
    field: str
    before: FieldEvidence | None
    after: FieldEvidence | None
    disposition: Literal["expected", "unexpected", "bookkeeping", "unknown"]


@dataclass(frozen=True)
class BookChange:
    book_id: int
    operation: Literal["add", "remove", "update"]
    fields: tuple[FieldChange, ...]
    expected: bool


@dataclass(frozen=True)
class CatalogueDiff:
    before_digest: str
    after_digest: str
    books: tuple[BookChange, ...]
    catalogue: tuple[FieldChange, ...]
    unknown_coverage: tuple[str, ...]
    cascade_book_ids: tuple[int, ...]
    missing_add_ids: tuple[int, ...]
    missing_remove_ids: tuple[int, ...]

    @property
    def unexpected_book_ids(self) -> tuple[int, ...]:
        return tuple(change.book_id for change in self.books if not change.expected)

    @property
    def verified(self) -> bool:
        return (
            not self.unknown_coverage
            and not self.missing_add_ids
            and not self.missing_remove_ids
            and not self.unexpected_book_ids
            and all(
                item.disposition not in {"unexpected", "unknown"}
                for item in self.catalogue
            )
        )


def _valid_id(value):
    return type(value) is int and value > 0


def _require_sorted_unique(values):
    if tuple(sorted(set(values))) != tuple(values):
        raise CatalogueEvidenceError("Snapshot values must be sorted and unique")


def _encode(value):
    return canonical_json(value, ensure_ascii=True)


def _value(value):
    # SQLite values are scalars, plus BLOB and non-finite REAL on old tables.
    if isinstance(value, bytes):
        return {"sqlite_blob": value.hex()}
    if isinstance(value, float) and not math.isfinite(value):
        return {"sqlite_real": str(value)}
    return value


def _hash(value) -> str:
    return sha256(_encode(value).encode("ascii")).hexdigest()


def _field(name, value, details=False):
    canonical = _encode(value)
    return FieldEvidence(
        name,
        sha256(canonical.encode("ascii")).hexdigest(),
        canonical if details else None,
    )


def _snapshot(library_id, scope, coverage, book_fields, books, catalogue):
    envelope = (
        1,
        library_id,
        scope,
        coverage,
        book_fields,
        [
            (row.book_id, [(item.field, item.digest) for item in row.fields])
            for row in books
        ],
        [(item.field, item.digest) for item in catalogue],
    )
    return CatalogueSnapshot(
        1, library_id, scope, coverage, book_fields, books, catalogue, _hash(envelope)
    )


def catalogue_field(domain: Literal["custom", "preference"], name: str) -> str:
    """Address a user-defined field or preference without exposing its name."""
    if domain not in ("custom", "preference") or not isinstance(name, str) or not name:
        raise CatalogueEvidenceError(
            "Expected a non-empty custom label or preference key"
        )
    return f"{domain}.{_hash(name)}"


def _sql_name(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({_sql_name(table)})")}


def _scoped(scope, column):
    """A WHERE clause and its parameters that keep only the scoped books."""
    if scope is None:
        return "", ()
    return (
        f" WHERE {column} IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(scope)),),
    )


def _collect_rows(
    conn,
    rows,
    field,
    sql,
    scope,
    *,
    book="book",
    order="",
    collection=False,
    many=True,
):
    ordered = bool(order)
    where, params = _scoped(scope, book)
    grouped = defaultdict(list)
    for row in conn.execute(sql + where + order, params):
        # SQL compares by column affinity, so Python still has the last word.
        if row[0] in rows:
            grouped[row[0]].append({key: _value(row[key]) for key in row.keys()[1:]})
    for book_id, fields in rows.items():
        values = grouped.get(book_id, [])
        if not ordered and len(values) > 1:
            values.sort(key=_encode)
        if collection:
            fields[field] = values
        elif many:
            fields[field] = values[0] if len(values) == 1 else values or None
        else:
            fields[field] = bool(values)


_ENTITIES = {
    "authors": ("author", "name"),
    "publishers": ("publisher", "name"),
    "ratings": ("rating", "rating"),
    "series": ("series", "name"),
    "tags": ("tag", "name"),
    "languages": ("lang_code", "lang_code"),
}
# Stable domain columns. Surrogate IDs and index maintenance timestamps
# are excluded. Newly added schema columns remain visible in schema evidence.
_BOOK_TABLES = {
    "data": ("formats", ("format", "name", "uncompressed_size"), True),
    "comments": ("comments", ("text",), False),
    "identifiers": ("identifiers", ("type", "val"), True),
    "books_pages_link": (
        "pages",
        ("pages", "algorithm", "format", "format_size", "needs_scan"),
        False,
    ),
    "books_plugin_data": ("plugin_data", ("name", "val"), True),
    "book_storage": (
        "book_storage",
        ("format", "user_type", "user", "timestamp", "data"),
        True,
    ),
    "conversion_options": ("conversion_options", ("format", "data"), True),
    "last_read_positions": (
        "reading_positions",
        ("format", "user", "device", "cfi", "epoch", "pos_frac"),
        True,
    ),
    "annotations": (
        "annotations",
        (
            "format",
            "user_type",
            "user",
            "timestamp",
            "annot_id",
            "annot_type",
            "annot_data",
        ),
        True,
    ),
    "metadata_dirtied": ("queue.metadata_dirtied", (), False),
    "annotations_dirtied": ("queue.annotations_dirtied", (), False),
}


def _catalogue_rows(conn, scope):
    book_columns = tuple(row[1] for row in conn.execute("PRAGMA table_info(books)"))
    if "id" not in book_columns:
        raise CatalogueEvidenceError("The catalogue has no book ID column")
    names = {column: "book." + column for column in book_columns if column != "id"}
    names["last_modified"] = "queue.last_modified"
    fields = {names[column] for column in book_columns if column != "id"}
    where, params = _scoped(scope, "id")
    rows = {
        row["id"]: {names[key]: _value(row[key]) for key in book_columns if key != "id"}
        for row in conn.execute("SELECT * FROM books" + where, params)
        if scope is None or row["id"] in scope
    }
    for table, (field, cols, many) in _BOOK_TABLES.items():
        available = _columns(conn, table)
        if "book" in available and set(cols).issubset(available):
            select = ", ".join(("book", *map(_sql_name, cols)))
            _collect_rows(
                conn,
                rows,
                field,
                f"SELECT {select} FROM {table}",
                scope,
                collection=many,
                many=bool(cols),
            )
            fields.add(field)
    for table, (foreign, value) in _ENTITIES.items():
        link = f"books_{table}_link"
        available = _columns(conn, table)
        linked = _columns(conn, link)
        if not {"id", value}.issubset(available) or not {
            "id",
            "book",
            foreign,
        }.issubset(linked):
            continue
        select = ", ".join(
            f"e.{key}" for key in (value, "sort", "link") if key in available
        )
        order = (
            " ORDER BY l.book, l.item_order, l.id"
            if table == "languages" and "item_order" in linked
            else " ORDER BY l.book, l.id"
        )
        _collect_rows(
            conn,
            rows,
            table,
            f"SELECT l.book, {select} FROM {link} AS l "
            f"JOIN {table} AS e ON e.id = l.{foreign}",
            scope,
            book="l.book",
            order=order if table in {"authors", "languages"} else "",
            collection=True,
        )
        fields.add(table)
    return rows, fields


def _decode(value):
    try:
        decoded = json.loads(value)
        _encode(decoded)
    except TypeError, ValueError:
        return _value(value)
    return decoded


def _custom_fields(conn, rows, fields, coverage, scope):
    columns = _columns(conn, "custom_columns")
    if not {"id", "label", "normalized"}.issubset(columns):
        return None
    specs = {}
    for record in conn.execute("SELECT * FROM custom_columns ORDER BY id"):
        number, label = record["id"], record["label"]
        if type(number) is not int or number <= 0 or not isinstance(label, str):
            raise CatalogueEvidenceError("Invalid custom column identity")
        field = catalogue_field("custom", label)
        if field in specs:
            raise CatalogueEvidenceError("Duplicate custom column identity")
        column_names = record.keys()
        specs[field] = {
            key: _decode(record[key]) if key == "display" else _value(record[key])
            for key in column_names
            if key != "id"
        }
        table = f"custom_column_{number}"
        available = _columns(conn, table)
        link = f"books_custom_column_{number}_link"
        linked = _columns(conn, link)
        # The link table decides the layout, not the normalized flag, exactly
        # like load_custom_column() (spec section 3.1).
        if {"id", "value"}.issubset(available) and {"book", "value"}.issubset(linked):
            select = "v.value"
            if "link" in available:
                select += ", v.link"
            if "extra" in linked:
                select += ", l.extra"
            _collect_rows(
                conn,
                rows,
                field,
                f"SELECT l.book, {select} FROM {link} AS l "
                f"JOIN {table} AS v ON v.id = l.value",
                scope,
                book="l.book",
                collection=True,
            )
        elif {"book", "value"}.issubset(available):
            _collect_rows(conn, rows, field, f"SELECT book, value FROM {table}", scope)
        else:
            if "datatype" not in column_names or record["datatype"] != "composite":
                # A composite stores nothing per book: its definition above is
                # complete evidence (issue #321).
                coverage.add("unavailable." + field)
            continue
        fields.add(field)
    return specs


def _schema_evidence(conn):
    # Compare catalogue structure without counting virtual table shadows or
    # database-local allocation state as user data.
    pragmas = {
        name: conn.execute(f"PRAGMA {name}").fetchone()[0]
        for name in ("application_id", "user_version")
    }
    objects = []
    for kind, name, table, sql in conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ):
        if (
            table.startswith(("annotations_fts_", "annotations_fts_stemmed_"))
            or sql is None
        ):
            continue
        objects.append([kind, name, table, sql])
    return {"pragmas": pragmas, "objects": objects}


def _sidecar(
    path,
    table,
    columns,
    optional_columns,
    side,
    rows,
    fields,
    evidence,
    coverage,
    leash,
    scope,
):
    if not path.is_file():
        return
    conn, tmp = _open_ro_with_snapshot(
        str(path),
        f"SELECT 1 FROM main.{table} LIMIT 1",
        prefix=f"cquarry_evidence_{side}_",
        leash=leash,
        optional=True,
    )
    if conn is None:
        return
    try:
        conn.execute("BEGIN")
        available = _columns(conn, table)
        if not set(columns).issubset(available):
            return
        selected = (*columns, *(col for col in optional_columns if col in available))
        coverage.add(side)
        evidence[f"coverage.{side}"] = list(selected)
        select = ", ".join(map(_sql_name, selected))
        if side == "fts":
            _collect_rows(
                conn,
                rows,
                "sidecar.fts",
                f"SELECT {select} FROM {table}",
                scope,
                collection=True,
            )
            fields.add("sidecar.fts")
            if {"book", "format"}.issubset(_columns(conn, "dirtied_formats")):
                coverage.add("fts-queue")
                _collect_rows(
                    conn,
                    rows,
                    "queue.fts",
                    "SELECT book, format FROM dirtied_formats",
                    scope,
                    collection=True,
                )
                fields.add("queue.fts")
        else:
            evidence["sidecar.notes"] = sorted(
                [
                    list(map(_value, row))
                    for row in conn.execute(f"SELECT {select} FROM {table}")
                ],
                key=_encode,
            )
    finally:
        _close_ro_handle(conn, tmp)


@contextmanager
def _consistent_read(conn):
    owned = not conn.in_transaction
    if owned:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if owned:
            conn.rollback()


def capture_catalogue(
    db: CalibreDB,
    *,
    book_ids: Iterable[int] | None = None,
    detail_book_ids: Iterable[int] = (),
    include_sidecars: bool = False,
) -> CatalogueSnapshot:
    """Capture logical evidence from one read transaction on metadata.db.

    Optional sidecars use their own read snapshots. A missing or unsupported
    sidecar is marked unknown. Detail is limited to explicitly requested IDs.
    """

    def ids(values):
        unique = set()
        for item in values:
            if not _valid_id(item):
                raise CatalogueEvidenceError("Book IDs must be positive integers")
            unique.add(item)
        return frozenset(unique)

    scope = None if book_ids is None else ids(book_ids)
    details = ids(detail_book_ids)
    if scope is not None and not details.issubset(scope):
        raise CatalogueEvidenceError("Detail IDs must be in the captured scope")
    coverage = {"metadata.db"}
    conn = db.conn
    with _consistent_read(conn):
        try:
            identities = conn.execute("SELECT uuid FROM library_id LIMIT 2").fetchall()
        except sqlite3.OperationalError as exc:
            if not _is_schema_error(exc):
                raise
            identities = []
        if (
            len(identities) != 1
            or not isinstance(identities[0][0], str)
            or not identities[0][0].strip()
        ):
            raise CatalogueEvidenceError(
                "Cannot bind evidence without a unique library UUID"
            )
        library_id = _hash(identities[0][0])
        rows, fields = _catalogue_rows(conn, scope)
        evidence = {"schema": _schema_evidence(conn)}
        specs = _custom_fields(conn, rows, fields, coverage, scope)
        if specs is not None:
            coverage.add("custom-columns")
            evidence["custom_columns"] = specs
        if {"key", "val"}.issubset(_columns(conn, "preferences")):
            coverage.add("preferences")
            for key, value in conn.execute("SELECT key, val FROM preferences"):
                field = {
                    "virtual_libraries": "virtual_libraries",
                    "saved_searches": "saved_searches",
                }.get(key)
                if field is None:
                    field = catalogue_field("preference", key)
                evidence[field] = _decode(value)
        if include_sidecars:
            coverage.add("sidecars-requested")
            root = Path(db.db_path).parent
            fts_path = Path(_contained_path(root, "full-text-search.db"))
            notes_path = Path(_contained_path(root, ".calnotes", "notes.db"))
            _sidecar(
                fts_path,
                "books_text",
                ("book", "format"),
                ("format_size", "format_hash", "text_size", "text_hash", "err_msg"),
                "fts",
                rows,
                fields,
                evidence,
                coverage,
                db.SNAPSHOT_LEASH,
                scope,
            )
            _sidecar(
                notes_path,
                "notes",
                ("item", "colname", "doc"),
                ("ctime", "mtime"),
                "notes",
                rows,
                fields,
                evidence,
                coverage,
                db.SNAPSHOT_LEASH,
                scope,
            )
    books = tuple(
        BookEvidence(
            book_id,
            tuple(
                _field(name, value, book_id in details)
                for name, value in sorted(values.items())
            ),
        )
        for book_id, values in sorted(rows.items())
    )
    return _snapshot(
        library_id,
        tuple(sorted(scope)) if scope is not None else None,
        tuple(sorted(coverage)),
        tuple(sorted(fields)),
        books,
        tuple(_field(name, value) for name, value in sorted(evidence.items())),
    )


def _disposition(name, expected, queue_policy, known=True):
    if not known:
        return "unknown"
    if name.startswith("queue."):
        if queue_policy == "ignore":
            return None
        if queue_policy == "report":
            return "bookkeeping"
        return "unexpected"
    return "expected" if expected else "unexpected"


def _compare_fields(old, new, expected, queue_policy, known):
    before = {item.field: item for item in old}
    after = {item.field: item for item in new}
    changes = []
    for name in sorted(before.keys() | after.keys()):
        a, b = before.get(name), after.get(name)
        if a is not None and b is not None and a.digest == b.digest:
            continue
        disposition = _disposition(name, name in expected, queue_policy, known(name))
        if disposition is not None:
            changes.append(FieldChange(name, a, b, disposition))
    return tuple(changes)


def diff_catalogues(
    before: CatalogueSnapshot,
    after: CatalogueSnapshot,
    *,
    policy: CatalogueDiffPolicy | None = None,
) -> CatalogueDiff:
    """Compare same-library, same-scope evidence under an explicit allowlist."""
    policy = policy if policy is not None else CatalogueDiffPolicy()
    if before.schema_version != 1 or after.schema_version != 1:
        raise CatalogueEvidenceError("Unsupported catalogue artifact schema")
    if before.library_id != after.library_id:
        raise CatalogueEvidenceError("Snapshots describe different libraries")
    for snapshot in (before, after):
        if (
            _snapshot(
                snapshot.library_id,
                snapshot.scope,
                snapshot.coverage,
                snapshot.book_fields,
                snapshot.books,
                snapshot.catalogue,
            ).digest
            != snapshot.digest
        ):
            raise CatalogueEvidenceError("Snapshot digest mismatch")
    if before.scope != after.scope:
        raise CatalogueEvidenceError("Snapshots use different book scopes")
    if policy.queue_changes not in ("report", "ignore", "forbid"):
        raise CatalogueEvidenceError("Unknown bookkeeping policy")
    updates = dict(policy.updates)
    if any(
        not _valid_id(book_id) for book_id in (*updates, *policy.added, *policy.removed)
    ):
        raise CatalogueEvidenceError("Policy book IDs must be positive integers")
    if before.scope is not None and not (
        set(updates) | policy.added | policy.removed
    ).issubset(before.scope):
        raise CatalogueEvidenceError("Policy IDs must be in the captured scope")
    if len(updates) != len(policy.updates):
        raise CatalogueEvidenceError("Duplicate book update policy")
    if (
        policy.added & policy.removed
        or (policy.added | policy.removed) & updates.keys()
    ):
        raise CatalogueEvidenceError("A book policy must describe one operation")
    covered_before, covered_after = set(before.coverage), set(after.coverage)
    both = covered_before & covered_after
    unknown = covered_before ^ covered_after
    unknown.update(item for item in both if item.startswith("unavailable."))
    if "sidecars-requested" in covered_before | covered_after:
        unknown.update({"fts", "notes", "fts-queue"} - both)
    unknown.update({"preferences", "custom-columns"} - both)
    comparable = set(before.book_fields) & set(after.book_fields)
    field_changes = set(before.book_fields) ^ set(after.book_fields)
    unknown.update(field_changes)
    declared = {field for field, _, _ in _BOOK_TABLES.values()} | set(_ENTITIES)
    unknown.update(declared - (set(before.book_fields) | set(after.book_fields)))
    old_rows = {row.book_id: row.fields for row in before.books}
    new_rows = {row.book_id: row.fields for row in after.books}
    books = []
    cascade = []
    for book_id in sorted(old_rows.keys() | new_rows.keys()):
        if book_id not in old_rows:
            expected = book_id in policy.added
            fields = _compare_fields(
                (),
                new_rows[book_id],
                comparable if expected else set(),
                "ignore" if policy.queue_changes == "ignore" else "report",
                lambda _: True,
            )
            books.append(BookChange(book_id, "add", fields, expected))
        elif book_id not in new_rows:
            expected = book_id in policy.removed
            fields = _compare_fields(
                old_rows[book_id],
                (),
                comparable if expected else set(),
                "ignore" if policy.queue_changes == "ignore" else "report",
                lambda _: True,
            )
            books.append(BookChange(book_id, "remove", fields, expected))
        else:
            fields = _compare_fields(
                old_rows[book_id],
                new_rows[book_id],
                updates.get(book_id, ()),
                policy.queue_changes,
                comparable.__contains__,
            )
            if not fields:
                continue
            expected = all(
                item.disposition in {"expected", "bookkeeping"} for item in fields
            )
            if book_id not in updates and any(
                item.disposition != "bookkeeping" for item in fields
            ):
                cascade.append(book_id)
            books.append(BookChange(book_id, "update", fields, expected))

    def known_catalogue(name):
        if name.startswith("coverage."):
            return False
        if name.startswith("sidecar."):
            return name.removeprefix("sidecar.") in both
        if name == "custom_columns":
            return "custom-columns" in both
        if name in ("virtual_libraries", "saved_searches") or name.startswith(
            "preference."
        ):
            return "preferences" in both
        return True

    catalogue = _compare_fields(
        before.catalogue,
        after.catalogue,
        policy.catalogue_fields,
        policy.queue_changes,
        known_catalogue,
    )
    return CatalogueDiff(
        before.digest,
        after.digest,
        tuple(books),
        catalogue,
        tuple(sorted(unknown)),
        tuple(cascade),
        tuple(sorted(policy.added - (new_rows.keys() - old_rows.keys()))),
        tuple(sorted(policy.removed - (old_rows.keys() - new_rows.keys()))),
    )
