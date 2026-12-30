"""Opt-in notes-sidecar writes through Calibre's own interpreter (issue #157).

The third engine tier beside the read path (:class:`cquarry.db.CalibreDB`)
and the metadata write path (:class:`cquarry.write.WritableCalibreDB`). It
is never reachable through either and must be imported on purpose; like
``cquarry.write`` it is pure stdlib, and it never opens
``.calnotes/notes.db`` for writing.

Why no native writer can exist: ``notes_fts`` / ``notes_fts_stemmed``
declare ``tokenize = 'calibre remove_diacritics 2'`` (and porter), four
triggers keep both indexes in sync on every notes-row write, and FTS5
re-tokenizes old and new text through that tokenizer -- which ships only
inside Calibre's interpreter (``calibre-extensions/sqlite_extension.so``,
loaded through apsw). A stdlib ``INSERT`` into the notes table on a
scratch copy of a real 9.21 sidecar fails with ``no such tokenizer``.
Writes therefore run INSIDE Calibre via a shipped runner script
(``calibre-debug -e``), so searchable-text derivation, resource diffing,
graveyard retirement, and FTS maintenance are correct by construction.

The engine owns mechanics; the frontend owns policy (closed-Calibre
guard, backup-dir location, dry-run default, exit codes, gate wiring,
rendering) exactly as it already does for ``metadata.db`` writes:

1. **Plan** (:meth:`NotesWriter.plan_notes`): builds a
   :class:`NotesWritePlan` from the existing stdlib reads. Colname
   canon = ``field_supports_notes()``'s set; normalization matches
   case-insensitively (``colname`` is ``COLLATE NOCASE`` under
   ``UNIQUE(item, colname)``) and rewrites spellings that differ.
   Orphan detection against the metadata entity tables. No alias table:
   singular forms like ``author`` are not Calibre spellings and stay
   unmapped until a real drift case appears.
2. **Snapshot**: a timestamped copy of the whole ``.calnotes/`` tree
   (notes.db + resources/ + retired/ + backup/) taken out of the sidecar
   before dispatch. The snapshot is the transaction boundary:
   ``batch()`` semantics are emulated across the foreign process with
   backup + restore.
3. **Dispatch**: ``calibre-debug -e <runner> -- --plan <json>``. Ops run
   in safe order -- colname renames, then note set/update/delete, then
   orphan re-points, then resource GC. One JSON result line per op;
   nonzero exit on the first failure.
4. **Compensation and verification**: a nonzero (or timed-out) dispatch
   auto-restores the snapshot. Read-back verification (stdlib) then
   checks each op's expected state; mismatches raise
   :class:`NotesVerifyError` and NEVER auto-restore, because the writes
   landed and auto-restoring could destroy data Calibre added meanwhile.
   :meth:`NotesWriter.restore` is the manual recovery verb.

Verified against Calibre 9.21: ``rename_note`` is a silent no-op against
an occupied target and a COPY (the source row stays) against a free one,
so the runner re-points by copying, then retiring the orphan source --
graveyard file move plus the live-row DELETE, which fires the notes FTS
triggers that only run inside Calibre. The public empty-doc delete
cannot stand in: it resolves the item's display value through Calibre's
field-id map first, which raises KeyError for an orphaned entity in a
fresh session. The sidecar's ``colname`` is ``COLLATE NOCASE``, so
every colname comparison here that distinguishes spellings compares
``COLLATE BINARY``. Example::

    from cquarry.db import CalibreDB
    from cquarry.writenotes import NotesWriter

    with CalibreDB("~/Calibre Library/metadata.db") as db:
        writer = NotesWriter(db)
        plan = writer.plan_notes(normalize_colnames=True, gc_resources=True)
        if plan.ops:
            result = writer.apply(plan)   # snapshots, dispatches, verifies
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cquarry._db_hydration import _is_schema_error
from cquarry.helpers import (
    _NOTE_RESOURCE_HASH,
    _note_resource_path,
    db_uri_ro,
    strip_html,
)

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "ApplyResult",
    "CalibreUnavailable",
    "GcResources",
    "NotesDispatchError",
    "NotesPlanError",
    "NotesSnapshotError",
    "NotesVerifyError",
    "NotesWriteError",
    "NotesWritePlan",
    "NotesWriter",
    "RenameColname",
    "RepointNote",
    "SetNote",
]

_PLAN_VERSION = 1
_RUNNER_NAME = "_writenotes_runner.py"


class NotesWriteError(Exception):
    """Base class for the writenotes tier's typed errors."""


class CalibreUnavailable(NotesWriteError):
    """``calibre-debug`` was not found, so the write cannot be delegated."""


class NotesPlanError(NotesWriteError, ValueError):
    """The requested plan is invalid against this library's state."""


class NotesSnapshotError(NotesWriteError):
    """The ``.calnotes/`` snapshot or restore could not be completed."""


