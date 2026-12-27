"""Exact links between books and catalogue entities (issue #307).

A graph here is a set of rows Calibre already stores. A node is one book or
one row of an entity table, identified by its ID. An edge is one row of a link
table, from a book to an entity. Two entities with similar names stay separate
nodes, a tag such as ``Fiction.Space`` is one node with no parent, and nothing
is inferred about people, works, or subjects. IDs are meaningful only within
one library, so every result names its library UUID.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections.abc import Collection, Iterable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

from cquarry._db_hydration import _is_schema_error, _known_book_ids
from cquarry.helpers import unpipe_author
from cquarry.search import _fold

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "GraphEdge",
    "GraphNode",
    "LinkPage",
    "MetadataGraph",
    "NodeRef",
    "TruncatedLinks",
    "find_entities",
    "linked_nodes",
    "metadata_graph",
]


@dataclass(frozen=True, order=True)
class NodeRef:
    """A node's identity: a kind and a row ID.

    The kind is ``"book"``, ``"authors"``, ``"series"``, ``"publisher"``,
    ``"tags"``, ``"languages"``, or a ``#label`` for a custom column.
    """

    kind: str
    id: int

    def __post_init__(self) -> None:
        # True is an int in Python; a bool seed resolved to row 1 (#363).
        # ValueError by design: NodeRef is the public surface, and the
        # traversal contract refuses bad seeds uniformly.
        if isinstance(self.id, bool) or not isinstance(self.id, int):
            raise ValueError("NodeRef id must be an integer")  # noqa: TRY004


@dataclass(frozen=True)
class GraphNode:
    """A node with its stored label. ``uuid`` is set for books."""

    ref: NodeRef
    label: str
    uuid: str | None = None


@dataclass(frozen=True)
class GraphEdge:
    """One link row, from a book to an entity.

    ``position`` counts from 1 in the book's stored order, which is the author
    order for authors. ``index`` is the series index where the field has one.
    """

    id: str
    book_id: int
    target: NodeRef
    link_id: int
    position: int
    index: float | None = None


@dataclass(frozen=True)
class TruncatedLinks:
    """A node whose links in one field were not all followed."""

    ref: NodeRef
    field: str
    shown: int
    total: int


@dataclass(frozen=True)
class MetadataGraph:
    """The nodes reached from the seeds and the links followed.

    ``scope`` is None for the whole library. ``coverage`` states for each field
    whether its tables were ``"read"`` or are ``"absent"`` from this library.
    ``limits`` names the overall limits that stopped the walk.
    """

    library_uuid: str | None
    scope: tuple[int, ...] | None
    seeds: tuple[NodeRef, ...]
    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]
    coverage: tuple[tuple[str, Literal["read", "absent"]], ...]
    truncated: tuple[TruncatedLinks, ...]
    limits: tuple[str, ...]

    @property
    def complete(self) -> bool:
        """Whether every link within the requested hops was followed."""
        return (
            not self.truncated
            and not self.limits
            and all(state == "read" for _field, state in self.coverage)
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the graph as JSON-compatible data."""
        out = asdict(self)
        out["coverage"] = dict(self.coverage)
        out["complete"] = self.complete
        return out


@dataclass(frozen=True)
class LinkPage:
    """One page of a node's direct links in one field."""

    library_uuid: str | None
    ref: NodeRef
    field: str
    offset: int
    total: int
    edges: tuple[GraphEdge, ...]
    nodes: tuple[GraphNode, ...]


@dataclass(frozen=True)
class _Field:
    name: str
    table: str
    links: str
    fk: str
    label: str
    index: str


