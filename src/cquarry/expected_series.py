"""Compare held books with an expected series list you supply (issue #309).

:func:`cquarry.integrity.find_series_gaps` sees only the numbers already in
the library. It cannot know that a first volume is missing, that a novella
exists, or that the last book was never published. Here the expected books
come from an :class:`ExpectedSeries` that names its source and the date it was
checked. Nothing is fetched, and nothing about a release is inferred from a
gap in the numbers.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal, get_args

from cquarry.curation import (
    HeldBook,
    _evidence,
    _Library,
)
from cquarry.helpers import unpipe_author
from cquarry.search import _fold

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "Confirmation",
    "EntryCoverage",
    "ExpectedEntry",
    "ExpectedSeries",
    "SeriesCoverage",
    "SeriesMatch",
    "compare_expected_series",
]

Order = Literal["core", "optional", "branch", "alternate"]
Release = Literal["released", "announced", "cancelled", "unknown"]
_LEVELS = {"exact": "held", "work": "other_edition", "ambiguous": "ambiguous"}
Holding = Literal[
    "held", "confirmed", "contained", "other_edition", "ambiguous", "absent"
]


@dataclass(frozen=True)
class ExpectedEntry:
    """One expected book, identified by a ``key`` unique within its list.

    ``position`` is free text, such as ``"2"``, ``"2.5"``, or ``"Prequel"``.
    ``excluded`` gives the reason a book is deliberately not wanted.
    """

    key: str
    title: str
    position: str = ""
    order: Order = "core"
    release: Release = "unknown"
    identifiers: tuple[tuple[str, str], ...] = ()
    authors: tuple[str, ...] = ()
    excluded: str = ""


@dataclass(frozen=True)
class ExpectedSeries:
    """An expected series, with the evidence behind it.

    ``checked`` is the date the source was read. Set ``exhaustive`` only when
    the source states the whole series. ``authors`` apply to every entry that
    names none.
    """

    name: str
    source: str
    checked: date | None
    entries: tuple[ExpectedEntry, ...]
    authors: tuple[str, ...] = ()
    exhaustive: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.checked, datetime):
            # Use the same calendar day convention as as_of.
            object.__setattr__(self, "checked", self.checked.date())
        elif self.checked is not None and not isinstance(self.checked, date):
            raise TypeError("checked must be a date or datetime, or None")
        if not isinstance(self.exhaustive, bool):
            # "false" is truthy as a string and flipped the completeness
            # answer it named (#386); from_dict wraps this as its
            # malformed-payload ValueError.
            raise TypeError("exhaustive must be a boolean")
        if not self.name.strip() or not self.source.strip():
            raise ValueError("An expected series needs a name and a source")
        if not self.entries:
            raise ValueError("An expected series needs at least one entry")
        keys = [entry.key for entry in self.entries]
        if not all(key.strip() for key in keys) or len(set(keys)) != len(keys):
            # Whitespace-only keys are not identifiers (#363).
            raise ValueError("Entry keys must be non-empty and unique")
        for entry in self.entries:
            if not entry.title.strip():
                raise ValueError(f"Entry {entry.key!r} needs a title")
            for name, value, allowed in (
                ("order", entry.order, get_args(Order)),
                ("release", entry.release, get_args(Release)),
            ):
                if value not in allowed:
                    raise ValueError(
                        f"Entry {entry.key!r} has an unknown {name} {value!r}. "
                        f"Available: {', '.join(allowed)}"
                    )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ExpectedSeries:
        """Read the version 1 form written by :meth:`to_dict`."""
        data = dict(payload)
        version = data.pop("schema_version", None)
        if version != 1 or isinstance(version, bool):
            # True == 1 in Python; a boolean is not the version (#363).
            raise ValueError("Unsupported expected-series schema version")
        try:
            checked = data.pop("checked", None)
            entries = []
            for raw in data.pop("entries"):
                entry = dict(raw)
                identifiers = tuple(sorted(dict(entry.pop("identifiers", {})).items()))
                authors = _names(entry.pop("authors", ()))
                entries.append(
                    ExpectedEntry(**entry, identifiers=identifiers, authors=authors)
                )
            return cls(
                **data | {"authors": _names(data.get("authors", ()))},
                checked=None if checked is None else date.fromisoformat(checked),
                entries=tuple(entries),
            )
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError(f"Malformed expected series: {exc}") from exc

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-compatible version 1 form."""
        out = asdict(self)
        out["schema_version"] = 1
        out["checked"] = None if self.checked is None else self.checked.isoformat()
        for entry in out["entries"]:
            entry["identifiers"] = dict(entry["identifiers"])
        return out


