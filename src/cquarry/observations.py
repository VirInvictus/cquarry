"""Canonical annotation observations for stable cross-reader evidence (#310).

Calibre's own annotation reads answer with local numeric IDs and Calibre-v1
shapes; that parity is deliberate and stays. This module adds a read-only,
additive observation schema for evidence and review history: every
observation is keyed by native annotation id plus its full scope (library
UUID, book UUID, representation digest, reader scope), carries the observed
locator, kind, and style, keeps the captured excerpt distinct from the
authored note, and records timestamps only as far as they are known.

Comparison keys on identity, never on text: a duplicate quote is not the
same annotation, divergent notes stay separate, and absence from a partial
snapshot is never reported as a deletion. A locator change between
snapshots is a reanchor candidate only; proving one takes a verified
old-to-new map (:mod:`cquarry.locators`, Bindery's job).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from cquarry._internal import canonical_json
from cquarry.reading_state import SourceCoverage, _cover

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "AnnotationObservation",
    "CapturedExcerpt",
    "ObservationChange",
    "ObservationDiff",
    "ObservationIdentity",
    "ObservationSet",
    "compare_observations",
    "observe_annotations",
    "to_web_annotation",
]

_MAX_TEXT = 20000
_MOTIVATIONS = {"highlight": "highlighting", "bookmark": "bookmarking"}


@dataclass(frozen=True)
class ObservationIdentity:
    """The full scope of one native annotation (issue #310).

    ``native_id`` is Calibre's ``annot_id``. The same native id under a
    different reader scope is a different observation; the local numeric
    row id is recorded as an alias, never as identity.
    """

    book_uuid: str
    format: str
    representation_digest: str | None
    user_type: str | None
    user: str | None
    native_id: str
    row_id: int | None = None

    @property
    def key(self) -> tuple[Any, ...]:
        """The comparison key: native id plus scope, bytes excluded.

        The representation digest is recorded on every observation but is
        not identity: one annotation survives an edition change and its
        digest change is reported separately (#310).
        """
        return (
            self.book_uuid,
            self.format,
            self.user_type,
            self.user,
            self.native_id,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the identity as JSON-compatible data."""
        return asdict(self)


@dataclass(frozen=True)
class CapturedExcerpt:
    """The captured quote, distinct from the authored note.

    ``witness_digest`` is the SHA-256 of the text's UTF-8 encoding: the
    exact bytes stay provable even when this module never shows the text
    (privacy default).
    """

    text: str
    witness_digest: str
    start_cfi: str | None = None
    end_cfi: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the excerpt as JSON-compatible data."""
        return asdict(self)


@dataclass(frozen=True)
class AnnotationObservation:
    """One native annotation observed through cquarry's read surface.

    ``note`` is the authored commentary, ``excerpt`` the captured quote;
    they never merge, and neither appears without ``include_text=True``.
    ``locator`` holds the recorded CFIs. ``created`` is the timestamp as
    recorded (ISO when the row carries an epoch, the raw text otherwise),
    None when unknown; Calibre records no annotation modification time, so
    there is deliberately no ``modified``. Fields this schema does not
    model ride in ``unknown_fields`` verbatim.
    """

    identity: ObservationIdentity
    kind: str
    locator: tuple[str, ...]
    style: dict[str, str] | None
    note: str | None
    excerpt: CapturedExcerpt | None
    created: str | None
    tombstone: bool
    unknown_fields: tuple[tuple[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the observation as JSON-compatible data."""
        return {
            **asdict(self),
            "identity": self.identity.to_dict(),
            "excerpt": self.excerpt.to_dict() if self.excerpt else None,
            "unknown_fields": [list(pair) for pair in self.unknown_fields],
        }


@dataclass(frozen=True)
class ObservationSet:
    """One snapshot of the annotation surface, with its own evidence.

    ``complete`` is True only when every source answered and no text was
    dropped for size; absence means deletion only on two complete sets.
    ``observed_at`` is the capture time in UTC ISO format.
    """

    observed_at: str
    coverage: tuple[SourceCoverage, ...]
    observations: tuple[AnnotationObservation, ...]
    text_truncated: int
    scope: tuple[int, ...]
    # The capture's own shape, recorded since #385: comparison needs to
    # know the filters and text mode, not infer them from what happened
    # to be captured (a user-filtered after set is a partial view, and a
    # cleared last note must not read as a capture-mode change).
    include_text: bool = False
    user_type: str | None = None
    user: str | None = None

    @property
    def complete(self) -> bool:
        """Whether every source answered and nothing was dropped."""
        return all(s.status == "available" for s in self.coverage) and (
            self.text_truncated == 0
        )

    def digest(self) -> str:
        """A deterministic SHA-256 over exactly what was observed."""
        body = canonical_json(
            {
                "observed_at": self.observed_at,
                "coverage": [s.to_dict() for s in self.coverage],
                "text_truncated": self.text_truncated,
                "scope": list(self.scope),
                "include_text": self.include_text,
                "user_type": self.user_type,
                "user": self.user,
                "observations": [o.to_dict() for o in self.observations],
            },
        )
        try:
            return hashlib.sha256(body.encode("utf-8")).hexdigest()
        except UnicodeEncodeError as error:
            # Stored text should be clean UTF-8; a lone surrogate in a
            # stored annotation surfaces here as the contract error, not
            # a raw codec traceback (#385's rule, #413's missed sites).
            raise ValueError(
                f"the observed annotations are not encodable as UTF-8: {error}"
            ) from error

    def to_dict(self) -> dict[str, Any]:
        """Return the set as JSON-compatible data."""
        return {
            "observed_at": self.observed_at,
            "coverage": [s.to_dict() for s in self.coverage],
            "observations": [o.to_dict() for o in self.observations],
            "text_truncated": self.text_truncated,
            "scope": list(self.scope),
            "include_text": self.include_text,
            "user_type": self.user_type,
            "user": self.user,
            "complete": self.complete,
            "digest": self.digest(),
        }


@dataclass(frozen=True)
class ObservationChange:
    """What changed for one identity between two snapshots."""

    key: tuple[Any, ...]
    kinds: tuple[str, ...]
    before: AnnotationObservation
    after: AnnotationObservation


@dataclass(frozen=True)
class ObservationDiff:
    """The comparison of two observation sets.

    ``removed_partial`` holds identities present before and absent after
    where the after set is incomplete: absence there is not deletion
    (#310). ``digest_changed`` attributes each representation-digest
    change to its identity key; the record survives, but it now describes
    different bytes. ``excerpt`` is a change kind only between snapshots
    that carry text.
    """

    added: tuple[AnnotationObservation, ...]
    removed: tuple[AnnotationObservation, ...]
    removed_partial: tuple[AnnotationObservation, ...]
    changed: tuple[ObservationChange, ...]
    digest_changed: tuple[tuple[tuple[Any, ...], str | None, str | None], ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the diff as JSON-compatible data."""
        return {
            "added": [o.to_dict() for o in self.added],
            "removed": [o.to_dict() for o in self.removed],
            "removed_partial": [o.to_dict() for o in self.removed_partial],
            "changed": [
                {
                    "key": list(change.key),
                    "kinds": list(change.kinds),
                    "before": change.before.to_dict(),
                    "after": change.after.to_dict(),
                }
                for change in self.changed
            ],
            "digest_changed": [
                [list(key), old, new] for key, old, new in self.digest_changed
            ],
        }


# Fields this schema models. Everything else in annot_data rides
# verbatim in unknown_fields (opaque in the privacy default), so nothing
# a reader recorded is silently dropped.
_KNOWN_FIELDS = {
    "type",
    "highlighted_text",
    "notes",
    "start_cfi",
    "end_cfi",
    "style",
    "pos",
    "removed",
}


def _witness(text: str) -> str:
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    except UnicodeEncodeError as error:
        # Stored text should be clean UTF-8; a lone surrogate surfaces
        # as the contract error, not a raw codec traceback (#413).
        raise ValueError(
            f"annotation text is not encodable as UTF-8: {error}"
        ) from error


def _locator_cfis(kind: str, data: dict[str, Any]) -> tuple[str, ...]:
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
        data[key]
        for key in ("start_cfi", "end_cfi", "pos", "cfi")
        if isinstance(data.get(key), str) and data[key]
    )


def _created(row: dict[str, Any]) -> str | None:
    raw = row.get("timestamp")
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(raw, tz=UTC).isoformat()
        except OverflowError, OSError, ValueError:
            # A corrupt epoch is recorded as the text it is, never a crash.
            return str(raw)
    return str(raw)


def _unknown_value(value: Any, include_text: bool) -> str:
    """Serialize an unknown payload field without leaking text by default."""
    rendered = json.dumps(value, sort_keys=True, ensure_ascii=False)
    if include_text:
        return rendered
    return f"<opaque: {len(rendered)} chars>"


def _annotation_kind(row: dict[str, Any]) -> str:
    """The one kind resolution the observation and the truncation count
    share: an empty ``"type"`` string falls through like a missing one,
    so a truncated highlight is counted exactly when it is captured
    (#384/#385 -- the divergent resolution left text_truncated at 0
    while _observation truncated the text)."""
    data = row.get("annot_data")
    kind = data.get("type") if isinstance(data, dict) else None
    kind = kind or row.get("annot_type") or "unknown"
    return kind if isinstance(kind, str) else str(kind)


def _observation(
    row: dict[str, Any],
    uuids: dict[int, str],
    digests: dict[tuple[int, str], str | None],
    include_text: bool,
) -> AnnotationObservation | None:
    book = row.get("book")
    fmt = (row.get("format") or "").upper()
    data = row.get("annot_data")
    if not isinstance(data, dict):
        # Malformed payloads stay observed: the record survives with the
        # raw text preserved as an unknown field, not silently dropped.
        data = {}
        raw = str(row.get("annot_data"))
        unknown = (("annot_data", _unknown_value(raw, include_text)),)
    else:
        unknown = tuple(
            (key, _unknown_value(value, include_text))
            for key, value in sorted(data.items())
            if key not in _KNOWN_FIELDS
        )
    kind = _annotation_kind(row)
    style = data.get("style")
    if not isinstance(style, dict):
        style = None
    # Notes are authored text: payload, not metadata. The privacy
    # default carries none of it (issue #310).
    note = data.get("notes") if include_text else None
    note = note if isinstance(note, str) else None
    if note and len(note) > _MAX_TEXT:
        # Bounded like the excerpt: a canonical record never carries an
        # unbounded field (#362; quotes were already bounded). The loop
        # counts the drop into the set's text_truncated coverage.
        note = note[:_MAX_TEXT]
    if note is not None:
        _witness(note)
    excerpt: CapturedExcerpt | None = None
    if include_text:
        text = data.get("highlighted_text") if kind == "highlight" else None
        if isinstance(text, str) and text:
            stored = text[:_MAX_TEXT]
            excerpt = CapturedExcerpt(
                text=stored,
                witness_digest=_witness(stored),
                start_cfi=(
                    data.get("start_cfi")
                    if isinstance(data.get("start_cfi"), str)
                    else None
                ),
                end_cfi=(
                    data.get("end_cfi")
                    if isinstance(data.get("end_cfi"), str)
                    else None
                ),
            )
    return AnnotationObservation(
        identity=ObservationIdentity(
            book_uuid=uuids.get(book, ""),
            format=fmt,
            representation_digest=digests.get((book, fmt)),
            user_type=row.get("user_type"),
            user=row.get("user"),
            native_id=row.get("annot_id") or "",
            row_id=row.get("id"),
        ),
        kind=kind,
        locator=_locator_cfis(kind, data),
        style={str(k): str(v) for k, v in style.items()} if style else None,
        note=note,
        excerpt=excerpt,
        created=_created(row),
        tombstone=bool(data.get("removed")),
        unknown_fields=unknown,
    )


def observe_annotations(
    db: CalibreDB,
    *,
    book_ids: Any = None,
    user_type: str | None = None,
    user: str | None = None,
    include_text: bool = False,
) -> ObservationSet:
    """Observe the annotation surface as canonical records (issue #310).

    The default answer carries metadata and locators only;
    ``include_text=True`` adds the captured excerpts (bounded, witness-
    digested) for a reviewed local pass. Unknown book ids raise
    ``ValueError``. A missing or unreadable annotations table is recorded
    coverage, never an empty answer (#285).
    """
    known: dict[int, str] = {row["id"]: row["uuid"] or "" for row in db.get_all_books()}
    if book_ids is None:
        scope = tuple(sorted(known))
    else:
        # Materialize once: a generator input exhausted itself in the
        # validation loop and silently answered an empty scope (#385).
        requested = list(book_ids)
        for b in requested:
            # True is an int in Python; a bool or a digit string used to
            # coerce into a scope it never named (#362).
            if isinstance(b, bool) or not isinstance(b, int):
                raise TypeError("book_ids must be integers")
        scope = tuple(sorted({int(b) for b in requested}))
        unknown = [book for book in scope if book not in known]
        if unknown:
            raise ValueError(f"no book with id {unknown[0]}")
    scope_set = set(scope)
    uuids: dict[int, str] = {
        book: name for book, name in known.items() if book in scope_set
    }
    digests: dict[tuple[int, str], str | None] = {}
    coverage = [
        _cover(
            db,
            "annotations",
            "SELECT COUNT(*) FROM annotations WHERE book IN "
            "(SELECT value FROM json_each(?))",
            (json.dumps(list(scope)),),
        )
        if scope
        else SourceCoverage("annotations", "available", 0, "empty scope"),
    ]
    observations: list[AnnotationObservation] = []
    text_truncated = 0
    reader_read = 0
    if coverage[0].status == "available" and scope:
        annotation_rows = db.get_annotations(book_ids=list(scope))
        reader_read = len(annotation_rows)
        for row in annotation_rows:
            if user_type is not None and row.get("user_type") != user_type:
                continue
            if user is not None and row.get("user") != user:
                continue
            book = row.get("book")
            fmt = (row.get("format") or "").upper()
            key = (book, fmt)
            if key not in digests:
                try:
                    digests[key] = db.format_hash(book, fmt)
                except FileNotFoundError, OSError, ValueError:
                    digests[key] = None
            if include_text:
                data = row.get("annot_data")
                kind = _annotation_kind(row)
                text = (
                    data.get("highlighted_text")
                    if isinstance(data, dict) and kind == "highlight"
                    else None
                )
                if isinstance(text, str) and len(text) > _MAX_TEXT:
                    text_truncated += 1
                note_text = data.get("notes") if isinstance(data, dict) else None
                if isinstance(note_text, str) and len(note_text) > _MAX_TEXT:
                    text_truncated += 1
            observed = _observation(row, uuids, digests, include_text)
            if observed is not None:
                observations.append(observed)
    # Coherence: a source the count probe can read but the row reader
    # cannot (a partial schema) is effectively unreadable -- "available
    # with zero rows read" would report presence never observed, and a
    # complete flag built on it would license deletion (#362). The
    # reader's own row count decides, before any user filter narrows the
    # observations.
    if coverage[0].status == "available" and coverage[0].count > 0 and reader_read == 0:
        coverage = [
            SourceCoverage(
                "annotations",
                "unreadable",
                0,
                "schema mismatch: the count probe saw rows the reader cannot",
            )
        ]
    observations.sort(
        key=lambda o: (
            o.identity.book_uuid,
            o.identity.format,
            o.identity.user_type or "",
            o.identity.user or "",
            o.identity.native_id,
        )
    )
    return ObservationSet(
        observed_at=datetime.now(UTC).isoformat(),
        coverage=tuple(coverage),
        observations=tuple(observations),
        text_truncated=text_truncated,
        scope=scope,
        include_text=include_text,
        user_type=user_type,
        user=user,
    )


def compare_observations(
    before: ObservationSet, after: ObservationSet
) -> ObservationDiff:
    """Compare two observation sets by identity, never by text (#310).

    The comparison key is the identity PLUS the annotation kind (#362):
    a highlight and a bookmark sharing one native id are two records,
    not one colliding pair. Removals from an incomplete ``after`` set --
    one whose book scope, capture filters, or text mode differs from the
    before set's -- are ``removed_partial``: absence on a partial
    snapshot, outside the compared scope, or outside the compared filter
    is not deletion (#362, #385). A changed representation digest is
    reported separately; the record survives but describes different
    bytes. Changed notes, styles, locators, and tombstones are
    per-identity change kinds; a metadata-only set against a
    text-capturing set reports ``capture_scope`` instead of a phantom
    note edit (#362) -- the mode is each set's recorded ``include_text``,
    not an inference from what was captured.
    """
    before_map = {(o.identity.key, o.kind): o for o in before.observations}
    after_map = {(o.identity.key, o.kind): o for o in after.observations}
    same_scope = set(before.scope) == set(after.scope)
    # The capture shape is recorded on each set (#385): a user-filtered
    # after set is a partial view of the before scope, so out-of-filter
    # rows are removed_partial, never fabricated deletions.
    same_capture = before.user_type == after.user_type and before.user == after.user

    def order(key: tuple[Any, ...]) -> tuple[str, ...]:
        # Identities carry None-valued scope parts; sort on text forms.
        return tuple("" if part is None else str(part) for part in key)

    added = tuple(
        after_map[k] for k in sorted(after_map, key=order) if k not in before_map
    )
    removed_keys = [k for k in sorted(before_map, key=order) if k not in after_map]
    removed_partial = tuple(
        before_map[k]
        for k in removed_keys
        if not after.complete or not same_scope or not same_capture
    )
    removed = tuple(
        before_map[k]
        for k in removed_keys
        if after.complete and same_scope and same_capture
    )
    # Capture mode is a recorded set-level fact (#385), not an inference
    # from what happened to be captured: two include_text=True sets stay
    # comparable when the last note or excerpt is cleared (the honest
    # report is "note"/"excerpt"), and only a real mode change between a
    # metadata-only and a text-capturing set reports capture_scope (#362).
    capture_mode_differs = before.include_text != after.include_text
    changed: list[ObservationChange] = []
    digest_changed: list[tuple[tuple[Any, ...], str | None, str | None]] = []
    for key in sorted(set(before_map) & set(after_map), key=order):
        old, new = before_map[key], after_map[key]
        kinds = []
        if capture_mode_differs and (
            (old.note is not None or old.excerpt is not None)
            != (new.note is not None or new.excerpt is not None)
        ):
            kinds.append("capture_scope")
        elif old.note != new.note:
            kinds.append("note")
        if old.style != new.style:
            kinds.append("style")
        if old.locator != new.locator:
            kinds.append("locator")
        if old.tombstone != new.tombstone:
            kinds.append("tombstone")
        if old.created != new.created:
            kinds.append("created")
        presence_changed = (old.excerpt is None) != (new.excerpt is None)
        if (presence_changed and not capture_mode_differs) or (
            old.excerpt is not None
            and new.excerpt is not None
            and old.excerpt.witness_digest != new.excerpt.witness_digest
        ):
            kinds.append("excerpt")
        if old.identity.representation_digest != new.identity.representation_digest:
            digest_changed.append(
                (
                    (*old.identity.key, old.kind),
                    old.identity.representation_digest,
                    new.identity.representation_digest,
                )
            )
        if kinds:
            changed.append(ObservationChange(key, tuple(kinds), old, new))
    return ObservationDiff(
        added=added,
        removed=removed,
        removed_partial=removed_partial,
        changed=tuple(changed),
        digest_changed=tuple(digest_changed),
    )


def to_web_annotation(observation: AnnotationObservation) -> dict[str, Any]:
    """A conservative W3C Web Annotation projection (advisory only).

    Only semantics with proven meaning are mapped: id, type, motivation
    for the two known kinds, and the excerpt/note as body values when
    present. The recorded CFIs ride as a source-specific ``sourceLocator``
    extension without selector semantics. Style, unknown kinds, and
    unknown fields are omitted rather than guessed, and no conformance is
    claimed (#310).
    """
    out: dict[str, Any] = {
        "@context": "http://www.w3.org/ns/anno.jsonld",
        "type": "Annotation",
        "id": f"urn:cquarry:{observation.identity.native_id}",
        "motivation": _MOTIVATIONS.get(observation.kind),
    }
    if out["motivation"] is None:
        del out["motivation"]
    target: dict[str, Any] = {"scope": observation.identity.book_uuid}
    if observation.locator:
        # The recorded CFIs ride as a source-specific extension: they are
        # EPUB CFIs, not W3C selector semantics, so no selector type is
        # claimed.
        target["sourceLocator"] = {"cfi": list(observation.locator)}
    out["target"] = target
    body: dict[str, Any] = {}
    if observation.excerpt is not None:
        body["value"] = observation.excerpt.text
    if observation.note is not None:
        body["note"] = observation.note
    if body:
        out["body"] = body
    if observation.created is not None:
        out["created"] = observation.created
    return out
