"""The opt-in bibliographic relationship catalogue (#388).

One Calibre row, an ISBN, a publisher UID, and a title/author match all
answer different questions; imports have handled translations, advance
proofs, omnibus constituents, scans and replacement editions by
manually recording caveats that nothing could query. This module gives
those caveats a home: a local, separately rooted SQLite sidecar
(`<library>/.calrelations/relations.db`) modeling reviewed
bibliographic relationships without replacing Calibre's own schema,
making ISBN mandatory, or ever writing `metadata.db`.

The identity model is IFLA LRM-lite: works, expressions, manifestations
and items, each with a locally minted UUID, bound to Calibre books by
UUID (never by numeric row id, which moves). Relationships are typed
edges between entities; candidates are UNREVIEWED pair proposals whose
confirmation or rejection is a human act -- similarity, shared titles
and matching ISBNs are candidates, never merging authority. Exact-byte
aliases (two representations whose SHA-256 matches) are recorded
apart from semantic equivalence, because byte equality and edition
identity answer different questions again.

Honesty rules baked into the read side: a missing sidecar is recorded
coverage (`RelationStore.available is False`), never an empty answer;
every record carries its evidence, provenance, and optional effective
date, and the store never infers or normalizes taxonomy on its own.
The write side lives in the equally opt-in :mod:`cquarry.writerelations`
(read-only code never imports it); this module reads.

This module ships the contract layer only: schema, typed readers, and
the dossier view. Surface wiring (CLI dossiers, plugin adoption) is
consumer work.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from cquarry._internal import canonical_json
from cquarry.helpers import _contained_path, db_uri_ro

SCHEMA_VERSION = 1
SIDECAR_DIR = ".calrelations"
SIDECAR_NAME = "relations.db"

LEVELS = ("work", "expression", "manifestation", "item")

RELATIONSHIPS = (
    "translation-of",
    "edition-of",
    "abridged-of",
    "expanded-of",
    "advance-proof-of",
    "contains-part",
    "part-of",
    "scan-of",
    "access-copy-of",
    "restoration-of",
    "derived-package-of",
)

CANDIDATE_STATUSES = ("prior", "confirmed", "rejected")

__all__ = [
    "CANDIDATE_STATUSES",
    "LEVELS",
    "RELATIONSHIPS",
    "SCHEMA_VERSION",
    "SIDECAR_DIR",
    "SIDECAR_NAME",
    "BindingRecord",
    "ByteAliasRecord",
    "CandidateRecord",
    "EntityRecord",
    "RelationStore",
    "RelationshipRecord",
    "schema_sql",
    "sidecar_path",
]


def sidecar_path(library_path: str | Path) -> Path:
    """The catalogue sidecar's path beside a library root."""
    return Path(library_path) / SIDECAR_DIR / SIDECAR_NAME


def _validated_sidecar(path: Path) -> str:
    return _contained_path(str(path.parent.parent), SIDECAR_DIR, SIDECAR_NAME)