@dataclass(frozen=True)
class Confirmation:
    """A person's decision that a held book covers an entry.

    ``"equivalent"`` is the same book, and ``"contains"`` is an omnibus or
    anthology that includes all of it.
    """

    key: str
    book_id: int
    relation: Literal["equivalent", "contains"] = "equivalent"

    def __post_init__(self) -> None:
        # True is an int in Python and aliased book 1 (#386).
        if isinstance(self.book_id, bool) or not isinstance(self.book_id, int):
            raise TypeError("book_id must be an integer")


@dataclass(frozen=True)
class SeriesMatch:
    """A held book considered for an entry, and what matched.

    ``numbering`` compares the library's own number with the expected position.
    ``"differs"`` points at local metadata, not at a missing book.
    """

    evidence: tuple[str, ...]
    numbering: Literal["matches", "differs", "not_in_series", "unknown"]
    book: HeldBook


@dataclass(frozen=True)
class EntryCoverage:
    """How the library covers one expected entry.

    ``"held"`` shares an edition identifier and a title or author.
    ``"other_edition"`` shares the full title and an author, without a shared
    identifier. ``"confirmed"`` and ``"contained"`` come from the caller's
    confirmations. ``"ambiguous"`` has only weaker evidence, or a book that
    also matches another entry.
    """

    entry: ExpectedEntry
    holding: Holding
    matches: tuple[SeriesMatch, ...]


