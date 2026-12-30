"""The opt-in writer for the bibliographic relationship catalogue
(#388). Read-only code never imports this module.

The catalogue is a separately rooted sidecar (`<library>/.calrelations/
relations.db`); it is cquarry's own file, not Calibre's, so writes go
through plain SQLite here rather than Calibre's interpreter -- but the
same discipline applies as everywhere else in the write tier: explicit
opt-in construction, `batch()` owning the transaction, strict typed
refusals for every contract violation, and no silent normalization.

What the writer refuses, always: unknown levels, relationship kinds,
or candidate statuses; entity ids that are not UUIDs minted by this
store; decisions on candidates not in `prior`; byte aliases whose
digests are not both 64-hex SHA-256 values (byte equality is recorded
only for exact bytes, never for "close enough"); and any call whose
evidence is not a JSON-serializable mapping. A decision records WHO
decided (provenance) and WHEN (the store clock), and a confirmed or
rejected candidate never flips again -- corrections are new candidates,
not rewrites, matching the receipt ledger's no-history-rewrite rule.

The store is single-writer by convention (SQLite's default locking is
the enforcement): concurrent writers get database-locked errors, not
merged histories.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cquarry._internal import canonical_json
from cquarry.helpers import db_uri_ro
from cquarry.relations import (
    LEVELS,
    RELATIONSHIPS,
    SCHEMA_VERSION,
    _validated_sidecar,
    schema_sql,
    sidecar_path,
)

__all__ = ["WritableRelationStore"]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _require_uuid(value: str, where: str) -> str:
    text = str(value)
    try:
        return str(uuid.UUID(text))
    except ValueError, AttributeError, TypeError:
        raise ValueError(f"{where} must be a UUID, not {value!r}") from None


def _require_evidence(evidence: Any, where: str) -> str:
    if not isinstance(evidence, dict):
        raise ValueError(f"{where}.evidence must be a mapping")  # noqa: TRY004
    try:
        text = canonical_json(evidence)
        text.encode("utf-8")
    except (TypeError, ValueError) as e:
        raise ValueError(f"{where}.evidence must serialize: {e}") from None
    return text


def _require_provenance(provenance: Any, where: str) -> str:
    if not isinstance(provenance, str) or not provenance.strip():
        raise ValueError(f"{where}.provenance must be a non-empty string")
    _validate_optional_text(provenance, f"{where}.provenance")
    return provenance


def _validate_optional_text(text: str | None, field: str) -> None:
    if text is None:
        return
    if not isinstance(text, str):
        raise TypeError(f"{field} must be a string or None")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{field} must be encodable as UTF-8") from None


def _require_entities(conn: sqlite3.Connection, *entity_ids: str) -> None:
    for entity_id in entity_ids:
        if (
            conn.execute(
                "SELECT 1 FROM entities WHERE entity_id = ?", (entity_id,)
            ).fetchone()
            is None
        ):
            raise ValueError(f"unknown entity {entity_id}")


class _RelationBatch:
    """The transaction gate `batch()` returns: opening (with the schema
    check), savepoint nesting so a failed inner body's writes roll back
    without committing or poisoning the enclosing batch, and the
    commit/rollback/close on exit."""

    def __init__(self, store: WritableRelationStore):
        self._store = store

    def __enter__(self) -> WritableRelationStore:
        store = self._store
        if store._conn is None:
            path = _validated_sidecar(store.path)
            if not Path(path).is_file():
                raise ValueError(f"no catalogue at {store.path}; initialize() first")
            try:
                store._conn = sqlite3.connect(
                    path, autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL
                )
                store._conn.row_factory = sqlite3.Row
                stored = store._conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
            except (sqlite3.Error, ValueError) as e:
                if store._conn is not None:
                    store._conn.close()
                    store._conn = None
                raise ValueError(
                    f"the catalogue at {store.path} is corrupt or foreign "
                    f"({type(e).__name__}); refusing to write across versions"
                ) from None
            if stored is None:
                store._conn.close()
                store._conn = None
                raise ValueError(
                    "the catalogue's schema version does not match this "
                    "writer; refusing to write across versions"
                )
            try:
                version = int(stored["value"])
            except TypeError, ValueError:
                version = None
            if version != SCHEMA_VERSION:
                store._conn.close()
                store._conn = None
                raise ValueError(
                    "the catalogue's schema version does not match this "
                    "writer; refusing to write across versions"
                )
            # Otherwise a savepoint before the first write is outermost
            # and releasing it commits the inner batch.
            try:
                store._conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error:
                store._conn.close()
                store._conn = None
                raise
        else:
            store._require().execute(
                f"SAVEPOINT cquarry_batch_{store._batch_depth + 1}"
            )
        store._batch_depth += 1
        return store

    def __exit__(self, exc_type, _exc, _tb) -> None:
        store = self._store
        depth = store._batch_depth
        store._batch_depth -= 1
        if store._batch_depth > 0:
            if not store._conn.in_transaction:
                # A SQLite rollback also removed every savepoint.
                return
            if exc_type is None:
                store._conn.execute(f"RELEASE SAVEPOINT cquarry_batch_{depth}")
            else:
                store._conn.execute(f"ROLLBACK TO SAVEPOINT cquarry_batch_{depth}")
                store._conn.execute(f"RELEASE SAVEPOINT cquarry_batch_{depth}")
            return
        conn = store._conn
        store._conn = None
        store._batch_depth = 0
        if conn is None:
            return
        try:
            if exc_type is None:
                if not conn.in_transaction:
                    raise sqlite3.OperationalError("batch transaction was rolled back")
                conn.commit()
            else:
                conn.rollback()
        finally:
            conn.close()


class WritableRelationStore:
    """Explicit writer for one library's relationship catalogue.

    Constructing the store does not create anything; `initialize()`
    creates the sidecar (refusing an existing foreign file), `batch()`
    owns every transaction, and every mutating verb validates strictly
    before it writes.
    """

    def __init__(self, library_path: str | Path):
        self.path = sidecar_path(library_path)
        self._conn: sqlite3.Connection | None = None
        self._batch_depth = 0

    # -- lifecycle ------------------------------------------------------

    def initialize(self, *, exist_ok: bool = False) -> None:
        """Create the sidecar with the v1 schema. Refuses an existing
        file unless `exist_ok` is set AND that file is a catalogue with
        the current schema version. Links are refused outright: a
        dangling or real symlink must never place the catalogue
        outside the library."""
        _validated_sidecar(self.path)
        if self.path.exists():
            if exist_ok and self._is_current_catalogue():
                return
            raise ValueError(
                f"refusing to replace an existing file at {self.path}; "
                "pass exist_ok=True only over a current-schema catalogue"
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript(schema_sql())
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.commit()
        finally:
            conn.close()

    def _is_current_catalogue(self) -> bool:
        try:
            conn = sqlite3.connect(db_uri_ro(str(self.path)), uri=True)
        except sqlite3.Error:
            return False
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            return row is not None and int(row[0]) == SCHEMA_VERSION
        except sqlite3.Error, TypeError, ValueError:
            return False
        finally:
            conn.close()

    def batch(self) -> _RelationBatch:
        """Own the transaction: every mutating verb must run inside a
        `with store.batch() as writer:` block; the batch commits on a
        clean exit and rolls back on any exception. Nested batches are
        supported (the innermost exit commits only when it is also the
        outermost). The gate refuses a missing or foreign-schema
        catalogue before the body runs."""
        return _RelationBatch(self)

    def _require(self) -> sqlite3.Connection:
        if self._conn is None or self._batch_depth == 0:
            raise ValueError("mutating verbs must run inside a batch()")
        if not self._conn.in_transaction:
            raise sqlite3.OperationalError("batch transaction was rolled back")
        return self._conn

    # -- verbs ----------------------------------------------------------

    def mint_entity(
        self,
        level: str,
        *,
        evidence: dict[str, Any],
        provenance: str,
        effective_date: str | None = None,
    ) -> str:
        """Mint one local identity. The id is a UUID4 this store mints;
        callers bring the evidence that justifies the entity and the
        provenance that names the claimer."""
        if level not in LEVELS:
            raise ValueError(f"unknown level {level!r}; levels are {', '.join(LEVELS)}")
        evidence_text = _require_evidence(evidence, "mint_entity")
        _require_provenance(provenance, "mint_entity")
        _validate_optional_text(effective_date, "mint_entity.effective_date")
        entity_id = str(uuid.uuid4())
        self._require().execute(
            "INSERT INTO entities (entity_id, level, evidence, provenance,"
            " created, effective_date) VALUES (?, ?, ?, ?, ?, ?)",
            (
                entity_id,
                level,
                evidence_text,
                provenance,
                _utc_now(),
                effective_date,
            ),
        )
        return entity_id

    def bind(
        self,
        book_uuid: str,
        entity_id: str,
        *,
        evidence: dict[str, Any],
        provenance: str,
    ) -> None:
        """Bind a Calibre book UUID to an entity. The binding is a
        reviewed claim (the caller's provenance says who reviewed it);
        the store checks nothing about the book, because metadata.db
        is never this catalogue's business."""
        book_uuid = _require_uuid(book_uuid, "bind.book_uuid")
        entity_id = _require_uuid(entity_id, "bind.entity_id")
        evidence_text = _require_evidence(evidence, "bind")
        _require_provenance(provenance, "bind")
        conn = self._require()
        _require_entities(conn, entity_id)
        conn.execute(
            "INSERT OR REPLACE INTO bindings (book_uuid, entity_id, evidence,"
            " provenance, created) VALUES (?, ?, ?, ?, ?)",
            (book_uuid, entity_id, evidence_text, provenance, _utc_now()),
        )

    def relate(
        self,
        kind: str,
        source_id: str,
        target_id: str,
        *,
        evidence: dict[str, Any],
        provenance: str,
        uncertain: bool = False,
        effective_date: str | None = None,
    ) -> str:
        """Record a typed relationship between two entities. Direction
        is part of the kind's meaning (a translation-of edge points from
        the translation to the original); the store enforces vocabulary,
        not bibliography."""
        if kind not in RELATIONSHIPS:
            raise ValueError(
                f"unknown relationship kind {kind!r}; kinds are "
                f"{', '.join(RELATIONSHIPS)}"
            )
        source_id = _require_uuid(source_id, "relate.source_id")
        target_id = _require_uuid(target_id, "relate.target_id")
        if source_id == target_id:
            raise ValueError("a relationship needs two distinct entities")
        evidence_text = _require_evidence(evidence, "relate")
        _require_provenance(provenance, "relate")
        _validate_optional_text(effective_date, "relate.effective_date")
        if not isinstance(uncertain, bool):
            raise ValueError("relate.uncertain must be a boolean")  # noqa: TRY004
        conn = self._require()
        _require_entities(conn, source_id, target_id)
        relationship_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO relationships (relationship_id, kind, source_id,"
            " target_id, uncertain, evidence, provenance, created,"
            " effective_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                relationship_id,
                kind,
                source_id,
                target_id,
                1 if uncertain else 0,
                evidence_text,
                provenance,
                _utc_now(),
                effective_date,
            ),
        )
        return relationship_id

    def propose_candidate(
        self,
        kind: str,
        subject_id: str,
        object_id: str,
        *,
        evidence: dict[str, Any],
        provenance: str,
    ) -> str:
        """Propose an unreviewed pair. A candidate is NEVER merging
        authority; only decide() turns it into a reviewed claim, and a
        rejection is recorded, not deleted (a rejected link must stay
        visible so the same proposal is not silently re-raised)."""
        if kind not in RELATIONSHIPS:
            raise ValueError(
                f"unknown relationship kind {kind!r}; candidate kinds use "
                f"the relationship vocabulary ({', '.join(RELATIONSHIPS)})"
            )
        subject_id = _require_uuid(subject_id, "propose_candidate.subject_id")
        object_id = _require_uuid(object_id, "propose_candidate.object_id")
        if subject_id == object_id:
            raise ValueError("a candidate needs two distinct entities")
        evidence_text = _require_evidence(evidence, "propose_candidate")
        _require_provenance(provenance, "propose_candidate")
        conn = self._require()
        _require_entities(conn, subject_id, object_id)
        candidate_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO candidates (candidate_id, kind, subject_id, object_id,"
            " status, note, evidence, provenance, created, decided)"
            " VALUES (?, ?, ?, ?, 'prior', NULL, ?, ?, ?, NULL)",
            (
                candidate_id,
                kind,
                subject_id,
                object_id,
                evidence_text,
                provenance,
                _utc_now(),
            ),
        )
        return candidate_id

    def decide_candidate(
        self,
        candidate_id: str,
        decision: str,
        *,
        provenance: str,
        note: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> str | None:
        """Review a prior candidate. Confirming records the reviewed
        claim as a relationship (returning its id); rejecting records
        the refusal. Both outcomes stamp the decision time, reviewer,
        and note; a decided candidate never flips (corrections are new
        candidates, never rewrites)."""
        candidate_id = _require_uuid(candidate_id, "decide_candidate.candidate_id")
        if decision not in ("confirmed", "rejected"):
            raise ValueError(
                f"decision must be 'confirmed' or 'rejected', not {decision!r}"
            )
        _require_provenance(provenance, "decide_candidate")
        _validate_optional_text(note, "decide_candidate.note")
        evidence_text = (
            _require_evidence(evidence, "decide_candidate")
            if evidence is not None
            else None
        )
        conn = self._require()
        row = conn.execute(
            "SELECT * FROM candidates WHERE candidate_id = ?", (candidate_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown candidate {candidate_id}")
        if row["status"] != "prior":
            raise ValueError(
                f"candidate {candidate_id} is already {row['status']}; "
                "decisions never flip -- record a new candidate instead"
            )
        now = _utc_now()
        if evidence_text is not None:
            merged = {
                **json.loads(row["evidence"]),
                **json.loads(evidence_text),
            }
            conn.execute(
                "UPDATE candidates SET evidence = ? WHERE candidate_id = ?",
                (canonical_json(merged), candidate_id),
            )
        conn.execute(
            "UPDATE candidates SET status = ?, note = COALESCE(?, note),"
            " provenance = ?, decided = ? WHERE candidate_id = ?",
            (decision, note, provenance, now, candidate_id),
        )
        relationship_id: str | None = None
        if decision == "confirmed":
            relationship_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO relationships (relationship_id, kind, source_id,"
                " target_id, uncertain, evidence, provenance, created,"
                " effective_date)"
                " VALUES (?, ?, ?, ?, 0,"
                " (SELECT evidence FROM candidates WHERE candidate_id = ?),"
                " ?, ?, NULL)",
                (
                    relationship_id,
                    row["kind"],
                    row["subject_id"],
                    row["object_id"],
                    candidate_id,
                    provenance,
                    now,
                ),
            )
        return relationship_id

    def record_byte_alias(
        self, digest_a: str, digest_b: str, *, provenance: str
    ) -> str:
        """Record that two representations are byte-identical. Both
        digests must be lowercase 64-hex SHA-256 values; byte equality
        is exact-byte identity and is recorded apart from semantic
        equivalence, never as a substitute for it."""
        for name, digest in (("digest_a", digest_a), ("digest_b", digest_b)):
            text = str(digest)
            if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
                raise ValueError(
                    f"{name} must be a lowercase 64-hex sha256 digest, not {digest!r}"
                )
        if digest_a == digest_b:
            raise ValueError("a byte alias needs two distinct digests")
        _require_provenance(provenance, "record_byte_alias")
        alias_id = str(uuid.uuid4())
        self._require().execute(
            "INSERT INTO byte_aliases (alias_id, digest_a, digest_b,"
            " provenance, created) VALUES (?, ?, ?, ?, ?)",
            (alias_id, digest_a, digest_b, provenance, _utc_now()),
        )
        return alias_id
