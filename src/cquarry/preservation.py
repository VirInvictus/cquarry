"""Versioned preservation-event receipts for long-lived evidence (#304).

A small stdlib-first interchange contract, not another library database:
one append-only JSONL ledger per library, stored wherever the caller
explicitly configures it, recording completed/failed/held mutations as
canonical receipts so a mutation stays explainable outside the process
and independent of the tool version that made it.

The shape: stable library and record UUIDs (local numeric IDs never
appear), object identity separate from storage reference (a relative
path is where bytes were, never what they were), byte identity as
algorithm+digest+size, predecessor/successor event links
(many-to-many), a controlled action vocabulary, expected-versus-observed
invariants kept separate from facts, corrections only as superseding
events -- history is never rewritten -- and a recovery reference when an
interruption ties to the write-recovery journal (:mod:`cquarry._write_recovery`,
issue #303).

Honesty rules baked into the API: a stored receipt's digest is tamper
EVIDENCE, not authorship or non-repudiation; validation is never
evidence of installation; a prepare intent is never completion; unknown
schema versions are refused on write; nothing is executed on import;
storage references must be relative and stay inside the library; and
facts/claims key names are screened for credential-shaped fields --
their VALUES are the caller's responsibility, and this module stores
whatever serializes, so source passages and private paths must be kept
out by the callers that build receipts. A PREMIS-aligned summary maps
the vocabulary without claiming conformance. The ledger assumes one
writer at a time: concurrent appends of the same event are a caller
error, surfaced later as duplicate coverage, never silently merged.

This module ships the contract: schema, canonical serialization, a
validating append-only store, chain verification, export/import, and
synthetic vectors. Recording receipts automatically from the write path
is consumer work (the issue's role split: CalibreQuarry owns workflow,
Bindery owns format evidence, plugins consume the host API).
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

from cquarry._internal import canonical_json, file_sha256
from cquarry.helpers import _contained_path, is_safe_book_path, safe_data_relpath

SCHEMA_VERSION = 1

__all__ = [
    "ACTIONS",
    "OBJECT_ALGORITHMS",
    "OUTCOMES",
    "SCHEMA_VERSION",
    "EventObject",
    "EventReceipt",
    "LedgerCoverage",
    "LedgerFinding",
    "LedgerVerification",
    "PreservationStore",
    "check_plan",
    "make_receipt",
    "receipt_digest",
    "supersedes",
    "synthetic_vectors",
    "to_premis_summary",
]

OBJECT_ALGORITHMS = ("sha256",)
ACTIONS = (
    "observation",
    "format_created",
    "metadata_only",
    "validation",
    "repair",
    "migration",
    "fixity",
    "restoration",
    "rejection",
    "rollback",
    "import",
    "stamp",
)
OUTCOMES = ("completed", "failed", "held", "unknown")

# Facts a receipt may not carry (#304): absolute or traversing storage
# references, credentials-shaped keys, and free-text fields that invite
# source-passage or reasoning dumps get refused at construction.
_FORBIDDEN_KEY_PARTS = ("password", "token", "secret", "credential", "key")


def receipt_digest(payload: dict[str, Any]) -> str:
    """The SHA-256 of a receipt's canonical serialization.

    Tamper evidence only: whoever holds the file can recompute it, so
    this is not authorship and not non-repudiation (#304).
    """
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EventObject:
    """One object a receipt talks about.

    ``object_id`` identifies the representation (format + record UUID is
    a stable choice); ``digest``/``size`` are the byte identity with the
    algorithm named; ``storage_ref`` is the RELATIVE reference where the
    bytes lived -- never identity, never an absolute or traversing path.
    ``derived_from`` marks provenance kind: ``"verified"``,
    ``"derived"``, ``"legacy"`` (an unverified import), or ``"planned"``
    (a candidate: not evidence of installation).
    """

    object_id: str
    algorithm: str = "sha256"
    digest: str | None = None
    size: int | None = None
    storage_ref: str | None = None
    provenance: str = "verified"

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible record."""
        return asdict(self)


@dataclass(frozen=True)
class EventReceipt:
    """One canonical preservation event (#304).

    ``facts`` carry what was observed; ``claims`` carry what a step
    asserts but did not prove (a candidate's expected digest, a planned
    mapping). ``superseded_by`` is the correction channel: history is
    appended, never rewritten.
    """

    schema_version: int
    event_id: str
    idempotency_key: str
    library_uuid: str
    record_uuid: str
    action: str
    outcome: str
    objects: tuple[EventObject, ...] = ()
    predecessors: tuple[str, ...] = ()
    started: str | None = None
    completed: str | None = None
    tool: dict[str, str] = field(default_factory=dict)
    facts: dict[str, Any] = field(default_factory=dict)
    claims: dict[str, Any] = field(default_factory=dict)
    invariants: tuple[tuple[str, str, str], ...] = ()
    approval_plan_digest: str | None = None
    recovery_ref: str | None = None
    superseded_by: str | None = None

    def to_payload(self) -> dict[str, Any]:
        """The canonical JSON payload (what the ledger stores and hashes)."""
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "idempotency_key": self.idempotency_key,
            "library_uuid": self.library_uuid,
            "record_uuid": self.record_uuid,
            "action": self.action,
            "outcome": self.outcome,
            "objects": [o.to_dict() for o in self.objects],
            "predecessors": list(self.predecessors),
            "started": self.started,
            "completed": self.completed,
            "tool": dict(self.tool),
            "facts": self.facts,
            "claims": self.claims,
            "invariants": [list(t) for t in self.invariants],
            "approval_plan_digest": self.approval_plan_digest,
            "recovery_ref": self.recovery_ref,
            "superseded_by": self.superseded_by,
        }

    def digest(self) -> str:
        """The SHA-256 of this receipt's canonical serialization."""
        return receipt_digest(self.to_payload())


def _digest_ok(digest: str | None) -> bool:
    return digest is None or (
        isinstance(digest, str)
        and len(digest) == 64
        and all(c in "0123456789abcdef" for c in digest)
    )