@dataclass(frozen=True)
class SeriesCoverage:
    """The comparison, in the order of the expected list.

    ``wanted`` counts released core entries that are not excluded, and
    ``covered`` counts those that are held, confirmed, contained, or held in
    another edition. ``complete`` is None whenever the evidence cannot settle
    it, and ``blockers`` says why.
    ``unexpected`` are books in the library's series of the same name, by a
    listed author, that matched no entry.
    """

    library_uuid: str | None
    series: ExpectedSeries
    entries: tuple[EntryCoverage, ...]
    unexpected: tuple[HeldBook, ...]
    wanted: int
    covered: int
    complete: bool | None
    blockers: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the comparison as JSON-compatible data."""
        out = asdict(self)
        out["series"] = self.series.to_dict()
        books = list(out["unexpected"])
        for entry in out["entries"]:
            entry["entry"]["identifiers"] = dict(entry["entry"]["identifiers"])
            books.extend(match["book"] for match in entry["matches"])
        for book in books:
            book["identifiers"] = dict(book["identifiers"])
        return out


def _names(value: Any) -> tuple[str, ...]:
    if isinstance(value, str) or not all(isinstance(name, str) for name in value):
        raise TypeError("authors must be a list of names")
    return tuple(value)


def _number(position: str) -> float | None:
    try:
        value = float(position)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _numbering(expected: ExpectedSeries, entry: ExpectedEntry, row: dict[str, Any]):
    if not row["series"] or _fold(row["series"]) != _fold(expected.name.strip()):
        return "not_in_series"
    number = _number(entry.position)
    if number is None or row["series_index"] is None:
        return "unknown"
    return "matches" if math.isclose(number, row["series_index"]) else "differs"


def _entry_row(expected: ExpectedSeries, entry: ExpectedEntry) -> dict[str, Any]:
    """The entry in the row shape the shared matching helpers read."""
    return {
        "title": entry.title,
        "authors": entry.authors or expected.authors,
        "identifiers": dict(entry.identifiers),
    }


def compare_expected_series(
    db: CalibreDB,
    expected: ExpectedSeries,
    *,
    confirmations: Iterable[Confirmation] = (),
    as_of: date | None = None,
    max_age_days: int | None = None,
) -> SeriesCoverage:
    """Compare the library with an expected list, one result per entry.

    The answer to ``complete`` is given only when the list is exhaustive and
    dated, every core entry has a known release status, and no core entry is
    ambiguous. Pass ``as_of`` and ``max_age_days`` together to refuse that
    answer from an old list. A confirmation for an unknown key or book raises
    ``ValueError``. The library and the list are never changed.
    """
    if (as_of is None) != (max_age_days is None):
        raise ValueError("Pass as_of and max_age_days together")
    if max_age_days is not None and (
        isinstance(max_age_days, bool)
        or not isinstance(max_age_days, int)
        or max_age_days <= 0
    ):
        # True, 0, and negative ages would silently widen or disable the
        # freshness gate (#363).
        raise ValueError("max_age_days must be a positive integer")
    if isinstance(as_of, datetime):
        # A datetime names an instant and the freshness math is
        # day-based; normalize it instead of crashing on
        # datetime - date subtraction (#386).
        as_of = as_of.date()
    elif as_of is not None and (isinstance(as_of, bool) or not isinstance(as_of, date)):
        raise TypeError("as_of must be a date or datetime, or None")
    library = _Library(db)
    confirmed: dict[str, dict[int, str]] = {}
    keys = {entry.key for entry in expected.entries}
    for item in confirmations:
        if not item.key.strip():
            raise ValueError("Confirmation keys must be non-empty")
        if item.key not in keys:
            raise ValueError(f"Confirmation for unknown entry {item.key!r}")
        if item.book_id not in library.rows:
            raise ValueError(f"Confirmation for unknown book {item.book_id}")
        if item.relation not in ("equivalent", "contains"):
            raise ValueError(f"Unknown confirmation relation {item.relation!r}")
        confirmed.setdefault(item.key, {})[item.book_id] = item.relation

    series_name = _fold(expected.name.strip())
    in_series = [
        i
        for name, ids in library.by_series.items()
        if _fold(name) == series_name
        for i in ids
    ]
    found: dict[str, dict[int, tuple[str, tuple[str, ...]]]] = {}
    claims: dict[int, set[str]] = {}
    for entry in expected.entries:
        candidates = {
            book_id: (_LEVELS[match], evidence)
            for book_id, (match, evidence) in library.compare(
                _entry_row(expected, entry)
            ).items()
        }
        for book_id, relation in confirmed.get(entry.key, {}).items():
            level = "confirmed" if relation == "equivalent" else "contained"
            _match, evidence = candidates.get(book_id, ("", ()))
            candidates[book_id] = (level, (f"confirmed:{relation}", *evidence))
        found[entry.key] = candidates
        for book_id, (level, _found) in candidates.items():
            if level != "ambiguous":
                claims.setdefault(book_id, set()).add(entry.key)
    # A number alone never identifies a book. It only raises a question when
    # nothing else says what the book at that position is.
    for entry in expected.entries:
        number = _number(entry.position)
        writers = {
            # The stored rows are unpiped on comparison, so the
            # expected side is too, and the Unknown placeholder names
            # no writer for any position (#363).
            _fold(unpipe_author(name))
            for name in (entry.authors or expected.authors)
        } - {"unknown"}
        for book_id in in_series if number is not None else ():
            row = library.rows[book_id]
            if (
                book_id not in claims
                and book_id not in found[entry.key]
                and row["series_index"] is not None
                and math.isclose(row["series_index"], number)
                and writers & {_fold(unpipe_author(a)) for a in row["authors"]}
            ):
                found[entry.key][book_id] = ("ambiguous", ("series-position",))

    order = get_args(Holding)
    entries = []
    matched: set[int] = set()
    for entry in expected.entries:
        candidates = found[entry.key]
        ranked = []
        for book_id, (level, evidence) in candidates.items():
            if level in ("held", "other_edition") and len(claims[book_id]) > 1:
                level, evidence = "ambiguous", (*evidence, "matches-several-entries")
            ranked.append((order.index(level), book_id, evidence))
        ranked.sort()
        matched.update(candidates)
        entries.append(
            EntryCoverage(
                entry=entry,
                holding=order[ranked[0][0]] if ranked else "absent",
                matches=tuple(
                    SeriesMatch(
                        evidence=evidence,
                        numbering=_numbering(expected, entry, library.rows[book_id]),
                        book=_evidence(library.rows[book_id]),
                    )
                    for _rank, book_id, evidence in ranked
                ),
            )
        )

    core = [e for e in entries if e.entry.order == "core" and not e.entry.excluded]
    wanted = [e for e in core if e.entry.release == "released"]
    covered = [e for e in wanted if e.holding not in ("ambiguous", "absent")]
    blockers = []
    if not expected.exhaustive:
        blockers.append("the list is not exhaustive")
    if expected.checked is None:
        blockers.append("the list has no checked date")
    elif as_of is not None and not 0 <= (as_of - expected.checked).days <= max_age_days:
        blockers.append("the checked date is outside the allowed age")
    if any(e.entry.release == "unknown" for e in core):
        blockers.append("a core entry has an unknown release status")
    if any(e.holding == "ambiguous" for e in wanted):
        blockers.append("a core entry has only ambiguous matches")
    writers = {
        # Same rule as the position matching: unpiped, and the Unknown
        # placeholder names nobody (#363).
        _fold(unpipe_author(name))
        for entry in expected.entries
        for name in (entry.authors or expected.authors)
    } - {"unknown"}
    unexpected = [
        i
        for i in sorted(set(in_series) - matched)
        if writers
        & {_fold(unpipe_author(a)) for a in library.rows[i]["authors"]} - {"unknown"}
    ]
    return SeriesCoverage(
        library_uuid=db.get_library_uuid(),
        series=expected,
        entries=tuple(entries),
        unexpected=library.cite(unexpected),
        wanted=len(wanted),
        covered=len(covered),
        complete=None if blockers else len(covered) == len(wanted),
        blockers=tuple(blockers),
    )
