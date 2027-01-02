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

import contextlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cquarry._atomic_files import _atomic_output
from cquarry._internal import file_sha256, remove_empty_directory, text_sha256
from cquarry.bagit import (
    BagExport,
    _check_bag,
    _empty_bag_root,
    _export_algorithms,
    _file_digests,
    _payload_name,
    _write_tags,
)
from cquarry.export import ExportFile
from cquarry.helpers import _contained_path, is_safe_file_name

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
    "export_version_bag",
    "initialize_repository",
    "manifest_digest",
]


class VersionRepoError(ValueError):
    """A refused repository operation; the message carries the reason."""


def _canonical(payload: Any) -> str:
    # indent=1 is the manifest digest form (#421 keeps it byte-stable);
    # allow_nan=False refuses NaN/Infinity instead of emitting invalid
    # JSON that later parsers would choke on.
    return json.dumps(
        payload, sort_keys=True, ensure_ascii=False, indent=1, allow_nan=False
    )


def _manifest_text(payload: Any) -> str:
    """Refuse metadata that cannot be written in canonical UTF-8 JSON."""
    try:
        text = _canonical(payload)
        text.encode("utf-8")
    except (TypeError, ValueError) as error:
        raise VersionRepoError(f"invalid manifest metadata: {error}") from error
    return text


def _schema_version_is(value: Any, expected: int) -> bool:
    # ``True == 1`` in Python, so a boolean schema version would pass a
    # bare equality check; versions are integers, never bools.
    return type(value) is int and value == expected


def _valid_manifest_objects(manifest: dict[str, Any]) -> bool:
    objects = manifest.get("objects")
    return isinstance(objects, list) and all(
        isinstance(obj, dict)
        and all(
            isinstance(obj.get(key), str) for key in ("storage_ref", "digest", "format")
        )
        for obj in objects
    )


def _repository_path(root: Path, *parts: str) -> Path:
    try:
        _contained_path(os.fspath(root), *parts)
    except (OSError, ValueError) as error:
        raise VersionRepoError(str(error)) from error
    return root.joinpath(*parts)


def _contained_object_path(root: Path, storage_ref: Any) -> Path:
    """Resolve a manifest ``storage_ref`` under the repository's
    objects/ tree, refusing separators, escapes, and links: a
    manifest's word is never proof, so every join is validated against
    the real tree."""
    parts = storage_ref.split("/") if isinstance(storage_ref, str) else None
    if (
        not parts
        or len(parts) < 2
        or parts[0] != "objects"
        or any(not is_safe_file_name(part) for part in parts)
    ):
        raise VersionRepoError(
            f"storage_ref {storage_ref!r} is not a contained objects/ path"
        )
    return _repository_path(root, *parts)


def manifest_digest(manifest: dict[str, Any]) -> str:
    """SHA-256 over the manifest's canonical form minus the wall-clock
    ``created`` field -- two manifests that agree on everything but
    their creation moment are the same claim."""
    body = {k: v for k, v in manifest.items() if k != "created"}
    return text_sha256(_canonical(body), field="manifest")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _atomic_write(path: Path, text: str) -> None:
    """Atomically place one UTF-8 text file, fsynced before the replace."""
    with _atomic_output(path) as payload, open(payload, "w", encoding="utf-8") as f:
        f.write(text)


def _refuse_library_path(resolved: Path, what: str) -> None:
    for candidate in (resolved, *resolved.parents):
        if (candidate / "metadata.db").is_file():
            raise VersionRepoError(
                f"refusing {what} inside a Calibre library "
                f"({candidate} holds metadata.db); the root must sit "
                "outside the library tree"
            )