def schema_sql() -> str:
    """The v1 DDL, shared with the writer so the two can never drift."""
    return """
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE entities (
    entity_id TEXT PRIMARY KEY,
    level TEXT NOT NULL,
    evidence TEXT NOT NULL,
    provenance TEXT NOT NULL,
    created TEXT NOT NULL,
    effective_date TEXT
);
CREATE TABLE bindings (
    book_uuid TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    evidence TEXT NOT NULL,
    provenance TEXT NOT NULL,
    created TEXT NOT NULL,
    PRIMARY KEY (book_uuid, entity_id),
    FOREIGN KEY (entity_id) REFERENCES entities (entity_id)
);
CREATE TABLE relationships (
    relationship_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    source_id TEXT NOT NULL REFERENCES entities (entity_id),
    target_id TEXT NOT NULL REFERENCES entities (entity_id),
    uncertain INTEGER NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL,
    provenance TEXT NOT NULL,
    created TEXT NOT NULL,
    effective_date TEXT
);
CREATE TABLE candidates (
    candidate_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    subject_id TEXT NOT NULL REFERENCES entities (entity_id),
    object_id TEXT NOT NULL REFERENCES entities (entity_id),
    status TEXT NOT NULL,
    note TEXT,
    evidence TEXT NOT NULL,
    provenance TEXT NOT NULL,
    created TEXT NOT NULL,
    decided TEXT
);
CREATE TABLE byte_aliases (
    alias_id TEXT PRIMARY KEY,
    digest_a TEXT NOT NULL,
    digest_b TEXT NOT NULL,
    provenance TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE INDEX idx_bindings_entity ON bindings (entity_id);
CREATE INDEX idx_relationships_source ON relationships (source_id);
CREATE INDEX idx_relationships_target ON relationships (target_id);
CREATE INDEX idx_candidates_subject ON candidates (subject_id);
CREATE INDEX idx_candidates_object ON candidates (object_id);
CREATE INDEX idx_aliases_a ON byte_aliases (digest_a);
CREATE INDEX idx_aliases_b ON byte_aliases (digest_b);
"""


@dataclass(frozen=True)
class EntityRecord:
    entity_id: str
    level: str
    evidence: dict[str, Any]
    provenance: str
    created: str
    effective_date: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BindingRecord:
    book_uuid: str
    entity_id: str
    evidence: dict[str, Any]
    provenance: str
    created: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RelationshipRecord:
    relationship_id: str
    kind: str
    source_id: str
    target_id: str
    uncertain: bool
    evidence: dict[str, Any]
    provenance: str
    created: str
    effective_date: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CandidateRecord:
    candidate_id: str
    kind: str
    subject_id: str
    object_id: str
    status: str
    note: str | None
    evidence: dict[str, Any]
    provenance: str
    created: str
    decided: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ByteAliasRecord:
    alias_id: str
    digest_a: str
    digest_b: str
    provenance: str
    created: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _row_entity(row: sqlite3.Row) -> EntityRecord:
    return EntityRecord(
        entity_id=row["entity_id"],
        level=row["level"],
        evidence=json.loads(row["evidence"]),
        provenance=row["provenance"],
        created=row["created"],
        effective_date=row["effective_date"],
    )


def _row_binding(row: sqlite3.Row) -> BindingRecord:
    return BindingRecord(
        book_uuid=row["book_uuid"],
        entity_id=row["entity_id"],
        evidence=json.loads(row["evidence"]),
        provenance=row["provenance"],
        created=row["created"],
    )


def _row_relationship(row: sqlite3.Row) -> RelationshipRecord:
    return RelationshipRecord(
        relationship_id=row["relationship_id"],
        kind=row["kind"],
        source_id=row["source_id"],
        target_id=row["target_id"],
        uncertain=bool(row["uncertain"]),
        evidence=json.loads(row["evidence"]),
        provenance=row["provenance"],
        created=row["created"],
        effective_date=row["effective_date"],
    )


def _row_candidate(row: sqlite3.Row) -> CandidateRecord:
    return CandidateRecord(
        candidate_id=row["candidate_id"],
        kind=row["kind"],
        subject_id=row["subject_id"],
        object_id=row["object_id"],
        status=row["status"],
        note=row["note"],
        evidence=json.loads(row["evidence"]),
        provenance=row["provenance"],
        created=row["created"],
        decided=row["decided"],
    )


def _row_alias(row: sqlite3.Row) -> ByteAliasRecord:
    return ByteAliasRecord(
        alias_id=row["alias_id"],
        digest_a=row["digest_a"],
        digest_b=row["digest_b"],
        provenance=row["provenance"],
        created=row["created"],
    )


