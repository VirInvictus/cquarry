"""BagIt export and offline verification (RFC 8493, issue #462).

:func:`export_bag` writes books outside the library as a BagIt 1.0 bag: the
payload under ``data/``, checksum manifests, and a short description.
:func:`verify_bag` checks any such bag from its own files. It needs no Calibre
library, never writes, and never follows a link inside the bag.

Two parts of the format are left out on purpose. ``fetch.txt`` is ignored, so
the files it names are never downloaded, and only UTF-8 tag files are read.
Tag files are read strictly, except that a 0.97 bag may pad its colons. A digest proves that bytes are unchanged, not who made them.
"""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import os
import re
import stat
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from cquarry._internal import canonical_json, remove_empty_directory
from cquarry.config import VERSION
from cquarry.export import ExportFile, _write_plan, plan_export
from cquarry.helpers import is_safe_book_path

if TYPE_CHECKING:
    from cquarry.db import CalibreDB
    from cquarry.preservation import PreservationStore

__all__ = [
    "BAG_ALGORITHMS",
    "BagExport",
    "BagFinding",
    "BagVerification",
    "export_bag",
    "verify_bag",
]

# The algorithms export_bag() writes. verify_bag() also reads the older ones
# that RFC 8493 keeps for existing bags.
BAG_ALGORITHMS = ("sha256", "sha512")
_READABLE_ALGORITHMS = frozenset({*BAG_ALGORITHMS, "md5", "sha1", "sha224", "sha384"})
_VERSIONS = ("0.97", "1.0")

_EVENTS_PATH = "metadata/preservation-events.jsonl"
_DECLARATION = b"BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n"

_MANIFEST_NAME = re.compile(r"(tag)?manifest-([A-Za-z0-9]+)\.txt")
_MANIFEST_LINE = re.compile(r"([0-9A-Fa-f]+)[ \t]+(.+)", re.DOTALL)
_OXUM = re.compile(r"([0-9]{1,30})\.([0-9]{1,30})")
_INFO_LINE = re.compile(r"[^\s:](?:[^:]*[^\s:])?:(?:[ \t].*)?", re.DOTALL)
_INFO_LINE_097 = re.compile(r"[^\s:](?:[^:]*[^\s:])?[ \t]*:.*", re.DOTALL)
# str.splitlines() also breaks on characters that are legal in a filename.
_LINE_END = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True)
class BagExport:
    """A written bag. ``files`` are the payload copies under ``data/``.

    ``event_count`` is the number of preservation receipts included, and
    ``torn_event_lines`` the ledger lines that could not be read.
    """

    path: Path
    algorithms: tuple[str, ...]
    files: tuple[ExportFile, ...]
    payload_bytes: int
    tag_files: tuple[Path, ...]
    event_count: int = 0
    torn_event_lines: tuple[int, ...] = ()


@dataclass(frozen=True)
class BagFinding:
    """One defect: a stable code, the path inside the bag, and the reason."""

    code: str
    path: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible record."""
        return {"code": self.code, "path": self.path, "detail": self.detail}


@dataclass(frozen=True)
class BagVerification:
    """What one :func:`verify_bag` pass found.

    ``ok`` means nothing was wrong in what the pass checked. ``valid`` also
    requires the checksums, so it is always False for a fast or inventory pass.
    """

    path: str
    version: str | None
    fast: bool
    algorithms: tuple[str, ...]
    payload_files: int
    payload_bytes: int
    findings: tuple[BagFinding, ...]
    inventory: bool = False

    @property
    def check(self) -> Literal["full", "fast", "inventory"]:
        """Which check this was. Only a full one reads the payload."""
        if self.inventory:
            return "inventory"
        return "fast" if self.fast else "full"

    @property
    def ok(self) -> bool:
        return not self.findings

    @property
    def valid(self) -> bool:
        return self.ok and self.check == "full"

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible record."""
        return {
            "path": self.path,
            "version": self.version,
            "fast": self.fast,
            "check": self.check,
            "ok": self.ok,
            "valid": self.valid,
            "algorithms": list(self.algorithms),
            "payload_files": self.payload_files,
            "payload_bytes": self.payload_bytes,
            "findings": [finding.to_dict() for finding in self.findings],
        }


