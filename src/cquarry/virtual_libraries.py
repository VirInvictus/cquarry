"""Inspect virtual-library dependencies and exchange portable definitions."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from cquarry._db_hydration import _is_schema_error
from cquarry._db_search_provider import _canonical_pref_name
from cquarry.search import ParseException, SearchEngine, _Parser

if TYPE_CHECKING:
    from cquarry.db import CalibreDB


__all__ = [
    "DefinitionReference",
    "DefinitionStatus",
    "MembershipChange",
    "MembershipGroup",
    "PreferenceChange",
    "StaleVirtualLibraryPlan",
    "VirtualLibraryAnalysis",
    "VirtualLibraryDefinitions",
    "VirtualLibraryError",
    "VirtualLibraryLayout",
    "VirtualLibraryMembership",
    "VirtualLibraryPair",
    "VirtualLibraryPlan",
    "VirtualLibraryRollup",
    "analyze_membership",
    "export_definitions",
    "inspect_definitions",
]


def _key(name: str) -> str:
    return name.strip().strip('"').strip().lower()


def _name(name: str) -> str:
    if not isinstance(name, str) or not _key(name) or name.strip().startswith("*"):
        raise VirtualLibraryError(f"Invalid virtual library name: {name!r}")
    if (
        name != name.strip()
        or name[0] == '"'
        or name[-1] == '"'
        or any(ord(char) < 32 for char in name)
    ):
        raise VirtualLibraryError(f"Ambiguous virtual library name: {name!r}")
    return name


class VirtualLibraryError(ValueError):
    """A requested definition or layout change would be ambiguous or invalid."""


class StaleVirtualLibraryPlan(VirtualLibraryError):
    """The catalogue no longer matches a previously previewed change."""


@dataclass(frozen=True, order=True)
class DefinitionReference:
    kind: Literal["vl", "search"]
    name: str


@dataclass(frozen=True)
class DefinitionStatus:
    reference: DefinitionReference
    direct: tuple[DefinitionReference, ...]
    transitive: tuple[DefinitionReference, ...]
    dependents: tuple[DefinitionReference, ...]
    missing: tuple[DefinitionReference, ...]
    cycle: tuple[DefinitionReference, ...]
    error: str | None


@dataclass(frozen=True)
class VirtualLibraryLayout:
    """Optional portable sidebar preferences. None leaves a preference unchanged."""

    order: tuple[str, ...] | None = None
    hidden: tuple[str, ...] | None = None
    startup: str | None = None

    def __post_init__(self):
        for values in (self.order, self.hidden):
            if values is not None and (
                not isinstance(values, tuple)
                or len({_key(_name(name)) for name in values}) != len(values)
            ):
                raise VirtualLibraryError("Layout names must be unique")
        if self.startup not in (None, ""):
            _name(self.startup)


@dataclass(frozen=True)
class VirtualLibraryDefinitions:
    """Portable version 1 definitions with optional layout."""

    definitions: tuple[tuple[str, str], ...]
    layout: VirtualLibraryLayout | None = None
    schema_version: int = 1

    def __post_init__(self):
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise VirtualLibraryError(
                f"Unsupported definition schema: {self.schema_version!r}"
            )
        if not isinstance(self.definitions, tuple):
            raise VirtualLibraryError("Expected a tuple of (name, expression) rows")
        names = set()
        for row in self.definitions:
            if not isinstance(row, tuple) or len(row) != 2:
                raise VirtualLibraryError("Expected (name, expression) rows")
            name, expression = row
            key = _key(_name(name))
            if key in names:
                raise VirtualLibraryError(f"Duplicate virtual library: {name!r}")
            if not isinstance(expression, str) or not expression.strip():
                raise VirtualLibraryError(f"Empty or non-text expression for {name!r}")
            names.add(key)
        if self.layout is not None and not isinstance(
            self.layout, VirtualLibraryLayout
        ):
            raise VirtualLibraryError("Invalid virtual library layout")

    def to_dict(self) -> dict[str, Any]:
        out = {
            "schema_version": self.schema_version,
            "definitions": [
                {"name": name, "expression": expr} for name, expr in self.definitions
            ],
        }
        if self.layout is not None:
            out["layout"] = {
                key: list(value) if isinstance(value, tuple) else value
                for key in ("order", "hidden", "startup")
                if (value := getattr(self.layout, key)) is not None
            }
        return out

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> VirtualLibraryDefinitions:
        if not isinstance(value, Mapping) or value.keys() - {
            "schema_version",
            "definitions",
            "layout",
        }:
            raise VirtualLibraryError("Invalid virtual library definitions object")
        rows = value.get("definitions")
        if not isinstance(rows, list) or any(
            not isinstance(row, Mapping) or row.keys() != {"name", "expression"}
            for row in rows
        ):
            raise VirtualLibraryError("Invalid virtual library definition rows")
        layout = value.get("layout")
        if layout is not None:
            if not isinstance(layout, Mapping) or layout.keys() - {
                "order",
                "hidden",
                "startup",
            }:
                raise VirtualLibraryError("Invalid virtual library layout object")
            layout = dict(layout)
            for key in ("order", "hidden"):
                if key in layout:
                    if not isinstance(layout[key], list):
                        raise VirtualLibraryError(f"Layout {key!r} must be a list")
                    layout[key] = tuple(layout[key])
            layout = VirtualLibraryLayout(**layout)
        return cls(
            tuple((row["name"], row["expression"]) for row in rows),
            layout,
            value.get("schema_version"),
        )


@dataclass(frozen=True)
class MembershipChange:
    name: str
    previous_name: str | None
    before: frozenset[int] | None
    after: frozenset[int] | None

    @property
    def added(self) -> frozenset[int] | None:
        return (
            self.after - self.before
            if self.before is not None and self.after is not None
            else None
        )

    @property
    def removed(self) -> frozenset[int] | None:
        return (
            self.before - self.after
            if self.before is not None and self.after is not None
            else None
        )


@dataclass(frozen=True)
class PreferenceChange:
    key: str
    before_json: str | None
    after_json: str


@dataclass(frozen=True)
class VirtualLibraryPlan:
    preferences: tuple[PreferenceChange, ...]
    membership: tuple[MembershipChange, ...]
    dependencies: tuple[DefinitionStatus, ...]
    _source: str
    _library_id: str | None
    _baseline: tuple[str | None, ...]
    _request: _ChangeRequest


@contextmanager
def _read_view(db: CalibreDB):
    # Fresh caches and one SQLite view. Preserve a caller's existing transaction.
    owns_transaction = not db.conn.in_transaction
    if owns_transaction:
        db.conn.execute("BEGIN")
    view = db._connection_view(db.db_path, db.conn)
    view.SNAPSHOT_LEASH = db.SNAPSHOT_LEASH
    try:
        yield view
    finally:
        view._close_sidecars()
        if owns_transaction:
            db.conn.rollback()


class _PreferenceProvider:
    def __init__(self, reader: CalibreDB, vls: dict, searches: dict):
        self.reader = reader
        self.vls = vls
        self.searches = searches

    def __getattr__(self, name):
        return getattr(self.reader, name)

    def vl_expression(self, name: str) -> str | None:
        return self.vls.get(_canonical_pref_name(name, self.vls))

    def saved_search(self, name: str) -> str | None:
        return self.searches.get(_canonical_pref_name(name, self.searches))


def _closure(start, edges):
    found = set()
    pending = list(edges.get(start, ()))
    while pending:
        ref = pending.pop()
        if ref not in found:
            found.add(ref)
            pending.extend(edges.get(ref, ()))
    return found


class _DefinitionGraph:
    def __init__(self, reader, vls, searches, *, safe_regex=True):
        self.engine = SearchEngine(
            _PreferenceProvider(reader, vls, searches), safe_regex=safe_regex
        )
        self.expressions = {
            DefinitionReference("vl", name): expr for name, expr in vls.items()
        } | {
            DefinitionReference("search", name): expr for name, expr in searches.items()
        }
        self.index = defaultdict(list)
        for ref in self.expressions:
            self.index[(ref.kind, _key(ref.name))].append(ref)
        self.spans = {}
        self.group_uses = defaultdict(set)
        self.edges = {}
        self.errors = {}
        self.incoming = defaultdict(set)
        parser = _Parser(self.engine.locations, reference_spans=True)
        for ref, expr in self.expressions.items():
            parser.references.clear()
            if not isinstance(expr, str) or not expr.strip():
                self.errors[ref] = "Empty or non-text definition"
            else:
                try:
                    parser.parse(expr)
                except (ParseException, ValueError, RecursionError) as exc:
                    self.errors[ref] = str(exc)
            spans = []
            for loc, raw, start, end in parser.references:
                canonical = self.engine._canonical(loc)
                if (
                    canonical not in {"vl", "search"}
                    and self.engine._datatype(canonical) is not None
                ):
                    # A real field shadows same-named grouped_search_terms:
                    # SearchEngine._get_matches checks the datatype before
                    # the group table (vl/search are dispatched before it
                    # ever consults one), so `title:Archive` with a
                    # {"title": ["vl"]} group searches plain title -- the
                    # graph reported a vl: dependency edge the engine
                    # never walked (#386).
                    continue
                kinds = (
                    (canonical,)
                    if canonical in {"vl", "search"}
                    else tuple(
                        self.engine._canonical(member)
                        for member in self.engine._grouped.get(
                            loc.removeprefix("@"), ()
                        )
                    )
                )
                for kind in set(kinds) & {"vl", "search"}:
                    name = raw.strip()
                    if canonical != kind and name.lower() == "false":
                        name = "true"
                    if kind == "search":
                        name = name.removeprefix("=").strip().strip('"')
                    if name:
                        target = self.resolve(kind, name)
                        if canonical != kind:
                            self.group_uses[ref].add(target)
                        else:
                            spans.append((target, start, end))
                        self.incoming[target].add(ref)
            self.spans[ref] = spans
            self.edges[ref] = {target for target, _, _ in spans} | self.group_uses[ref]

    def resolve(self, kind, name):
        refs = self.index.get((kind, _key(name)), ())
        if len(refs) == 1:
            return refs[0]
        return DefinitionReference(kind, name)

    def status(self, ref: DefinitionReference) -> DefinitionStatus:
        reachable = _closure(ref, self.edges)
        missing = {
            target
            for target in reachable
            if (target.kind, _key(target.name)) not in self.index
        }
        ambiguous = [
            target
            for target in reachable | {ref}
            if len(self.index.get((target.kind, _key(target.name)), ())) > 1
        ]
        cycle = {
            target for target in reachable if target in _closure(target, self.edges)
        }
        error = self.errors.get(ref)
        if not error:
            if ambiguous:
                error = f"Ambiguous definition: {min(ambiguous).name!r}"
            elif missing:
                error = f"Unknown {min(missing).kind} definition: {min(missing).name!r}"
            elif cycle:
                error = f"Recursive definition: {min(cycle).name!r}"
            elif ref not in self.expressions:
                error = f"Unknown {ref.kind} definition: {ref.name!r}"
            elif invalid := sorted(reachable & self.errors.keys()):
                error = f"{invalid[0].name!r}: {self.errors[invalid[0]]}"
            else:
                try:
                    kind = "ss" if ref.kind == "search" else ref.kind
                    self.engine._compile_with_seen(
                        self.expressions[ref], frozenset({f"{kind}:{_key(ref.name)}"})
                    )
                except (ParseException, ValueError) as exc:
                    error = str(exc)
        return DefinitionStatus(
            ref,
            tuple(sorted(self.edges.get(ref, ()))),
            tuple(sorted(reachable - {ref})),
            tuple(sorted(_closure(ref, self.incoming) - {ref})),
            tuple(sorted(missing)),
            tuple(sorted(cycle)),
            error,
        )

    def membership(self, ref, candidates, status=None) -> frozenset[int] | None:
        if ref is None:
            return frozenset()
        status = status or self.status(ref)
        if status.error:
            return None
        if ref.kind == "vl":
            return frozenset(self.engine._match_vl(ref.name, candidates, set()))
        return frozenset(self.engine._match_saved_search(ref.name, candidates, set()))


def inspect_definitions(
    db: CalibreDB, *, safe_regex: bool = True
) -> tuple[DefinitionStatus, ...]:
    """Report direct and transitive references for VLs and saved searches."""
    with _read_view(db) as view:
        graph = _DefinitionGraph(
            view,
            view.get_virtual_libraries(),
            view.get_saved_searches(),
            safe_regex=safe_regex,
        )
        return tuple(graph.status(ref) for ref in sorted(graph.expressions))


def export_definitions(
    db: CalibreDB, *, include_layout: bool = False
) -> VirtualLibraryDefinitions:
    """Read all definitions and optionally portable layout from one catalogue view."""
    with _read_view(db) as view:
        entries = view.get_virtual_libraries()
        layout = None
        if include_layout:
            state = view.get_vl_ui_state()
            ordered = view.ordered_virtual_library_names(include_hidden=True)
            hidden = {_key(name) for name in state["hidden"]}
            startup = view._preferences().get("virtual_lib_on_startup", "")
            layout = VirtualLibraryLayout(
                tuple(ordered),
                tuple(name for name in ordered if _key(name) in hidden),
                (_canonical_pref_name(startup, entries) or "")
                if isinstance(startup, str)
                else "",
            )
        return VirtualLibraryDefinitions(tuple(entries.items()), layout)


_PREFS = (
    "virtual_libraries",
    "saved_searches",
    "virt_libs_order",
    "virt_libs_hidden",
    "virtual_lib_on_startup",
)


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _library_id(conn) -> str | None:
    try:
        row = conn.execute("SELECT uuid FROM library_id ORDER BY id LIMIT 1").fetchone()
    except sqlite3.OperationalError as exc:
        if not _is_schema_error(exc):
            raise
        return None
    return row[0] if row and isinstance(row[0], str) and row[0] else None


def _baseline(conn):
    prefs = dict(
        conn.execute(
            "SELECT key, val FROM preferences WHERE key IN (?, ?, ?, ?, ?)", _PREFS
        )
    )
    return tuple(prefs.get(key) for key in _PREFS)


def _unpack(value: str | None):
    try:
        return json.loads(value) if value is not None else None
    except TypeError, ValueError:
        return None


@dataclass(frozen=True)
class _ChangeRequest:
    definitions: VirtualLibraryDefinitions | None
    rename: tuple[tuple[str, str], ...]
    delete: tuple[str, ...]
    layout: VirtualLibraryLayout | None
    mode: Literal["merge", "replace"]
    conflict: Literal["error", "keep", "overwrite"]


def _strict_lookup(graph, name):
    matches = graph.index.get(("vl", _key(_name(name))), ())
    if len(matches) != 1:
        raise VirtualLibraryError(
            f"Expected one virtual library named {name!r}, found {len(matches)}"
        )
    return matches[0]


def _rewrite(expression: str, graph, ref, renamed) -> str:
    if any(
        target.kind == "vl" and target.name in renamed
        for target in graph.group_uses[ref]
    ):
        raise VirtualLibraryError(
            f"Cannot migrate {ref.name!r}: grouped search shares the virtual library operand"
        )
    replacements = [
        (start, end, renamed[target.name])
        for target, start, end in graph.spans[ref]
        if target.kind == "vl" and target.name in renamed
    ]
    if replacements and ref in graph.errors:
        raise VirtualLibraryError(f"Cannot migrate {ref.name!r}: {graph.errors[ref]}")
    for start, end, name in reversed(replacements):
        escaped = "".join(("\\" + ch) if ch in '\\"()' else ch for ch in name)
        loc = expression[start:end].partition(":")[0]
        expression = expression[:start] + f'{loc}:"{escaped}"' + expression[end:]
    return expression


def _update_layout(raw: tuple, vls, renamed, removed, layout):
    names = {_key(name): name for name in vls}
    changes = {_key(name): new for name, new in renamed.items()}
    drops = {_key(name) for name in removed}

    def retained(value):
        return not isinstance(value, str) or _key(value) not in drops

    def renamed_value(value):
        return changes.get(_key(value), value) if isinstance(value, str) else value

    def resolve(value):
        found = names.get(_key(value))
        if found is None:
            raise VirtualLibraryError(f"Unknown layout name: {value!r}")
        return found

    order, hidden, startup = raw
    if isinstance(order, dict):
        order = {
            renamed_value(key): value for key, value in order.items() if retained(key)
        }
    if isinstance(order, list):
        order = [renamed_value(name) for name in order if retained(name)]
    if isinstance(hidden, list):
        hidden = [renamed_value(name) for name in hidden if retained(name)]
    if isinstance(startup, str):
        startup = renamed_value(startup) if retained(startup) else ""

    if layout is not None:
        if layout.order is not None:
            ordered = [resolve(name) for name in layout.order]
            ordered_keys = {_key(name) for name in ordered}
            # Preserve the relative order of destination entries omitted by
            # a partial portable layout, including unrecognized GUI entries.
            if isinstance(order, list):
                order = ordered + [
                    entry
                    for entry in order
                    if not isinstance(entry, str) or _key(entry) not in ordered_keys
                ]
            elif isinstance(order, dict):
                tail = [
                    (key, val)
                    for key, val in order.items()
                    if _key(key) not in ordered_keys
                ]

                def sort_tail(entry):
                    val = entry[1]
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        return (0, val)
                    return (1, 0)

                order = {name: i for i, name in enumerate(ordered)}
                next_index = len(order)
                for key, val in sorted(tail, key=sort_tail):
                    if _key(key) in names:
                        order[key] = next_index
                        next_index += 1
                    else:
                        order[key] = val
            else:
                order = {name: i for i, name in enumerate(ordered)}
        if layout.hidden is not None:
            unknown = (
                [
                    value
                    for value in hidden or []
                    if not isinstance(value, str) or _key(value) not in names
                ]
                if isinstance(hidden, list)
                else []
            )
            hidden = [resolve(name) for name in layout.hidden] + unknown
        if layout.startup is not None:
            startup = resolve(layout.startup) if layout.startup else ""
    return order, hidden, startup


def _make_plan(view, request: _ChangeRequest) -> VirtualLibraryPlan:
    baseline = _baseline(view.conn)
    previous = tuple(_unpack(item) for item in baseline)
    old_vls = view.get_virtual_libraries()
    old_searches = view.get_saved_searches()
    if any(
        val is not None and not isinstance(decoded, dict)
        for val, decoded in zip(baseline[:2], previous[:2], strict=True)
    ):
        raise VirtualLibraryError(
            "Malformed virtual libraries or saved searches preference"
        )
    before = _DefinitionGraph(view, old_vls, old_searches)
    renames = {}
    for old, new in request.rename:
        ref = _strict_lookup(before, old)
        if ref.name in renames:
            raise VirtualLibraryError(f"Duplicate rename for {ref.name!r}")
        renames[ref.name] = _name(new)
    removed = {_strict_lookup(before, name).name for name in request.delete}
    if removed & renames.keys():
        raise VirtualLibraryError("Cannot delete and rename the same virtual library")
    renames = {name: new for name, new in renames.items() if name != new}
    if {_key(name) for name in renames.values()} & {_key(name) for name in removed}:
        raise VirtualLibraryError("Rename target is scheduled for deletion")
    updated_names = [renames.get(name, name) for name in old_vls if name not in removed]
    if len({_key(name) for name in updated_names}) != len(updated_names):
        raise VirtualLibraryError("Virtual library names would collide")

    vls = {
        renames.get(name, name): _rewrite(
            expr, before, DefinitionReference("vl", name), renames
        )
        for name, expr in old_vls.items()
        if name not in removed
    }
    searches = {
        name: _rewrite(expr, before, DefinitionReference("search", name), renames)
        for name, expr in old_searches.items()
    }
    if request.definitions is not None:
        portable = dict(request.definitions.definitions)
        incoming = {_key(name): name for name in portable}
        existing = {_key(name): name for name in vls}
        for key, name in incoming.items():
            match = existing.get(key)
            if match is None:
                vls[name] = portable[name]
            elif vls[match] != portable[name]:
                if request.conflict == "error":
                    raise VirtualLibraryError(f"Conflicting expression for {match!r}")
                if request.conflict == "overwrite":
                    vls[match] = portable[name]
        if request.mode == "replace":
            for name in tuple(vls):
                if _key(name) not in incoming:
                    del vls[name]

    # Final name -> the old definition it continues. An import that reuses the
    # name of a renamed or deleted definition is a new library (issue #319).
    origins = {
        renames.get(name, name): name
        for name in old_vls
        if name not in removed and renames.get(name, name) in vls
    }
    all_removed = old_vls.keys() - origins.values()
    after = _DefinitionGraph(view, vls, searches)
    affected = set()
    for old in (*renames, *all_removed):
        ref = DefinitionReference("vl", old)
        affected.update(
            DefinitionReference(item.kind, renames.get(item.name, item.name))
            if item.kind == "vl"
            else item
            for item in _closure(ref, before.incoming)
        )
    for ref, expr in after.expressions.items():
        old = origins.get(ref.name) if ref.kind == "vl" else ref.name
        if (
            old != ref.name
            or before.expressions.get(DefinitionReference(ref.kind, old)) != expr
        ):
            affected.add(ref)
            affected.update(_closure(ref, after.incoming))
    targets = (
        after.expressions.keys()
        if request.definitions is not None
        else affected & after.expressions.keys()
    )
    statuses = tuple(after.status(ref) for ref in sorted(targets))
    for item in statuses:
        if item.error:
            raise VirtualLibraryError(
                f"{item.reference.kind} {item.reference.name!r}: {item.error}"
            )
    layout = request.layout or (
        request.definitions.layout if request.definitions is not None else None
    )
    # Layout entries follow a rename, or stay with a name that survives.
    final = {_key(name): name for name in vls}
    layout_names = {old: new for new, old in origins.items() if new != old} | {
        name: final[_key(name)] for name in all_removed if _key(name) in final
    }
    dropped = {name for name in all_removed if _key(name) not in final}
    updated = (
        vls,
        searches,
        *_update_layout(previous[2:], vls, layout_names, dropped, layout),
    )
    changes = tuple(
        PreferenceChange(key, old_raw, _json(new))
        for key, old_raw, old, new in zip(
            _PREFS, baseline, previous, updated, strict=True
        )
        if old != new and (old_raw is not None or new not in ({}, None))
    )
    candidates = view.all_ids() if affected or all_removed else set()
    memberships = []
    for name in sorted(
        {ref.name for ref in affected if ref.kind == "vl" and ref.name in vls}
        | all_removed
    ):
        old = origins.get(name) if name in vls else name
        old_ref = DefinitionReference("vl", old) if old is not None else None
        new_ref = DefinitionReference("vl", name) if name in vls else None
        memberships.append(
            MembershipChange(
                name,
                old,
                before.membership(old_ref, candidates),
                after.membership(new_ref, candidates),
            )
        )
    return VirtualLibraryPlan(
        changes,
        tuple(memberships),
        statuses,
        view._source_db_path,
        _library_id(view.conn),
        baseline,
        request,
    )


def _plan_on_writer(
    writer,
    definitions: VirtualLibraryDefinitions | None,
    *,
    rename: Mapping[str, str] | None,
    delete: Iterable[str],
    layout: VirtualLibraryLayout | None,
    mode: Literal["merge", "replace"],
    conflict: Literal["error", "keep", "overwrite"],
) -> VirtualLibraryPlan:
    if mode not in ("merge", "replace") or conflict not in (
        "error",
        "keep",
        "overwrite",
    ):
        raise VirtualLibraryError("Invalid import mode or conflict policy")
    if definitions is not None and not isinstance(
        definitions, VirtualLibraryDefinitions
    ):
        raise VirtualLibraryError("Expected VirtualLibraryDefinitions")
    if mode == "replace" and definitions is None:
        raise VirtualLibraryError("Replacing definitions requires a definition set")
    if layout is not None and not isinstance(layout, VirtualLibraryLayout):
        raise VirtualLibraryError("Expected VirtualLibraryLayout")
    if isinstance(delete, str) or (
        rename is not None and not isinstance(rename, Mapping)
    ):
        raise VirtualLibraryError(
            "Expected a sequence of deletions and a mapping of renames"
        )
    request = _ChangeRequest(
        definitions,
        tuple((rename or {}).items()),
        tuple(delete),
        layout,
        mode,
        conflict,
    )
    with _read_view(writer._opf_reader()) as view:
        return _make_plan(view, request)


def _apply_on_writer(writer, plan: VirtualLibraryPlan) -> bool:
    if not isinstance(plan, VirtualLibraryPlan):
        raise VirtualLibraryError("Expected VirtualLibraryPlan")
    with writer._write_tx():
        with _read_view(writer._opf_reader()) as view:
            if (
                view._source_db_path != plan._source
                or _library_id(view.conn) != plan._library_id
                or _baseline(view.conn) != plan._baseline
            ):
                raise StaleVirtualLibraryPlan(
                    "Virtual library preferences or library changed"
                )
            try:
                current = _make_plan(view, plan._request)
            except (VirtualLibraryError, ParseException) as exc:
                raise StaleVirtualLibraryPlan(
                    f"Virtual library plan no longer applies: {exc}"
                ) from exc
            if current != plan:
                raise StaleVirtualLibraryPlan(
                    "Virtual library dependencies or membership changed"
                )
        for change in current.preferences:
            writer._write_pref_json(change.key, json.loads(change.after_json))
        return bool(current.preferences)


@dataclass(frozen=True)
class VirtualLibraryRollup:
    formats: tuple[tuple[str, int], ...]
    format_bytes: int
    tags: tuple[tuple[str, int], ...]
    additions_by_month: tuple[tuple[str, int], ...]
    authors: tuple[tuple[str, int], ...]
    series: tuple[tuple[str, int], ...]
    integrity: tuple[tuple[str, tuple[int, ...]], ...]


@dataclass(frozen=True)
class VirtualLibraryMembership:
    name: str
    book_ids: tuple[int, ...] | None
    exclusive_ids: tuple[int, ...] | None
    fraction: float | None
    error: str | None
    rollup: VirtualLibraryRollup | None

    @property
    def count(self) -> int | None:
        return len(self.book_ids) if self.book_ids is not None else None


@dataclass(frozen=True)
class VirtualLibraryPair:
    left: str
    right: str
    intersection: tuple[int, ...]
    left_only: tuple[int, ...]
    right_only: tuple[int, ...]

    @property
    def symmetric_difference(self) -> tuple[int, ...]:
        return tuple(sorted(self.left_only + self.right_only))

    @property
    def jaccard(self) -> float:
        union_size = len(self.intersection) + len(self.left_only) + len(self.right_only)
        return len(self.intersection) / union_size if union_size else 1.0

    @property
    def left_contained(self) -> bool:
        return not self.left_only

    @property
    def right_contained(self) -> bool:
        return not self.right_only


@dataclass(frozen=True)
class MembershipGroup:
    names: tuple[str, ...]
    book_ids: tuple[int, ...]


@dataclass(frozen=True)
class VirtualLibraryAnalysis:
    universe: tuple[int, ...]
    wings: tuple[VirtualLibraryMembership, ...]
    covered_ids: tuple[int, ...]
    unassigned_ids: tuple[int, ...] | None
    histogram: tuple[tuple[int, int], ...] | None
    groups: tuple[MembershipGroup, ...] | None
    pairs: tuple[VirtualLibraryPair, ...]
    complete: bool

    @property
    def coverage(self) -> float:
        """Fraction matched by the valid definitions, a lower bound if incomplete."""
        return len(self.covered_ids) / len(self.universe) if self.universe else 0.0


def _rollups(view, memberships):
    from collections import Counter

    from cquarry import integrity
    from cquarry.helpers import (
        SENTINEL_DATE_PREFIXES,
        normalize_author_display,
        unpipe_author,
    )

    selected = set().union(*memberships)
    rows = (
        {row["id"]: row for row in view.get_all_books() if row["id"] in selected}
        if selected
        else {}
    )

    class ScopedRows:
        def get_all_books(self):
            return rows.values()

    scoped = ScopedRows()
    checks = (
        integrity.find_untagged,
        integrity.find_unrated,
        integrity.find_authorless,
        integrity.find_formatless,
        integrity.find_coverless,
        integrity.find_identifierless,
    )
    findings = {
        check.__name__.removeprefix("find_"): set(check(scoped)) for check in checks
    }
    results = []
    for ids in memberships:
        formats, tags, additions, authors, series = (Counter() for _ in range(5))
        size = 0
        for book_id in ids:
            row = rows[book_id]
            formats.update(set(row["formats"]))
            tags.update(set(row["tags"]))
            ts = row["timestamp"] or ""
            if (
                len(ts) >= 7
                and ts[:4].isdigit()
                and not ts.startswith(SENTINEL_DATE_PREFIXES)
            ):
                additions[ts[:7]] += 1
            if row["authors"]:
                author = normalize_author_display(
                    [unpipe_author(a) for a in row["authors"]], primary_only=True
                )
                authors[author] += 1
            if row["series"]:
                series[row["series"]] += 1
            size += row["size"] or 0
        counts = [
            tuple(sorted(counter.items()))
            for counter in (formats, tags, additions, authors, series)
        ]
        results.append(
            VirtualLibraryRollup(
                counts[0],
                size,
                *counts[1:],
                tuple(
                    (key, tuple(sorted(ids & value))) for key, value in findings.items()
                ),
            )
        )
    return results


def analyze_membership(
    db: CalibreDB,
    names: Iterable[str],
    *,
    candidates: Iterable[int] | None = None,
    max_wings: int = 64,
    max_pairs: int = 0,
    include_rollups: bool = False,
    safe_regex: bool = True,
) -> VirtualLibraryAnalysis:
    """Return exact groups and scoped coverage in one consistent view.

    Pairwise drilldowns are opt-in. Set max_pairs to at least the number of
    pairs to request them. Invalid definitions leave results that need a
    complete partition unavailable.
    """
    from collections import Counter
    from itertools import combinations

    if isinstance(names, str):
        raise VirtualLibraryError("Expected an iterable of virtual library names")
    if (
        type(max_wings) is not int
        or max_wings < 1
        or type(max_pairs) is not int
        or max_pairs < 0
    ):
        raise VirtualLibraryError(
            "max_wings must be positive and max_pairs nonnegative"
        )
    requested = {}
    for value in names:
        if not isinstance(value, str):
            raise VirtualLibraryError(f"Invalid virtual library name: {value!r}")
        requested.setdefault(_key(value), value)
        if len(requested) > max_wings:
            raise VirtualLibraryError(
                f"Selected more than {max_wings} virtual libraries"
            )
    num_wings = len(requested)
    if max_pairs and num_wings * (num_wings - 1) // 2 > max_pairs:
        raise VirtualLibraryError(
            f"Selected virtual libraries exceed {max_pairs} pairs"
        )
    candidate_ids = set()
    for value in candidates if candidates is not None else ():
        if type(value) is not int:
            raise VirtualLibraryError(f"Invalid candidate book ID: {value!r}")
        candidate_ids.add(value)

    with _read_view(db) as view:
        graph = _DefinitionGraph(
            view,
            view.get_virtual_libraries(),
            view.get_saved_searches(),
            safe_regex=safe_regex,
        )
        universe = view.all_ids()
        if candidates is not None:
            universe &= candidate_ids
        refs = [graph.resolve("vl", name) for name in requested.values()]
        statuses = [graph.status(ref) for ref in refs]
        membership = []
        for index, (ref, status) in enumerate(zip(refs, statuses, strict=True)):
            try:
                ids = graph.membership(ref, universe, status)
            except ParseException as exc:
                statuses[index] = replace(status, error=str(exc))
                ids = None
            membership.append(ids)
        complete = all(ids is not None for ids in membership)
        by_book = defaultdict(list)
        for ref, ids in zip(refs, membership, strict=True):
            if ids is not None:
                for book_id in ids:
                    by_book[book_id].append(ref.name)
        groups = defaultdict(list)
        for book_id in sorted(universe):
            groups[tuple(by_book.get(book_id, ()))].append(book_id)
        rollups = (
            _rollups(view, [ids or frozenset() for ids in membership])
            if include_rollups
            else [None] * num_wings
        )
        wings = tuple(
            VirtualLibraryMembership(
                ref.name,
                tuple(sorted(ids)) if ids is not None else None,
                tuple(groups.get((ref.name,), ())) if complete else None,
                (len(ids) / len(universe) if universe else 0.0)
                if ids is not None
                else None,
                status.error,
                rollup if ids is not None else None,
            )
            for ref, ids, status, rollup in zip(
                refs, membership, statuses, rollups, strict=True
            )
        )
        pairs = []
        if max_pairs:
            valid = [
                (ref.name, ids)
                for ref, ids in zip(refs, membership, strict=True)
                if ids is not None
            ]
            for (left, first), (right, second) in combinations(valid, 2):
                pairs.append(
                    VirtualLibraryPair(
                        left,
                        right,
                        tuple(sorted(first & second)),
                        tuple(sorted(first - second)),
                        tuple(sorted(second - first)),
                    )
                )
        histogram = Counter()
        for members, ids in groups.items():
            histogram[len(members)] += len(ids)
        return VirtualLibraryAnalysis(
            tuple(sorted(universe)),
            wings,
            tuple(sorted(by_book)),
            tuple(groups.get((), ())) if complete else None,
            tuple((i, histogram[i]) for i in range(num_wings + 1))
            if complete
            else None,
            tuple(
                MembershipGroup(names, tuple(ids))
                for names, ids in sorted(groups.items())
            )
            if complete
            else None,
            tuple(pairs),
            complete,
        )