def _iso_ok(value: str) -> bool:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _storage_ref_ok(ref: str | None) -> bool:
    # The real guard is relative-and-inside on every platform; credential
    # words are screened on facts/claims KEY names, never on paths -- real
    # libraries contain The Secret History and monkey.epub (review,
    # 2026-12-27). is_safe_book_path carries the cross-platform component
    # checks (backslash steps, drive prefixes, NUL, "."/".."), which the
    # hand-rolled POSIX split missed (#357). The explicit strip check
    # aligns with safe_data_relpath(), which verify(db=...) applies to
    # the same string: a receipt accepted here must never fail there (#379).
    if ref is None:
        return True
    if not ref.strip():
        return False
    return is_safe_book_path(ref)


def _payload_ok(key: str) -> str | None:
    lowered = key.lower()
    if any(part in lowered for part in _FORBIDDEN_KEY_PARTS):
        return f"field {key!r} looks like a credential channel"
    return None


def _credential_key_problem(node: Any) -> str | None:
    """Screen every mapping key at any depth (#357).

    Credential-shaped keys nested inside facts/claims mappings -- or
    wrapped in lists -- face the same refusal a top-level key does, and
    a non-string key is a rejection rather than an ``AttributeError``.
    """
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if not isinstance(key, str):
                    return "field names must be strings"
                problem = _payload_ok(key)
                if problem:
                    return problem
                stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)
    return None


def _reject_json_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid interchange JSON")


def _validated_payload(payload: dict[str, Any]) -> EventReceipt | str:
    """Every contract predicate, applied to a raw payload.

    One source of truth for construction AND import: a forged
    interchange line faces exactly the refusals a builder call faces
    (#304). A string return is the rejection reason.
    """
    if (
        isinstance(payload.get("schema_version"), bool)
        or payload.get("schema_version") != SCHEMA_VERSION
    ):
        return (
            f"unknown schema version {payload.get('schema_version')!r}; "
            f"this contract speaks {SCHEMA_VERSION}"
        )
    for field_name in ("event_id", "idempotency_key", "library_uuid", "record_uuid"):
        value = payload.get(field_name)
        if not isinstance(value, str) or not value.strip():
            return f"{field_name} must be a non-empty string"
    # .get, not [ ]: a line missing action or outcome is a rejection, not
    # a KeyError (#357).
    if payload.get("action") not in ACTIONS:
        return f"unknown action {payload.get('action')!r}"
    if payload.get("outcome") not in OUTCOMES:
        return f"unknown outcome {payload.get('outcome')!r}"
    started, completed = payload.get("started"), payload.get("completed")
    if started is not None and (not isinstance(started, str) or not _iso_ok(started)):
        return "started must be an ISO timestamp string or None"
    if completed is not None and (
        not isinstance(completed, str) or not _iso_ok(completed)
    ):
        return "completed must be an ISO timestamp string or None"
    if payload["outcome"] == "completed" and completed is None:
        return "a completed receipt carries its completion timestamp"
    plan = payload.get("approval_plan_digest")
    if plan is not None and not _digest_ok(plan):
        return "approval_plan_digest must be a SHA-256 hex string"
    recovery_ref = payload.get("recovery_ref")
    if recovery_ref is not None and (
        not isinstance(recovery_ref, str) or not recovery_ref.strip()
    ):
        return "recovery_ref must be a non-empty string or None"
    superseded_by = payload.get("superseded_by")
    if superseded_by is not None and (
        not isinstance(superseded_by, str) or not superseded_by.strip()
    ):
        return "superseded_by must be a non-empty string or None"
    # `or {}` would silently coerce a falsy non-mapping into an empty
    # tool record; null and non-mappings are schema rejections (#379).
    tool = payload.get("tool", {})
    if not isinstance(tool, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in tool.items()
    ):
        return "tool must be a string-to-string mapping"
    objects = payload.get("objects", [])
    if not isinstance(objects, list):
        return "objects must be a list"
    for obj in objects:
        if not isinstance(obj, dict):
            return "each object must be a mapping"
        if not isinstance(obj.get("object_id"), str) or not obj["object_id"].strip():
            return "each object needs a non-empty object_id"
        if obj.get("algorithm", "sha256") not in OBJECT_ALGORITHMS:
            return f"unknown digest algorithm {obj.get('algorithm')!r}"
        if not _digest_ok(obj.get("digest")):
            return f"object {obj.get('object_id')!r} digest is not SHA-256 hex"
        size = obj.get("size")
        if size is not None and (type(size) is not int or size < 0):
            return f"object {obj.get('object_id')!r} size must be a byte count"
        if not _storage_ref_ok(obj.get("storage_ref")):
            return (
                f"object {obj.get('object_id')!r} storage_ref must be a "
                "relative in-library reference"
            )
        if obj.get("provenance", "verified") not in (
            "verified",
            "derived",
            "legacy",
            "planned",
        ):
            return f"unknown provenance {obj.get('provenance')!r}"
    predecessors = payload.get("predecessors", [])
    if not isinstance(predecessors, list) or any(
        not isinstance(p, str) or not p.strip() for p in predecessors
    ):
        return "predecessors must be non-empty event-id strings"
    invariants = payload.get("invariants", [])
    # A null or scalar invariants field is a schema rejection, not a
    # TypeError at iteration time (#379).
    if not isinstance(invariants, (list, tuple)):
        return "invariants must be a list of (name, expected, observed)"
    for invariant in invariants:
        # A bare "abc" string has len 3 and string parts; only a real
        # 3-tuple carries the (name, expected, observed) shape (#357).
        if (
            not isinstance(invariant, (list, tuple))
            or len(invariant) != 3
            or any(not isinstance(part, str) for part in invariant)
        ):
            return "invariants are (name, expected, observed) strings"
    # `or {}` would silently coerce a falsy non-mapping ("" , [], 0,
    # false) into an empty section; null and non-mappings are schema
    # rejections instead (#379).
    facts = payload.get("facts", {})
    claims = payload.get("claims", {})
    if not isinstance(facts, dict) or not isinstance(claims, dict):
        return "facts and claims must be mappings"
    for name, section in (("facts", facts), ("claims", claims)):
        problem = _credential_key_problem(section)
        if problem:
            return problem
        try:
            canonical_json(section)
        except TypeError, ValueError:
            return f"{name} must be deterministically serializable"
    try:
        canonical_json(payload).encode("utf-8")
    except UnicodeEncodeError:
        return "receipt text must be encodable as UTF-8"
    except TypeError, ValueError:
        return "receipt must be deterministically serializable"
    return EventReceipt(
        schema_version=SCHEMA_VERSION,
        event_id=payload["event_id"],
        idempotency_key=payload["idempotency_key"],
        library_uuid=payload["library_uuid"],
        record_uuid=payload["record_uuid"],
        action=payload["action"],
        outcome=payload["outcome"],
        objects=tuple(
            EventObject(
                object_id=obj.get("object_id", ""),
                algorithm=obj.get("algorithm", "sha256"),
                digest=obj.get("digest"),
                size=obj.get("size"),
                storage_ref=obj.get("storage_ref"),
                provenance=obj.get("provenance", "verified"),
            )
            for obj in objects
        ),
        predecessors=tuple(predecessors),
        started=started,
        completed=completed,
        tool=dict(tool),
        facts=dict(facts),
        claims=dict(claims),
        invariants=tuple(tuple(t) for t in invariants),
        approval_plan_digest=plan,
        recovery_ref=recovery_ref,
        superseded_by=payload.get("superseded_by"),
    )