class RelationStore:
    """Read-only access to one library's relationship catalogue.

    Opens the sidecar in SQLite read-only mode (the same discipline as
    `CalibreDB`). A missing sidecar is recorded coverage: `available`
    is False and every read returns an empty-but-labelled answer, never
    a fabricated empty catalogue.
    """

    def __init__(self, library_path: str | Path):
        self.path = sidecar_path(library_path)
        self.available = False
        self._conn: sqlite3.Connection | None = None
        self.unusable_version: int | None = None
        try:
            validated = _validated_sidecar(self.path)
            self.available = Path(validated).is_file()
        except OSError, ValueError:
            return
        if self.available:
            try:
                self._conn = sqlite3.connect(db_uri_ro(validated), uri=True)
                self._conn.row_factory = sqlite3.Row
                stored = self._conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
            except sqlite3.Error, ValueError:
                # a corrupt or foreign sidecar is recorded coverage, not
                # a crash; the connection is never left open
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
                self.available = False
                self.unusable_version = None
                return
            if stored is None:
                version = None
            else:
                try:
                    version = int(stored["value"])
                except TypeError, ValueError:
                    version = None
            if version != SCHEMA_VERSION:
                self._conn.close()
                self._conn = None
                self.available = False
                self.unusable_version = version

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> RelationStore:  # noqa: PYI034 (runtime is self)
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise ValueError(
                "the relationship catalogue is unavailable "
                f"(missing or foreign-schema sidecar at {self.path}); "
                "absence of a catalogue is coverage, never an empty answer"
            )
        return self._conn

    def store_identity(self) -> dict[str, Any]:
        """Coverage facts about the sidecar itself."""
        return {
            "path": str(self.path),
            "available": self.available,
            "unusable_version": self.unusable_version,
        }

    def entity(self, entity_id: str) -> EntityRecord | None:
        row = (
            self._require()
            .execute("SELECT * FROM entities WHERE entity_id = ?", (entity_id,))
            .fetchone()
        )
        return _row_entity(row) if row else None

    def entities(self, level: str | None = None) -> list[EntityRecord]:
        """Every entity, optionally one level. Unknown levels are
        strict ValueErrors, not empty answers."""
        conn = self._require()
        if level is not None and level not in LEVELS:
            raise ValueError(
                f"unknown level {level!r}; the catalogue levels are {', '.join(LEVELS)}"
            )
        if level is None:
            rows = conn.execute("SELECT * FROM entities ORDER BY created, entity_id")
        else:
            rows = conn.execute(
                "SELECT * FROM entities WHERE level = ? ORDER BY created, entity_id",
                (level,),
            )
        return [_row_entity(r) for r in rows]

    def bindings_for_book(self, book_uuid: str) -> list[BindingRecord]:
        rows = (
            self._require()
            .execute(
                "SELECT * FROM bindings WHERE book_uuid = ? ORDER BY created, entity_id",
                (book_uuid,),
            )
            .fetchall()
        )
        return [_row_binding(r) for r in rows]

    def bindings_for_entity(self, entity_id: str) -> list[BindingRecord]:
        rows = (
            self._require()
            .execute(
                "SELECT * FROM bindings WHERE entity_id = ? ORDER BY created, book_uuid",
                (entity_id,),
            )
            .fetchall()
        )
        return [_row_binding(r) for r in rows]

    def relationships_for_entity(
        self, entity_id: str, *, direction: str = "both"
    ) -> list[RelationshipRecord]:
        """Typed edges touching one entity. `direction` is
        "outgoing", "incoming", or "both"; unknown directions are
        strict ValueErrors."""
        if direction not in ("outgoing", "incoming", "both"):
            raise ValueError("direction must be 'outgoing', 'incoming', or 'both'")
        conn = self._require()
        if direction == "outgoing":
            rows = conn.execute(
                "SELECT * FROM relationships WHERE source_id = ?"
                " ORDER BY created, relationship_id",
                (entity_id,),
            ).fetchall()
        elif direction == "incoming":
            rows = conn.execute(
                "SELECT * FROM relationships WHERE target_id = ?"
                " ORDER BY created, relationship_id",
                (entity_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM relationships WHERE source_id = ? OR target_id = ?"
                " ORDER BY created, relationship_id",
                (entity_id, entity_id),
            ).fetchall()
        return [_row_relationship(r) for r in rows]

    def candidates(self, status: str | None = None) -> list[CandidateRecord]:
        """Candidate pairs, optionally one status. Unknown statuses are
        strict ValueErrors; a candidate is never merging authority."""
        conn = self._require()
        if status is not None and status not in CANDIDATE_STATUSES:
            raise ValueError(
                f"unknown status {status!r}; candidate statuses are "
                f"{', '.join(CANDIDATE_STATUSES)}"
            )
        if status is None:
            rows = conn.execute(
                "SELECT * FROM candidates ORDER BY created, candidate_id"
            )
        else:
            rows = conn.execute(
                "SELECT * FROM candidates WHERE status = ? ORDER BY created, candidate_id",
                (status,),
            )
        return [_row_candidate(r) for r in rows]

    def aliases_for_digest(self, digest: str) -> list[ByteAliasRecord]:
        rows = (
            self._require()
            .execute(
                "SELECT * FROM byte_aliases WHERE digest_a = ? OR digest_b = ?"
                " ORDER BY created, alias_id",
                (digest, digest),
            )
            .fetchall()
        )
        return [_row_alias(r) for r in rows]

    def dossier(self, book_uuid: str) -> dict[str, Any]:
        """Everything the catalogue claims about one Calibre book UUID:
        its bindings, each bound entity's record, the typed edges within
        one bounded hop, and the candidates touching those entities.
        Byte aliases are a whole-catalogue projection (aliases_for_digest
        and graph()); a dossier does not carry them. Absence from a
        dossier means the catalogue has no claim; it never means the
        books are unrelated."""
        conn = self._require()
        bindings = self.bindings_for_book(book_uuid)
        entity_ids = sorted({b.entity_id for b in bindings})
        # One batched read per table (#415): the per-entity loops were
        # 1 + 3*K queries. The ordering rules below reproduce them
        # exactly -- entities by id, then edges and candidates walked
        # per bound entity in (created, id) order with first-owner dedup.
        if entity_ids:
            ids_json = json.dumps(entity_ids)
            bound = set(entity_ids)
            entity_rows = conn.execute(
                "SELECT * FROM entities WHERE entity_id IN"
                " (SELECT value FROM json_each(?))",
                (ids_json,),
            ).fetchall()
            entities = sorted(
                (_row_entity(r) for r in entity_rows),
                key=lambda e: e.entity_id,
            )
            rels_by_entity: dict[str, list[RelationshipRecord]] = {}
            rel_rows = conn.execute(
                "SELECT * FROM relationships WHERE source_id IN"
                " (SELECT value FROM json_each(?)) OR target_id IN"
                " (SELECT value FROM json_each(?))",
                (ids_json, ids_json),
            ).fetchall()
            for row in sorted(
                rel_rows, key=lambda r: (r["created"], r["relationship_id"])
            ):
                rec = _row_relationship(row)
                for owner in (row["source_id"], row["target_id"]):
                    if owner in bound:
                        rels_by_entity.setdefault(owner, []).append(rec)
            relationships: list[RelationshipRecord] = []
            seen: set[str] = set()
            for entity_id in entity_ids:
                for rec in rels_by_entity.get(entity_id, []):
                    if rec.relationship_id not in seen:
                        seen.add(rec.relationship_id)
                        relationships.append(rec)
            cands_by_entity: dict[str, list[CandidateRecord]] = {}
            cand_rows = conn.execute(
                "SELECT * FROM candidates WHERE subject_id IN"
                " (SELECT value FROM json_each(?)) OR object_id IN"
                " (SELECT value FROM json_each(?))",
                (ids_json, ids_json),
            ).fetchall()
            for row in sorted(
                cand_rows, key=lambda r: (r["created"], r["candidate_id"])
            ):
                rec = _row_candidate(row)
                for owner in (row["subject_id"], row["object_id"]):
                    if owner in bound:
                        cands_by_entity.setdefault(owner, []).append(rec)
            candidate_ids: set[str] = set()
            candidates: list[CandidateRecord] = []
            for entity_id in entity_ids:
                for rec in cands_by_entity.get(entity_id, []):
                    if rec.candidate_id not in candidate_ids:
                        candidate_ids.add(rec.candidate_id)
                        candidates.append(rec)
        else:
            entities = []
            relationships = []
            candidates = []
        return {
            "book_uuid": book_uuid,
            "bindings": bindings,
            "entities": entities,
            "relationships": relationships,
            "candidates": candidates,
            "coverage": {
                "entities_bound": len(entity_ids),
                "relationships_within_one_hop": len(relationships),
                "candidates_touching": len(candidates),
            },
        }

    def graph(self, *, max_nodes: int = 500) -> dict[str, Any]:
        """A bounded whole-catalogue projection: entities, bindings,
        relationships and candidates with an explicit truncation flag.
        Ordering is deterministic (created, then id) so two stores with
        the same content project identically."""
        if type(max_nodes) is not int or max_nodes < 0:
            raise ValueError(
                f"max_nodes must be a non-negative integer, not {max_nodes!r}"
            )
        conn = self._require()
        entity_rows = conn.execute(
            "SELECT * FROM entities ORDER BY created, entity_id"
        ).fetchall()
        binding_rows = conn.execute(
            "SELECT * FROM bindings ORDER BY created, book_uuid, entity_id"
        ).fetchall()
        relationship_rows = conn.execute(
            "SELECT * FROM relationships ORDER BY created, relationship_id"
        ).fetchall()
        candidate_rows = conn.execute(
            "SELECT * FROM candidates ORDER BY created, candidate_id"
        ).fetchall()
        alias_rows = conn.execute(
            "SELECT * FROM byte_aliases ORDER BY created, alias_id"
        ).fetchall()
        truncated = (
            len(entity_rows) > max_nodes
            or len(binding_rows) > max_nodes
            or len(relationship_rows) > max_nodes
            or len(candidate_rows) > max_nodes
            or len(alias_rows) > max_nodes
        )
        return {
            "entities": [_row_entity(r).to_dict() for r in entity_rows[:max_nodes]],
            "bindings": [_row_binding(r).to_dict() for r in binding_rows[:max_nodes]],
            "relationships": [
                _row_relationship(r).to_dict() for r in relationship_rows[:max_nodes]
            ],
            "candidates": [
                _row_candidate(r).to_dict() for r in candidate_rows[:max_nodes]
            ],
            "byte_aliases": [_row_alias(r).to_dict() for r in alias_rows[:max_nodes]],
            "counts": {
                "entities": len(entity_rows),
                "bindings": len(binding_rows),
                "relationships": len(relationship_rows),
                "candidates": len(candidate_rows),
                "byte_aliases": len(alias_rows),
            },
            "truncated": truncated,
            "max_nodes": max_nodes,
        }

    def evidence_digest(self) -> str:
        """A deterministic digest of the catalogue's claim CONTENT, so a
        dossier or export can name exactly which catalogue state it
        answered from (the #304 discipline: identity, not timestamps).
        Wall-clock fields (created, decided) are stripped before
        hashing: two stores holding the same claims -- reviewed at
        different moments -- digest identically."""
        import hashlib

        graph = self.graph(max_nodes=10**9)
        # graph() projects in SQL (created, id) order, but identical
        # claim sets created at different moments order differently
        # there -- so the digest re-orders every stripped section by
        # its claim identity before hashing. Bindings have no minted
        # id; (book_uuid, entity_id) is their identity.
        order_keys = {
            "entities": ("entity_id",),
            "bindings": ("book_uuid", "entity_id"),
            "relationships": ("relationship_id",),
            "candidates": ("candidate_id",),
            "byte_aliases": ("alias_id",),
        }
        for section, keys in order_keys.items():
            rows = graph[section]
            for row in rows:
                row.pop("created", None)
                row.pop("decided", None)
            rows.sort(key=lambda r, k=keys: tuple(r[key] for key in k))
        payload = canonical_json(graph)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
