"""Reading-state snapshots bound to one format's exact bytes (issue #301).

A snapshot records what reading state exists for one book format --
annotations, bookmarks, last-read positions, viewer storage, pending
annotation writes -- scoped to the book UUID and the format file's SHA-256.
By default it carries presence, counts and coverage only. Pass
``include_payload=True`` for the local full export with anchors, users and
recorded payloads; the digest covers whichever content was captured.

Nothing here reads quote text into a summary, writes anything, or gates
:meth:`WritableCalibreDB.replace_format_file`. ``diff_reading_state``
grades a caller-supplied old-to-new anchor mapping (Bindery's job) and says
when a replacement must hold, but the hold is a verdict, never a lock.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

from cquarry._internal import canonical_json

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "LiveAnchor",
    "ReadingStateDiff",
    "ReadingStateSnapshot",
    "ReplacementImpact",
    "SourceCoverage",
    "diff_reading_state",
    "format_replacement_impact",
    "snapshot_digest",
    "snapshot_reading_state",
]

SourceStatus = Literal["available", "table_missing", "unreadable"]
ImpactLevel = Literal["none", "recorded_state", "live_positions", "unknown"]

# annot_data keys that may carry a position, checked for anchor kinds this
# module does not model specifically (issue #301: unknown types stay
# present, not uninterpreted).
_CFI_KEYS = ("start_cfi", "end_cfi", "pos", "cfi")


@dataclass(frozen=True)
class SourceCoverage:
    """What is known about one backing table for the scoped book format.

    ``count`` is meaningful only when ``status`` is ``"available"``. A
    missing table is schema degradation recorded as such, never an empty
    answer (#285).
    """

    source: str
    status: SourceStatus
    count: int
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """Return the coverage as JSON-compatible data."""
        return asdict(self)


@dataclass(frozen=True)
class LiveAnchor:
    """One stored anchor a format replacement must account for.

    ``kind`` is ``"highlight"``, ``"bookmark"``, ``"last_read"``, or the
    raw ``annot_type`` for kinds this module does not model. ``cfis`` holds
    every CFI the anchor carries, in record order. ``identity`` is the
    ``annot_id``, or ``"user/device"`` for a last-read row.
    """

    kind: str
    cfis: tuple[str, ...]
    identity: str
    live: bool

    def to_dict(self) -> dict[str, Any]:
        """Return the anchor as JSON-compatible data."""
        return asdict(self)


@dataclass(frozen=True)
class ReadingStateSnapshot:
    """Reading state for one book format, tied to the bytes on disk.

    ``anchors``, ``annotations_payload`` and ``last_read_payload`` are None
    unless the snapshot was taken with ``include_payload=True``. ``counts``
    is always present, mode-invariant, and never contains text.
    """

    book_id: int
    book_uuid: str
    format: str
    format_digest: str | None
    format_state: Literal["verified", "absent", "unreadable"]
    sources: tuple[SourceCoverage, ...]
    annotations_split: tuple[int, int]
    annotations_kinds: tuple[tuple[str, int], ...]
    anchors: tuple[LiveAnchor, ...] | None
    annotations_payload: tuple[dict[str, Any], ...] | None
    last_read_payload: tuple[dict[str, Any], ...] | None

    @property
    def annotations_dirty(self) -> bool:
        """Whether pending annotation writes exist for the book.

        Book-scoped by schema: the ``annotations_dirtied`` table has no
        format column, so a pending queue dirtied by any format shows here.
        """
        for source in self.sources:
            if source.source == "annotations_dirtied":
                return source.status == "available" and source.count > 0
        return False

    @property
    def counts(self) -> dict[str, int]:
        """Row counts per source and kind, including the zeros."""
        out = {
            "annotations": 0,
            "annotations_live": self.annotations_split[0],
            "annotations_tombstoned": self.annotations_split[1],
            "bookmarks": 0,
            "highlights": 0,
            "last_read": 0,
            "book_storage": 0,
            "annotations_dirty": 0,
        }
        for kind, count in self.annotations_kinds:
            if kind in ("bookmark", "highlight"):
                out[kind + "s"] = count
        for source in self.sources:
            if source.status != "available":
                continue
            if source.source == "annotations":
                out["annotations"] = source.count
            elif source.source == "last_read_positions":
                out["last_read"] = source.count
            elif source.source == "book_storage":
                out["book_storage"] = source.count
            elif source.source == "annotations_dirtied":
                out["annotations_dirty"] = source.count
        return out

    def to_dict(self) -> dict[str, Any]:
        """Return the snapshot as JSON-compatible data."""
        return {
            **asdict(self),
            "annotations_dirty": self.annotations_dirty,
            "counts": self.counts,
            "sources": [source.to_dict() for source in self.sources],
            "anchors": (
                [anchor.to_dict() for anchor in self.anchors]
                if self.anchors is not None
                else None
            ),
        }


@dataclass(frozen=True)
class ReplacementImpact:
    """The cheap verdict a caller checks before replacing a format.

    ``"live_positions"`` means the format carries last-read rows or live
    anchors with CFIs: replacing the bytes can orphan them.
    ``"recorded_state"`` means rows exist but none carries a live CFI
    anchor. ``"unknown"`` means a source table could not be read, so the
    presence of state cannot be answered; treat it as needing review,
    never as ``"none"`` (#285). ``sources`` carries the coverage behind
    the verdict. Structural changes must hold when known live positions
    are unmappable unless separately approved, or install the new bytes as
    a new copy (#301).
    """

    book_id: int
    book_uuid: str
    format: str
    format_digest: str | None
    impact: ImpactLevel
    counts: dict[str, int]
    sources: tuple[SourceCoverage, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the impact as JSON-compatible data."""
        return {
            **asdict(self),
            "sources": [source.to_dict() for source in self.sources],
        }


@dataclass(frozen=True)
class ReadingStateDiff:
    """How a caller-supplied anchor map grades against two snapshots.

    ``verdict`` is ``"unchanged"`` when the bytes are identical,
    ``"applicable"`` when every live old anchor is mapped, ``"hold_required"``
    when any live anchor is unmappable (``None`` in the map) or unassessed
    (absent from the map). Last-read CFIs count as live positions. A hold is
    a verdict for the caller's approval workflow, never a lock (#301).
    ``mapped``, ``unmappable``, ``unassessed`` and ``orphans`` count CFIs,
    not anchors: one highlight with a start and an end is two. ``orphans``
    are live new CFIs no mapped target covers; reported, never a hold by
    themselves.
    """

    verdict: Literal["unchanged", "applicable", "hold_required"]
    mapped: int
    unmappable: int
    unassessed: int
    orphans: int
    holds: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the diff as JSON-compatible data."""
        return asdict(self)


def _table_exists(db: CalibreDB, table: str) -> bool:
    row = db.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _cover(
    db: CalibreDB, source: str, sql: str, params: tuple[Any, ...]
) -> SourceCoverage:
    if not _table_exists(db, source):
        return SourceCoverage(source, "table_missing", 0, "the table does not exist")
    try:
        count = int(db.conn.execute(sql, params).fetchone()[0])
    except sqlite3.DatabaseError as error:
        return SourceCoverage(source, "unreadable", 0, type(error).__name__)
    return SourceCoverage(source, "available", count, "")


def _anchor_cfis(kind: str, data: Any) -> tuple[str, ...]:
    if not isinstance(data, dict):
        return ()
    if kind == "highlight":
        return tuple(
            data[key]
            for key in ("start_cfi", "end_cfi")
            if isinstance(data.get(key), str) and data[key]
        )
    if kind == "bookmark":
        pos = data.get("pos")
        return (pos,) if isinstance(pos, str) and pos else ()
    return tuple(
        data[key] for key in _CFI_KEYS if isinstance(data.get(key), str) and data[key]
    )


def _live(data: Any) -> bool:
    return not (isinstance(data, dict) and data.get("removed"))


def _read_state(
    db: CalibreDB, book_id: int, fmt: str
) -> tuple[
    tuple[LiveAnchor, ...],
    tuple[int, int],
    tuple[tuple[str, int], ...],
    tuple[dict[str, Any], ...],
    tuple[dict[str, Any], ...],
]:
    annotations: list[dict[str, Any]] = []
    anchors: list[LiveAnchor] = []
    kinds: dict[str, int] = {}
    live = tombstoned = 0
    # A busy or foreign-erroring source degrades to zero rows here; the
    # coverage probes in snapshot_reading_state record the source as
    # unreadable, so the snapshot reports instead of crashing (#360).
    try:
        annotation_rows = db.get_annotations(book_id)
    except sqlite3.OperationalError:
        annotation_rows = []
    for row in annotation_rows:
        if (row.get("format") or "").upper() != fmt:
            continue
        annotations.append(row)
        kind = row.get("annot_type") or "unknown"
        kinds[kind] = kinds.get(kind, 0) + 1
        data = row.get("annot_data")
        if _live(data):
            live += 1
        else:
            tombstoned += 1
        anchors.append(
            LiveAnchor(
                kind=kind,
                cfis=_anchor_cfis(kind, data),
                identity=row.get("annot_id") or "",
                live=_live(data),
            )
        )
    try:
        position_rows = db.get_last_read_positions(book_id)
    except sqlite3.OperationalError:
        position_rows = []
    last_read = [
        row for row in position_rows if (row.get("format") or "").upper() == fmt
    ]
    for row in last_read:
        cfi = row.get("cfi")
        anchors.append(
            LiveAnchor(
                kind="last_read",
                cfis=(cfi,) if isinstance(cfi, str) and cfi else (),
                identity=f"{row.get('user')}/{row.get('device')}",
                live=True,
            )
        )
    split = (live, tombstoned)
    ordered_kinds = tuple(sorted(kinds.items()))
    return tuple(anchors), split, ordered_kinds, tuple(annotations), tuple(last_read)


def snapshot_reading_state(
    db: CalibreDB,
    book_id: int,
    fmt: str,
    *,
    include_payload: bool = False,
) -> ReadingStateSnapshot:
    """Snapshot one book format's reading state against the current bytes.

    The format must be catalogued; an unknown book or format raises
    ``ValueError`` with the available names. ``format_digest`` is the file's
    SHA-256, or None with ``format_state`` explaining why. Summary mode
    retains no payloads; ``include_payload=True`` adds anchors, annotation
    rows and last-read rows (the local full export for reviewed
    verification). A missing or unreadable source table is recorded in
    ``sources``, never swallowed into an empty answer (#301, #285).
    """
    if isinstance(book_id, bool) or not isinstance(book_id, int):
        raise TypeError("book_id must be an integer")
    book = db.get_book(book_id)
    if book is None:
        raise ValueError(f"no book with id {book_id}")
    names = {f.strip().upper() for f in book["formats"]} - {""}
    fmt_u = (fmt or "").strip().upper()
    if not fmt_u:
        raise ValueError("fmt must name a format")
    if fmt_u not in names:
        raise ValueError(
            f"unknown format {fmt!r}; available: {', '.join(sorted(names))}"
        )
    try:
        digest = db.format_hash(book_id, fmt_u)
        format_state = "verified"
    except FileNotFoundError:
        digest, format_state = None, "absent"
    except OSError:
        digest, format_state = None, "unreadable"
    except ValueError:
        # A linked format path is not a readable regular file (the same
        # containment guard the write path applies) (#360).
        digest, format_state = None, "unreadable"

    sources = (
        _cover(
            db,
            "annotations",
            "SELECT COUNT(*) FROM annotations WHERE book = ? AND UPPER(format) = ?",
            (book_id, fmt_u),
        ),
        _cover(
            db,
            "last_read_positions",
            "SELECT COUNT(*) FROM last_read_positions"
            " WHERE book = ? AND UPPER(format) = ?",
            (book_id, fmt_u),
        ),
        _cover(
            db,
            "book_storage",
            "SELECT COUNT(*) FROM book_storage WHERE book = ? AND UPPER(format) = ?",
            (book_id, fmt_u),
        ),
        _cover(
            db,
            "annotations_dirtied",
            "SELECT COUNT(*) FROM annotations_dirtied WHERE book = ?",
            (book_id,),
        ),
    )

    anchors, split, kinds, payload, last_read = _read_state(db, book_id, fmt_u)
    # Coherence: a source the count probe can read but the row reader
    # cannot (a partial schema, a degraded reader) is effectively
    # unreadable -- "available with zero rows read" would report presence
    # the snapshot never observed (#360).
    for index, read_count in ((0, len(payload)), (1, len(last_read))):
        source = sources[index]
        if source.status == "available" and source.count > 0 and read_count == 0:
            sources = (
                *sources[:index],
                SourceCoverage(
                    source.source,
                    "unreadable",
                    0,
                    "schema mismatch: the count probe saw rows the reader cannot",
                ),
                *sources[index + 1 :],
            )
    if not include_payload:
        anchors = payload = last_read = None
    return ReadingStateSnapshot(
        book_id=book_id,
        book_uuid=book["uuid"] or "",
        format=fmt_u,
        format_digest=digest,
        format_state=format_state,
        sources=sources,
        annotations_split=split,
        annotations_kinds=kinds,
        anchors=anchors,
        annotations_payload=payload,
        last_read_payload=last_read,
    )


def snapshot_digest(snapshot: ReadingStateSnapshot) -> str:
    """A deterministic SHA-256 over exactly what the snapshot captured.

    Same content, same digest, regardless of dict ordering. A digest covers
    the captured content only: a summary snapshot does not commit to
    payload it never retained.
    """
    body = canonical_json(snapshot.to_dict())
    try:
        encoded = body.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("reading state is not encodable as UTF-8") from error
    return hashlib.sha256(encoded).hexdigest()


def diff_reading_state(
    old: ReadingStateSnapshot,
    new: ReadingStateSnapshot,
    mapping: Mapping[str, str | None],
) -> ReadingStateDiff:
    """Grade an old-to-new anchor map against before/after snapshots.

    ``mapping`` keys are the old CFIs: the value is the new CFI, or None
    for a known-unmappable anchor. A CFI absent from the map is
    unassessed. Any unmappable or unassessed live old anchor -- last-read
    positions included -- makes the verdict ``"hold_required"`` (#301).
    Both snapshots must carry payloads; otherwise ``ValueError`` is raised.
    Pure classification of the snapshots and the map: no library reads.
    """
    if old.anchors is None or new.anchors is None:
        raise ValueError("both snapshots must carry payloads (include_payload=True)")
    if old.format != new.format or old.book_uuid != new.book_uuid:
        raise ValueError("snapshots must cover the same book UUID and format")
    # Identity must be provable: two snapshots with empty UUIDs could be
    # two different books, and a diff across them would grade anchors
    # that were never the same reading state (#360).
    if not old.book_uuid or not new.book_uuid:
        raise ValueError("both snapshots must carry a non-empty book UUID")
    # A malformed map entry is a caller bug: refuse before any
    # classification, the fast paths included (#360).
    for key, value in mapping.items():
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(
                f"mapping values must be new CFIs or None, got {value!r} for {key!r}"
            )
    # A source either side could not read means an anchor set is not
    # trustworthy; and coverage that regressed (rows the old side saw
    # that the new side can no longer read at all) means the diff would
    # grade against an incomplete picture (#360).
    old_sources = {source.source: source for source in old.sources or ()}
    new_sources = {source.source: source for source in new.sources or ()}
    holds_early: list[str] = []
    for name, source in old_sources.items():
        if source.status == "unreadable":
            holds_early.append(f"unreadable source: {name}")
        elif (
            source.status == "available"
            and source.count > 0
            and name in new_sources
            and new_sources[name].status != "available"
        ):
            holds_early.append(
                f"source coverage regressed: {name} was readable, now "
                f"{new_sources[name].status}"
            )
    for name, source in new_sources.items():
        if source.status == "unreadable":
            holds_early.append(f"unreadable source: {name}")
    if (
        not holds_early
        and old.format_digest
        and new.format_digest
        and old.format_digest == new.format_digest
    ):
        return ReadingStateDiff("unchanged", 0, 0, 0, 0, ())
    mapped = unmappable = unassessed = 0
    holds: list[str] = list(holds_early)
    targets: set[str] = set()
    for anchor in old.anchors:
        if not anchor.live:
            continue
        for cfi in anchor.cfis:
            if cfi not in mapping:
                unassessed += 1
                holds.append(f"unassessed: {anchor.identity} {cfi}")
            elif mapping[cfi] is None:
                unmappable += 1
                holds.append(f"unmappable: {anchor.identity} {cfi}")
            else:
                mapped += 1
                targets.add(mapping[cfi])
    orphans = 0
    for anchor in new.anchors:
        if not anchor.live:
            continue
        for cfi in anchor.cfis:
            if cfi not in targets:
                orphans += 1
    verdict = "hold_required" if holds else "applicable"
    return ReadingStateDiff(
        verdict, mapped, unmappable, unassessed, orphans, tuple(holds)
    )


def format_replacement_impact(
    db: CalibreDB,
    book_id: int,
    fmt: str,
) -> ReplacementImpact:
    """Assess what a format replacement would touch, before doing it.

    ``"none"`` means no recorded reading state for this format.
    ``"recorded_state"`` means rows exist but none carries a live CFI
    anchor. ``"live_positions"`` means last-read rows or live anchors with
    CFIs exist and replacement can orphan them. ``"unknown"`` means a
    source table could not be read, so presence cannot be answered (#301,
    #285).
    """
    snapshot = snapshot_reading_state(db, book_id, fmt, include_payload=True)
    counts = snapshot.counts
    live_positions = counts["last_read"] > 0 or any(
        anchor.live and anchor.cfis for anchor in snapshot.anchors or ()
    )
    impact: ImpactLevel = "none"
    if any(source.status == "unreadable" for source in snapshot.sources):
        impact = "unknown"
    elif live_positions:
        impact = "live_positions"
    elif any(
        source.status == "available" and source.count for source in snapshot.sources
    ):
        impact = "recorded_state"
    return ReplacementImpact(
        book_id=snapshot.book_id,
        book_uuid=snapshot.book_uuid,
        format=snapshot.format,
        format_digest=snapshot.format_digest,
        impact=impact,
        counts=counts,
        sources=snapshot.sources,
    )