class NotesDispatchError(NotesWriteError):
    """The dispatched runner failed; the snapshot was restored."""


class NotesVerifyError(NotesWriteError):
    """Read-back verification found mismatches; the snapshot is retained."""


@dataclass(frozen=True)
class RenameColname:
    """Rewrite one stored ``colname`` spelling to its canon spelling.

    ``item_ids`` are the items the drifted spelling held at plan time;
    ``existing_new_items`` are the items already under the canon
    spelling. The post-write expectation is the union of both.
    """

    old: str
    new: str
    item_ids: tuple[int, ...]
    existing_new_items: tuple[int, ...] = ()


@dataclass(frozen=True)
class SetNote:
    """Create, update, or delete one entity note through ``set_notes_for``.

    An empty ``doc`` deletes the note and retires it to Calibre's
    graveyard (Calibre's own semantics). ``existed_before`` records
    whether a note row was present at plan time. ``orphan`` marks an
    empty-doc delete whose entity item no longer exists: Calibre's
    resolving delete path cannot retire it (issue #206), so the runner
    takes the direct retirement path instead.
    """

    colname: str
    item: int
    doc: str
    existed_before: bool
    orphan: bool = False


@dataclass(frozen=True)
class RepointNote:
    """Re-point an orphaned note to a live entity of the same column.

    When the target is free, ``rename_note`` copies the doc and
    resource links onto the target and the orphan source is retired to
    the graveyard (Calibre's ``rename_note`` copies rather than moves,
    verified against 9.21). When the target already holds a note the
    copy is skipped and the orphan source is retired alone
    (conservative: a live note is never merged or overwritten).
    """

    colname: str
    from_item: int
    to_item: int
    item_value: str
    source_doc: str


@dataclass(frozen=True)
class GcResources:
    """Run Calibre's ``remove_unreferenced_resources`` (always ordered last).

    ``unreferenced`` carries the resource hashes the planner found
    orphaned in the ``resources`` table (no note links them); the
    read-back verification checks they are gone after dispatch.
    """

    unreferenced: tuple[str, ...]


@dataclass(frozen=True)
class NotesWritePlan:
    """An ordered, verified-against-pre-state set of notes-sidecar ops."""

    ops: tuple[RenameColname | SetNote | RepointNote | GcResources, ...]
    drifted_colnames: tuple[dict[str, Any], ...] = ()
    orphaned_notes: tuple[dict[str, Any], ...] = ()

    def to_payload(self, library_path: str) -> dict[str, Any]:
        """The runner-plan JSON dict (version 1 schema)."""
        ops = []
        for op in self.ops:
            if isinstance(op, RenameColname):
                ops.append({"kind": "rename_colname", "from": op.old, "to": op.new})
            elif isinstance(op, SetNote):
                ops.append(
                    {
                        "kind": "set_note",
                        "colname": op.colname,
                        "item": op.item,
                        "doc": op.doc,
                        "orphan": op.orphan,
                    }
                )
            elif isinstance(op, RepointNote):
                ops.append(
                    {
                        "kind": "repoint_note",
                        "colname": op.colname,
                        "from_item": op.from_item,
                        "to_item": op.to_item,
                        "item_value": op.item_value,
                    }
                )
            else:
                ops.append({"kind": "gc_resources"})
        return {
            "version": _PLAN_VERSION,
            "library_path": os.path.abspath(library_path),
            "ops": ops,
        }


@dataclass(frozen=True)
class ApplyResult:
    """What one successful :meth:`NotesWriter.apply` did."""

    snapshot_dir: str | None
    results: tuple[dict[str, Any], ...]


def _connect_notes_ro(db_path: str) -> sqlite3.Connection | None:
    """Open ``.calnotes/notes.db`` read-only (fresh, never cached).

    The planner and the verifier each open their own connection: the
    verifier's must be opened after dispatch so a reader's cached
    connection cannot answer from pre-write state. The URI goes through
    :func:`cquarry.helpers.db_uri_ro` -- hand-built ``file:`` strings
    break on library paths carrying ``?`` or ``#``.
    """
    path = Path(db_path).parent / ".calnotes" / "notes.db"
    _refuse_link(path.parent)
    _refuse_link(path)
    try:
        path.stat()
    except FileNotFoundError:
        return None
    conn = sqlite3.connect(db_uri_ro(os.fspath(path)), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _notes_has_searchable(conn: sqlite3.Connection) -> bool:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()}
    return "searchable_text" in cols