def _file_digests(path: str, algorithms: Iterable[str]) -> tuple[int, dict[str, str]]:
    """The size and every requested digest of one file, read once."""
    hashes = {
        name: hashlib.new(name, usedforsecurity=False) for name in set(algorithms)
    }
    size = 0
    with open(path, "rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            for digest in hashes.values():
                digest.update(chunk)
    return size, {name: digest.hexdigest() for name, digest in hashes.items()}


def _encode_path(path: str) -> str:
    """Escape the only three characters RFC 8493 allows to be escaped."""
    return path.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _decode_path(path: str) -> str:
    """Undo :func:`_encode_path`, leaving any other percent sign alone.

    Some tools write a bare ``%``, so only the three known escapes decode.
    """
    return re.sub(r"%(25|0[AaDd])", lambda match: chr(int(match.group(1), 16)), path)


# --- export ------------------------------------------------------------------


def _export_algorithms(algorithms: Iterable[str]) -> tuple[str, ...]:
    if isinstance(algorithms, str):
        algorithms = (algorithms,)
    chosen = tuple(dict.fromkeys(algorithms))
    unknown = [name for name in chosen if name not in BAG_ALGORITHMS]
    if unknown or not chosen:
        raise ValueError(
            f"Unknown bag algorithms {unknown!r}. Available: "
            f"{', '.join(BAG_ALGORITHMS)}"
            if unknown
            else "A bag needs at least one checksum algorithm"
        )
    return chosen


def _payload_name(root: Path, target: Path) -> str:
    """The manifest path of one planned file, refused if it cannot be listed."""
    name = target.relative_to(root).as_posix()
    try:
        name.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError(f"File name is not valid UTF-8: {name!r}") from error
    if not is_safe_book_path(name):
        raise ValueError(f"File name is not portable in a bag: {name!r}")
    return name


def _events_for(
    db: CalibreDB, store: PreservationStore, book_ids: Iterable[int]
) -> tuple[list[dict[str, Any]], tuple[int, ...]]:
    """The exported books' receipts, plus every event those receipts name.

    Receipts for other books stay out of the bag unless one is referenced,
    and the result still imports with its predecessors present.
    """
    if not os.path.exists(store.path):
        raise FileNotFoundError(f"No preservation ledger at {store.path}")
    library_uuid = db.get_library_uuid()
    if not library_uuid:
        raise ValueError("The library has no UUID, so its receipts are unknown")
    coverage = store.read(library_uuid=library_uuid)
    by_id = {receipt["event_id"]: receipt for receipt in coverage.receipts}
    books = {str(value).casefold() for value in db._book_uuids(book_ids)}
    wanted: set[str] = set()
    pending = [
        event_id
        for event_id, receipt in by_id.items()
        if str(receipt.get("record_uuid")).casefold() in books
    ]
    while pending:
        event_id = pending.pop()
        if event_id in wanted or event_id not in by_id:
            continue
        wanted.add(event_id)
        receipt = by_id[event_id]
        predecessors = receipt.get("predecessors")
        if isinstance(predecessors, list):
            pending.extend(name for name in predecessors if isinstance(name, str))
        superseded_by = receipt.get("superseded_by")
        if isinstance(superseded_by, str):
            pending.append(superseded_by)
    return [r for r in coverage.receipts if r["event_id"] in wanted], (
        coverage.torn_lines
    )


def _discard_payload(plan: Iterable[ExportFile], payload_root: Path) -> None:
    """Remove the planned copies and the directories they leave empty."""
    directories = {payload_root}
    for entry in plan:
        with contextlib.suppress(OSError):
            entry.destination.unlink()
        directories.update(
            parent
            for parent in entry.destination.parents
            if parent.is_relative_to(payload_root)
        )
    for directory in sorted(directories, key=lambda d: len(d.parts), reverse=True):
        remove_empty_directory(directory)


def _empty_bag_root(destination: str | os.PathLike[str]) -> Path:
    root = Path(destination).expanduser().resolve()
    if root.exists() and not root.is_dir():
        raise FileExistsError(f"Bag destination is not a directory: {root}")
    if root.is_dir() and any(root.iterdir()):
        raise FileExistsError(f"Bag destination is not empty: {root}")
    return root


def _write_tags(
    root: Path,
    payload: Mapping[str, Path],
    chosen: tuple[str, ...],
    info: Iterable[str],
    tags: dict[str, bytes],
    rollback: contextlib.ExitStack,
) -> int:
    """Write every tag file for a payload already in place, ``bagit.txt`` last.

    ``tags`` holds the caller's own tag files and gains the rest. Each file
    written is added to ``rollback``. Returns the payload's size.
    """
    total = 0
    lines: dict[str, list[str]] = {name: [] for name in chosen}
    for name in sorted(payload):
        size, digests = _file_digests(os.fspath(payload[name]), chosen)
        total += size
        for algorithm in chosen:
            lines[algorithm].append(f"{digests[algorithm]}  {_encode_path(name)}\n")
    for algorithm in chosen:
        tags[f"manifest-{algorithm}.txt"] = "".join(lines[algorithm]).encode()
    lead = [
        f"Bag-Software-Agent: cquarry {VERSION}",
        f"Bagging-Date: {datetime.now(UTC).date().isoformat()}",
        f"Payload-Oxum: {total}.{len(payload)}",
    ]
    tags["bag-info.txt"] = ("\n".join([*lead, *info]) + "\n").encode()
    listed = {**tags, "bagit.txt": _DECLARATION}
    for algorithm in chosen:
        tags[f"tagmanifest-{algorithm}.txt"] = "".join(
            f"{hashlib.new(algorithm, listed[name]).hexdigest()}  {name}\n"
            for name in sorted(listed)
        ).encode()
    tags["bagit.txt"] = _DECLARATION

    for name, data in tags.items():
        target = root / name
        if not target.parent.exists():
            target.parent.mkdir()
            rollback.callback(remove_empty_directory, target.parent)
        with open(target, "xb") as stream:
            rollback.callback(target.unlink)
            stream.write(data)
    return total


def export_bag(
    db: CalibreDB,
    book_ids: Iterable[int],
    destination: str | os.PathLike[str],
    *,
    algorithms: Iterable[str] = ("sha256",),
    include_preservation: PreservationStore | None = None,
    **export_options: Any,
) -> BagExport:
    """Export books as a BagIt 1.0 bag in a new or empty directory.

    ``export_options`` are those of :func:`cquarry.export.plan_export`, which
    also supplies the collision and outside-the-library checks. The digests
    are read back from the copies. ``bagit.txt`` is written last, so an
    interrupted export is never mistaken for a bag, and a failed one removes
    what it wrote.

    ``include_preservation`` adds the exported books' receipts, with any
    events they name, as ``metadata/preservation-events.jsonl``.
    """
    chosen = _export_algorithms(algorithms)
    book_ids = tuple(dict.fromkeys(book_ids))
    root = _empty_bag_root(destination)
    payload_root = root / "data"
    plan = plan_export(db, book_ids, payload_root, **export_options)
    if not plan:
        raise ValueError("The selected books have no files to put in a bag")
    names = {_payload_name(root, entry.destination): entry for entry in plan}
    tags: dict[str, bytes] = {}
    events: list[dict[str, Any]] = []
    torn: tuple[int, ...] = ()
    if include_preservation is not None:
        events, torn = _events_for(db, include_preservation, book_ids)
        tags[_EVENTS_PATH] = "".join(canonical_json(r) + "\n" for r in events).encode()
    library_uuid = " ".join(str(db.get_library_uuid() or "").split())
    missing = [path for path in (root, *root.parents) if not path.exists()]

    with contextlib.ExitStack() as rollback:
        for directory in reversed(missing):
            rollback.callback(remove_empty_directory, directory)
        _write_plan(db, plan, payload_root)
        rollback.callback(_discard_payload, plan, payload_root)

        payload = {name: entry.destination for name, entry in names.items()}
        info = [f"Calibre-Library-UUID: {library_uuid}"] if library_uuid else []
        total = _write_tags(root, payload, chosen, info, tags, rollback)
        rollback.pop_all()
    return BagExport(
        path=root,
        algorithms=chosen,
        files=plan,
        payload_bytes=total,
        tag_files=tuple(root / name for name in sorted(tags)),
        event_count=len(events),
        torn_event_lines=torn,
    )


# --- verification ------------------------------------------------------------


class _Bag:
    """One bag being checked. Manifest paths only look up scanned files, so
    no path written in a bag is ever opened."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.findings: list[BagFinding] = []
        self.files: dict[str, int] = {}
        self.directories: set[str] = set()
        self.refused: set[str] = set()
        self._scan()

    def report(self, code: str, path: str, detail: str) -> None:
        shown = path.encode("utf-8", "backslashreplace").decode()
        self.findings.append(BagFinding(code, shown, detail))

    def _scan(self) -> None:
        pending = [""]
        while pending:
            prefix = pending.pop()
            try:
                with os.scandir(os.path.join(self.root, prefix)) as entries:
                    found = sorted(entries, key=lambda entry: entry.name)
            except OSError as error:
                self.report("BAG-UNREADABLE", prefix.rstrip("/"), str(error.strerror))
                continue
            for entry in found:
                name = prefix + entry.name
                try:
                    linked = entry.is_symlink() or entry.is_junction()
                    if not linked and entry.is_dir(follow_symlinks=False):
                        self.directories.add(name)
                        pending.append(name + "/")
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError as error:
                    self.refused.add(name)
                    self.report("BAG-UNREADABLE", name, str(error.strerror))
                    continue
                if linked or not stat.S_ISREG(info.st_mode):
                    self.refused.add(name)
                    reason = "is a link" if linked else "is not a regular file"
                    self.report("BAG-UNSAFE-PATH", name, reason)
                else:
                    self.files[name] = info.st_size

    def digests(self, name: str, algorithms: Iterable[str]) -> dict[str, str] | None:
        try:
            return _file_digests(os.path.join(self.root, name), algorithms)[1]
        except OSError as error:
            self.report("BAG-UNREADABLE", name, str(error.strerror))
            return None

    def tag_lines(self, name: str) -> list[str] | None:
        """The lines of one UTF-8 tag file, or None after reporting why not."""
        try:
            with open(os.path.join(self.root, name), "rb") as stream:
                data = stream.read()
        except OSError as error:
            self.report("BAG-UNREADABLE", name, str(error.strerror))
            return None
        if data.startswith(codecs.BOM_UTF8):
            self.report("BAG-INVALID-TAG", name, "starts with a byte order mark")
            return None
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self.report("BAG-INVALID-TAG", name, "is not valid UTF-8")
            return None
        lines = _LINE_END.split(text)
        return lines[:-1] if lines[-1] == "" else lines

    def declaration(self) -> tuple[str | None, bool]:
        """The declared version, and whether the tag files can be read."""
        name = "bagit.txt"
        if name not in self.files:
            if name not in self.refused:
                self.report("BAG-MISSING-TAG", name, "the bag has no declaration")
            return None, True
        lines = self.tag_lines(name)
        if lines is None:
            return None, True
        fields = [
            re.fullmatch(rf"{label}[ \t]*:[ \t]*(\S+)[ \t]*", line)
            for label, line in zip(
                ("BagIt-Version", "Tag-File-Character-Encoding"), lines, strict=False
            )
        ]
        if len(lines) != 2 or None in fields:
            self.report("BAG-INVALID-TAG", name, "is not a BagIt declaration")
            return None, True
        version, encoding = (match.group(1) for match in fields if match)
        if version == "1.0" and lines != [
            "BagIt-Version: 1.0",
            f"Tag-File-Character-Encoding: {encoding}",
        ]:
            self.report("BAG-INVALID-TAG", name, "has extra or missing whitespace")
        if version not in _VERSIONS:
            self.report("BAG-INVALID-TAG", name, f"unsupported version {version!r}")
        try:
            readable = codecs.lookup(encoding).name == "utf-8"
        except LookupError, ValueError:  # ValueError: a NUL in the name
            readable = False
        if not readable:
            self.report("BAG-INVALID-TAG", name, f"unsupported encoding {encoding!r}")
        return version, readable

    def check_info(self, version: str | None, fast: bool) -> None:
        name = "bag-info.txt"
        lines = self.tag_lines(name) if name in self.files else []
        if lines is None:
            return
        # An indented line continues the previous value, including the linebreak.
        fields: list[list[str]] = []
        for line in lines:
            if line.startswith((" ", "\t")):
                if not fields:
                    self.report("BAG-INVALID-TAG", name, "continuation without a field")
                    return
                fields[-1].append(line.lstrip(" \t"))
            elif line.strip():
                pattern = _INFO_LINE_097 if version == "0.97" else _INFO_LINE
                if not pattern.fullmatch(line):
                    self.report(
                        "BAG-INVALID-TAG", name, f"malformed line {line[:80]!r}"
                    )
                    return
                fields.append([line])
        values = []
        for first, *continuations in fields:
            label, _, value = first.partition(":")
            if label.strip().casefold() == "payload-oxum":
                value = value.strip() if version == "0.97" else value[1:]
                values.append("\n".join([value, *continuations]))
        if not values:
            if fast:
                self.report("BAG-MISSING-OXUM", name, "a fast check needs Payload-Oxum")
            return
        match = _OXUM.fullmatch(values[0])
        if len(values) > 1 or match is None:
            self.report(
                "BAG-INVALID-TAG", name, "Payload-Oxum is repeated or malformed"
            )
            return
        sizes = [size for path, size in self.files.items() if path.startswith("data/")]
        declared = (int(match.group(1)), int(match.group(2)))
        if declared != (sum(sizes), len(sizes)):
            self.report(
                "BAG-OXUM-MISMATCH",
                name,
                f"declares {values[0]}, found {sum(sizes)}.{len(sizes)}",
            )

    def entries(self, manifest: str, algorithm: str, tag: bool) -> dict[str, str]:
        """``{path: digest}`` from one manifest, without its bad lines."""
        out: dict[str, str] = {}
        width = (
            hashlib.new(algorithm, usedforsecurity=False).digest_size * 2
            if algorithm in _READABLE_ALGORITHMS
            else None
        )
        for number, line in enumerate(self.tag_lines(manifest) or (), 1):
            if not line.strip():
                continue
            match = _MANIFEST_LINE.fullmatch(line)
            if match is None or width not in (None, len(match.group(1))):
                self.report("BAG-INVALID-TAG", manifest, f"line {number} is malformed")
                continue
            path = _decode_path(match.group(2))
            if not is_safe_book_path(path) or (
                not tag and not path.startswith("data/")
            ):
                self.report("BAG-UNSAFE-PATH", path, f"{manifest} line {number}")
            elif tag and path.startswith("data/"):
                self.report(
                    "BAG-INVALID-TAG", manifest, f"line {number} lists a payload file"
                )
            elif tag and re.fullmatch(r"tagmanifest-[A-Za-z0-9]+\.txt", path):
                self.report(
                    "BAG-INVALID-TAG", manifest, f"line {number} lists a tag manifest"
                )
            elif path in out:
                self.report(
                    "BAG-INVALID-TAG", manifest, f"line {number} repeats {path!r}"
                )
            else:
                out[path] = match.group(1).lower()
        return out


def _match_names(listed: Iterable[str], present: Iterable[str]) -> dict[str, str]:
    """Pair listed names with scanned ones, allowing a Unicode form change.

    Copying through macOS or vfat can turn NFC names into NFD or back. An
    exact match wins, and an ambiguous one stays unmatched.
    """
    remaining = set(present)
    pairs = {name: name for name in listed if name in remaining}
    remaining -= pairs.keys()
    by_form: dict[str, list[str]] = {}
    for name in remaining:
        by_form.setdefault(unicodedata.normalize("NFC", name), []).append(name)
    unmatched: dict[str, list[str]] = {}
    for name in listed:
        if name not in pairs:
            unmatched.setdefault(unicodedata.normalize("NFC", name), []).append(name)
    for form, names in unmatched.items():
        candidates = by_form.get(form, [])
        if len(names) == len(candidates) == 1:
            pairs[names[0]] = candidates[0]
    return pairs


def _manifests(bag: _Bag, *, tag: bool) -> Iterator[tuple[str, str]]:
    """``(file name, algorithm)`` for each manifest, reporting unknown ones."""
    for name in sorted(bag.files):
        match = _MANIFEST_NAME.fullmatch(name)
        if match is None or bool(match.group(1)) != tag:
            continue
        algorithm = match.group(2).lower()
        if algorithm not in _READABLE_ALGORITHMS:
            bag.report(
                "BAG-UNSUPPORTED-ALGORITHM", name, f"cannot check {algorithm!r} digests"
            )
        yield name, algorithm


def verify_bag(
    bag_dir: str | os.PathLike[str], *, fast: bool = False, inventory: bool = False
) -> BagVerification:
    """Check a bag against its own manifests, reading nothing outside it.

    The full check hashes every listed file. ``fast=True`` hashes nothing: it
    checks the tag files, that the listed and present files agree, and the
    total size and count in ``Payload-Oxum``. It cannot see changed bytes, so
    its result is never ``valid``.

    ``inventory=True`` is the fast check for a bag that may not have the
    optional ``Payload-Oxum``: a missing one is not a finding, and a wrong one
    still is. Use it to see whether an incoming bag is complete before the
    full check reads every byte. It cannot be combined with ``fast``.

    Defects come back as findings, in a stable order. A missing or
    non-directory ``bag_dir`` raises. Non-boolean options raise TypeError,
    and passing both options as True raises ValueError.
    """
    if not isinstance(fast, bool):
        raise TypeError("fast must be a bool")
    if not isinstance(inventory, bool):
        raise TypeError("inventory must be a bool")
    if fast and inventory:
        raise ValueError("Choose either fast or inventory")
    return _check_bag(bag_dir, fast=fast, inventory=inventory)[0]


def _check_bag(
    bag_dir: str | os.PathLike[str], *, fast: bool = False, inventory: bool = False
) -> tuple[BagVerification, dict[str, dict[str, str]]]:
    """The check, and the manifest digests listed for each payload file."""
    root = Path(bag_dir).expanduser()
    if not root.exists():
        raise FileNotFoundError(f"No bag at {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"Not a bag directory: {root}")
    bag = _Bag(os.fspath(root.absolute()))
    payload = {name for name in bag.files if name.startswith("data/")}
    algorithms: list[str] = []
    # Scanned name to the (manifest, algorithm, digest) claims about it.
    claims: dict[str, list[tuple[str, str, str]]] = {}

    version, readable = bag.declaration()
    if "data" not in bag.directories and "data" not in bag.refused:
        bag.report("BAG-MISSING-PAYLOAD", "data", "the bag has no payload directory")
    if readable:
        bag.check_info(version, fast)
        payload_manifests = list(_manifests(bag, tag=False))
        if not payload_manifests:
            bag.report(
                "BAG-MISSING-TAG", "manifest-sha256.txt", "the bag has no manifest"
            )
        absent: set[str] = set()
        covered: dict[str, set[str]] = {}
        for manifest, algorithm in payload_manifests:
            algorithms.append(algorithm)
            entries = bag.entries(manifest, algorithm, tag=False)
            pairs = _match_names(entries, payload)
            covered[manifest] = set(pairs.values())
            absent.update(entries.keys() - pairs.keys() - bag.refused)
            for listed, actual in pairs.items():
                claims.setdefault(actual, []).append(
                    (manifest, algorithm, entries[listed])
                )
        for name in sorted(absent):
            bag.report("BAG-MISSING-PAYLOAD", name, "is listed but not present")
        for name in sorted(payload) if payload_manifests else ():
            without = [m for m, names in covered.items() if name not in names]
            if len(without) == len(covered):
                bag.report("BAG-EXTRA-PAYLOAD", name, "is not in any manifest")
            elif version != "0.97":
                for manifest in without:
                    bag.report("BAG-INVALID-TAG", manifest, f"does not list {name!r}")

        tag_files = bag.files.keys() - payload
        for manifest, algorithm in _manifests(bag, tag=True):
            entries = bag.entries(manifest, algorithm, tag=True)
            pairs = _match_names(entries, tag_files)
            for name in sorted(entries.keys() - pairs.keys() - bag.refused):
                bag.report("BAG-MISSING-TAG", name, f"is listed in {manifest}")
            for name, _ in payload_manifests:
                if name not in entries:
                    bag.report("BAG-INVALID-TAG", manifest, f"does not list {name!r}")
            for listed, actual in pairs.items():
                claims.setdefault(actual, []).append(
                    (manifest, algorithm, entries[listed])
                )

    for name in () if fast or inventory else sorted(claims):
        checkable = [c for c in claims[name] if c[1] in _READABLE_ALGORITHMS]
        actual = bag.digests(name, (c[1] for c in checkable)) if checkable else None
        for manifest, algorithm, digest in checkable if actual else ():
            if actual[algorithm] != digest:
                bag.report("BAG-DIGEST-MISMATCH", name, f"differs from {manifest}")

    listed = {
        name: {algorithm: digest for _manifest, algorithm, digest in claims[name]}
        for name in sorted(payload & claims.keys())
    }
    result = BagVerification(
        path=bag.root,
        version=version,
        fast=fast,
        algorithms=tuple(dict.fromkeys(algorithms)),
        payload_files=len(payload),
        payload_bytes=sum(bag.files[name] for name in payload),
        findings=tuple(bag.findings),
        inventory=inventory,
    )
    return result, listed