def make_receipt(
    *,
    library_uuid: str,
    record_uuid: str,
    action: str,
    outcome: str,
    objects: Iterable[EventObject] = (),
    predecessors: tuple[str, ...] | list[str] = (),
    started: str | None = None,
    completed: str | None = None,
    tool: dict[str, str] | None = None,
    facts: dict[str, Any] | None = None,
    claims: dict[str, Any] | None = None,
    invariants: Iterable[tuple[str, str, str] | list[str]] = (),
    approval_plan_digest: str | None = None,
    recovery_ref: str | None = None,
    idempotency_key: str | None = None,
    event_id: str | None = None,
    superseded_by: str | None = None,
) -> EventReceipt:
    """Build a receipt, refusing anything the contract forbids (#304).

    Total construction through the same predicate set import uses:
    unknown actions/outcomes, wrong digest shapes, absolute or
    traversing storage references, credential-shaped field names,
    unserializable payloads, and missing identity all raise
    ``ValueError``. An idempotency key and event id are minted when the
    caller has none.
    """
    objects = tuple(objects)
    invariants = tuple(invariants)
    for obj in objects:
        # A non-receipt entry is a caller bug: refuse it instead of
        # silently dropping the object from the record (#357).
        if not isinstance(obj, EventObject):
            # Every contract refusal is a ValueError by design (#357).
            raise ValueError("objects must be EventObject records")  # noqa: TRY004
    for invariant in invariants:
        # list("abc") would silently reinterpret a bare string as the
        # 3-part shape; the (name, expected, observed) tuple is checked
        # before the conversion (#357).
        if (
            not isinstance(invariant, (list, tuple))
            or len(invariant) != 3
            or any(not isinstance(part, str) for part in invariant)
        ):
            raise ValueError("invariants are (name, expected, observed) strings")
    if any(
        section is not None and not isinstance(section, Mapping)
        for section in (facts, claims)
    ):
        raise ValueError("facts and claims must be mappings")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "event_id": event_id or uuid.uuid4().hex,
        "idempotency_key": idempotency_key or uuid.uuid4().hex,
        "library_uuid": library_uuid,
        "record_uuid": record_uuid,
        "action": action,
        "outcome": outcome,
        "objects": [obj.to_dict() for obj in objects],
        "predecessors": list(predecessors),
        "started": started,
        "completed": completed,
        "tool": dict(tool or {}),
        "facts": dict(facts) if facts is not None else {},
        "claims": dict(claims) if claims is not None else {},
        "invariants": [list(t) for t in invariants],
        "approval_plan_digest": approval_plan_digest,
        "recovery_ref": recovery_ref,
        "superseded_by": superseded_by,
    }
    receipt = _validated_payload(payload)
    if isinstance(receipt, str):
        # Every contract refusal is a ValueError by design, including
        # shape complaints: the house error surface for contract
        # violations (AGENTS.md).
        raise ValueError(receipt)  # noqa: TRY004
    return receipt


def supersedes(
    original: EventReceipt,
    *,
    correction: dict[str, Any],
    **builder_kwargs: Any,
) -> EventReceipt:
    """A correction receipt that supersedes an earlier one (#304).

    History is append-only: the correction names the event it supersedes
    and carries the corrected facts; the original's record is never
    rewritten. The correction inherits identity and action by default.
    """
    merged: dict[str, Any] = {
        "library_uuid": original.library_uuid,
        "record_uuid": original.record_uuid,
        "action": original.action,
        "outcome": original.outcome,
        "completed": original.completed,
        "predecessors": (original.event_id,),
        "superseded_by": original.event_id,
        "facts": {"correction": correction},
    }
    for key, value in builder_kwargs.items():
        if key == "facts" and isinstance(value, dict):
            # A caller's facts merge under the correction instead of
            # silently dropping it (review, 2026-12-27).
            merged["facts"] = {**value, "correction": correction}
        else:
            merged[key] = value
    return make_receipt(**merged)