def _fields(db: CalibreDB, wanted: Collection[str] | None) -> list[_Field]:
    fields = [
        _Field("authors", "authors", "books_authors_link", "author", "name", "NULL"),
        _Field(
            "series",
            "series",
            "books_series_link",
            "series",
            "name",
            "(SELECT series_index FROM books WHERE id = l.book)",
        ),
        _Field(
            "publisher",
            "publishers",
            "books_publishers_link",
            "publisher",
            "name",
            "NULL",
        ),
        _Field("tags", "tags", "books_tags_link", "tag", "name", "NULL"),
        _Field(
            "languages",
            "languages",
            "books_languages_link",
            "lang_code",
            "lang_code",
            "NULL",
        ),
    ]
    columns = sorted(db.get_custom_columns().values(), key=lambda c: c["id"])
    for column in columns:
        # Only a normalized column stores its values as shared rows, and
        # only a column whose link table actually exists can be walked:
        # a lingering metadata row without its tables reports as absent
        # coverage instead of erroring per query (#363).
        link_table = f"books_custom_column_{column['id']}_link"
        tables = db.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (link_table,),
        ).fetchone()
        if (
            column.get("normalized")
            and column.get("datatype") != "composite"
            and tables is not None
        ):
            fields.append(
                _Field(
                    f"#{column['label']}",
                    f"custom_column_{column['id']}",
                    f"books_custom_column_{column['id']}_link",
                    "value",
                    "value",
                    "l.extra" if column["datatype"] == "series" else "NULL",
                )
            )
    if wanted is None:
        return fields
    if isinstance(wanted, str):
        raise TypeError("fields must be a collection of names")
    unknown = set(wanted) - {f.name for f in fields}
    if unknown:
        raise ValueError(
            f"Unknown graph fields: {', '.join(sorted(map(repr, unknown)))}. "
            f"Available: {', '.join(f.name for f in fields)}"
        )
    return [f for f in fields if f.name in set(wanted)]


def _label(field: _Field, value: Any) -> str:
    text = str(value)
    return unpipe_author(text) if field.name == "authors" else text


def _links(
    db: CalibreDB,
    field: _Field,
    side: Literal["book", "entity"],
    ids: Iterable[int],
    scope: tuple[int, ...] | None,
    offset: int,
    limit: int,
) -> tuple[list[tuple[int, GraphEdge, str]], dict[int, int]] | None:
    """``(rows, totals)`` for one field, or None when its tables are absent.

    Rows are ``(source id, edge, entity label)``. SQL applies the scope and the
    per-node window, so a language with every book costs one short read.
    """
    source = "l.book" if side == "book" else f"l.{field.fk}"
    # Languages follow item_order with the link-id tiebreaker
    # (programmer-contracts.md); pre-item_order schemas degrade to the
    # link id (#363). Every other field keeps the link id.
    key = "l.id"
    if field.name == "languages":
        columns = {
            r[1] for r in db.conn.execute("PRAGMA table_info(books_languages_link)")
        }
        if "item_order" in columns:
            key = "l.item_order, l.id"
    order = key if side == "book" else f"l.book, {key}"
    params: list[Any] = [json.dumps(sorted(ids))]
    scoped = ""
    if scope is not None:
        scoped = " AND l.book IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(scope))
    sql = (
        "WITH picked AS ("
        f" SELECT l.id AS link_id, l.book AS book, l.{field.fk} AS entity,"
        f" {source} AS source, e.{field.label} AS label, {field.index} AS idx,"
        + (
            # The position rank below compares item orders, so the
            # column must ride the inner select (#363).
            " l.item_order AS item_order,"
            if field.name == "languages" and "item_order" in columns
            else ""
        )
        + f" ROW_NUMBER() OVER (PARTITION BY {source} ORDER BY {order}) AS n,"
        f" COUNT(*) OVER (PARTITION BY {source}) AS total"
        f" FROM {field.links} l JOIN {field.table} e ON e.id = l.{field.fk}"
        " JOIN books b ON b.id = l.book"
        f" WHERE {source} IN (SELECT value FROM json_each(?)){scoped})"
        " SELECT *, ("
        + (
            # Positions count the book's stored order: item_order first
            # for languages (the contract), the link id everywhere else
            # (#363).
            "(SELECT COUNT(*) FROM books_languages_link x"
            " WHERE x.book = picked.book"
            " AND (x.item_order, x.id) <= (picked.item_order, picked.link_id))"
            if field.name == "languages" and "item_order" in columns
            else (
                "(SELECT COUNT(*) FROM"
                f" {field.links} x WHERE x.book = picked.book AND x.id <= link_id)"
            )
        )
        + " ) AS position"
        " FROM picked WHERE n = 1 OR (n > ? AND n <= ?) ORDER BY source, n"
    )
    try:
        rows = db.conn.execute(sql, (*params, offset, offset + limit)).fetchall()
    except sqlite3.OperationalError as exc:
        if not _is_schema_error(exc):
            raise
        return None
    out = []
    totals: dict[int, int] = {}
    for row in rows:
        totals[row["source"]] = row["total"]
        if not offset < row["n"] <= offset + limit:
            continue
        edge = GraphEdge(
            id=f"book:{row['book']}/{field.name}:{row['entity']}",
            book_id=row["book"],
            target=NodeRef(field.name, row["entity"]),
            link_id=row["link_id"],
            position=row["position"],
            index=row["idx"],
        )
        out.append((row["source"], edge, _label(field, row["label"])))
    return out, totals


