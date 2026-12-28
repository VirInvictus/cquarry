"""The version repository (#389): an opt-in, separately rooted local
store for retained representations -- immutable masters (as accepted
or acquired, never a claim of publisher authenticity), accepted
reading copies, derived alternatives, and held/rejected candidates.

Contract shape:

* The root is explicitly configured and NEVER inside a Calibre
  library; nothing here writes metadata.db, a book file, or a library
  directory. Objects are content-addressed by their own SHA-256 and
  deduplicated by identical bytes ONLY within this repository root,
  and only after the stored bytes are re-read and verified -- a
  manifest's word is never proof. The live library file is never
  hardlinked or aliased; every acquisition copies bytes.
* Versions are immutable manifests (role transitions rewrite the
  manifest atomically and append to an in-manifest ``role_history``;
  nothing is silently rewritten). ``master`` and ``rejected`` are
  terminal roles. Every manifest names its predecessor, its library
  and book UUIDs (recorded provenance, not identity), and optionally
  the digests of the #304 receipts that witnessed it.
* The read side treats a missing or foreign root as recorded coverage
  (``available is False``), never an empty answer. Every refusal is a
  strict ``VersionRepoError`` with a stated reason.

Honesty rules: retention is a DRY RUN ONLY in this release -- the plan
reports affected objects, sharing, unique recoverable copies and
bytes, and never deletes (prune execution is separately authorized
consumer work). Restore writes NEW files into a caller-named target
that must not exist; a live representation switch is a separate gated
decision. A hash proves byte identity, not authorship or literary
completeness. The layout is deliberately minimal; an OCFL 1.1 adapter
is an explicit future evaluation, not a silent format invention.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VERSIONS_SCHEMA_VERSION = 1
REPOSITORY_SCHEMA_VERSION = 1

ROLES = ("master", "accepted", "derived", "held", "rejected")
# provenance reuses the #304 vocabulary; "planned" is not a stored
# object state here (a candidate becomes held/derived once bytes land).
PROVENANCES = ("verified", "derived", "legacy")

#: Allowed role transitions. ``master`` and ``rejected`` are terminal;
#: every other move is recorded in the manifest's ``role_history``.
_ROLE_TRANSITIONS = {
    "master": frozenset(),
    "rejected": frozenset(),
    "held": frozenset({"accepted", "rejected"}),
    "derived": frozenset({"accepted", "rejected"}),
    "accepted": frozenset({"held"}),
}

_CHUNK = 1 << 20

__all__ = [
    "PROVENANCES",
    "REPOSITORY_SCHEMA_VERSION",
    "ROLES",
    "VERSIONS_SCHEMA_VERSION",
    "VersionRepo",
    "VersionRepoError",
    "initialize_repository",
    "manifest_digest",
]


class VersionRepoError(ValueError):
    """A refused repository operation; the message carries the reason."""


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=1)


def manifest_digest(manifest: dict[str, Any]) -> str:
    """SHA-256 over the manifest's canonical form minus the wall-clock
    ``created`` field -- two manifests that agree on everything but
    their creation moment are the same claim."""
    import hashlib

    body = {k: v for k, v in manifest.items() if k != "created"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _atomic_write(path: Path, text: str, *, readonly: bool = False) -> None:
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if readonly:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def initialize_repository(root: str | Path) -> Path:
    """Create the repository root. Refuses a non-empty directory, a
    directory that IS a Calibre library (metadata.db present), and a
    directory directly inside one."""
    root = Path(root)
    if root.exists() and any(root.iterdir()):
        raise VersionRepoError(
            f"refusing to initialize inside the non-empty directory {root}"
        )
    for candidate in (root, root.parent):
        if (candidate / "metadata.db").is_file():
            raise VersionRepoError(
                f"refusing a repository inside a Calibre library "
                f"({candidate} holds metadata.db); the root must sit "
                "outside the library tree"
            )
    root.mkdir(parents=True, exist_ok=True)
    record = {
        "repository_schema_version": REPOSITORY_SCHEMA_VERSION,
        "repository_uuid": uuid.uuid4().hex,
        "created": _now(),
    }
    _atomic_write(root / "repository.json", _canonical(record))
    (root / "objects").mkdir(exist_ok=True)
    (root / "versions").mkdir(exist_ok=True)
    return root


class VersionRepo:
    """The read/write surface over one repository root. Construction
    never raises for a missing or foreign root: ``available`` reports
    recorded coverage, and the verbs refuse with the reason."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.available = False
        self.unusable_reason: str | None = None
        self.repository_uuid: str | None = None
        marker = self.root / "repository.json"
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.unusable_reason = "no repository.json at the root (not initialized)"
            return
        except (json.JSONDecodeError, OSError) as e:
            self.unusable_reason = f"repository.json unreadable ({type(e).__name__})"
            return
        if not isinstance(record, dict):
            self.unusable_reason = "repository.json is not an object"
            return
        if record.get("repository_schema_version") != REPOSITORY_SCHEMA_VERSION:
            self.unusable_reason = (
                f"repository schema {record.get('repository_schema_version')!r} "
                f"is not {REPOSITORY_SCHEMA_VERSION}"
            )
            return
        self.repository_uuid = record.get("repository_uuid")
        self.available = True

    # -- internals ---------------------------------------------------------

    def _require(self) -> None:
        if not self.available:
            raise VersionRepoError(
                f"the repository at {self.root} is unavailable: {self.unusable_reason}"
            )

    def _object_path(self, digest: str) -> Path:
        return self.root / "objects" / digest[:2] / digest

    def _version_path(self, version_id: str) -> Path:
        import re

        if not re.fullmatch(r"[0-9a-f]{32}", version_id or ""):
            raise VersionRepoError(
                f"{version_id!r} is not a version id (32 lowercase hex "
                "characters); ids are minted by acquire(), never guessed"
            )
        return self.root / "versions" / f"{version_id}.json"

    def _read_manifest(self, version_id: str) -> dict[str, Any]:
        path = self._version_path(version_id)
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise VersionRepoError(f"no such version {version_id!r}") from None
        except (json.JSONDecodeError, OSError) as e:
            raise VersionRepoError(
                f"the manifest for {version_id!r} is unreadable ({type(e).__name__})"
            ) from e
        if not isinstance(manifest, dict) or (
            manifest.get("manifest_schema_version") != VERSIONS_SCHEMA_VERSION
        ):
            raise VersionRepoError(
                f"the manifest for {version_id!r} is foreign or malformed"
            )
        return manifest

    def _write_staged_object(self, source: Path, digest: str) -> int:
        """Copy the source through a staging file while hashing, then
        place it under its content address. Returns the byte size. The
        live source file is only ever READ; the stored object is a new
        private copy (never a hardlink)."""
        object_path = self._object_path(digest)
        if object_path.is_file():
            self._verify_object_bytes(object_path, digest)
            return object_path.stat().st_size
        object_path.parent.mkdir(parents=True, exist_ok=True)
        staged = object_path.with_name(object_path.name + f".tmp-{os.getpid()}")
        import hashlib

        hasher = hashlib.sha256()
        size = 0
        try:
            with source.open("rb") as src, staged.open("wb") as dst:
                while True:
                    chunk = src.read(_CHUNK)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    dst.write(chunk)
                    size += len(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            if hasher.hexdigest() != digest:
                raise VersionRepoError(
                    "the source's bytes changed while the copy was being "
                    "taken; nothing was recorded -- re-run the acquisition"
                )
            os.chmod(staged, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            os.replace(staged, object_path)
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
        return size

    def _verify_object_bytes(self, object_path: Path, digest: str) -> None:
        import hashlib

        hasher = hashlib.sha256()
        with object_path.open("rb") as f:
            for chunk in iter(lambda: f.read(_CHUNK), b""):
                hasher.update(chunk)
        found = hasher.hexdigest()
        if found != digest:
            raise VersionRepoError(
                f"the stored object {digest[:12]} does not match its own "
                f"content digest ({found[:12]}): the repository is "
                "corrupted; nothing was recorded"
            )

    # -- write side ----------------------------------------------------------

    def acquire(
        self,
        *,
        book_uuid: str,
        fmt: str,
        source_path: str | Path,
        role: str,
        provenance: str = "verified",
        library_uuid: str | None = None,
        predecessor: str | None = None,
        receipt_digests: tuple[str, ...] = (),
        note: str = "",
    ) -> dict[str, Any]:
        """Copy one file into the repository under a new version
        manifest. Identical bytes already stored are verified and
        shared; distinct bytes are new objects. Storage failure leaves
        no manifest and no partial object: the acquisition simply did
        not happen, and the source file is untouched."""
        self._require()
        if role not in ROLES:
            raise VersionRepoError(f"role {role!r} is not one of {', '.join(ROLES)}")
        if provenance not in PROVENANCES:
            raise VersionRepoError(
                f"provenance {provenance!r} is not one of {', '.join(PROVENANCES)}"
            )
        if predecessor is not None:
            prior = self._read_manifest(predecessor)
            if prior.get("book_uuid") != book_uuid:
                raise VersionRepoError(
                    "the predecessor names a different book; a version "
                    "chain never crosses books"
                )
        source = Path(source_path)
        if not source.is_file():
            raise VersionRepoError(f"the source file {source} does not exist")

        import hashlib

        # Hash the source first; the staged copy re-hashes what it
        # actually wrote and refuses on any divergence.
        hasher = hashlib.sha256()
        size = 0
        try:
            with source.open("rb") as f:
                for chunk in iter(lambda: f.read(_CHUNK), b""):
                    hasher.update(chunk)
                    size += len(chunk)
        except OSError as e:
            raise VersionRepoError(
                f"the source file could not be read ({type(e).__name__})"
            ) from e
        digest = hasher.hexdigest()
        try:
            self._write_staged_object(source, digest)
        except VersionRepoError:
            raise
        except OSError as e:
            # a full disk or an unwritable root records NOTHING: no
            # manifest, no partial object, and the source is untouched
            raise VersionRepoError(
                f"the object could not be stored ({type(e).__name__}: {e}); "
                "nothing was recorded -- free space and retry the "
                "acquisition"
            ) from e

        version_id = uuid.uuid4().hex
        manifest = {
            "manifest_schema_version": VERSIONS_SCHEMA_VERSION,
            "version_id": version_id,
            "book_uuid": book_uuid,
            "library_uuid": library_uuid,
            "role": role,
            "created": _now(),
            "predecessor": predecessor,
            "objects": [
                {
                    "format": fmt,
                    "algorithm": "sha256",
                    "digest": digest,
                    "size": size,
                    "storage_ref": f"objects/{digest[:2]}/{digest}",
                    "provenance": provenance,
                }
            ],
            "receipt_digests": list(receipt_digests),
            "note": note,
            "role_history": [],
        }
        _atomic_write(self._version_path(version_id), _canonical(manifest))
        return manifest

    def set_role(self, version_id: str, role: str, *, note: str = "") -> dict[str, Any]:
        """Move a version to a new role. Every move is recorded in the
        manifest's ``role_history``; master and rejected are terminal;
        nothing else about the manifest changes."""
        self._require()
        if role not in ROLES:
            raise VersionRepoError(f"role {role!r} is not one of {', '.join(ROLES)}")
        manifest = self._read_manifest(version_id)
        current = manifest.get("role")
        if role == current:
            return manifest
        if role not in _ROLE_TRANSITIONS[current]:
            raise VersionRepoError(
                f"a {current} version cannot become {role!r}; allowed: "
                + (", ".join(sorted(_ROLE_TRANSITIONS[current])) or "nothing")
            )
        manifest["role"] = role
        manifest["role_history"].append(
            {"from": current, "to": role, "at": _now(), "note": note}
        )
        _atomic_write(self._version_path(version_id), _canonical(manifest))
        return manifest

    # -- read side -----------------------------------------------------------

    def manifest(self, version_id: str) -> dict[str, Any]:
        self._require()
        return self._read_manifest(version_id)

    def history(self, book_uuid: str) -> list[dict[str, Any]]:
        """Every manifest for one book, newest first (created desc,
        version_id asc for determinism). An empty list is a real
        answer: this repository holds no versions of that book."""
        self._require()
        out = []
        for path in (self.root / "versions").glob("*.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError, OSError:
                continue  # unreadable manifests are verify()'s finding
            if isinstance(manifest, dict) and manifest.get("book_uuid") == book_uuid:
                out.append(manifest)
        out.sort(key=lambda m: (m.get("created") or "", m.get("version_id") or ""))
        out.reverse()
        return out

    def verify(self, *, book_uuid: str | None = None) -> dict[str, Any]:
        """Re-read actual bytes for every referenced object in scope
        and report missing, corrupted, unreadable-manifest, and
        unreferenced (prune-candidate) objects. ``valid`` means no
        defect-class findings; unreferenced objects are coverage, not
        defects."""
        self._require()
        findings: list[dict[str, Any]] = []
        referenced: dict[str, str] = {}
        versions = 0
        for path in (self.root / "versions").glob("*.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError, OSError:
                findings.append({"code": "MANIFEST-UNREADABLE", "path": path.name})
                continue
            if not isinstance(manifest, dict) or (
                manifest.get("manifest_schema_version") != VERSIONS_SCHEMA_VERSION
            ):
                findings.append({"code": "MANIFEST-FOREIGN", "path": path.name})
                continue
            if book_uuid and manifest.get("book_uuid") != book_uuid:
                continue
            versions += 1
            for obj in manifest.get("objects") or []:
                referenced[obj.get("storage_ref") or ""] = obj.get("digest") or ""
        for storage_ref, digest in sorted(referenced.items()):
            object_path = self.root / storage_ref
            if not object_path.is_file():
                findings.append({"code": "OBJECT-MISSING", "storage_ref": storage_ref})
                continue
            try:
                self._verify_object_bytes(object_path, digest)
            except VersionRepoError as e:
                findings.append(
                    {
                        "code": "OBJECT-CORRUPT",
                        "storage_ref": storage_ref,
                        "reason": str(e),
                    }
                )
            except OSError as e:
                findings.append(
                    {
                        "code": "OBJECT-UNREADABLE",
                        "storage_ref": storage_ref,
                        "reason": type(e).__name__,
                    }
                )
        stray = [
            p.relative_to(self.root).as_posix()
            for p in (self.root / "objects").rglob("*")
            if p.is_file()
            and p.relative_to(self.root).as_posix() not in referenced
            and ".tmp-" not in p.name  # this process's own staging files
        ]
        for ref in sorted(stray):
            findings.append({"code": "OBJECT-UNREFERENCED", "storage_ref": ref})
        defect_codes = {
            "OBJECT-MISSING",
            "OBJECT-CORRUPT",
            "OBJECT-UNREADABLE",
            "MANIFEST-UNREADABLE",
            "MANIFEST-FOREIGN",
        }
        return {
            "scope": book_uuid or "whole repository",
            "versions_scanned": versions,
            "findings": findings,
            "valid": not any(f["code"] in defect_codes for f in findings),
            "notes": [
                "OBJECT-UNREFERENCED rows are prune candidates, not defects: "
                + "an interrupted publish leaves the object without its manifest",
            ],
        }

    def diff(self, version_id_a: str, version_id_b: str) -> dict[str, Any]:
        """Object-level comparison of two versions: byte changes by
        format, plus role and predecessor context. Byte identity only
        -- this says nothing about semantic or literary difference."""
        self._require()
        a = self._read_manifest(version_id_a)
        b = self._read_manifest(version_id_b)
        if a.get("book_uuid") != b.get("book_uuid"):
            raise VersionRepoError("diff refuses versions of different books")
        by_format_a = {o["format"]: o for o in a.get("objects") or []}
        by_format_b = {o["format"]: o for o in b.get("objects") or []}
        rows = []
        for fmt in sorted(set(by_format_a) | set(by_format_b)):
            oa = by_format_a.get(fmt)
            ob = by_format_b.get(fmt)
            if oa is None:
                rows.append(
                    {
                        "format": fmt,
                        "status": "ADDED",
                        "digest": ob.get("digest"),
                        "size": ob.get("size"),
                    }
                )
            elif ob is None:
                rows.append(
                    {
                        "format": fmt,
                        "status": "REMOVED",
                        "digest": oa.get("digest"),
                        "size": oa.get("size"),
                    }
                )
            elif oa.get("digest") == ob.get("digest"):
                rows.append(
                    {
                        "format": fmt,
                        "status": "IDENTICAL-BYTES",
                        "digest": oa.get("digest"),
                        "size": oa.get("size"),
                    }
                )
            else:
                rows.append(
                    {
                        "format": fmt,
                        "status": "CHANGED-BYTES",
                        "digest": ob.get("digest"),
                        "size": ob.get("size"),
                        "previous_digest": oa.get("digest"),
                        "previous_size": oa.get("size"),
                    }
                )
        return {
            "version_a": version_id_a,
            "version_b": version_id_b,
            "book_uuid": a.get("book_uuid"),
            "role_a": a.get("role"),
            "role_b": b.get("role"),
            "objects": rows,
            "notes": [
                "a digest change is byte identity only; run the format's "
                + "own validator for semantic comparison",
            ],
        }

    def retention_plan(self, *, book_uuid: str | None = None) -> dict[str, Any]:
        """The dry run ONLY: per-version object references, sharing,
        unique recoverable copies and bytes for the scoped set. This
        release ships no pruning execution -- removing versions is
        separately authorized consumer work, and this plan is the
        evidence it must show first."""
        self._require()
        versions: list[dict[str, Any]] = []
        share_index: dict[str, set[str]] = {}
        for path in (self.root / "versions").glob("*.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError, OSError:
                continue
            if not isinstance(manifest, dict):
                continue
            in_scope = not book_uuid or manifest.get("book_uuid") == book_uuid
            refs = {o.get("storage_ref") for o in manifest.get("objects") or []}
            for ref in refs:
                share_index.setdefault(ref, set()).add(manifest["version_id"])
            if in_scope:
                versions.append(manifest)
        rows = []
        reclaimable_bytes = 0
        for manifest in sorted(
            versions, key=lambda m: (m.get("created") or "", m["version_id"])
        ):
            refs = sorted({o.get("storage_ref") for o in manifest.get("objects") or []})
            shared = sorted(
                other
                for ref in refs
                for other in share_index.get(ref, set())
                if other != manifest["version_id"]
            )
            # An object is reclaimable only when NO other version
            # references it -- in scope or out. Shared storage is
            # protected by any referencing version, wherever it sits.
            reclaimable = [ref for ref in refs if not shared]
            for ref in reclaimable:
                object_path = self.root / ref
                if object_path.is_file():
                    reclaimable_bytes += object_path.stat().st_size
            rows.append(
                {
                    "version_id": manifest["version_id"],
                    "book_uuid": manifest.get("book_uuid"),
                    "role": manifest.get("role"),
                    "created": manifest.get("created"),
                    "objects": refs,
                    "shared_with_versions": shared,
                    "receipt_digests": manifest.get("receipt_digests") or [],
                }
            )
        return {
            "scope": book_uuid or "whole repository",
            "versions": rows,
            "reclaimable_bytes_if_pruned": reclaimable_bytes,
            "notes": [
                "dry run only: this release never deletes; master roles "
                + "and receipt-linked versions are the policy's floor",
                "shared objects are reclaimable only when every "
                + "referencing version goes",
            ],
        }

    def restore_plan(self, version_id: str, target_dir: str | Path) -> dict[str, Any]:
        """The plan for writing a version's objects into a NEW caller-
        named directory. Refuses an existing target file set; the live
        switch over library bytes is a separate gated decision this
        module never performs."""
        self._require()
        manifest = self._read_manifest(version_id)
        target = Path(target_dir)
        if target.exists() and any(target.iterdir()):
            raise VersionRepoError(
                f"the restore target {target} exists and is not empty; "
                "restore writes new copies only"
            )
        rows = []
        for obj in manifest.get("objects") or []:
            object_path = self.root / (obj.get("storage_ref") or "")
            rows.append(
                {
                    "format": obj.get("format"),
                    "digest": obj.get("digest"),
                    "size": obj.get("size"),
                    "from": obj.get("storage_ref"),
                    "to": (
                        target / f"{obj.get('format')}.{obj.get('digest')[:12]}"
                    ).as_posix()
                    if object_path.is_file()
                    else None,
                    "available": object_path.is_file(),
                }
            )
        return {
            "version_id": version_id,
            "role": manifest.get("role"),
            "target": str(target),
            "objects": rows,
            "notes": [
                "restore writes NEW files into an empty target directory; "
                + "it never touches the library",
            ],
        }

    def restore(self, version_id: str, target_dir: str | Path) -> list[Path]:
        """Write the version's objects into a NEW caller-named
        directory, digest-verified after the copy. The library is never
        touched; making the restored copy the live representation is a
        separate, gated decision."""
        plan = self.restore_plan(version_id, target_dir)
        target = Path(plan["target"])
        target.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        import hashlib

        for row in plan["objects"]:
            if not row["available"]:
                raise VersionRepoError(
                    f"the object {row['digest'][:12]} is missing from the "
                    "repository; restore refused"
                )
            destination = Path(row["to"])
            with (
                (self.root / row["from"]).open("rb") as src,
                destination.open("wb") as dst,
            ):
                shutil.copyfileobj(src, dst, _CHUNK)
            hasher = hashlib.sha256()
            with destination.open("rb") as f:
                for chunk in iter(lambda: f.read(_CHUNK), b""):
                    hasher.update(chunk)
            if hasher.hexdigest() != row["digest"]:
                destination.unlink(missing_ok=True)
                raise VersionRepoError(
                    f"the restored copy of {row['digest'][:12]} did not "
                    "verify; the partial file was removed"
                )
            written.append(destination)
        return written