@dataclass(frozen=True)
class LedgerCoverage:
    """What a ledger read could and could not see."""

    path: str
    lines: int
    torn_lines: tuple[int, ...]
    foreign_lines: tuple[int, ...]
    duplicate_events: tuple[str, ...]
    receipts: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible record."""
        return {
            **asdict(self),
            "receipts": list(self.receipts),
        }


# --- structured ledger verification (#364, Option A) -------------------------------

# Stable diagnostic codes. LEDGER-FOREIGN is informational (another
# library shares the file); every other code marks a defect and makes
# verify() report valid=False.
_INFORMATIONAL_CODES = ("LEDGER-FOREIGN",)


@dataclass(frozen=True)
class LedgerFinding:
    """One diagnostic from a single verification pass: a stable code,
    where it happened (line number and event id when known), and the
    reason. Codes, never prose, are the contract consumers branch on."""

    code: str
    line: int | None
    event_id: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "line": self.line,
            "event_id": self.event_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class LedgerVerification:
    """The whole pass's result: valid means no defect-class findings
    (LEDGER-FOREIGN notes do not count), and ``fixity_checked`` says
    whether a live library was consulted for byte identity.
    ``fixity_mode`` names the consulted level ("none" without a db,
    "stat" for presence-and-size-only checks, "full" for SHA-256
    hashing), so a stat-only pass is never mistaken for cryptographic
    fixity (#393); ``fixity_objects_skipped`` counts the historical
    representations the active-representation rule left unchecked
    (#389)."""

    path: str
    library_uuid: str
    valid: bool
    receipt_count: int
    chain_digest: str
    findings: tuple[LedgerFinding, ...]
    fixity_checked: bool
    fixity_mode: str = "none"
    fixity_objects_skipped: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "library_uuid": self.library_uuid,
            "valid": self.valid,
            "receipt_count": self.receipt_count,
            "chain_digest": self.chain_digest,
            "findings": [f.to_dict() for f in self.findings],
            "fixity_checked": self.fixity_checked,
            "fixity_mode": self.fixity_mode,
            "fixity_objects_skipped": self.fixity_objects_skipped,
        }


class PreservationStore:
    """An append-only JSONL ledger of receipts (#304).

    One line per receipt, canonical JSON. Appends are fsynced. Nothing
    in a ledger is ever edited in place: corrections are new receipts
    that supersede earlier ones. Reads are tolerant and explicit -- a
    torn line (an interrupted append) is reported in the coverage and
    never silently skipped -- and the source bytes and unrelated records
    are untouched by any operation here.
    """

    def __init__(self, path: str) -> None:
        # The location is the caller's explicit configuration choice.
        self.path = path

    def _ensure_parent(self) -> None:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)

    def append(self, receipt: EventReceipt, *, library_uuid: str | None = None) -> str:
        """Validate and append one receipt; returns its digest.

        The store refuses: unknown schema versions (a v2 receipt cannot
        be written by this writer), events this library does not own
        when the caller scopes it, duplicate event ids or idempotency
        keys, declared predecessors that do not exist, and superseding
        chains already superseded.
        """
        payload = receipt.to_payload()
        if payload["schema_version"] != SCHEMA_VERSION:
            raise ValueError(
                f"refusing to write schema version {payload['schema_version']!r}; "
                f"this writer speaks {SCHEMA_VERSION}"
            )
        if library_uuid is not None and payload["library_uuid"] != library_uuid:
            raise ValueError("the event belongs to a different library")
        existing = self.read(library_uuid=library_uuid)
        seen_events = {r["event_id"] for r in existing.receipts}
        seen_keys = {
            key
            for r in existing.receipts
            if isinstance(key := r.get("idempotency_key"), str)
        }
        if payload["event_id"] in seen_events:
            raise ValueError(f"duplicate event id {payload['event_id']!r}")
        if payload["idempotency_key"] in seen_keys:
            raise ValueError(
                f"duplicate idempotency key {payload['idempotency_key']!r}"
            )
        for predecessor in payload["predecessors"]:
            if predecessor not in seen_events:
                raise ValueError(f"missing predecessor event {predecessor!r}")
        superseded_target = payload.get("superseded_by")
        if superseded_target is not None:
            # A supersede names an event that must already exist and
            # cannot be the superseding receipt itself (#357).
            if superseded_target == payload["event_id"]:
                raise ValueError("an event cannot supersede itself")
            if superseded_target not in seen_events:
                raise ValueError(
                    f"superseded event {superseded_target!r} does not exist"
                )
        already_superseded = {
            target
            for r in existing.receipts
            if isinstance(target := r.get("superseded_by"), str)
        }
        if superseded_target is not None and superseded_target in already_superseded:
            raise ValueError(f"event {superseded_target!r} is already superseded")
        digest = receipt_digest(payload)
        self._ensure_parent()
        lead = ""
        if os.path.exists(self.path) and os.path.getsize(self.path):
            with open(self.path, "rb") as existing:
                existing.seek(-1, os.SEEK_END)
                if existing.read(1) != b"\n":
                    # A torn final line stays isolated: the new record
                    # starts on its own line and the tear stays reportable.
                    lead = "\n"
        with open(self.path, "a", encoding="utf-8") as stream:
            stream.write(lead + canonical_json(payload) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return digest

    def read(
        self, *, library_uuid: str | None = None, record_uuid: str | None = None
    ) -> LedgerCoverage:
        """Every readable receipt, with explicit coverage of the rest.

        A torn final line (an interrupted append) is reported, not
        hidden; foreign-library lines are reported separately and never
        surfaced as this library's records; source bytes and unrelated
        records are untouched.
        """
        receipts: list[dict[str, Any]] = []
        torn: list[int] = []
        foreign: list[int] = []
        duplicates: list[str] = []
        seen: set[str] = set()
        total = 0
        try:
            # Binary iteration with a per-line decode: a torn final line
            # with truncated UTF-8 reports as torn instead of crashing
            # the whole read (#357).
            with open(self.path, "rb") as stream:
                for number, line_bytes in enumerate(stream, 1):
                    total = number
                    try:
                        line = line_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        torn.append(number)
                        continue
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        # parse_constant refuses NaN/Infinity: a ledger
                        # line carrying them is a torn or foreign line,
                        # never a receipt, and must not poison
                        # chain_digest() or export later (#357).
                        payload = json.loads(raw, parse_constant=_reject_json_constant)
                    except ValueError:
                        torn.append(number)
                        continue
                    if not isinstance(payload, dict):
                        torn.append(number)
                        continue
                    if library_uuid is not None and (
                        payload.get("library_uuid") != library_uuid
                    ):
                        foreign.append(number)
                        continue
                    event_id = payload.get("event_id")
                    # An unhashable event_id (a JSON array) is a torn
                    # line, not a TypeError (#357).
                    if not isinstance(event_id, str):
                        torn.append(number)
                        continue
                    try:
                        canonical_json(payload).encode("utf-8")
                    except TypeError, ValueError:
                        torn.append(number)
                        continue
                    if event_id in seen:
                        duplicates.append(event_id)
                        continue
                    seen.add(event_id)
                    if record_uuid is None or (
                        payload.get("record_uuid") == record_uuid
                    ):
                        receipts.append(payload)
        except FileNotFoundError:
            pass
        return LedgerCoverage(
            path=self.path,
            lines=total,
            torn_lines=tuple(torn),
            foreign_lines=tuple(foreign),
            duplicate_events=tuple(duplicates),
            receipts=tuple(receipts),
        )

    def chain_digest(self, *, library_uuid: str) -> str:
        """A rolling SHA-256 over one library's receipts, canonically.

        Only this library's receipts feed the digest -- foreign lines do
        not -- and each is hashed through its canonical serialization,
        so an edit, deletion, or reordering changes the digest. Tamper
        evidence only (#304).
        """
        rolling = hashlib.sha256()
        coverage = self.read(library_uuid=library_uuid)
        for payload in coverage.receipts:
            rolling.update(canonical_json(payload).encode("utf-8"))
        return rolling.hexdigest()

    def verify(
        self,
        *,
        library_uuid: str,
        db: CalibreDB | None = None,
        fixity_mode: str = "full",
    ) -> LedgerVerification:
        """One structured pass over the ledger (#364, Option A): every
        torn line, schema rejection, duplicate id, reused idempotency
        key, missing predecessor, predecessor cycle, and supersede
        violation collected as code-keyed findings without stopping at
        the first problem. With ``db`` given, each ACTIVE object's
        bytes are checked against its receipt (read-only fixity; the
        ledger and the database are never modified): since v3.14.0
        (#389) fixity uses the latest eligible receipt per object.
        Eligible receipts are non-superseded, verified, and carry both
        a digest and a storage reference. The skipped count rides
        ``fixity_objects_skipped``. ``fixity_mode`` (issue #393) picks
        the consulted level: "full" streams SHA-256 over every active
        object, "stat" verifies containment, presence, and recorded
        byte size via lstat alone (sub-second audits of large
        libraries; never a cryptographic answer). The ``db`` annotation
        is quoted, so no import cycle exists at runtime."""
        if fixity_mode not in ("full", "stat"):
            raise ValueError(
                f"fixity_mode must be 'full' or 'stat', not {fixity_mode!r}"
            )
        findings: list[LedgerFinding] = []
        receipts: list[dict[str, Any]] = []
        receipt_count = 0
        rolling = hashlib.sha256()
        seen_events: set[str] = set()
        idempotency: dict[str, str] = {}
        by_id: dict[str, tuple[str, ...]] = {}
        line_of: dict[str, int] = {}
        try:
            with open(self.path, "rb") as stream:
                for number, line_bytes in enumerate(stream, 1):
                    try:
                        line = line_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        findings.append(
                            LedgerFinding(
                                "LEDGER-TORN", number, None, "undecodable bytes"
                            )
                        )
                        continue
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        payload = json.loads(raw, parse_constant=_reject_json_constant)
                    except ValueError:
                        findings.append(
                            LedgerFinding(
                                "LEDGER-TORN", number, None, "unparsable JSON"
                            )
                        )
                        continue
                    if not isinstance(payload, dict):
                        findings.append(
                            LedgerFinding(
                                "LEDGER-TORN", number, None, "line is not an object"
                            )
                        )
                        continue
                    line_lib = payload.get("library_uuid")
                    if (
                        isinstance(line_lib, str)
                        and line_lib.strip()
                        and line_lib != library_uuid
                    ):
                        # A different library's line: informational here,
                        # and excluded from the digest. A line with NO
                        # library uuid falls through to the schema check,
                        # which owns that rejection.
                        findings.append(
                            LedgerFinding(
                                "LEDGER-FOREIGN",
                                number,
                                payload.get("event_id")
                                if isinstance(payload.get("event_id"), str)
                                else None,
                                "another library's line; excluded from the digest",
                            )
                        )
                        continue
                    reason = _validated_payload(payload)
                    if isinstance(reason, str):
                        findings.append(
                            LedgerFinding(
                                "LEDGER-SCHEMA",
                                number,
                                payload.get("event_id")
                                if isinstance(payload.get("event_id"), str)
                                else None,
                                reason,
                            )
                        )
                        continue
                    event_id = payload["event_id"]
                    if event_id in seen_events:
                        findings.append(
                            LedgerFinding(
                                "LEDGER-DUPLICATE-EVENT",
                                number,
                                event_id,
                                "the same event id appears twice",
                            )
                        )
                        continue
                    seen_events.add(event_id)
                    key = payload["idempotency_key"]
                    if key in idempotency:
                        findings.append(
                            LedgerFinding(
                                "LEDGER-IDEMPOTENCY-REUSE",
                                number,
                                event_id,
                                f"idempotency key first used on {idempotency[key]}",
                            )
                        )
                    else:
                        idempotency[key] = event_id
                    receipts.append(payload)
                    line_of[event_id] = number
                    by_id[event_id] = tuple(
                        p
                        for p in payload.get("predecessors", [])
                        if isinstance(p, str) and p.strip()
                    )
                    rolling.update(canonical_json(payload).encode("utf-8"))
                    receipt_count += 1
        except FileNotFoundError:
            pass
        digest = rolling.hexdigest()

        # Graph checks over this library's receipts (in-memory; the file
        # was read once). These mirror what append() and import_events()
        # refuse (#379): a ledger import_events() would reject must never
        # pass verify() with valid=True.
        superseded_by_targets: dict[str, str] = {}
        for payload in receipts:
            event_id = payload["event_id"]
            for pred in payload.get("predecessors", []):
                if pred not in seen_events:
                    findings.append(
                        LedgerFinding(
                            "LEDGER-MISSING-PREDECESSOR",
                            None,
                            event_id,
                            f"predecessor {pred!r} names no earlier event in this library",
                        )
                    )
                elif line_of.get(pred, 0) > line_of.get(event_id, 0):
                    findings.append(
                        LedgerFinding(
                            "LEDGER-FORWARD-REF",
                            None,
                            event_id,
                            f"predecessor {pred!r} names a later line "
                            "(append() and import_events() refuse forward references)",
                        )
                    )
            superseded = payload.get("superseded_by")
            if superseded is not None:
                if superseded == event_id:
                    findings.append(
                        LedgerFinding(
                            "LEDGER-SUPERSEDE-SELF",
                            None,
                            event_id,
                            "a receipt cannot supersede itself",
                        )
                    )
                elif superseded not in seen_events:
                    findings.append(
                        LedgerFinding(
                            "LEDGER-SUPERSEDE-DANGLING",
                            None,
                            event_id,
                            f"superseded_by {superseded!r} names no event in this library",
                        )
                    )
                elif line_of.get(superseded, 0) > line_of.get(event_id, 0):
                    findings.append(
                        LedgerFinding(
                            "LEDGER-FORWARD-REF",
                            None,
                            event_id,
                            f"superseded_by {superseded!r} names a later line "
                            "(append() and import_events() refuse forward references)",
                        )
                    )
                elif superseded in superseded_by_targets:
                    findings.append(
                        LedgerFinding(
                            "LEDGER-SUPERSEDE-DUPLICATE",
                            None,
                            event_id,
                            f"event {superseded!r} is already superseded by "
                            f"{superseded_by_targets[superseded]!r} "
                            "(append() and import_events() refuse double supersedes)",
                        )
                    )
                else:
                    superseded_by_targets[superseded] = event_id

        # Predecessor cycles: 3-color iterative DFS over ALL predecessor
        # edges. Predecessors are many-to-many, so a cycle reachable only
        # through a second or third predecessor edge must still be found
        # (#379) -- the old walk followed preds[0] alone. A cycle is
        # reported once, at its back-edge entry point.
        WHITE, GRAY, BLACK = 0, 1, 2
        color: dict[str, int] = {event_id: WHITE for event_id in seen_events}
        reported_cycles: set[str] = set()
        for payload in receipts:
            start = payload["event_id"]
            if color.get(start, WHITE) != WHITE:
                continue
            stack: list[tuple[str, Any]] = [
                (start, iter(p for p in by_id.get(start, ()) if p in seen_events))
            ]
            color[start] = GRAY
            trail = [start]
            position = {start: 0}
            while stack:
                node, edge_iter = stack[-1]
                advanced = False
                for nxt in edge_iter:
                    state = color.get(nxt, WHITE)
                    if state == GRAY:
                        cycle = trail[position[nxt] :]
                        if cycle[0] not in reported_cycles:
                            reported_cycles.add(cycle[0])
                            findings.append(
                                LedgerFinding(
                                    "LEDGER-PREDECESSOR-CYCLE",
                                    None,
                                    cycle[0],
                                    " -> ".join([*cycle, cycle[0]]),
                                )
                            )
                        continue
                    if state == WHITE:
                        color[nxt] = GRAY
                        position[nxt] = len(trail)
                        trail.append(nxt)
                        stack.append(
                            (
                                nxt,
                                iter(p for p in by_id.get(nxt, ()) if p in seen_events),
                            )
                        )
                        advanced = True
                        break
                    # BLACK: already proven cycle-free
                if not advanced:
                    color[node] = BLACK
                    stack.pop()
                    if trail and trail[-1] == node:
                        trail.pop()
                        position.pop(node, None)

        # Optional live-library fixity: check the current bytes of each
        # ACTIVE verified-provenance object against its receipt (#389).
        # The ledger is append-only, so a format replacement or a
        # superseding correction leaves historical receipts whose
        # digests the disk can no longer carry; hashing those would
        # fail every real library permanently. receipts is in line
        # order, so the LAST verified sighting of an object_id names
        # its active representation; a superseded event's objects are
        # history by definition (superseded_by_targets maps the
        # superseded event to its correction).
        fixity_checked = False
        fixity_objects_skipped = 0
        if db is not None:
            fixity_checked = True
            library_root = os.path.dirname(os.path.abspath(db.db_path))
            superseded_events = set(superseded_by_targets)
            latest_verified_line: dict[str, int] = {}
            for payload in receipts:
                event_id = payload.get("event_id")
                if event_id in superseded_events:
                    continue
                line = line_of.get(event_id, 0)
                for obj in payload.get("objects", []):
                    if (
                        obj.get("provenance") == "verified"
                        and obj.get("object_id")
                        and obj.get("digest")
                        and obj.get("storage_ref")
                    ):
                        latest_verified_line[obj["object_id"]] = max(
                            latest_verified_line.get(obj["object_id"], 0), line
                        )
            # Receipts can share a file but carry different expected digests.
            # Re-read it on the next verification, even on the same store.
            current_digests: dict[str, str] = {}
            for payload in receipts:
                event_line = line_of.get(payload.get("event_id"), 0)
                superseded_here = payload.get("event_id") in superseded_events
                for obj in payload.get("objects", []):
                    digest_value = obj.get("digest")
                    storage_ref = obj.get("storage_ref")
                    if (
                        obj.get("provenance") != "verified"
                        or not digest_value
                        or not storage_ref
                    ):
                        continue
                    object_id = obj.get("object_id")
                    if superseded_here or (
                        object_id is not None
                        and latest_verified_line.get(object_id, event_line) > event_line
                    ):
                        fixity_objects_skipped += 1
                        continue
                    parts = safe_data_relpath(storage_ref)
                    if parts is None:
                        findings.append(
                            LedgerFinding(
                                "FIXITY-UNSAFE-REF",
                                None,
                                payload["event_id"],
                                f"storage_ref {storage_ref!r} is not a safe library path",
                            )
                        )
                        continue
                    # Lexical safety is not containment: a file or
                    # directory symlink inside the library pointing
                    # outside must be refused, not followed and hashed
                    # (#379).
                    try:
                        current_path = _contained_path(library_root, *parts)
                    except ValueError:
                        findings.append(
                            LedgerFinding(
                                "FIXITY-UNSAFE-REF",
                                None,
                                payload["event_id"],
                                f"storage_ref {storage_ref!r} escapes the "
                                "library through a link",
                            )
                        )
                        continue
                    try:
                        if fixity_mode == "stat":
                            current = os.lstat(current_path)
                            if not stat.S_ISREG(current.st_mode):
                                raise FileNotFoundError(current_path)
                            recorded_size = obj.get("size")
                            if (
                                recorded_size is not None
                                and current.st_size != recorded_size
                            ):
                                findings.append(
                                    LedgerFinding(
                                        "FIXITY-SIZE-MISMATCH",
                                        None,
                                        payload["event_id"],
                                        f"{obj.get('object_id')}: the file "
                                        f"holds {current.st_size} bytes, the "
                                        f"receipt recorded {recorded_size}",
                                    )
                                )
                            continue
                        if not os.path.isfile(current_path):
                            raise FileNotFoundError(current_path)
                        if current_path not in current_digests:
                            current_digests[current_path] = file_sha256(current_path)
                    except FileNotFoundError:
                        findings.append(
                            LedgerFinding(
                                "FIXITY-MISSING",
                                None,
                                payload["event_id"],
                                f"{obj.get('object_id')}: the stored bytes are gone",
                            )
                        )
                        continue
                    except OSError as exc:
                        findings.append(
                            LedgerFinding(
                                "FIXITY-UNREADABLE",
                                None,
                                payload["event_id"],
                                f"{obj.get('object_id')}: the stored bytes are "
                                f"unreadable ({type(exc).__name__})",
                            )
                        )
                        continue
                    if current_digests[current_path] != digest_value:
                        findings.append(
                            LedgerFinding(
                                "FIXITY-MISMATCH",
                                None,
                                payload["event_id"],
                                f"{obj.get('object_id')}: current bytes differ from the receipt digest",
                            )
                        )

        defects = [f for f in findings if f.code not in _INFORMATIONAL_CODES]
        return LedgerVerification(
            path=str(self.path),
            library_uuid=library_uuid,
            valid=not defects,
            receipt_count=receipt_count,
            chain_digest=digest,
            findings=tuple(findings),
            fixity_checked=fixity_checked,
            fixity_mode="none" if db is None else fixity_mode,
            fixity_objects_skipped=fixity_objects_skipped,
        )

    def export_events(self, *, library_uuid: str) -> str:
        """Canonical JSONL for one library's receipts, for interchange.

        Export is byte-exact canonical serialization; importing it
        elsewhere validates and appends without executing anything.
        """
        coverage = self.read(library_uuid=library_uuid)
        return "".join(canonical_json(r) + "\n" for r in coverage.receipts)

    def import_events(self, blob: str, *, library_uuid: str) -> tuple[str, ...]:
        """Validate and append exported receipts; returns their digests.

        Every line is schema-checked and identity-scoped before
        anything is written; duplicates, foreign events, missing
        predecessors, and unknown schema versions abort the whole import
        with nothing appended (#304: import never executes content).
        """
        staged: list[EventReceipt] = []
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        # JSONL uses LF between receipts. Unicode line separators can be part of a string.
        for number, line in enumerate(blob.split("\n"), 1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line, parse_constant=_reject_json_constant)
            except ValueError as error:
                raise ValueError(f"line {number} is not JSON: {error}") from error
            if not isinstance(payload, dict):
                raise TypeError(f"line {number} is not a receipt")
            if payload.get("library_uuid") != library_uuid:
                raise ValueError(f"line {number} belongs to a foreign library")
            # The SAME predicate set a builder call faces: a forged
            # interchange line gets nothing past the contract (review,
            # 2026-12-27).
            parsed = _validated_payload(payload)
            if isinstance(parsed, str):
                raise ValueError(f"line {number}: {parsed}")  # noqa: TRY004
            if parsed.event_id in seen_ids:
                raise ValueError(f"line {number} duplicates an earlier event id")
            if parsed.idempotency_key in seen_keys:
                raise ValueError(f"line {number} duplicates an earlier idempotency key")
            seen_ids.add(parsed.event_id)
            seen_keys.add(parsed.idempotency_key)
            staged.append(parsed)
        # Store-level pre-checks before the first append, so a refusal
        # anywhere leaves the ledger untouched (review, 2026-12-27). The
        # predecessor and supersede checks run IN append order against
        # the events visible at each position (#357): a receipt naming a
        # later staged event is an ordering error the per-receipt append
        # would reject mid-import, after earlier receipts had persisted.
        existing = self.read(library_uuid=library_uuid)
        store_ids = {r["event_id"] for r in existing.receipts}
        store_keys = {
            key
            for r in existing.receipts
            if isinstance(key := r.get("idempotency_key"), str)
        }
        for receipt in staged:
            if receipt.event_id in store_ids:
                raise ValueError(f"duplicate event id {receipt.event_id!r}")
            if receipt.idempotency_key in store_keys:
                raise ValueError(
                    f"duplicate idempotency key {receipt.idempotency_key!r}"
                )
            store_ids.add(receipt.event_id)
            store_keys.add(receipt.idempotency_key)
        known_events = {r["event_id"] for r in existing.receipts}
        superseded = {
            target
            for r in existing.receipts
            if isinstance(target := r.get("superseded_by"), str)
        }
        for receipt in staged:
            for predecessor in receipt.predecessors:
                if predecessor not in known_events:
                    raise ValueError(f"missing predecessor event {predecessor!r}")
            target = receipt.superseded_by
            if target is not None:
                if target == receipt.event_id:
                    raise ValueError("an event cannot supersede itself")
                if target not in known_events:
                    raise ValueError(f"superseded event {target!r} does not exist")
                if target in superseded:
                    raise ValueError(f"event {target!r} is already superseded")
                superseded.add(target)
            known_events.add(receipt.event_id)
        # One buffered append for the whole validated batch (#365): the
        # pre-checks above already ran every refusal append() would run
        # (schema, identity scope, duplicates against the same single
        # initial read, predecessor and supersede chains in staged order),
        # so the per-receipt re-read-append-fsync loop was O(N*(M+N)) disk
        # work re-proving what this method has already proven.
        digests: list[str] = []
        if staged:
            self._ensure_parent()
            lead = ""
            if os.path.exists(self.path) and os.path.getsize(self.path):
                with open(self.path, "rb") as raw_stream:
                    raw_stream.seek(-1, os.SEEK_END)
                    if raw_stream.read(1) != b"\n":
                        # A torn final line stays isolated: the batch
                        # starts on its own line and the tear stays
                        # reportable (the same rule append() applies).
                        lead = "\n"
            lines = []
            for receipt in staged:
                payload = receipt.to_payload()
                digests.append(receipt_digest(payload))
                lines.append(canonical_json(payload) + "\n")
            with open(self.path, "a", encoding="utf-8") as stream:
                stream.write(lead + "".join(lines))
                stream.flush()
                os.fsync(stream.fileno())
        return tuple(digests)


def check_plan(receipt: EventReceipt, plan_digest: str) -> str | None:
    """Is the receipt's approval the plan under review?

    None means the receipt carries this plan's approval digest. A string
    return is the mismatch reason: a stale approved plan, or a receipt
    approved under a different plan entirely (#304).
    """
    recorded = receipt.approval_plan_digest
    if recorded is None:
        return "the receipt names no approval plan"
    if recorded != plan_digest:
        return "the receipt was approved under a different plan"
    return None


def _premis_characteristics(obj: dict[str, Any]) -> dict[str, Any]:
    # Size is a fact of its own: an object without a digest still
    # carries its byte count instead of dropping it (#357).
    characteristics: dict[str, Any] = {}
    if obj.get("digest"):
        characteristics["fixity"] = {
            "messageDigestAlgorithm": obj.get("algorithm"),
            "messageDigest": obj.get("digest"),
            "messageDigestOriginator": "cquarry preservation ledger",
        }
    if obj.get("size") is not None:
        characteristics["size"] = obj.get("size")
    return characteristics


def to_premis_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """A PREMIS-aligned view of one receipt (advisory, no conformance).

    The mapping is structural: objects, the event with its
    outcome/information, and the implementing agent. PREMIS vocabulary
    differences are kept visible rather than papered over.
    """
    return {
        "premis": "aligned, not conformant",
        "objects": [
            {
                "identifier": obj.get("object_id"),
                "characteristics": _premis_characteristics(obj),
                "storage": (
                    {"contentLocation": {"value": obj["storage_ref"]}}
                    if obj.get("storage_ref")
                    else {}
                ),
            }
            for obj in payload.get("objects", [])
        ],
        "event": {
            "identifier": payload.get("event_id"),
            "type": payload.get("action"),
            "outcome": payload.get("outcome"),
            "dateTime": payload.get("completed") or payload.get("started"),
        },
        # A receipt whose tool block is None or missing still maps to the
        # unknown agent instead of crashing the summary (#357).
        "agent": {"identifier": (payload.get("tool") or {}).get("name", "unknown")},
    }


def synthetic_vectors() -> list[dict[str, Any]]:
    """Canonical example receipts and their digests, for consumer pins.

    The acceptance chain from the issue -- import, stamp, repair,
    replace, rejected repair, restoration -- as six receipts over one
    record, each digest-stable across runs and platforms (relative
    storage references, sorted-key canonical JSON). Consumers pin these
    digests to detect accidental schema drift.
    """
    lib = "vector-library-uuid"
    record = "vector-record-uuid"

    def _pinned(n: int) -> dict[str, str]:
        return {
            "event_id": hashlib.sha256(f"{n}-event".encode()).hexdigest(),
            "idempotency_key": hashlib.sha256(f"{n}-key".encode()).hexdigest(),
        }

    stamp = make_receipt(
        library_uuid=lib,
        record_uuid=record,
        action="import",
        outcome="completed",
        completed="2026-12-27T00:00:00+00:00",
        tool={"name": "cquarry", "version": "vectors"},
        objects=(
            EventObject(
                object_id=f"{record}:EPUB",
                digest="aa" * 32,
                size=11,
                storage_ref="A/Title (1)/Title - Author.epub",
                provenance="legacy",
            ),
        ),
        facts={"source": "acquisition manifest"},
        **_pinned(1),
    )
    stamped = make_receipt(
        library_uuid=lib,
        record_uuid=record,
        action="stamp",
        outcome="completed",
        completed="2026-12-27T00:00:01+00:00",
        predecessors=(stamp.event_id,),
        tool={"name": "cquarry", "version": "vectors"},
        facts={"fields": ["title", "authors"]},
        **_pinned(2),
    )
    repair_plan = "cc" * 32
    repair = make_receipt(
        library_uuid=lib,
        record_uuid=record,
        action="repair",
        outcome="completed",
        completed="2026-12-27T00:00:02+00:00",
        predecessors=(stamped.event_id,),
        tool={"name": "bindery", "version": "vectors"},
        approval_plan_digest=repair_plan,
        objects=(
            EventObject(
                object_id=f"{record}:EPUB",
                digest="bb" * 32,
                size=12,
                storage_ref="A/Title (1)/Title - Author.epub",
                provenance="derived",
            ),
        ),
        facts={"changes": 1},
        **_pinned(3),
    )
    replace = make_receipt(
        library_uuid=lib,
        record_uuid=record,
        action="format_created",
        outcome="completed",
        completed="2026-12-27T00:00:03+00:00",
        predecessors=(repair.event_id,),
        tool={"name": "cquarry", "version": "vectors"},
        objects=(
            EventObject(
                object_id=f"{record}:EPUB",
                digest="dd" * 32,
                size=13,
                storage_ref="A/Title (1)/Title - Author.epub",
                provenance="planned",
            ),
        ),
        claims={"expected_digest": "dd" * 32},
        **_pinned(4),
    )
    rejected = make_receipt(
        library_uuid=lib,
        record_uuid=record,
        action="rejection",
        outcome="failed",
        completed="2026-12-27T00:00:04+00:00",
        predecessors=(replace.event_id,),
        tool={"name": "bindery", "version": "vectors"},
        approval_plan_digest="ee" * 32,
        invariants=(("candidate_digest", "ee" * 32, "dd" * 32),),
        facts={"reason": "candidate did not match the approved plan"},
        **_pinned(5),
    )
    restore = make_receipt(
        library_uuid=lib,
        record_uuid=record,
        action="restoration",
        outcome="completed",
        completed="2026-12-27T00:00:05+00:00",
        predecessors=(rejected.event_id,),
        tool={"name": "cquarry", "version": "vectors"},
        recovery_ref="journal-tx-id",
        facts={"restored_to": "bb" * 32},
        **_pinned(6),
    )
    return [
        {"digest": r.digest(), "receipt": r.to_payload()}
        for r in (stamp, stamped, repair, replace, rejected, restore)
    ]
