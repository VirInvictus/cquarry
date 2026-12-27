"""Typed passage locators verified against the exact bytes on disk (issue #306).

A locator names one passage in one exact representation: book UUID, format,
SHA-256 of the bytes the anchor was made against, a typed anchor (EPUB CFI,
EPUB text offset, PDF physical page, DjVu page), and an optional bounded
quote carried with its own witness digest. ``verify_locator`` checks the
identity against the library and the representation against the file on
disk, then grades the answer ``verified`` / ``stale`` / ``ambiguous`` /
``unresolved`` / ``unsupported`` / ``unknown`` instead of guessing.

Resolution itself belongs to an injected resolver (Bindery's EPUB engine or
a PDF reader); this module never parses book markup. Printed page labels
are recorded, never inferred. Nothing here writes to the library, and no
full-text export happens by default.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import unquote

from cquarry.annotations import _EMPTY_SORT_KEY, cfi_sort_key
from cquarry.fulltext import _digests, _sidecar

if TYPE_CHECKING:
    from cquarry.db import CalibreDB
    from cquarry.reading_state import ReadingStateSnapshot

__all__ = [
    "Anchor",
    "AnchorResolver",
    "BoundedQuote",
    "DjVuPage",
    "EpubCfi",
    "EpubTextOffset",
    "LocatorVerification",
    "PassageLocator",
    "PdfPage",
    "Representation",
    "ResolvedPassage",
    "ResolverAnswer",
    "anchor_identity",
    "codepoint_index",
    "href_key",
    "locators_from_snapshot",
    "make_locator",
    "utf16_units",
    "verify_locator",
]

OffsetConvention = Literal["code_points", "utf16_units"]
_OFFSET_CONVENTIONS = ("code_points", "utf16_units")
LocatorStatus = Literal[
    "verified", "stale", "ambiguous", "unresolved", "unsupported", "unknown"
]
RepresentationState = Literal[
    "verified", "stale", "absent", "unreadable", "not_checked"
]
TextIndexState = Literal["aligned", "stale", "absent", "unreadable", "not_checked"]

_DEFAULT_QUOTE_CHARS = 1000


@dataclass(frozen=True)
class EpubCfi:
    """One EPUB CFI fragment identifier (``epubcfi(...)`` or a bare path)."""

    cfi: str


@dataclass(frozen=True)
class EpubTextOffset:
    """A text offset inside one spine member, in a stated convention."""

    spine_index: int
    offset: int
    offset_convention: OffsetConvention
    href: str | None = None


@dataclass(frozen=True)
class PdfPage:
    """A physical PDF page, with printed facts only when separately known."""

    page: int
    printed_label: str | None = None
    coordinates: tuple[float, float] | None = None


@dataclass(frozen=True)
class DjVuPage:
    """A DjVu page number."""

    page: int


Anchor = EpubCfi | EpubTextOffset | PdfPage | DjVuPage


class Representation:
    """Handed to resolvers so they can open the verified bytes themselves."""

    def __init__(self, book_id: int, format: str, digest: str, path: str) -> None:
        self.book_id = book_id
        self.format = format
        self.digest = digest
        self.path = path

    def __repr__(self) -> str:
        return (
            f"Representation(book_id={self.book_id!r}, format={self.format!r}, "
            f"digest={self.digest!r}, path={self.path!r})"
        )


@dataclass(frozen=True)
class BoundedQuote:
    """A bounded recorded passage and the digest that pins its exact bytes.

    ``witness_digest`` is the SHA-256 of the text's UTF-8 encoding. It is
    the quote's identity: a later resolution matches only on this digest,
    never on similarity.
    """

    text: str
    offset_convention: OffsetConvention
    witness_digest: str

    def to_dict(self) -> dict[str, Any]:
        """Return the quote as JSON-compatible data."""
        return asdict(self)


def _witness(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ResolvedPassage:
    """One passage a resolver found, with its stated offset convention."""

    text: str
    offset_convention: OffsetConvention
    offset: int | None = None


@dataclass(frozen=True)
class ResolverAnswer:
    """What a resolver reports for one anchor.

    ``passages`` is non-empty only for ``"resolved"``; more than one
    passage means the anchor was not unique.
    """

    outcome: Literal["resolved", "unresolved", "ambiguous", "unsupported"]
    passages: tuple[ResolvedPassage, ...] = ()
    detail: str = ""


class AnchorResolver(Protocol):
    """A caller-injected resolver for one anchor kind (Bindery's job)."""

    def __call__(
        self, anchor: Any, representation: Representation, locator: PassageLocator
    ) -> ResolverAnswer: ...


@dataclass(frozen=True)
class PassageLocator:
    """One passage in one exact representation of one book."""

    book_uuid: str
    format: str
    representation_digest: str
    anchor: Anchor
    library_uuid: str | None = None
    extraction_version: str | None = None
    quote: BoundedQuote | None = None

    def digest(self) -> str:
        """A deterministic SHA-256 over the locator's recorded facts."""
        body = json.dumps(
            asdict(self),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        """Return the locator as JSON-compatible data, with its digest."""
        return {**asdict(self), "locator_digest": self.digest()}


@dataclass(frozen=True)
class LocatorVerification:
    """What ``verify_locator`` could and could not prove.

    ``resolved`` carries passages only for a ``"verified"`` status. A
    ``"stale"`` status always means the bytes changed: the locator needs an
    old-to-new reanchor before it describes this file again.
    """

    locator: PassageLocator
    status: LocatorStatus
    reason: str
    representation_state: RepresentationState
    text_index: TextIndexState
    resolved: tuple[ResolvedPassage, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return the verification as JSON-compatible data."""
        return {
            **asdict(self),
            "locator": self.locator.to_dict(),
        }


def _cfi_parses(cfi: str) -> bool:
    return cfi_sort_key(cfi, only_path=False) is not _EMPTY_SORT_KEY or (
        cfi_sort_key(cfi, only_path=True) is not _EMPTY_SORT_KEY
    )


def _validated_anchor(anchor: Anchor) -> Anchor:
    if isinstance(anchor, EpubCfi):
        if not isinstance(anchor.cfi, str) or not _cfi_parses(anchor.cfi):
            raise ValueError(f"anchor is not a parseable EPUB CFI: {anchor.cfi!r}")
        return anchor
    if isinstance(anchor, EpubTextOffset):
        if type(anchor.spine_index) is not int or anchor.spine_index < 0:
            raise ValueError("spine_index must be a non-negative integer")
        if type(anchor.offset) is not int or anchor.offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if anchor.offset_convention not in _OFFSET_CONVENTIONS:
            raise ValueError(
                f"offset_convention must be one of {', '.join(_OFFSET_CONVENTIONS)}"
            )
        if anchor.href is not None and not isinstance(anchor.href, str):
            raise ValueError("href must be a string or None")
        return anchor
    if isinstance(anchor, PdfPage):
        if type(anchor.page) is not int or anchor.page < 1:
            raise ValueError("page must be a positive integer")
        if anchor.printed_label is not None and not isinstance(
            anchor.printed_label, str
        ):
            raise ValueError("printed_label must be a string or None")
        coords = anchor.coordinates
        if coords is not None and (
            not isinstance(coords, tuple)
            or len(coords) != 2
            or any(
                type(v) not in (int, float)
                or (type(v) is float and not math.isfinite(v))
                for v in coords
            )
        ):
            raise ValueError("coordinates must be a pair of finite numbers or None")
        return anchor
    if isinstance(anchor, DjVuPage):
        if type(anchor.page) is not int or anchor.page < 1:
            raise ValueError("page must be a positive integer")
        return anchor
    raise TypeError("anchor must be an EpubCfi, EpubTextOffset, PdfPage, or DjVuPage")


def utf16_units(text: str, index: int) -> int:
    """UTF-16 code units used by ``text[:index]`` (code point index in).

    Astral characters cost two units; combining marks cost one. An index
    past the end raises ``ValueError``.
    """
    if type(index) is not int or index < 0 or index > len(text):
        raise ValueError(f"index {index!r} is not a code point position in text")
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text[:index])


def codepoint_index(text: str, units: int) -> int:
    """The code point index at ``units`` UTF-16 code units (UTF-16 in).

    Landing inside a surrogate pair raises ``ValueError``: a mid-pair
    offset does not name a code point, and this module does not guess.
    """
    if type(units) is not int or units < 0:
        raise ValueError(f"units {units!r} is not a UTF-16 offset")
    used = 0
    for position, ch in enumerate(text):
        if used == units:
            return position
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > units:
            raise ValueError(f"units {units} lands inside a surrogate pair")
        used += width
    if units == used:
        return len(text)
    raise ValueError(f"units {units} is past the end of the text")


def href_key(href: str) -> str:
    """A comparison key for an EPUB spine href, decoded and fragment-free.

    The href is treated as an opaque string: percent-encoding is decoded
    best-effort and any fragment is dropped. Nothing here parses XML, so a
    hostile href is data, never markup.
    """
    if not isinstance(href, str):
        raise TypeError("href must be a string")
    base = href.split("#", 1)[0]
    try:
        return unquote(base, errors="strict")
    except UnicodeDecodeError:
        return base


def make_locator(
    *,
    book_uuid: str,
    format: str,
    representation_digest: str,
    anchor: Anchor,
    library_uuid: str | None = None,
    extraction_version: str | None = None,
    quote: BoundedQuote | None = None,
    max_quote_chars: int = _DEFAULT_QUOTE_CHARS,
) -> PassageLocator:
    """Build a locator, refusing anything malformed or unbounded.

    The digest must be a SHA-256 hex string; the quote must fit in
    ``max_quote_chars``, use a stated offset convention, and its
    ``witness_digest`` must match its text. Malformed input raises
    ``ValueError`` (wrong types raise ``TypeError``): a locator never
    exists half-made (#306: return a status, never a guess -- construction
    is stricter still).
    """
    if not isinstance(book_uuid, str) or not book_uuid.strip():
        raise ValueError("book_uuid must be a non-empty string")
    if not isinstance(format, str):
        raise TypeError("format must be a string")
    fmt = format.strip().upper()
    if not fmt:
        raise ValueError("format must be a non-empty string")
    if not isinstance(representation_digest, str):
        raise TypeError("representation_digest must be a string")
    digest = representation_digest.strip().lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("representation_digest must be a SHA-256 hex string")
    anchor = _validated_anchor(anchor)
    if quote is not None:
        if not isinstance(quote, BoundedQuote):
            raise TypeError("quote must be a BoundedQuote or None")
        if not isinstance(quote.text, str):
            raise TypeError("quote text must be a string")
        if quote.offset_convention not in _OFFSET_CONVENTIONS:
            raise ValueError(
                "quote offset_convention must be one of "
                f"{', '.join(_OFFSET_CONVENTIONS)}"
            )
        if len(quote.text) > max_quote_chars:
            raise ValueError(
                f"quote is {len(quote.text)} characters, more than "
                f"max_quote_chars={max_quote_chars}"
            )
        if quote.witness_digest != _witness(quote.text):
            raise ValueError("quote witness_digest does not match its text")
    if library_uuid is not None and not isinstance(library_uuid, str):
        raise ValueError("library_uuid must be a string or None")
    if extraction_version is not None and not isinstance(extraction_version, str):
        raise ValueError("extraction_version must be a string or None")
    return PassageLocator(
        book_uuid=book_uuid.strip(),
        format=fmt,
        representation_digest=digest,
        anchor=anchor,
        library_uuid=library_uuid,
        extraction_version=extraction_version,
        quote=quote,
    )


def anchor_identity(anchor: Anchor) -> str:
    """The canonical identity key for one anchor (receipts and reanchor maps).

    Position-only: printed labels and quotes never appear in the key, so
    the same place keeps one identity however it was annotated.
    """
    if isinstance(anchor, EpubCfi):
        return f"epub-cfi:{anchor.cfi}"
    if isinstance(anchor, EpubTextOffset):
        base = (
            f"epub-text:{anchor.spine_index}:{anchor.offset}:{anchor.offset_convention}"
        )
        return f"{base}@{href_key(anchor.href)}" if anchor.href else base
    if isinstance(anchor, PdfPage):
        base = f"pdf-page:{anchor.page}"
        if anchor.coordinates is not None:
            base += f":{anchor.coordinates[0]!r},{anchor.coordinates[1]!r}"
        return base
    if isinstance(anchor, DjVuPage):
        return f"djvu-page:{anchor.page}"
    raise TypeError("anchor must be one of this module's anchor types")


def _book_id_for_uuid(db: CalibreDB, uuid: str) -> int | None:
    # Case-insensitive on purpose: the house uuid read (get_book_by_uuid)
    # matches that way, so a hand-built locator following the house
    # convention cannot get a false unknown.
    row = db.conn.execute(
        "SELECT id FROM books WHERE uuid = ? COLLATE NOCASE", (uuid,)
    ).fetchone()
    return row[0] if row is not None else None


def _text_index_state(
    db: CalibreDB, book_id: int, fmt: str, source_sha1: str
) -> TextIndexState:
    """Compare the extraction index with the bytes just read from disk."""
    try:
        with _sidecar(db) as (conn, state):
            if conn is None:
                return "not_checked" if state == "missing" else "unreadable"
            try:
                row = conn.execute(
                    "SELECT format_hash FROM books_text "
                    "WHERE book = ? AND upper(format) = ?",
                    (book_id, fmt),
                ).fetchone()
            except sqlite3.DatabaseError:
                return "unreadable"
    except sqlite3.DatabaseError:
        return "unreadable"
    if row is None:
        return "absent"
    recorded = (row["format_hash"] or "").lower()
    return "aligned" if recorded == source_sha1.lower() else "stale"


def verify_locator(
    db: CalibreDB,
    locator: PassageLocator,
    resolvers: AnchorResolver | Mapping[type[Anchor], AnchorResolver] | None = None,
    *,
    check_text_index: bool = True,
) -> LocatorVerification:
    """Check a locator against the library and the file on disk.

    Representation first: the format file is read once, its SHA-256 must
    equal the locator's ``representation_digest`` (anything else is
    ``"stale"``), and with ``check_text_index`` its SHA-1 is compared with
    the extraction index's recorded file hash. Then, when a resolver is
    registered for the anchor kind, resolution must be unique, and a
    recorded quote must match the resolved passage's witness digest
    exactly. Every dead end is a status with a reason (#306).
    """
    book_id = _book_id_for_uuid(db, locator.book_uuid)
    if book_id is None:
        return LocatorVerification(
            locator, "unknown", "no book with this UUID", "not_checked", "not_checked"
        )
    try:
        path = db.get_format_path(book_id, locator.format)
        source_sha1, source_sha256, _size = _digests(path)
    except FileNotFoundError:
        return LocatorVerification(
            locator, "unknown", "the format file is absent", "absent", "not_checked"
        )
    except OSError:
        return LocatorVerification(
            locator,
            "unknown",
            "the format file could not be read",
            "unreadable",
            "not_checked",
        )
    except ValueError as error:
        return LocatorVerification(
            locator, "unknown", str(error), "absent", "not_checked"
        )
    if source_sha256 != locator.representation_digest:
        return LocatorVerification(
            locator,
            "stale",
            "the representation bytes changed after the locator was made",
            "stale",
            "not_checked",
        )
    text_index: TextIndexState = "not_checked"
    if check_text_index:
        text_index = _text_index_state(db, book_id, locator.format, source_sha1)
    representation = Representation(book_id, locator.format, source_sha256, path)
    if resolvers is None:
        resolver = None
    elif isinstance(resolvers, Mapping):
        resolver = resolvers.get(type(locator.anchor))
    else:
        resolver = resolvers
    if resolver is None:
        return LocatorVerification(
            locator,
            "unsupported",
            "no resolver for this anchor kind",
            "verified",
            text_index,
        )
    try:
        answer = resolver(locator.anchor, representation, locator)
    except Exception as error:
        return LocatorVerification(
            locator,
            "unknown",
            f"the resolver raised {type(error).__name__}",
            "verified",
            text_index,
        )
    if answer.outcome == "unsupported":
        return LocatorVerification(
            locator,
            "unsupported",
            answer.detail or "the resolver declined this anchor",
            "verified",
            text_index,
        )
    if answer.outcome == "unresolved":
        return LocatorVerification(
            locator,
            "unresolved",
            answer.detail or "the anchor resolved to nothing",
            "verified",
            text_index,
        )
    if answer.outcome == "ambiguous" or len(answer.passages) != 1:
        return LocatorVerification(
            locator,
            "ambiguous",
            answer.detail or f"the anchor resolved to {len(answer.passages)} passages",
            "verified",
            text_index,
        )
    passage = answer.passages[0]
    if (
        locator.quote is not None
        and _witness(passage.text) != locator.quote.witness_digest
    ):
        return LocatorVerification(
            locator,
            "unresolved",
            "the resolved passage does not match the quote witness",
            "verified",
            text_index,
        )
    return LocatorVerification(
        locator,
        "verified",
        answer.detail or "resolved uniquely against the current bytes",
        "verified",
        text_index,
        (passage,),
    )


def locators_from_snapshot(
    db: CalibreDB,
    snapshot: ReadingStateSnapshot,
    *,
    extraction_version: str | None = None,
    max_quote_chars: int = _DEFAULT_QUOTE_CHARS,
) -> tuple[PassageLocator, ...]:
    """One locator per live payload anchor whose CFI parses as EPUB CFI.

    The snapshot must carry payloads and a verified format digest; the
    digest becomes the representation identity, so every locator made here
    is verifiable against the same bytes it was read from (#301 + #306).
    Anchors whose CFIs do not parse (PDF-style positions, MOBI data) are
    skipped here, not guessed into the wrong anchor type.
    """
    if snapshot.anchors is None or snapshot.annotations_payload is None:
        raise ValueError("the snapshot must carry payloads (include_payload=True)")
    if not snapshot.format_digest:
        raise ValueError(
            f"the snapshot has no verified format digest (state: "
            f"{snapshot.format_state})"
        )
    library_uuid = db.get_library_uuid()
    rows_by_identity: dict[str, dict[str, Any]] = {
        row.get("annot_id") or "": row for row in snapshot.annotations_payload
    }
    out: list[PassageLocator] = []
    for anchor in snapshot.anchors:
        if not anchor.live or anchor.kind == "last_read" or not anchor.cfis:
            continue
        quote = None
        row = rows_by_identity.get(anchor.identity, {})
        data = row.get("annot_data")
        text = data.get("highlighted_text") if isinstance(data, dict) else None
        if isinstance(text, str) and text and len(text) <= max_quote_chars:
            quote = BoundedQuote(text, "code_points", _witness(text))
        for cfi in anchor.cfis:
            if not _cfi_parses(cfi):
                continue
            out.append(
                make_locator(
                    book_uuid=snapshot.book_uuid,
                    format=snapshot.format,
                    representation_digest=snapshot.format_digest,
                    anchor=EpubCfi(cfi),
                    library_uuid=library_uuid,
                    extraction_version=extraction_version,
                    quote=quote,
                    max_quote_chars=max_quote_chars,
                )
            )
    return tuple(out)