def _book_nodes(db: CalibreDB, book_ids: Iterable[int]) -> dict[int, GraphNode]:
    ids = json.dumps(sorted(set(book_ids)))
    where = "FROM books WHERE id IN (SELECT value FROM json_each(?))"
    try:
        rows = db.conn.execute(f"SELECT id, title, uuid {where}", (ids,)).fetchall()
    except sqlite3.OperationalError as exc:
        if not _is_schema_error(exc):
            raise
        # The schema predates books.uuid.
        rows = db.conn.execute(f"SELECT id, title, NULL {where}", (ids,)).fetchall()
    return {
        row[0]: GraphNode(NodeRef("book", row[0]), row[1] or "", row[2] or None)
        for row in rows
    }


def _seed_nodes(db: CalibreDB, seeds: Iterable[NodeRef]) -> dict[NodeRef, GraphNode]:
    fields = {f.name: f for f in _fields(db, None)}
    out: dict[NodeRef, GraphNode] = {}
    refs = sorted(set(seeds))
    books = _book_nodes(db, [r.id for r in refs if r.kind == "book"])
    for ref in refs:
        node = None
        if ref.kind == "book":
            node = books.get(ref.id)
        elif ref.kind in fields:
            field = fields[ref.kind]
            try:
                row = db.conn.execute(
                    f"SELECT {field.label} FROM {field.table} WHERE id = ?", (ref.id,)
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if not _is_schema_error(exc):
                    raise
                row = None
            if row is not None:
                node = GraphNode(ref, _label(field, row[0]))
        else:
            raise ValueError(
                f"Unknown node kind {ref.kind!r}. Available: book, {', '.join(fields)}"
            )
        if node is None:
            raise ValueError(f"No such node in this library: {ref.kind}:{ref.id}")
        out[ref] = node
    return out


def find_entities(db: CalibreDB, field: str, label: str) -> tuple[GraphNode, ...]:
    """Every entity in one field whose label matches, ignoring case and accents.

    An exact label comes first. More than one result means the name is
    ambiguous, and the caller has to choose. One result can still cover two
    people who share a stored name.
    """
    (spec,) = _fields(db, [field])
    key = _fold(label.strip())
    try:
        rows = db.conn.execute(f"SELECT id, {spec.label} FROM {spec.table}").fetchall()
    except sqlite3.OperationalError as exc:
        if not _is_schema_error(exc):
            raise
        return ()
    found = [
        GraphNode(NodeRef(field, row[0]), _label(spec, row[1]))
        for row in rows
        if row[1] is not None and _fold(_label(spec, row[1]).strip()) == key
    ]
    return tuple(sorted(found, key=lambda n: (n.label != label.strip(), n.ref)))


def linked_nodes(
    db: CalibreDB,
    ref: NodeRef,
    field: str | None = None,
    *,
    book_ids: Iterable[int] | None = None,
    offset: int = 0,
    limit: int = 100,
) -> LinkPage:
    """Page through one node's direct links in a fixed order.

    For a book, name the ``field`` to list. For an entity, the page lists its
    books and ``field`` can be left out. ``book_ids`` limits the books counted.
    A node or book ID that does not exist raises ``ValueError``.
    """
    if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 0:
        raise ValueError("offset and limit must be non-negative integers")
    _seed_nodes(db, [ref])
    side = "book" if ref.kind == "book" else "entity"
    if side == "entity":
        if field not in (None, ref.kind):
            raise ValueError(f"A {ref.kind} node links only through {ref.kind!r}")
        field = ref.kind
    elif field is None:
        raise ValueError("Name the field to list for a book")
    (spec,) = _fields(db, [field])
    scope = None if book_ids is None else _known_book_ids(db, book_ids)
    rows, totals = _links(db, spec, side, [ref.id], scope, offset, limit) or ([], {})
    books = _book_nodes(db, [edge.book_id for _source, edge, _text in rows])
    return LinkPage(
        library_uuid=db.get_library_uuid(),
        ref=ref,
        field=field,
        offset=offset,
        total=totals.get(ref.id, 0),
        edges=tuple(edge for _source, edge, _text in rows),
        nodes=tuple(
            GraphNode(edge.target, text) if side == "book" else books[edge.book_id]
            for _source, edge, text in rows
        ),
    )


def metadata_graph(
    db: CalibreDB,
    seeds: Iterable[NodeRef],
    *,
    hops: int = 1,
    fields: Collection[str] | None = None,
    book_ids: Iterable[int] | None = None,
    max_nodes: int = 500,
    max_links: int = 100,
    max_seconds: float | None = None,
) -> MetadataGraph:
    """Walk outward from the seeds, one kind of link at a time.

    One hop goes from books to their entities, or from entities to their
    books. ``max_links`` bounds the links followed from one node in one field,
    and ``max_nodes`` bounds the whole result. Whatever a limit leaves out is
    recorded in ``truncated`` or ``limits``. The result is the same for the
    same library and arguments, unless ``max_seconds`` stops it.

    ``book_ids`` limits the walk to those books. An empty selection, a seed
    book outside it, or an ID that does not exist raises ``ValueError``.
    """
    for name, value, least in (
        ("hops", hops, 0),
        ("max_nodes", max_nodes, 1),
        ("max_links", max_links, 1),
    ):
        if type(value) is not int or value < least:
            raise ValueError(f"{name} must be an integer of at least {least}")
    if max_seconds is not None:
        # A NaN deadline compares False against every monotonic reading,
        # silently disabling the budget; inf/-1/0/True were accepted too
        # (#363).
        if isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float)):
            raise TypeError("max_seconds must be a number or None")
        # A NaN deadline compares False against every monotonic reading,
        # silently disabling the budget (#363); a negative is nonsense.
        # Zero stays legal (the pinned cut-immediately value) and inf is
        # an explicit unbounded pass.
        if math.isnan(max_seconds) or max_seconds < 0:
            raise ValueError(
                "max_seconds must be a non-negative number (NaN would "
                "silently disable the budget)"
            )
    specs = _fields(db, fields)
    scope = None if book_ids is None else _known_book_ids(db, book_ids)
    if scope == ():
        raise ValueError("book_ids must name at least one book")
    found = _seed_nodes(db, seeds)
    if not found:
        raise ValueError("seeds must name at least one node")
    if len(found) > max_nodes:
        raise ValueError(f"{len(found)} seeds, more than max_nodes={max_nodes}")
    if scope is not None:
        outside = sorted(r.id for r in found if r.kind == "book" and r.id not in scope)
        if outside:
            raise ValueError(f"Seed books outside book_ids: {outside[:10]}")
    seed_refs = tuple(sorted(found))
    deadline = None if max_seconds is None else time.monotonic() + max_seconds
    edges: dict[str, GraphEdge] = {}
    coverage: dict[str, Literal["read", "absent"]] = {}
    truncated: list[TruncatedLinks] = []
    limits: set[str] = set()
    frontier = list(seed_refs)
    for _hop in range(hops):
        reached: list[NodeRef] = []
        for spec in specs:
            for side, ids in (
                ("book", [r.id for r in frontier if r.kind == "book"]),
                ("entity", [r.id for r in frontier if r.kind == spec.name]),
            ):
                if not ids:
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    limits.add("max_seconds")
                    break
                answer = _links(db, spec, side, ids, scope, 0, max_links)
                if answer is None:
                    coverage[spec.name] = "absent"
                    continue
                coverage[spec.name] = "read"
                rows, totals = answer
                books = (
                    _book_nodes(db, [edge.book_id for _source, edge, _text in rows])
                    if side == "entity"
                    else {}
                )
                for source, total in sorted(totals.items()):
                    if total > max_links:
                        kind = "book" if side == "book" else spec.name
                        truncated.append(
                            TruncatedLinks(
                                NodeRef(kind, source), spec.name, max_links, total
                            )
                        )
                for _source, edge, text in rows:
                    if side == "book":
                        node = GraphNode(edge.target, text)
                    else:
                        node = books[edge.book_id]
                    if node.ref not in found:
                        if len(found) >= max_nodes:
                            limits.add("max_nodes")
                            continue
                        found[node.ref] = node
                        reached.append(node.ref)
                    edges.setdefault(edge.id, edge)
        frontier = sorted(reached)
        if not frontier or "max_seconds" in limits:
            break
    return MetadataGraph(
        library_uuid=db.get_library_uuid(),
        scope=scope,
        seeds=seed_refs,
        nodes=tuple(found[ref] for ref in sorted(found)),
        edges=tuple(
            sorted(edges.values(), key=lambda e: (e.book_id, e.target.kind, e.position))
        ),
        coverage=tuple(sorted(coverage.items())),
        truncated=tuple(
            dict.fromkeys(sorted(truncated, key=lambda t: (t.ref, t.field)))
        ),
        limits=tuple(sorted(limits)),
    )
