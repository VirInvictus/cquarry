"""Stable edition-bound citations (#392 foundation).

The research-citation contract: one normalized record per book that
survives numeric-id changes, library moves, and metadata corrections,
rendered as structured CSL-JSON or a conservative BibTeX projection.
This is NOT the catalogue exporter (the CLI's ``bibtex`` catalog-parity
output stays untouched); this module is the edition-bound surface a CLI
research export wires against.

Identity rules: the citation key is ``cit-<uuid8>-<entity8>`` -- the
book's UUID plus, when the caller supplies it, the first eight chars of
the #388 manifestation entity the book binds to. Numeric row ids never
appear; two editions of one work (translations, scans, omnibus
constituents) carry DIFFERENT keys because their UUIDs or bound
entities differ; the same book keeps one key across moves and metadata
corrections. DOI/ISBN ride along only when the caller's row carries
them; the module treats a stored identifier as EDITION evidence the
caller has already vetted and never guesses one from a title.

Honesty rules: Calibre's sentinel values (the literal ``Unknown``
author or publisher) export as MISSING, never as a publisher named
Unknown; a missing date is ``issued: None`` plus a loss row, not a
fabricated year; comments/abstracts are never copied (privacy is the
default, opt-in is the caller's job); losses are itemized by
``citation_losses`` instead of silently dropped; and the BibTeX
projection is deliberately conservative -- anything it cannot render
faithfully lands in the losses list, not in mangled output. No page
numbers are inferred from EPUB positions anywhere.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from cquarry.helpers import unpipe_author
from cquarry.opf import OPFContributor

__all__ = [
    "SENTINEL_VALUES",
    "CitationName",
    "CitationRecord",
    "build_citation_record",
    "citation_losses",
    "records_for_books",
    "to_bibtex",
    "to_csl_json",
]

SENTINEL_VALUES = frozenset({"unknown"})

_NAME_SPLIT = re.compile(r",\s*")
_BIBTEX_UNSAFE = re.compile(r"[^A-Za-z0-9]")
_BIBTEX_ESCAPES = str.maketrans(
    {
        **{char: "\\" + char for char in "{}%&#_$"},
        "\\": r"{\textbackslash}",
        "~": r"{\textasciitilde}",
        "^": r"{\textasciicircum}",
    }
)


@dataclass(frozen=True)
class CitationName:
    family: str
    given: str | None
    literal: bool  # a corporate/whole name: render as-is, never split


@dataclass(frozen=True)
class CitationRecord:
    key: str
    book_uuid: str
    edition_entity_id: str | None
    title: str
    authors: tuple[CitationName, ...]
    publisher: str | None
    issued: date | None
    language: str | None
    isbn: str | None
    doi: str | None
    series: str | None
    series_index: float | None
    edition: str | None
    translators: tuple[CitationName, ...] = ()
    editors: tuple[CitationName, ...] = ()
    illustrators: tuple[CitationName, ...] = ()
    narrators: tuple[CitationName, ...] = ()
    losses: tuple[str, ...] = field(default_factory=tuple)


def _sentinel(value: str | None) -> bool:
    return bool(value) and value.strip().casefold() in SENTINEL_VALUES


def _name(raw: str) -> CitationName:
    """One display name: 'Last, First' splits at the first comma; a
    single token (or an empty give-up) renders literal -- corporate
    authors, initials-only names, and anything ambiguous stay whole."""
    text = " ".join(unpipe_author(raw).split())
    if not text:
        return CitationName(family="", given=None, literal=True)
    parts = _NAME_SPLIT.split(text, maxsplit=1)
    if len(parts) == 2 and parts[0] and parts[1]:
        return CitationName(family=parts[0], given=parts[1], literal=False)
    return CitationName(family=text, given=None, literal=True)


def _key_part(identifier: str) -> str:
    compact = identifier.replace("-", "")
    if not compact or _BIBTEX_UNSAFE.search(compact):
        raise ValueError(
            "expected a nonempty alphanumeric citation ID after removing hyphens"
        )
    return compact[:8].lower()


def build_citation_record(
    row: Mapping[str, Any],
    *,
    edition_entity_id: str | None = None,
    contributors: Sequence[OPFContributor] | None = None,
    edition: str | None = None,
) -> CitationRecord:
    """Normalize one hydrated book row (a ``get_all_books()`` dict) into
    a citation record. The row's numeric id is read for nothing; the
    UUID (and the optional bound entity) are the identity. A single text
    author counts as one name. ``contributors`` carries the caller's
    :class:`cquarry.opf.OPFContributor` evidence (#420): MARC relators
    trl/edt/ill/nrt map to translators/editors/illustrators/narrators,
    sentinel names drop with a loss entry, and unmapped roles stay
    unrepresented. ``edition`` is the caller's edition text for this
    representation. Binary names and malformed key components raise
    TypeError and ValueError respectively."""
    uuid_value = str(row.get("uuid") or "").strip()
    if not uuid_value:
        raise ValueError(
            "the row carries no book UUID; a citation key cannot be "
            "minted from a numeric id"
        )
    if edition_entity_id is not None:
        edition_entity_id = str(edition_entity_id).strip() or None
    entity8 = _key_part(edition_entity_id) if edition_entity_id else "unbound"
    key = f"cit-{_key_part(uuid_value)}-{entity8}"
    losses: list[str] = []

    authors_raw = row.get("authors")
    if isinstance(authors_raw, (bytes, bytearray)):
        raise TypeError("authors must contain text names")
    if isinstance(authors_raw, str):
        authors_raw = [authors_raw]
    names: list[CitationName] = []
    for raw in authors_raw or []:
        if isinstance(raw, (bytes, bytearray, memoryview)):
            raise TypeError("authors must contain text names")
        name = _name(str(raw))
        if not name.family:
            losses.append("an empty author name was dropped")
            continue
        if _sentinel(name.family):
            losses.append('the sentinel "Unknown" author exports as missing')
            continue
        names.append(name)
    if not names:
        losses.append("no usable author: the citation cites by title alone")

    publisher = row.get("publisher")
    publisher_text: str | None = None
    if publisher:
        text = str(publisher).strip()
        if _sentinel(text):
            losses.append('the sentinel "Unknown" publisher exports as missing')
        elif text:
            publisher_text = text

    issued: date | None = None
    pubdate = row.get("pubdate")
    if isinstance(pubdate, str) and pubdate:
        try:
            pubdate = datetime.fromisoformat(pubdate.strip())
        except ValueError:
            pass  # Preserve the malformed value for the loss report below.
    if isinstance(pubdate, datetime):
        pubdate = pubdate.date()
    if isinstance(pubdate, date) and pubdate.year <= 101:
        pubdate = None  # Calibre's undefined publication date.
    if isinstance(pubdate, date):
        issued = pubdate
    elif pubdate:
        losses.append("the pubdate was not a date value and was dropped")
    else:
        losses.append("no publication date")

    identifiers = row.get("identifiers") or {}
    isbn = (identifiers.get("isbn") or "").strip() or None
    doi = (identifiers.get("doi") or "").strip() or None

    language = row.get("languages") or row.get("language")
    if isinstance(language, (list, tuple)):
        language = language[0] if language else None
    language_text = str(language).strip() or None if language else None
    if language_text is None:
        losses.append("no language")

    series = row.get("series") or None
    series_text = str(series).strip() or None if series else None
    series_index = None
    raw_index = row.get("series_index")
    if series_text and raw_index is not None:
        try:
            index = float(raw_index)
        except TypeError, ValueError, OverflowError:
            index = math.nan
        if isinstance(raw_index, bool) or not math.isfinite(index):
            losses.append("the series index was not a finite number and was dropped")
        else:
            series_index = index

    edition_text: str | None = None
    if edition is not None:
        if not isinstance(edition, str):
            raise TypeError("edition must be a string or None")
        text = edition.strip()
        if not text:
            losses.append("an empty edition text was dropped")
        elif _sentinel(text):
            losses.append('the sentinel "Unknown" edition exports as missing')
        else:
            edition_text = text

    # Role-typed contributors (#420): the caller's OPF evidence maps by
    # MARC relator; every other role stays unrepresented rather than
    # guessed into author.
    roles: dict[str, list[CitationName]] = {
        "translators": [],
        "editors": [],
        "illustrators": [],
        "narrators": [],
    }
    role_losses = {
        "trl": ("translators", "translator"),
        "edt": ("editors", "editor"),
        "ill": ("illustrators", "illustrator"),
        "nrt": ("narrators", "narrator"),
    }
    if contributors is not None:
        for contributor in contributors:
            if not isinstance(contributor, OPFContributor):
                raise TypeError(
                    "contributors must hold OPFContributor records, got "
                    f"{type(contributor).__name__}"
                )
            role = (contributor.effective_role or contributor.role or "").strip()
            role_key = role.casefold()
            if role_key in ("aut", "author"):
                continue  # the catalogue row owns the citation's author list
            bucket = role_losses.get(role_key)
            if bucket is None:
                losses.append(
                    f"contributor role {role!r} has no citation slot and was dropped"
                )
                continue
            name = _name(str(contributor.name))
            if not name.family:
                losses.append(f"an empty {bucket[1]} name was dropped")
                continue
            if _sentinel(name.family):
                losses.append(f'the sentinel "Unknown" {bucket[1]} exports as missing')
                continue
            roles[bucket[0]].append(name)

    return CitationRecord(
        key=key,
        book_uuid=uuid_value,
        edition_entity_id=edition_entity_id,
        title=str(row.get("title") or "").strip(),
        authors=tuple(names),
        publisher=publisher_text,
        issued=issued,
        language=language_text,
        isbn=isbn,
        doi=doi,
        series=series_text,
        series_index=series_index,
        edition=edition_text,
        translators=tuple(roles["translators"]),
        editors=tuple(roles["editors"]),
        illustrators=tuple(roles["illustrators"]),
        narrators=tuple(roles["narrators"]),
        losses=tuple(losses),
    )


def _series_number(index: float) -> str:
    return str(int(index)) if index.is_integer() else str(index)


def to_csl_json(record: CitationRecord) -> dict[str, Any]:
    """The CSL-JSON shape for a book. Absent facts are ABSENT KEYS, not
    nulls (a consumer must not be able to mistake a missing fact for an
    empty one)."""
    out: dict[str, Any] = {"id": record.key, "type": "book"}
    if record.title:
        out["title"] = record.title
    if record.authors:
        out["author"] = [
            {
                "family": name.family,
                **({"given": name.given} if name.given else {}),
            }
            if not name.literal
            else {"literal": name.family}
            for name in record.authors
        ]
    for field_name, names in (
        ("translator", record.translators),
        ("editor", record.editors),
        ("illustrator", record.illustrators),
        ("narrator", record.narrators),
    ):
        if names:
            out[field_name] = [
                {
                    "family": name.family,
                    **({"given": name.given} if name.given else {}),
                }
                if not name.literal
                else {"literal": name.family}
                for name in names
            ]
    if record.edition:
        out["edition"] = record.edition
    out["citation-key"] = record.key
    if record.publisher:
        out["publisher"] = record.publisher
    if record.issued:
        out["issued"] = {
            "date-parts": [[record.issued.year, record.issued.month, record.issued.day]]
        }
    if record.language:
        out["language"] = record.language
    if record.isbn:
        out["ISBN"] = record.isbn
    if record.doi:
        out["DOI"] = record.doi
    if record.series:
        out["collection-title"] = record.series
        if record.series_index is not None:
            out["collection-number"] = _series_number(record.series_index)
    return out


def _bibtex_escape(value: str) -> str:
    """Escape each input character once so generated TeX braces stay intact."""
    return value.translate(_BIBTEX_ESCAPES)


def _bibtex_name_part(part: str) -> str:
    escaped = _bibtex_escape(part)
    # BibTeX splits names on an unbraced "and", even at a component boundary.
    return f"{{{escaped}}}" if "and" in part.casefold().split() else escaped


def _bibtex_name(name: CitationName) -> str:
    if name.literal or not name.given:
        return f"{{{_bibtex_escape(name.family)}}}"
    return f"{_bibtex_name_part(name.family)}, {_bibtex_name_part(name.given)}"


_BIBTEX_MONTHS = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)


def to_bibtex(record: CitationRecord) -> str:
    """The BibTeX projection. The key is the record's stable key; the
    entry is @book with the role-aware name lists: editor and
    translator carry the standard BibTeX fields, while illustrators and
    narrators ride the CSL-JSON projection only (no standard @book
    field exists). Months render as the standard unenclosed
    three-letter macros so styles localize them (#420)."""
    lines = ["@book{" + record.key + ","]
    if record.title:
        lines.append("  title = {" + _bibtex_escape(record.title) + "},")
    if record.authors:
        joined = " and ".join(_bibtex_name(name) for name in record.authors)
        lines.append("  author = {" + joined + "},")
    if record.editors:
        joined = " and ".join(_bibtex_name(name) for name in record.editors)
        lines.append("  editor = {" + joined + "},")
    if record.translators:
        joined = " and ".join(_bibtex_name(name) for name in record.translators)
        lines.append("  translator = {" + joined + "},")
    if record.publisher:
        lines.append("  publisher = {" + _bibtex_escape(record.publisher) + "},")
    if record.issued:
        lines.append(f"  year = {{{record.issued.year}}},")
        lines.append(f"  month = {_BIBTEX_MONTHS[record.issued.month - 1]},")
    if record.edition:
        lines.append("  edition = {" + _bibtex_escape(record.edition) + "},")
    if record.language:
        lines.append("  language = {" + _bibtex_escape(record.language) + "},")
    if record.isbn:
        lines.append(f"  isbn = {{{_bibtex_escape(record.isbn)}}},")
    if record.doi:
        lines.append(f"  doi = {{{_bibtex_escape(record.doi)}}},")
    if record.series:
        lines.append("  series = {" + _bibtex_escape(record.series) + "},")
        if record.series_index is not None:
            lines.append("  number = {" + _series_number(record.series_index) + "},")
    lines.append("}")
    return "\n".join(lines)


def citation_losses(record: CitationRecord) -> tuple[str, ...]:
    """The explicit missing/uncertain list (already accumulated at
    build time; rendered as a tuple so callers cannot mutate it)."""
    return record.losses


def records_for_books(
    rows: Iterable[Mapping[str, Any]],
    *,
    entity_for_uuid: Mapping[str, str] | None = None,
) -> list[CitationRecord]:
    """Convenience: one record per row, with #388 manifestation entity
    ids supplied as a uuid -> entity-id mapping when the caller has a
    relations store open (the identity layer the keys bind to)."""
    entity_for_uuid = entity_for_uuid or {}
    out = []
    for row in rows:
        entity = entity_for_uuid.get(str(row.get("uuid") or ""))
        out.append(build_citation_record(row, edition_entity_id=entity))
    return out
