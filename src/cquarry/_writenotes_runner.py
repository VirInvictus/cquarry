"""calibre-debug runner for cquarry.writenotes dispatch (issue #157).

Executed INSIDE Calibre's interpreter as::

    calibre-debug -e <this file> -- --plan <plan.json>

cquarry never imports this module: it exists so the notes ops run through
Calibre's own notes machinery (the compiled ``calibre`` FTS tokenizer,
searchable-text derivation, resource diffing, graveyard retirement), which
no stdlib writer can reproduce. One JSON result line per op on stdout;
nonzero exit on the first failing op. The cquarry side snapshots the whole
``.calnotes/`` tree before dispatch and restores it when this script exits
nonzero -- that restore is the transaction boundary across the foreign
process.

Verified against Calibre 9.21: ``Notes.rename_note`` is a silent no-op
when the target item already holds a note, so the repoint op checks
occupancy itself and retires the orphan source through ``retire_entry``
instead of ever merging into a live note.
"""

import json
import sys


def _load_plan(path):
    with open(path, encoding="utf-8") as handle:
        plan = json.load(handle)
    if not isinstance(plan, dict):
        raise TypeError("Plan is not a JSON object")
    if plan.get("version") != 1:
        raise ValueError(f"Unsupported plan schema: {plan.get('version')!r}")
    if not isinstance(plan.get("ops"), list):
        raise TypeError("Plan carries no ops list")
    if not plan.get("library_path"):
        raise ValueError("Plan carries no library_path")
    return plan


def _op_rename_colname(ctx, op):
    # One UPDATE plus the backup-dir move, Calibre's own rename_field.
    ctx["notes"].rename_field(ctx["conn"], op["from"], op["to"])
    return {}


def _op_set_note(ctx, op):
    # The public Cache write: resolves the item's display value through
    # Calibre's field metadata, derives searchable_text, and (empty doc)
    # deletes plus retires. -1 means deleted. A doc UPDATE must carry
    # the note's existing resource hashes explicitly: with the default
    # (), Calibre treats "not passed" as "removed" -- it drops the
    # notes_resources_link rows AND hard-deletes the resource files
    # (verified against the 9.21 source), which would silently destroy
    # attachments on every rewrite. Deletes pass nothing: the links go
    # with the note.
    conn = ctx["conn"]
    colname = op["colname"]
    item = int(op["item"])
    doc = op["doc"]
    if doc == "":
        if op.get("orphan"):
            # A stored orphan has no display value for Calibre's
            # entity-resolving delete path (the resolver raises KeyError
            # and the dispatch exits 3); retire it directly, exactly like
            # the repoint path's orphan cleanup (issue #206).
            _retire_orphan(conn, ctx["notes"], colname, item)
            return {"note_id": -1, "deleted": True}
        note_id = ctx["cache"].set_notes_for(colname, item, doc)
        return {"note_id": note_id, "deleted": note_id == -1}
    existing = [
        r[0]
        for r in conn.execute(
            "SELECT l.resource FROM notes_db.notes_resources_link l "
            "JOIN notes_db.notes n ON n.id = l.note "
            "WHERE n.colname = ? AND n.item = ?",
            (colname, item),
        ).fetchall()
    ]
    note_id = ctx["cache"].set_notes_for(colname, item, doc, resource_hashes=existing)
    return {"note_id": note_id, "deleted": False, "resources_kept": len(existing)}


def _op_repoint_note(ctx, op):
    field = op["colname"]
    old_item = int(op["from_item"])
    new_item = int(op["to_item"])
    conn, notes = ctx["conn"], ctx["notes"]
    occupied = conn.execute(
        "SELECT 1 FROM notes_db.notes WHERE colname = ? AND item = ? LIMIT 1",
        (field, new_item),
    ).fetchone()
    if occupied is not None:
        # Conservative skip: retire the orphan source (graveyard keeps it
        # recoverable) rather than merging into the target's live note.
        _retire_orphan(conn, notes, field, old_item)
        return {"status": "retired_source"}
    # rename_note COPIES the note (doc and resource links) onto the
    # target; the source row stays behind (verified against 9.21), so
    # the re-point completes by retiring the source -- the design's
    # "copy doc and resources, retire the source".
    notes.rename_note(conn, field, old_item, new_item, op["item_value"])
    _retire_orphan(conn, notes, field, old_item)
    return {"status": "renamed"}