class NotesWriter:
    """Plan, snapshot, dispatch, and verify notes-sidecar writes.

    ``reader`` is a :class:`cquarry.db.CalibreDB` opened on the library
    whose ``metadata.db`` the entity lookups ride; its notes-sidecar
    connection is NOT used (this class reads the sidecar through fresh
    own connections so verification cannot answer from stale state).
    ``calibre_debug`` names the ``calibre-debug`` executable (resolved
    via ``PATH`` when None); ``snapshot_dir`` is the timestamped backup
    root (default ``<library>/.calnotes-snapshots/``); ``dispatch_timeout``
    bounds one runner invocation in seconds. Every ``apply()`` retains
    its snapshot as the backup of record -- the engine has no pruning
    verb by design (retention is frontend policy); sweep-style callers
    own pruning ``notes-*`` directories they no longer need.
    """

    def __init__(
        self,
        reader: CalibreDB,
        *,
        calibre_debug: str | None = None,
        snapshot_dir: str | None = None,
        dispatch_timeout: float = 300.0,
    ):
        self._reader = reader
        self._db_path = reader.db_path
        self._library_dir = os.path.dirname(self._db_path)
        self._calibre_debug = calibre_debug or shutil.which("calibre-debug")
        self._snapshot_dir = snapshot_dir or os.path.join(
            self._library_dir, ".calnotes-snapshots"
        )
        self._dispatch_timeout = dispatch_timeout

    # -- planning --

    def _canon_colnames(self) -> frozenset[str]:
        return self._reader.field_supports_notes()  # type: ignore[return-value]

    def _stored_notes(self) -> list[dict[str, Any]]:
        conn = _connect_notes_ro(self._db_path)
        if conn is None:
            return []
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT item, colname, doc FROM notes ORDER BY id"
                ).fetchall()
            ]
        except sqlite3.OperationalError as error:
            if not _is_schema_error(error):
                raise
            # A sidecar file without the notes table (pre-notes schema)
            # reads as empty, like every sidecar read on the read side.
            return []
        finally:
            conn.close()

    def _entity_items(self, colname: str) -> dict[int, str]:
        return self._reader._note_entity_name_map(colname)

    def _resource_hashes(self, *, unreferenced_only: bool) -> tuple[str, ...]:
        """Read the resource table. Calibre's own GC selects rows that
        no ``notes_resources_link`` row references (verified against 9.21).
        When a note is rewritten without a resource, Calibre deletes the
        resource FILE immediately and leaves the table row for the GC;
        files on disk with no table row are invisible to Calibre's GC
        and stay out of this set (this tier never writes the sidecar,
        so it cannot clean them either). The verification for the GC op
        checks exactly these hashes are gone from the table, with their
        files absent.
        """
        conn = _connect_notes_ro(self._db_path)
        if conn is None:
            return ()
        try:
            try:
                query = "SELECT hash FROM resources"
                if unreferenced_only:
                    query += (
                        " WHERE hash NOT IN (SELECT resource FROM notes_resources_link)"
                    )
                rows = conn.execute(query + " ORDER BY hash").fetchall()
            except sqlite3.OperationalError as error:
                if not unreferenced_only or not _is_schema_error(error):
                    raise
                return ()
            return tuple(row[0] for row in rows)
        finally:
            conn.close()

    def plan_notes(
        self,
        *,
        normalize_colnames: bool = False,
        nfc_normalize_docs: bool = False,
        set_notes: Iterable[dict[str, Any]] | None = None,
        repoints: Iterable[dict[str, Any]] | None = None,
        gc_resources: bool = False,
    ) -> NotesWritePlan:
        """Build a :class:`NotesWritePlan` from the stdlib reads.

        ``normalize_colnames`` emits a :class:`RenameColname` per stored
        spelling that differs from its canon spelling (case-insensitive
        match; canon = ``field_supports_notes()``'s set).
        ``nfc_normalize_docs`` emits a :class:`SetNote` per stored doc
        that is not already NFC. ``set_notes`` takes
        ``{"colname", "item", "doc"}`` directives (canon colnames; an
        empty ``doc`` deletes); ``repoints`` takes
        ``{"colname", "from_item", "to_item"}`` directives where the
        source item is an orphan (its entity row is gone) and the target
        item is live. ``gc_resources`` appends the resource GC, which
        always runs last; it targets the resources-table rows no note
        links (Calibre's own GC scope -- files it already removed at
        unlink time, and untracked files it never sees).
        """
        canon = self._canon_colnames()
        stored = self._stored_notes()
        conn = _connect_notes_ro(self._db_path)
        try:
            if (set_notes or repoints) and conn is None:
                raise NotesPlanError(
                    "No .calnotes/notes.db sidecar: nothing to write notes against"
                )
            drift: list[dict[str, Any]] = []
            renames: list[RenameColname] = []
            by_colname: dict[str, list[int]] = {}
            for row in stored:
                by_colname.setdefault(row["colname"], []).append(int(row["item"]))
            for stored_name, items in sorted(by_colname.items()):
                lowered = stored_name.strip().lower()
                if lowered in canon and stored_name != lowered:
                    drift.append(
                        {"stored": stored_name, "canon": lowered, "items": len(items)}
                    )
                    if normalize_colnames:
                        renames.append(
                            RenameColname(
                                old=stored_name,
                                new=lowered,
                                item_ids=tuple(items),
                                existing_new_items=tuple(by_colname.get(lowered, ())),
                            )
                        )
            orphans: list[dict[str, Any]] = []
            entity_maps: dict[str, dict[int, str]] = {}
            for row in stored:
                colname = row["colname"]
                canon_name = colname.strip().lower()
                if canon_name not in canon:
                    continue
                if canon_name not in entity_maps:
                    entity_maps[canon_name] = self._entity_items(canon_name)
                imap = entity_maps[canon_name]
                if int(row["item"]) not in imap:
                    orphans.append({"colname": colname, "item": int(row["item"])})

            set_ops: list[SetNote] = []

            def target_colname(stored_name: str) -> str:
                return (
                    stored_name.strip() if normalize_colnames else stored_name
                ).lower()

            existing = {(int(r["item"]), target_colname(r["colname"])) for r in stored}
            if nfc_normalize_docs:
                # NFC rewrites go first so an explicit directive for the
                # same note replaces them in the dedupe below. The op
                # targets the canon spelling (renames run first at
                # dispatch, and Calibre's field tables are keyed by
                # canon -- a drifted spelling raises KeyError there) and
                # skips orphaned items (the entity-id lookup inside
                # Calibre would raise for them; their docs stay as
                # stored, and the orphaned_notes report names them).
                for row in stored:
                    doc = row["doc"] or ""
                    if not doc or unicodedata.normalize("NFC", doc) == doc:
                        continue
                    colname = row["colname"]
                    canon_name = target_colname(colname)
                    item = int(row["item"])
                    if canon_name not in canon:
                        continue
                    imap = entity_maps.get(canon_name)
                    if imap is not None and item not in imap:
                        continue
                    set_ops.append(
                        SetNote(
                            canon_name,
                            item,
                            unicodedata.normalize("NFC", doc),
                            (item, canon_name) in existing,
                        )
                    )
            for directive in set_notes or ():
                colname = str(directive.get("colname", ""))
                item = directive.get("item")
                doc = directive.get("doc")
                # bool is an int subclass but True/False are not entity
                # ids (issue #242, matching the trash verbs' refusal).
                if not isinstance(item, int) or isinstance(item, bool):
                    raise NotesPlanError("set_notes directive needs an integer item")
                if not isinstance(doc, str):
                    raise NotesPlanError("set_notes directive needs a string doc")
                self._require_canon(colname, canon)
                key = (item, colname.lower())
                if doc == "":
                    # Delete-and-retire is also the orphan cleanup path:
                    # the item need not exist when deleting. The orphan
                    # flag rides the payload so the runner retires a
                    # stored orphan directly instead of through Calibre's
                    # entity-resolving delete, which exits 3 on it
                    # (issue #206).
                    imap = entity_maps.get(colname.lower())
                    if imap is None:
                        imap = entity_maps[colname.lower()] = self._entity_items(
                            colname
                        )
                    set_ops.append(
                        SetNote(colname, item, doc, key in existing, item not in imap)
                    )
                    continue
                imap = entity_maps.get(colname.lower())
                if imap is None:
                    imap = entity_maps[colname.lower()] = self._entity_items(colname)
                if item not in imap:
                    raise NotesPlanError(
                        f"No {colname} entity {item!r}; live entities: {sorted(imap)}"
                    )
                set_ops.append(SetNote(colname, item, doc, key in existing))
            # NFC rewrites ride the set path; dedupe per (colname, item)
            # keeping the last entry (explicit directives win).
            deduped: dict[tuple[str, int], SetNote] = {}
            for op in set_ops:
                deduped[(op.colname.lower(), op.item)] = op

            repoint_ops: list[RepointNote] = []
            repoint_sources: set[tuple[str, int]] = set()
            for directive in repoints or ():
                colname = str(directive.get("colname", ""))
                self._require_canon(colname, canon)
                from_item = directive.get("from_item")
                to_item = directive.get("to_item")
                if (
                    not isinstance(from_item, int)
                    or isinstance(from_item, bool)
                    or not isinstance(to_item, int)
                    or isinstance(to_item, bool)
                ):
                    raise NotesPlanError(
                        "repoints directive needs integer from_item and to_item"
                    )
                source_key = (colname.lower(), from_item)
                if source_key in repoint_sources:
                    raise NotesPlanError(
                        f"Duplicate repoint source {colname} item {from_item}"
                    )
                repoint_sources.add(source_key)
                if from_item == to_item:
                    raise NotesPlanError("repoint source and target are the same item")
                imap = entity_maps.get(colname.lower())
                if imap is None:
                    imap = entity_maps[colname.lower()] = self._entity_items(colname)
                if from_item in imap:
                    raise NotesPlanError(
                        f"repoint source {colname} item {from_item} is not an "
                        "orphan; its entity row is still live"
                    )
                if to_item not in imap:
                    raise NotesPlanError(
                        f"repoint target {colname} item {to_item} has no entity "
                        f"row; live entities: {sorted(imap)}"
                    )
                source_doc = next(
                    (
                        r["doc"]
                        for r in stored
                        if int(r["item"]) == from_item
                        and target_colname(r["colname"]) == colname.lower()
                    ),
                    None,
                )
                if source_doc is None:
                    raise NotesPlanError(
                        f"No note to repoint for {colname} item {from_item}"
                    )
                repoint_ops.append(
                    RepointNote(
                        colname=colname,
                        from_item=from_item,
                        to_item=to_item,
                        item_value=imap[to_item],
                        source_doc=source_doc,
                    )
                )

            gc_op: list[GcResources] = []
            if gc_resources:
                unreferenced = self._resource_hashes(unreferenced_only=True)
                # An empty set skips the op: apply() stays an honest
                # no-op instead of spending a Calibre startup on a
                # provable nothing.
                if unreferenced:
                    gc_op.append(GcResources(unreferenced=unreferenced))
        finally:
            if conn is not None:
                conn.close()

        ops: tuple[Any, ...] = (
            tuple(renames) + tuple(deduped.values()) + tuple(repoint_ops) + tuple(gc_op)
        )
        # Contradictory same-plan directives (issue #242): a delete of
        # an item that a repoint in the SAME plan sources from runs the
        # delete first, starving the repoint -- the caller must choose
        # one.
        delete_items = {
            (op.colname.lower(), op.item) for op in deduped.values() if op.doc == ""
        }
        for repoint in repoint_ops:
            if (repoint.colname.lower(), repoint.from_item) in delete_items:
                raise NotesPlanError(
                    f"Plan deletes and repoints {repoint.colname} item "
                    f"{repoint.from_item} at once; the delete would run first "
                    "and starve the repoint -- issue one op or the other"
                )
        return NotesWritePlan(
            ops=ops,
            drifted_colnames=tuple(drift),
            orphaned_notes=tuple(orphans),
        )

    def _require_canon(self, colname: str, canon: frozenset[str]) -> None:
        if colname not in canon:
            raise NotesPlanError(
                f"Unknown notes colname {colname!r}; supported colnames: "
                f"{sorted(canon)}"
            )

    def dry_run(self, plan: NotesWritePlan) -> list[dict[str, Any]]:
        """Preview rows for a plan. Nothing is written or dispatched."""
        rows: list[dict[str, Any]] = []
        for op in plan.ops:
            if isinstance(op, RenameColname):
                rows.append(
                    {
                        "kind": "rename_colname",
                        "target": f"{op.old} -> {op.new}",
                        "effect": f"rewrite colname for items {list(op.item_ids)}",
                    }
                )
            elif isinstance(op, SetNote):
                action = (
                    "delete-and-retire"
                    if op.doc == ""
                    else ("update" if op.existed_before else "create")
                )
                rows.append(
                    {
                        "kind": "set_note",
                        "target": f"{op.colname}[{op.item}]",
                        "effect": action,
                    }
                )
            elif isinstance(op, RepointNote):
                rows.append(
                    {
                        "kind": "repoint_note",
                        "target": f"{op.colname}[{op.from_item} -> {op.to_item}]",
                        "effect": (
                            "copy the note onto the live target and retire "
                            "the orphan source; retire alone when the "
                            "target is occupied"
                        ),
                    }
                )
            else:
                rows.append(
                    {
                        "kind": "gc_resources",
                        "target": f"{len(op.unreferenced)} orphaned resource row(s)",
                        "effect": "remove_unreferenced_resources",
                    }
                )
        return rows

    # -- snapshot / restore --

    def _make_snapshot(self) -> str:
        source = Path(self._library_dir, ".calnotes")
        root = Path(self._snapshot_dir)
        try:
            _validate_notes_snapshot(source)
            _refuse_link(root)
            if root.resolve().is_relative_to(source.resolve()):
                raise NotesSnapshotError(f"Snapshot root is inside the sidecar: {root}")
            root.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            target = Path(tempfile.mkdtemp(prefix=f"notes-{stamp}-", dir=root))
            try:
                shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)
                _validate_notes_snapshot(target)
            except NotesSnapshotError, OSError:
                shutil.rmtree(target, ignore_errors=True)
                raise
        except OSError as exc:
            raise NotesSnapshotError(f"Snapshot of {source} failed: {exc}") from exc
        return os.fspath(target)

    def restore(self, snapshot_dir: str) -> None:
        """Replace the live sidecar with a validated copy of the snapshot.

        Keep the previous sidecar until the replacement is installed. If
        installation and rollback both fail, report its recovery path.
        """
        snapshot = Path(snapshot_dir)
        library = Path(self._library_dir)
        calnotes = library / ".calnotes"
        staging = None
        keep_aside = False
        try:
            _refuse_link(snapshot)
            _refuse_link(calnotes)
            snapshot_root = snapshot.resolve()
            if library.resolve().is_relative_to(
                snapshot_root
            ) or snapshot_root.is_relative_to(calnotes.resolve()):
                raise NotesSnapshotError(f"Snapshot overlaps the sidecar: {snapshot}")
            _validate_notes_snapshot(snapshot)
            if calnotes.exists():
                _validate_notes_tree(calnotes)

            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            staging = Path(
                tempfile.mkdtemp(prefix=f".calnotes.pre-restore-{stamp}-", dir=library)
            )
            replacement = staging / "replacement"
            aside = staging / "previous"
            shutil.copytree(snapshot, replacement, symlinks=True)
            _validate_notes_snapshot(replacement)

            if calnotes.exists():
                calnotes.rename(aside)
                keep_aside = True
            try:
                replacement.rename(calnotes)
            except OSError:
                if keep_aside:
                    aside.rename(calnotes)
                    keep_aside = False
                raise
            keep_aside = False
        except OSError as exc:
            if keep_aside:
                raise NotesSnapshotError(
                    f"Restore from {snapshot} failed. The previous sidecar "
                    f"survives at {aside}: {exc}"
                ) from exc
            raise NotesSnapshotError(f"Restore from {snapshot} failed: {exc}") from exc
        finally:
            if staging is not None and not keep_aside:
                shutil.rmtree(staging, ignore_errors=True)

    # -- dispatch --

    def _runner_path(self) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), _RUNNER_NAME)

    def _dispatch(self, plan: NotesWritePlan) -> list[dict[str, Any]]:
        if not self._calibre_debug:
            raise CalibreUnavailable(
                "calibre-debug was not found on PATH; notes-sidecar writes "
                "must run inside Calibre's own interpreter. Install Calibre "
                "or pass calibre_debug= explicitly."
            )
        # Calibre's db() takes the LIBRARY DIRECTORY, not metadata.db.
        payload = plan.to_payload(self._library_dir)
        plan_path = None
        try:
            fd, plan_path = tempfile.mkstemp(
                prefix="cquarry-notes-plan-", suffix=".json"
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            try:
                completed = subprocess.run(
                    [
                        self._calibre_debug,
                        "-e",
                        self._runner_path(),
                        "--",
                        "--plan",
                        plan_path,
                    ],
                    capture_output=True,
                    timeout=self._dispatch_timeout,
                    cwd=tempfile.gettempdir(),
                    check=False,  # the return code is the dispatch signal
                )
            except subprocess.TimeoutExpired as exc:
                raise NotesDispatchError(
                    f"calibre-debug dispatch timed out after {self._dispatch_timeout}s"
                ) from exc
            except FileNotFoundError as exc:
                raise CalibreUnavailable(
                    f"The calibre-debug executable is not usable: "
                    f"{self._calibre_debug!r}"
                ) from exc
        except OSError as exc:
            raise NotesDispatchError(f"calibre-debug dispatch failed: {exc}") from exc
        finally:
            if plan_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(plan_path)

        # Keep diagnostics readable on failure, but require valid UTF-8
        # before treating a zero exit as a successful runner response.
        errors = "replace" if completed.returncode else "strict"
        try:
            stdout = completed.stdout.decode("utf-8", errors=errors)
            stderr = completed.stderr.decode("utf-8", errors="replace")
        except UnicodeDecodeError as exc:
            raise NotesDispatchError("calibre-debug emitted invalid UTF-8") from exc

        results = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                results.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        if completed.returncode != 0:
            runner_errors = "\n".join(
                str(row["error"])
                for row in results
                if row.get("status") == "error" and "error" in row
            )
            detail = "\n".join(
                part
                for part in (
                    (runner_errors or stdout).strip()[-2000:],
                    stderr.strip()[-1000:],
                )
                if part
            )
            raise _DispatchFailure(results, completed.returncode, detail)
        return results

    # -- apply --

    def apply(self, plan: NotesWritePlan) -> ApplyResult:
        """Snapshot, dispatch, and verify one plan.

        An empty plan is an honest no-op. A dispatch failure restores the
        snapshot and raises a :class:`NotesWriteError`; a failed restore never
        replaces the dispatch error (the message records the restore
        failure instead). A verification mismatch -- including runner
        output that parsed as success but does not match the sidecar --
        raises :class:`NotesVerifyError` and keeps the snapshot for
        :meth:`restore`: the writes already landed, so auto-restoring
        could destroy newer Calibre-side data.
        """
        if not plan.ops:
            return ApplyResult(snapshot_dir=None, results=())
        if not self._calibre_debug:
            # Fail closed BEFORE the snapshot: there is nothing to
            # compensate when the delegation itself is unavailable.
            raise CalibreUnavailable(
                "calibre-debug was not found on PATH; notes-sidecar writes "
                "must run inside Calibre's own interpreter. Install Calibre "
                "or pass calibre_debug= explicitly."
            )
        gc_ops = [op for op in plan.ops if isinstance(op, GcResources)]
        if gc_ops:
            # Calibre finds orphans at dispatch time. Earlier ops in the
            # plan can unlink resources that are still referenced here.
            try:
                for resource_hash in self._resource_hashes(unreferenced_only=False):
                    self._resource_file_path(resource_hash)
                for op in gc_ops:
                    for resource_hash in op.unreferenced:
                        self._resource_file_path(resource_hash)
            except (ValueError, OSError, sqlite3.Error) as exc:
                raise NotesPlanError(f"Cannot resolve a GC resource: {exc}") from exc
        snapshot = self._make_snapshot()
        try:
            results = self._dispatch(plan)
        except NotesWriteError as dispatch_error:
            try:
                self.restore(snapshot)
            except NotesWriteError as restore_failure:
                raise NotesDispatchError(
                    f"{dispatch_error} -- ADDITIONALLY the automatic "
                    f"snapshot restore failed ({restore_failure}); the "
                    f"pre-write copy survives at {snapshot}"
                ) from restore_failure
            raise
        mismatches = self._verify(plan, results)
        if mismatches:
            raise NotesVerifyError(
                "Read-back verification found mismatches after the notes "
                "write; the snapshot is retained at "
                f"{snapshot} for NotesWriter.restore(): " + "; ".join(mismatches)
            )
        return ApplyResult(snapshot_dir=snapshot, results=tuple(results))

    def _verify(self, plan: NotesWritePlan, results: list[dict[str, Any]]) -> list[str]:
        by_index: dict[int, dict[str, Any]] = {}
        for row in results:
            index = row.get("index")
            if isinstance(index, int) and not isinstance(index, bool):
                by_index[index] = row
        mismatches: list[str] = []
        conn = _connect_notes_ro(self._db_path)
        if conn is None:
            return [
                "the notes sidecar is gone after dispatch; refusing to report success"
            ]
        try:
            for index, op in enumerate(plan.ops):
                row = by_index.get(index)
                if row is None or row.get("status") == "error":
                    mismatches.append(
                        f"op {index} ({_op_kind(op)}): no success result "
                        f"from the runner ({row!r})"
                    )
                    continue
                mismatches.extend(self._verify_op(op, row, conn, plan.ops, index))
        finally:
            conn.close()
        return mismatches

    def _verify_op(
        self,
        op: Any,
        row: dict[str, Any],
        conn: sqlite3.Connection,
        plan_ops: list[Any],
        op_index: int = 0,
    ) -> list[str]:
        if isinstance(op, RenameColname):
            # Post-all-ops state is what verification reads, so the new
            # spelling is checked as a SUPERSET of the plan-time
            # expectation: same-plan set_note creates/deletes and
            # repoint landings legitimately change the row set, NOCASE
            # makes one rename rewrite every drifted spelling of the
            # colname, and equality would flag all of those as failures
            # and recommend restoring good data. What must hold exactly
            # is the old spelling's absence -- a missed rename always
            # shows up there.
            old = conn.execute(
                "SELECT item FROM notes WHERE colname = ? COLLATE BINARY",
                (op.old,),
            ).fetchall()
            new_items = {
                int(r[0])
                for r in conn.execute(
                    "SELECT item FROM notes WHERE colname = ? COLLATE BINARY",
                    (op.new,),
                ).fetchall()
            }
            if old:
                return [f"rename {op.old!r} -> {op.new!r}: old spelling still present"]
            expected_items = set(op.item_ids) | set(op.existing_new_items)
            # Same-plan later ops legitimately remove items from the new
            # spelling (issue #242): a following set_note delete or a
            # repoint's from_item move means the item is ABSENT after
            # the whole plan, and the superset check must expect that.
            for later in plan_ops[op_index + 1 :]:
                if isinstance(later, SetNote) and later.doc == "":
                    removed = later.item
                elif isinstance(later, RepointNote):
                    removed = later.from_item
                else:
                    continue
                if later.colname.lower() == op.new.lower():
                    expected_items.discard(removed)
            if not expected_items.issubset(new_items):
                return [
                    (
                        f"rename {op.old!r} -> {op.new!r}: expected items "
                        f"{sorted(expected_items)} not all present under the "
                        f"new spelling (found {sorted(new_items)})"
                    )
                ]
            return []
        if isinstance(op, SetNote):
            has_searchable = _notes_has_searchable(conn)
            columns = "doc, searchable_text" if has_searchable else "doc"
            found = conn.execute(
                f"SELECT {columns} FROM notes WHERE colname = ? AND item = ?",
                (op.colname, op.item),
            ).fetchone()
            if op.doc == "":
                # A later same-plan repoint may legitimately LAND on this
                # item (issue #242: set runs first, repoint second), so
                # the row's absence is only expected when nothing
                # repoints onto it; the repoint branch verifies its own
                # landing either way.
                repointed_onto = any(
                    isinstance(later, RepointNote)
                    and later.colname.lower() == op.colname.lower()
                    and later.to_item == op.item
                    for later in plan_ops[op_index + 1 :]
                )
                if found is not None and not repointed_onto:
                    return [
                        (
                            f"set_note {op.colname}[{op.item}]: delete did not "
                            "remove the row"
                        )
                    ]
                return []
            if found is None:
                return [f"set_note {op.colname}[{op.item}]: note row absent"]
            if found["doc"] != op.doc:
                return [
                    (
                        f"set_note {op.colname}[{op.item}]: stored doc differs "
                        "from the dispatched doc"
                    )
                ]
            # An HTML note with no visible text (an image-only note,
            # issue #242) derives an empty searchable_text in Calibre;
            # only a note whose dispatched HTML carries plain text
            # proves the FTS derivation ran.
            if (
                has_searchable
                and strip_html(op.doc).strip()
                and not (found["searchable_text"] or "").strip()
            ):
                return [
                    (
                        f"set_note {op.colname}[{op.item}]: searchable_text is "
                        "empty (FTS derivation did not run)"
                    )
                ]
            return []
        if isinstance(op, RepointNote):
            source = conn.execute(
                "SELECT 1 FROM notes WHERE colname = ? AND item = ? LIMIT 1",
                (op.colname, op.from_item),
            ).fetchone()
            if source is not None:
                return [
                    (
                        f"repoint {op.colname}[{op.from_item} -> {op.to_item}]: "
                        "source note still present"
                    )
                ]
            if row.get("status") == "retired_source":
                return []
            target = conn.execute(
                "SELECT doc FROM notes WHERE colname = ? AND item = ?",
                (op.colname, op.to_item),
            ).fetchone()
            if target is None or target["doc"] != op.source_doc:
                return [
                    (
                        f"repoint {op.colname}[{op.from_item} -> {op.to_item}]: "
                        "target note missing or its doc is not the source's"
                    )
                ]
            return []
        if isinstance(op, GcResources):
            # Calibre deletes the resource FILE when a note is rewritten
            # without it; the GC's own job is the orphaned TABLE rows.
            # One batched query (#415): a large GC used to run one
            # SELECT per hash.
            known_rows: set[str] = set()
            if op.unreferenced:
                known_rows = {
                    row[0]
                    for row in conn.execute(
                        "SELECT hash FROM resources WHERE hash IN"
                        " (SELECT value FROM json_each(?))",
                        (json.dumps(list(op.unreferenced)),),
                    ).fetchall()
                }
            still_rows = [h for h in op.unreferenced if h in known_rows]
            try:
                still_files = [
                    h
                    for h in op.unreferenced
                    if os.path.isfile(self._resource_file_path(h))
                ]
            except (ValueError, OSError) as exc:
                return [f"gc_resources: cannot resolve a resource: {exc}"]
            if still_rows or still_files:
                return [
                    (
                        f"gc_resources: still present -- table rows: {still_rows}, "
                        f"files: {still_files}"
                    )
                ]
            return []
        return []

    def _resource_file_path(self, resource_hash: str) -> str:
        """The on-disk path for a ``algorithm:digest`` resource hash."""
        match = (
            _NOTE_RESOURCE_HASH.fullmatch(resource_hash)
            if isinstance(resource_hash, str)
            else None
        )
        if match is None:
            raise ValueError(f"Invalid Calibre note resource hash: {resource_hash!r}")
        return _note_resource_path(self._library_dir, *match.groups())


def _refuse_link(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise NotesSnapshotError(f"Linked path is not allowed: {path}")


def _validate_notes_tree(root: Path) -> None:
    def raise_walk_error(error: OSError) -> None:
        raise error

    _refuse_link(root)
    for directory, subdirs, files in root.walk(on_error=raise_walk_error):
        for name in (*subdirs, *files):
            _refuse_link(directory / name)


def _validate_notes_snapshot(root: Path) -> None:
    _validate_notes_tree(root)
    if not (root / "notes.db").is_file():
        raise NotesSnapshotError(f"Not a notes snapshot. Missing notes.db: {root}")


class _DispatchFailure(NotesDispatchError):
    """Internal: carries the runner's partial results across the restore."""

    def __init__(self, results: list[dict[str, Any]], returncode: int, detail: str):
        self.results = results
        self.returncode = returncode
        self.detail = detail
        tail = detail or "no output"
        super().__init__(
            f"calibre-debug runner exited {returncode}; snapshot restored. "
            f"Runner output tail: {tail}"
        )


def _op_kind(op: Any) -> str:
    if isinstance(op, RenameColname):
        return "rename_colname"
    if isinstance(op, SetNote):
        return "set_note"
    if isinstance(op, RepointNote):
        return "repoint_note"
    return "gc_resources"