def initialize_repository(root: str | Path) -> Path:
    """Create the repository root. Refuses a non-directory, a non-empty
    directory, a linked root, a directory that IS a Calibre library
    (metadata.db present), and a directory inside one at any depth
    (ancestor symlinks are resolved before the walk)."""
    root = Path(root)
    if root.is_symlink() or root.is_junction():
        raise VersionRepoError(f"refusing to initialize a linked path: {root}")
    if root.exists() and not root.is_dir():
        raise VersionRepoError(
            f"refusing to initialize: {root} exists and is not a directory"
        )
    if root.exists() and any(root.iterdir()):
        raise VersionRepoError(
            f"refusing to initialize inside the non-empty directory {root}"
        )
    _refuse_library_path(root.resolve(), "a repository")
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise VersionRepoError(
            f"could not initialize repository {root}: {error}"
        ) from error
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
        try:
            marker = _repository_path(self.root, "repository.json")
            record = json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.unusable_reason = "no repository.json at the root (not initialized)"
            return
        except (OSError, ValueError) as error:
            self.unusable_reason = f"repository.json unreadable ({error})"
            return
        if not isinstance(record, dict):
            self.unusable_reason = "repository.json is not an object"
            return
        if not _schema_version_is(
            record.get("repository_schema_version"), REPOSITORY_SCHEMA_VERSION
        ):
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

    def _version_path(self, version_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", version_id or ""):
            raise VersionRepoError(
                f"{version_id!r} is not a version id (32 lowercase hex "
                "characters); ids are minted by acquire(), never guessed"
            )
        return _repository_path(self.root, "versions", f"{version_id}.json")

    def _read_manifest(self, version_id: str) -> dict[str, Any]:
        path = self._version_path(version_id)
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise VersionRepoError(f"no such version {version_id!r}") from None
        except (OSError, ValueError) as error:
            raise VersionRepoError(
                f"the manifest for {version_id!r} is unreadable ({type(error).__name__})"
            ) from error
        if (
            not isinstance(manifest, dict)
            or not _schema_version_is(
                manifest.get("manifest_schema_version"), VERSIONS_SCHEMA_VERSION
            )
            or not _valid_manifest_objects(manifest)
        ):
            raise VersionRepoError(
                f"the manifest for {version_id!r} is foreign or malformed"
            )
        return manifest

    def _iter_manifests(self) -> Iterator[tuple[Path, Any, str | None]]:
        """Every versions/*.json parsed once (#421): the shared scan the
        read verbs used to hand-roll three times. Yields
        ``(path, payload, error)`` where error is ``None``, or one of
        ``"unreadable"`` (could not parse) / ``"foreign"`` (parsed but
        not an object). Schema checking stays with the caller, whose
        findings differ."""
        try:
            versions = _repository_path(self.root, "versions")
        except VersionRepoError:
            yield self.root / "versions", None, "unreadable"
            return
        for path in versions.glob("*.json"):
            try:
                _repository_path(self.root, "versions", path.name)
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except OSError, ValueError:
                yield path, None, "unreadable"
                continue
            yield path, manifest, None if isinstance(manifest, dict) else "foreign"

    def _verify_object_bytes(self, object_path: Path, digest: str) -> None:
        found = file_sha256(os.fspath(object_path))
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
        if not isinstance(book_uuid, str) or not book_uuid.strip():
            raise VersionRepoError("book_uuid must be a non-empty string")
        if not is_safe_file_name(fmt):
            raise VersionRepoError(
                f"format {fmt!r} is not a safe single format token (no "
                "separators, '..' or absolute spellings); restore names "
                "its output file from the manifest's format"
            )
        if isinstance(receipt_digests, (str, bytes)):
            raise VersionRepoError(
                "receipt_digests must be a sequence of 64-character hex "
                "digest strings, not a bare string"
            )
        for receipt in receipt_digests:
            if not isinstance(receipt, str) or not re.fullmatch(
                r"[0-9a-f]{64}", receipt
            ):
                raise VersionRepoError(
                    f"receipt digest {receipt!r} is not a 64-character "
                    "lowercase hex digest"
                )
        if predecessor is not None:
            prior = self._read_manifest(predecessor)
            if prior.get("book_uuid") != book_uuid:
                raise VersionRepoError(
                    "the predecessor names a different book; a version "
                    "chain never crosses books"
                )
        # Validate caller metadata before staging or publishing any object.
        # The remaining manifest values are generated or validated above.
        _manifest_text(
            {
                "book_uuid": book_uuid,
                "library_uuid": library_uuid,
                "format": fmt,
                "note": note,
            }
        )
        source = Path(source_path)
        if not source.is_file():
            raise VersionRepoError(f"the source file {source} does not exist")

        import hashlib

        # One pass (#415): the source is streamed into a private staging
        # file while it is hashed, so a large acquisition reads the file
        # once instead of hashing it and reading it again. The digest is
        # taken over the bytes actually staged, so the recorded claim and
        # the stored object cannot disagree; on deduplication the staged
        # copy is discarded and the stored object's bytes are verified
        # against it instead.
        object_root = _repository_path(self.root, "objects")
        try:
            object_root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise VersionRepoError(
                f"the object could not be stored ({type(e).__name__}: {e}); "
                "nothing was recorded -- free space and retry the "
                "acquisition"
            ) from e
        try:
            with tempfile.TemporaryDirectory(
                dir=object_root, prefix=".cquarry-"
            ) as staging:
                staged = os.path.join(staging, "object")
                hasher = hashlib.sha256()
                size = 0
                try:
                    src = source.open("rb")
                except OSError as error:
                    raise VersionRepoError(
                        f"the source file could not be read ({type(error).__name__})"
                    ) from error
                with src, open(staged, "wb") as dst:
                    while True:
                        try:
                            chunk = src.read(_CHUNK)
                        except OSError as error:
                            raise VersionRepoError(
                                f"the source file could not be read ({type(error).__name__})"
                            ) from error
                        if not chunk:
                            break
                        hasher.update(chunk)
                        dst.write(chunk)
                        size += len(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                digest = hasher.hexdigest()
                storage_ref = f"objects/{digest[:2]}/{digest}"
                object_path = _contained_object_path(self.root, storage_ref)
                if object_path.is_file():
                    # identical bytes already stored: verify the STORED
                    # object against the staged digest and share it
                    self._verify_object_bytes(object_path, digest)
                else:
                    object_path.parent.mkdir(parents=True, exist_ok=True)
                    os.chmod(staged, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
                    os.replace(staged, object_path)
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
                    "storage_ref": storage_ref,
                    "provenance": provenance,
                }
            ],
            "receipt_digests": list(receipt_digests),
            "note": note,
            "role_history": [],
        }
        self._write_manifest_and_sidecar(version_id, manifest)
        return manifest

    def acquire_from_bag(
        self,
        bag_dir: str | os.PathLike[str],
        *,
        book_uuid: str,
        role: str,
        fmt: str | None = None,
        provenance: str = "verified",
        library_uuid: str | None = None,
        predecessor: str | None = None,
        receipt_digests: tuple[str, ...] = (),
        note: str = "",
    ) -> dict[str, Any]:
        """Acquire one payload file of a BagIt bag as a new version (#595).

        The bag must pass the full :func:`cquarry.bagit.verify_bag` check
        first, and the stored bytes are compared with its manifests again, so
        a file that changes in between is refused. ``fmt`` picks the payload
        file with that extension. Without it the bag must hold one payload
        file, whose extension becomes the format. The other arguments are
        those of :meth:`acquire`. The bag is never changed.
        """
        self._require()
        try:
            result, listed = _check_bag(bag_dir)
        except OSError as error:
            raise VersionRepoError(f"the bag could not be read: {error}") from error
        if not result.valid:
            shown = "; ".join(
                f"{f.code} {f.path}: {f.detail}" for f in result.findings[:3]
            )
            raise VersionRepoError(
                f"the bag is not valid ({shown}); nothing was recorded"
            )
        wanted = None if fmt is None else f".{fmt}".lower()
        names = [n for n in listed if wanted is None or n.lower().endswith(wanted)]
        if len(names) != 1:
            kind = "" if fmt is None else f"{fmt} "
            raise VersionRepoError(
                f"the bag has {len(names)} {kind}payload files, and one version "
                f"takes one file; pass fmt to choose. The bag holds: "
                f"{', '.join(list(listed)[:10]) or 'nothing'}"
            )
        (name,) = names
        if fmt is None:
            fmt = Path(name).suffix[1:].upper()
            if not fmt:
                raise VersionRepoError(
                    f"{name!r} has no extension to take a format from; pass fmt"
                )
        object_root = _repository_path(self.root, "objects")
        try:
            object_root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                dir=object_root, prefix=".cquarry-"
            ) as staging:
                staged = os.path.join(staging, "payload")
                shutil.copyfile(Path(result.path, *name.split("/")), staged)
                if _file_digests(staged, listed[name])[1] != listed[name]:
                    raise VersionRepoError(
                        f"{name!r} changed after the bag was verified; "
                        "nothing was recorded"
                    )
                return self.acquire(
                    book_uuid=book_uuid,
                    fmt=fmt,
                    source_path=staged,
                    role=role,
                    provenance=provenance,
                    library_uuid=library_uuid,
                    predecessor=predecessor,
                    receipt_digests=receipt_digests,
                    note=note,
                )
        except OSError as error:
            raise VersionRepoError(
                f"{name!r} could not be copied from the bag ({error}); "
                "nothing was recorded"
            ) from error

    def _write_manifest_and_sidecar(
        self, version_id: str, manifest: dict[str, Any]
    ) -> None:
        """Place one manifest, then its digest sidecar as the final
        commit step (#419, OCFL 1.1 E058-E062): an interrupted write or
        a silently edited manifest is caught by verify() instead of
        passing while the payload hashes still match."""
        text = _manifest_text(manifest)
        path = self._version_path(version_id)
        sidecar = _repository_path(self.root, "versions", path.name + ".sha256")
        try:
            _atomic_write(path, text)
        except OSError as error:
            raise VersionRepoError(
                f"could not store manifest {path.name}: {error}"
            ) from error
        try:
            _atomic_write(sidecar, f"{text_sha256(text)} {path.name}\n")
        except OSError as error:
            raise VersionRepoError(
                f"manifest {path.name} was stored but its digest sidecar could not be written: {error}"
            ) from error

    def set_role(self, version_id: str, role: str, *, note: str = "") -> dict[str, Any]:
        """Move a version to a new role. Every move is recorded in the
        manifest's ``role_history``; master and rejected are terminal;
        nothing else about the manifest changes."""
        self._require()
        if role not in ROLES:
            raise VersionRepoError(f"role {role!r} is not one of {', '.join(ROLES)}")
        _manifest_text({"note": note})
        manifest = self._read_manifest(version_id)
        current = manifest.get("role")
        if current not in _ROLE_TRANSITIONS:
            raise VersionRepoError(
                f"the version {version_id!r} carries unknown role {current!r}; "
                "the manifest is malformed"
            )
        history = manifest.get("role_history")
        if not isinstance(history, list):
            raise VersionRepoError(
                f"the version {version_id!r} carries a malformed role_history"
            )
        if role == current:
            return manifest
        if role not in _ROLE_TRANSITIONS[current]:
            raise VersionRepoError(
                f"a {current} version cannot become {role!r}; allowed: "
                + (", ".join(sorted(_ROLE_TRANSITIONS[current])) or "nothing")
            )
        manifest["role"] = role
        history.append({"from": current, "to": role, "at": _now(), "note": note})
        self._write_manifest_and_sidecar(version_id, manifest)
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
        for _path, manifest, error in self._iter_manifests():
            if error is not None:
                continue  # unreadable manifests are verify()'s finding
            if manifest.get("book_uuid") == book_uuid:
                out.append(manifest)
        # created descending with version_id ascending as the tie-break:
        # two stable passes, so a later reverse() cannot flip the tie.
        out.sort(key=lambda m: m.get("version_id") or "")
        out.sort(key=lambda m: m.get("created") or "", reverse=True)
        return out

    def verify(self, *, book_uuid: str | None = None) -> dict[str, Any]:
        """Re-read actual bytes for every referenced object in scope
        and report missing, corrupted, unreadable-manifest, and
        unreferenced (prune-candidate) objects. ``valid`` means no
        defect-class findings; unreferenced objects are coverage, not
        defects. Since v3.14.0 (#419) each manifest's OCFL-style digest
        sidecar is checked too: MANIFEST-DIGEST-MISMATCH is a defect
        (silent editing or bit-rot), MANIFEST-DIGEST-MISSING is
        informational on repositories that predate the sidecar."""
        self._require()
        findings: list[dict[str, Any]] = []
        # Every valid manifest contributes to ``referenced`` (the
        # whole-repo stray scan and the digest-conflict check); only
        # in-scope manifests contribute to ``scoped``, whose objects
        # get their bytes verified here.
        referenced: dict[str, set[str]] = {}
        scoped: dict[str, set[str]] = {}
        versions = 0
        for path, manifest, error in self._iter_manifests():
            if error == "unreadable":
                findings.append({"code": "MANIFEST-UNREADABLE", "path": path.name})
                continue
            if (
                error == "foreign"
                or not _schema_version_is(
                    manifest.get("manifest_schema_version"), VERSIONS_SCHEMA_VERSION
                )
                or not _valid_manifest_objects(manifest)
            ):
                findings.append({"code": "MANIFEST-FOREIGN", "path": path.name})
                continue
            in_scope = not book_uuid or manifest.get("book_uuid") == book_uuid
            for obj in manifest.get("objects") or []:
                ref = obj.get("storage_ref") or ""
                referenced.setdefault(ref, set()).add(obj.get("digest") or "")
                if in_scope:
                    scoped.setdefault(ref, set()).add(obj.get("digest") or "")
            if not in_scope:
                continue
            versions += 1
            # A legacy repository can lack a digest sidecar. A present
            # but unreadable sidecar is a defect, as is a digest mismatch.
            try:
                sidecar_path = _repository_path(
                    self.root, "versions", path.name + ".sha256"
                )
                sidecar = sidecar_path.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                findings.append({"code": "MANIFEST-DIGEST-MISSING", "path": path.name})
                continue
            except OSError, ValueError:
                findings.append({"code": "MANIFEST-DIGEST-MISMATCH", "path": path.name})
                continue
            try:
                manifest_text = _repository_path(
                    self.root, "versions", path.name
                ).read_text(encoding="utf-8")
            except OSError, ValueError:
                findings.append({"code": "MANIFEST-UNREADABLE", "path": path.name})
                continue
            expected_digest, _, rest = sidecar.partition(" ")
            if (
                not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
                or rest.strip() != path.name
                or text_sha256(manifest_text) != expected_digest
            ):
                findings.append({"code": "MANIFEST-DIGEST-MISMATCH", "path": path.name})
        for storage_ref, digests in sorted(scoped.items()):
            try:
                object_path = _contained_object_path(self.root, storage_ref)
            except VersionRepoError as e:
                findings.append(
                    {
                        "code": "OBJECT-UNSAFE-REF",
                        "storage_ref": storage_ref,
                        "reason": str(e),
                    }
                )
                continue
            if not object_path.is_file():
                findings.append({"code": "OBJECT-MISSING", "storage_ref": storage_ref})
                continue
            for digest in sorted(digests):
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
        stray = []
        try:
            object_root = _repository_path(self.root, "objects")
        except VersionRepoError as error:
            findings.append(
                {
                    "code": "OBJECT-UNSAFE-REF",
                    "storage_ref": "objects",
                    "reason": str(error),
                }
            )
        else:
            for directory, subdirs, filenames in object_root.walk():
                subdirs[:] = [
                    name
                    for name in subdirs
                    if not name.startswith(".cquarry-")
                    and not (directory / name).is_symlink()
                    and not (directory / name).is_junction()
                ]
                for name in filenames:
                    if re.fullmatch(r"[0-9a-f]{64}\.tmp-[0-9]+", name):
                        continue  # staging left by an older writer
                    path = directory / name
                    ref = path.relative_to(self.root).as_posix()
                    if (
                        ref not in referenced
                        and not path.is_symlink()
                        and path.is_file()
                    ):
                        stray.append(ref)
        for ref in sorted(stray):
            findings.append({"code": "OBJECT-UNREFERENCED", "storage_ref": ref})
        defect_codes = {
            "OBJECT-MISSING",
            "OBJECT-CORRUPT",
            "OBJECT-UNREADABLE",
            "OBJECT-UNSAFE-REF",
            "MANIFEST-UNREADABLE",
            "MANIFEST-FOREIGN",
            "MANIFEST-DIGEST-MISMATCH",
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
        for _path, manifest, error in self._iter_manifests():
            # foreign and malformed manifests are verify()'s finding,
            # not this plan's crash
            if (
                error is not None
                or not _schema_version_is(
                    manifest.get("manifest_schema_version"), VERSIONS_SCHEMA_VERSION
                )
                or not _valid_manifest_objects(manifest)
            ):
                continue
            version_id = manifest.get("version_id")
            if not isinstance(version_id, str):
                continue
            in_scope = not book_uuid or manifest.get("book_uuid") == book_uuid
            refs = {
                o.get("storage_ref")
                for o in manifest.get("objects") or []
                if o.get("storage_ref")
            }
            for ref in refs:
                share_index.setdefault(ref, set()).add(version_id)
            if in_scope:
                versions.append(manifest)
        rows = []
        reclaimable_bytes = 0
        for manifest in sorted(
            versions, key=lambda m: (m.get("created") or "", m.get("version_id") or "")
        ):
            vid = manifest["version_id"]
            refs = sorted(
                {
                    o.get("storage_ref")
                    for o in manifest.get("objects") or []
                    if o.get("storage_ref")
                }
            )
            shared = sorted(
                {
                    other
                    for ref in refs
                    for other in share_index.get(ref, set())
                    if other != vid
                }
            )
            # An object is reclaimable only when NO other version
            # references IT -- in scope or out, per object and not per
            # manifest. Shared storage is protected by any referencing
            # version, wherever it sits.
            reclaimable = [
                ref for ref in refs if not (share_index.get(ref, set()) - {vid})
            ]
            for ref in reclaimable:
                try:
                    object_path = _contained_object_path(self.root, ref)
                except VersionRepoError:
                    continue  # an uncontainable ref holds no plan bytes
                if object_path.is_file():
                    reclaimable_bytes += object_path.stat().st_size
            rows.append(
                {
                    "version_id": vid,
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
        if target.is_symlink() or target.is_junction():
            raise VersionRepoError(f"the restore target {target} is a linked path")
        if target.exists() and not target.is_dir():
            raise VersionRepoError(
                f"the restore target {target} exists and is not a directory"
            )
        if target.exists() and any(target.iterdir()):
            raise VersionRepoError(
                f"the restore target {target} exists and is not empty; "
                "restore writes new copies only"
            )
        rows = []
        for obj in manifest.get("objects") or []:
            fmt_name = obj.get("format")
            digest = obj.get("digest")
            # the manifest's format names a file restore() will write;
            # a traversal spelling must not leave the target
            if not is_safe_file_name(fmt_name) or not isinstance(digest, str):
                raise VersionRepoError(
                    f"the manifest names format {fmt_name!r} or a non-string "
                    "digest, which restore cannot turn into a safe "
                    "filename; restore refused"
                )
            object_path = _contained_object_path(self.root, obj.get("storage_ref"))
            available = object_path.is_file()
            rows.append(
                {
                    "format": fmt_name,
                    "digest": digest,
                    "size": obj.get("size"),
                    "from": obj.get("storage_ref"),
                    "to": (target / f"{fmt_name}.{digest[:12]}").as_posix()
                    if available
                    else None,
                    "available": available,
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
        missing = [row for row in plan["objects"] if not row["available"]]
        if missing:
            raise VersionRepoError(
                f"the object {missing[0]['digest'][:12]} is missing from the "
                "repository; restore refused"
            )
        target = Path(plan["target"])
        # remember what existed before the mkdir so a mid-copy failure
        # can remove exactly what this restore created
        pre_existing = {p for p in (target, *target.parents) if p.exists()}
        target.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []

        try:
            for row in plan["objects"]:
                destination = Path(row["to"])
                source = _contained_object_path(self.root, row["from"])
                with source.open("rb") as src, destination.open("wb") as dst:
                    shutil.copyfileobj(src, dst, _CHUNK)
                if file_sha256(os.fspath(destination)) != row["digest"]:
                    destination.unlink(missing_ok=True)
                    raise VersionRepoError(
                        f"the restored copy of {row['digest'][:12]} did not "
                        "verify; the partial file was removed"
                    )
                written.append(destination)
        except BaseException:
            # a multi-object restore that fails partway leaves nothing
            # behind: every file it wrote goes, then its own directories
            for p in written:
                p.unlink(missing_ok=True)
            created = sorted(
                (p for p in (target, *target.parents) if p not in pre_existing),
                key=lambda p: len(p.parts),
                reverse=True,
            )
            for d in created:
                try:
                    d.rmdir()
                except OSError:
                    break  # something external landed inside; stop pruning
            raise
        return written


def export_version_bag(
    repo: VersionRepo,
    version_id: str,
    destination: str | os.PathLike[str],
    *,
    algorithms: Iterable[str] = ("sha256",),
) -> BagExport:
    """Write one version as a BagIt 1.0 bag in a new or empty directory (#595).

    The payload is ``data/<digest start>.<format>``, verified against the
    version's manifest as it is copied. ``bag-info.txt`` names the book, the
    version, and its role, and ``metadata/version.json`` is the whole manifest.
    No Calibre library is needed, and a destination inside one or inside the
    repository is refused. ``bagit.txt`` is written last, and a failed export
    removes what it wrote. In the result, each file's ``book_id`` is 0.
    """
    chosen = _export_algorithms(algorithms)
    manifest = repo.manifest(version_id)
    try:
        root = _empty_bag_root(destination)
    except OSError as error:
        raise VersionRepoError(str(error)) from error
    _refuse_library_path(root, "a bag")
    if root.is_relative_to(repo.root.resolve()):
        raise VersionRepoError(f"refusing a bag inside the repository: {root}")
    plan = repo.restore_plan(version_id, root / "data")["objects"]
    if not plan:
        raise VersionRepoError(f"the version {version_id!r} holds no objects")
    tags = {"metadata/version.json": _manifest_text(manifest).encode()}
    info = [
        f"{label}: {' '.join(str(value).split())}"
        for label, value in (
            ("Calibre-Library-UUID", manifest.get("library_uuid")),
            ("Calibre-Book-UUID", manifest.get("book_uuid")),
            ("Version-ID", version_id),
            ("Version-Role", manifest.get("role")),
        )
        if value
    ]
    # Restored names end in a digest; a bag's files should open in a reader.
    targets = {
        row["to"]: root / "data" / f"{row['digest'][:12]}.{row['format'].lower()}"
        for row in plan
        if row["available"]
    }
    sources = {
        _payload_name(root, targets[row["to"]]): _contained_object_path(
            repo.root, row["from"]
        )
        for row in plan
        if row["available"]
    }
    missing = [path for path in (root, *root.parents) if not path.exists()]
    with contextlib.ExitStack() as rollback:
        for directory in reversed(missing):
            rollback.callback(remove_empty_directory, directory)
        rollback.callback(remove_empty_directory, root / "data")
        for target in targets.values():
            rollback.callback(target.unlink, missing_ok=True)
        for restored in repo.restore(version_id, root / "data"):
            rollback.callback(restored.unlink, missing_ok=True)
            os.replace(restored, targets[restored.as_posix()])
        payload = {name: root / name for name in sources}
        total = _write_tags(root, payload, chosen, info, tags, rollback)
        rollback.pop_all()
    return BagExport(
        path=root,
        algorithms=chosen,
        files=tuple(
            ExportFile(0, root / name, source) for name, source in sources.items()
        ),
        payload_bytes=total,
        tag_files=tuple(root / name for name in sorted(tags)),
    )