def _retire_orphan(conn, notes, field, old_item):
    # The public delete path (set_notes_for with an empty doc) resolves
    # the item's display value through the field-id map first, and a
    # fresh session has no entry for an orphaned entity (verified
    # against 9.21: KeyError). The retire is two halves -- the graveyard
    # file move (retire_entry) and the live-row DELETE, which fires the
    # notes FTS triggers that only exist inside Calibre (the whole
    # reason this tier delegates).
    note_row = conn.execute(
        "SELECT id FROM notes_db.notes WHERE colname = ? AND item = ? LIMIT 1",
        (field, old_item),
    ).fetchone()
    if note_row is None:
        return
    # retire_entry's resources parameter unpacks (hash, name) pairs
    # (connect.py add_retired_metadata); bare hash strings raise
    # ValueError inside Calibre the moment a backup file exists.
    linked = [
        (r[0], r[1])
        for r in conn.execute(
            "SELECT l.resource, r.name FROM notes_db.notes_resources_link l "
            "JOIN notes_db.resources r ON r.hash = l.resource "
            "JOIN notes_db.notes n ON n.id = l.note "
            "WHERE n.colname = ? AND n.item = ?",
            (field, old_item),
        ).fetchall()
    ]
    notes.retire_entry(field, old_item, "", linked, note_row[0])
    conn.execute(
        "DELETE FROM notes_db.notes WHERE colname = ? AND item = ?",
        (field, old_item),
    )


def _op_gc_resources(ctx, op):
    ctx["notes"].remove_unreferenced_resources(ctx["conn"])
    return {}


_HANDLERS = {
    "rename_colname": _op_rename_colname,
    "set_note": _op_set_note,
    "repoint_note": _op_repoint_note,
    "gc_resources": _op_gc_resources,
}


def main():
    args = sys.argv[1:]
    plan_path = None
    index = 0
    while index < len(args):
        if args[index] == "--plan" and index + 1 < len(args):
            plan_path = args[index + 1]
            index += 2
        else:
            print(f"Unknown runner argument: {args[index]!r}", file=sys.stderr)
            sys.exit(2)
    if plan_path is None:
        print(
            "Usage: calibre-debug -e runner.py -- --plan <plan.json>", file=sys.stderr
        )
        sys.exit(2)
    try:
        plan = _load_plan(plan_path)
    except (OSError, TypeError, ValueError) as exc:
        print(f"Bad plan: {exc}", file=sys.stderr)
        sys.exit(2)

    # Imports ride inside main(): this module is executed as a script and
    # nothing outside Calibre's interpreter can satisfy them.
    from calibre.library import db as _calibre_db

    database = _calibre_db(plan["library_path"])
    cache = database.new_api
    backend = cache.backend
    ctx = {
        "cache": cache,
        "backend": backend,
        "conn": backend.conn,
        "notes": backend.notes,
    }
    for index, op in enumerate(plan["ops"]):
        handler = _HANDLERS.get(op.get("kind"))
        if handler is None:
            print(
                json.dumps(
                    {
                        "index": index,
                        "kind": op.get("kind"),
                        "status": "error",
                        "error": f"Unknown op kind: {op.get('kind')!r}",
                    }
                ),
                flush=True,
            )
            sys.exit(3)
        try:
            detail = handler(ctx, op)
            # The notes writes are only durable once the backend's open
            # transaction commits; renames leave one open (verified
            # against 9.21) and an interpreter exit rolls it back --
            # the copy landing while the retire vanished was exactly
            # that split. The snapshot-restore path still covers any
            # failure below.
            if ctx["conn"].in_transaction:
                ctx["conn"].execute("COMMIT")
            print(
                json.dumps(
                    {"index": index, "kind": op["kind"], "status": "ok", **detail}
                ),
                flush=True,
            )
        except Exception as exc:  # the boundary reports every failure honestly
            print(
                json.dumps(
                    {
                        "index": index,
                        "kind": op["kind"],
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                ),
                flush=True,
            )
            sys.exit(3)


# Executed by calibre-debug -e, which runs the script with
# __name__ == "__main__" (calibre debug.py run_script); a stdlib-side
# accidental import of this module stays inert instead of exiting the
# importer. cquarry never imports it either way.
if __name__ == "__main__":
    main()
