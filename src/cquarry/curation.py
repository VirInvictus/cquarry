"""Read-only evidence for curating a batch of books (issue #299).

:func:`curation_dossiers` gathers what a curator looks up by hand: how the
author's other books are tagged, where a book sits in its series, and which
held books may be the same book or another edition of it. Every record names
the books it came from. Nothing here chooses a tag, an edition, or a value.

The module reads the cached rows once per call and runs one query for the
author IDs, whatever the batch size.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

from cquarry._db_hydration import _duplicate_title_key, _known_book_ids
from cquarry.helpers import isbn_check_digit_is_valid, to_isbn13, unpipe_author
from cquarry.search import _fold

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "AuthorPrecedent",
    "CurationDossier",
    "EditionCandidate",
    "HeldBook",
    "SeriesPlacement",
    "TagCount",
    "author_precedents",
    "curation_dossiers",
]

# Identifier types that name one edition or product. A shared classification
# number or an unlisted type is not evidence that two books are the same.
_ASIN_TYPES = ("asin", "mobi-asin", "amazon")
_EDITION_TYPES = frozenset({"doi", "goodreads", "google", "isbn", "oclc"})


@dataclass(frozen=True)
class HeldBook:
    """One held book, as cited by a dossier."""

    book_id: int
    title: str
    authors: tuple[str, ...]
    tags: tuple[str, ...]
    series: str | None
    series_index: float | None
    formats: tuple[str, ...]
    languages: tuple[str, ...]
    publisher: str | None
    pubdate: str | None
    identifiers: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class TagCount:
    """A tag and how many of the author's books carry it."""

    tag: str
    count: int


@dataclass(frozen=True)
class AuthorPrecedent:
    """How one stored author's books are tagged.

    ``match`` is ``"exact"`` when the names differ at most by case, and
    ``"folded"`` when they also differ by accents. ``book_count`` and
    ``tag_count`` are full totals; ``tags`` and ``examples`` may be shorter.
    """

    query: str
    author_id: int
    author: str
    match: Literal["exact", "folded"]
    book_count: int
    tag_count: int
    tags: tuple[TagCount, ...]
    examples: tuple[HeldBook, ...]


@dataclass(frozen=True)
class SeriesPlacement:
    """The books around one series position, nearest first on each side.

    ``conflicts`` are other books at the same index. ``conflict_count`` is
    their full total; ``conflicts`` may be shorter.
    """

    series: str
    index: float | None
    book_count: int
    before: tuple[HeldBook, ...]
    after: tuple[HeldBook, ...]
    conflict_count: int
    conflicts: tuple[HeldBook, ...]


@dataclass(frozen=True)
class EditionCandidate:
    """A held book that may be the same book or the same work.

    ``"exact"`` shares an edition identifier and a title or an author.
    ``"work"`` shares the full title and an author. ``"ambiguous"`` is
    anything weaker, such as an identifier alone, a title by someone else, or
    titles that agree only up to a colon. ``evidence`` lists what matched.
    """

    match: Literal["exact", "work", "ambiguous"]
    evidence: tuple[str, ...]
    book: HeldBook


@dataclass(frozen=True)
class CurationDossier:
    """The evidence for one selected book.

    ``candidate_count`` is the full total; ``candidates`` may be shorter.
    """

    book: HeldBook
    precedents: tuple[AuthorPrecedent, ...]
    series: SeriesPlacement | None
    candidate_count: int
    candidates: tuple[EditionCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the dossier as JSON-compatible dictionaries and sequences."""
        out = asdict(self)
        records = [out["book"]]
        for precedent in out["precedents"]:
            records.extend(precedent["examples"])
        if out["series"]:
            for side in ("before", "after", "conflicts"):
                records.extend(out["series"][side])
        records.extend(candidate["book"] for candidate in out["candidates"])
        for record in records:
            record["identifiers"] = dict(record["identifiers"])
        return out


def _evidence(row: dict[str, Any]) -> HeldBook:
    return HeldBook(
        book_id=row["id"],
        title=row["title"] or "",
        authors=tuple(unpipe_author(a) for a in row["authors"]),
        tags=tuple(sorted(row["tags"], key=lambda t: (_fold(t), t))),
        series=row["series"],
        series_index=row["series_index"] if row["series"] else None,
        formats=tuple(sorted(row["formats"])),
        languages=tuple(row["languages"]),
        publisher=row["publisher"],
        pubdate=row["pubdate"],
        identifiers=tuple(sorted(row["identifiers"].items())),
    )


def _whole_title_key(row: dict[str, Any]) -> str:
    return _duplicate_title_key((row["title"] or "").replace(":", " "))


def _edition_keys(row: dict[str, Any]) -> dict[tuple[str, str], str]:
    """``{comparison key: "type:value" as stored}`` for edition identifiers."""
    out: dict[tuple[str, str], str] = {}
    for kind, raw in row["identifiers"].items():
        value = str(raw or "").strip()
        if not value:
            continue
        name = kind.lower()
        if name == "isbn":
            if not isbn_check_digit_is_valid(value):
                continue
            key = ("isbn", to_isbn13(value) or value)
        elif name in _ASIN_TYPES or name.startswith("amazon_"):
            key = ("asin", value.upper())
        elif name in _EDITION_TYPES:
            key = (name, value.lower())
        else:
            continue
        out[key] = f"{kind}:{value}"
    return out


class _Library:
    """The cached rows, indexed once for a whole batch."""

    def __init__(self, db: CalibreDB) -> None:
        self.rows = {row["id"]: row for row in db.get_all_books()}
        # Folded display name to (id, stored spelling). Two rows can fold alike.
        self.authors: dict[str, list[tuple[int, str]]] = {}
        for entity in db.get_entities("authors"):
            stored = entity["name"] or ""
            self.authors.setdefault(_fold(unpipe_author(stored)), []).append(
                (entity["id"], stored)
            )
        self.by_author: dict[str, list[int]] = {}
        self.by_title: dict[str, list[int]] = {}
        self.by_series: dict[str, list[int]] = {}
        self.by_edition: dict[tuple[str, str], list[int]] = {}
        for book_id, row in sorted(self.rows.items()):
            for name in dict.fromkeys(row["authors"]):
                self.by_author.setdefault(name, []).append(book_id)
            title = _duplicate_title_key(row["title"] or "")
            if title:
                self.by_title.setdefault(title, []).append(book_id)
            if row["series"]:
                self.by_series.setdefault(row["series"], []).append(book_id)
            for key in _edition_keys(row):
                self.by_edition.setdefault(key, []).append(book_id)

    def cite(self, book_ids: Iterable[int]) -> tuple[HeldBook, ...]:
        return tuple(_evidence(self.rows[book_id]) for book_id in book_ids)

    def precedents(
        self,
        names: Iterable[str],
        excluded: frozenset[int],
        max_tags: int,
        max_examples: int,
        series: str | None = None,
    ) -> tuple[AuthorPrecedent, ...]:
        out = []
        for query in dict.fromkeys(unpipe_author(n or "").strip() for n in names):
            key = _fold(query)
            if not query or key == "unknown":
                continue

            def _canonical(text: str) -> str:
                # Exactness compares NFC-canonical casefolded forms: an
                # NFC query against an NFD-stored spelling of the same
                # name is the same name, not a folded match (#363).
                return unicodedata.normalize("NFC", text).casefold()

            matches = [
                (_canonical(unpipe_author(name)) != _canonical(query), author_id, name)
                for author_id, name in self.authors.get(key, ())
            ]
            for folded, author_id, name in sorted(matches):
                ids = [i for i in self.by_author.get(name, ()) if i not in excluded]
                if not ids:
                    continue
                counts: dict[str, int] = {}
                for book_id in ids:
                    for tag in self.rows[book_id]["tags"]:
                        counts[tag] = counts.get(tag, 0) + 1
                ranked = sorted(counts, key=lambda t: (-counts[t], _fold(t), t))
                examples = sorted(
                    ids,
                    key=lambda i: (
                        series is None or self.rows[i]["series"] != series,
                        not self.rows[i]["tags"],
                        i,
                    ),
                )
                out.append(
                    AuthorPrecedent(
                        query=query,
                        author_id=author_id,
                        author=unpipe_author(name),
                        match="folded" if folded else "exact",
                        book_count=len(ids),
                        tag_count=len(counts),
                        tags=tuple(TagCount(t, counts[t]) for t in ranked[:max_tags]),
                        examples=self.cite(examples[:max_examples]),
                    )
                )
        return tuple(out)

    def placement(
        self, book_id: int, neighbours: int, max_conflicts: int
    ) -> SeriesPlacement | None:
        row = self.rows[book_id]
        if not row["series"]:
            return None
        index = row["series_index"]
        members = self.by_series[row["series"]]
        others = [
            (self.rows[i]["series_index"], i)
            for i in members
            if i != book_id and self.rows[i]["series_index"] is not None
        ]
        before: list[int] = []
        after: list[int] = []
        conflicts: list[int] = []
        if index is not None:
            before = [
                i for at, i in sorted(others, key=lambda o: (-o[0], o[1])) if at < index
            ]
            after = [i for at, i in sorted(others) if at > index]
            conflicts = [i for at, i in others if at == index]
        return SeriesPlacement(
            series=row["series"],
            index=index,
            book_count=len(members),
            before=self.cite(before[:neighbours]),
            after=self.cite(after[:neighbours]),
            conflict_count=len(conflicts),
            conflicts=self.cite(conflicts[:max_conflicts]),
        )

    def compare(self, row: dict[str, Any]) -> dict[int, tuple[str, tuple[str, ...]]]:
        """``{book_id: (match, evidence)}`` for a row, held or described."""
        editions = _edition_keys(row)
        title = _duplicate_title_key(row["title"] or "")
        authors = {_fold(unpipe_author(a)) for a in row["authors"]} - {"unknown"}
        same_title = set(self.by_title.get(title, ())) if title else set()
        same_edition = {i for key in editions for i in self.by_edition.get(key, ())}
        whole = _whole_title_key(row)
        out = {}
        for other in sorted(same_title | same_edition):
            held = self.rows[other]
            shared = [
                editions[key]
                for key in sorted(editions.keys() & _edition_keys(held).keys())
            ]
            names = {unpipe_author(a) for a in held["authors"]}
            shared_authors = sorted(n for n in names if _fold(n) in authors)
            same_work = other in same_title and _whole_title_key(held) == whole
            evidence = list(shared)
            if same_work:
                evidence.append("title")
            elif other in same_title:
                evidence.append("title-before-colon")
            evidence.extend(f"author:{name}" for name in shared_authors)
            if shared and (other in same_title or shared_authors):
                match = "exact"
            elif same_work and shared_authors:
                match = "work"
            else:
                match = "ambiguous"
            out[other] = (match, tuple(evidence))
        return out

    def candidates(self, book_id: int) -> list[tuple[str, tuple[str, ...], int]]:
        found = self.compare(self.rows[book_id])
        found.pop(book_id, None)
        order = ("exact", "work", "ambiguous")
        return sorted(
            ((match, evidence, other) for other, (match, evidence) in found.items()),
            key=lambda c: (order.index(c[0]), c[2]),
        )


def _limit(name: str, value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def author_precedents(
    db: CalibreDB,
    authors: Iterable[str],
    *,
    exclude_ids: Iterable[int] = (),
    max_tags: int = 12,
    max_examples: int = 5,
) -> tuple[AuthorPrecedent, ...]:
    """Report how each named author's books are tagged, one record per author.

    Names match in either storage spelling. Records follow the order of
    ``authors``, with an exact match ahead of an accent-insensitive one. An
    author with no other books, and the ``Unknown`` placeholder, has no record.
    :meth:`CalibreDB.precedent_tags` remains the plain list of tag names.
    """
    if isinstance(authors, str):
        raise TypeError("authors must be an iterable of names, not a string")
    if isinstance(exclude_ids, (str, bytes)):
        # A bare string frozensets into characters, excluding nothing
        # meaningful (#363).
        raise TypeError("exclude_ids must be an iterable of ids, not a string")
    for book_id in exclude_ids:
        if isinstance(book_id, bool) or not isinstance(book_id, int):
            raise TypeError("exclude_ids must be integers")
    return _Library(db).precedents(
        authors,
        frozenset(exclude_ids),
        _limit("max_tags", max_tags),
        _limit("max_examples", max_examples),
    )


def curation_dossiers(
    db: CalibreDB,
    *,
    book_ids: Iterable[int] | None = None,
    query: str | None = None,
    max_books: int = 200,
    max_tags: int = 12,
    max_examples: int = 5,
    max_neighbours: int = 2,
    max_candidates: int = 10,
) -> tuple[CurationDossier, ...]:
    """Gather curation evidence for the books named by IDs or by a search.

    Pass exactly one of ``book_ids`` and ``query``. Results are ordered by book
    ID. An unknown ID raises ``ValueError``, and so does a selection larger
    than ``max_books``, instead of a silently shortened answer.

    ``max_candidates`` also bounds the listed series conflicts. A book is
    never evidence about itself. Other books in the batch can be, so
    compare the cited IDs with the batch when they share an author.
    """
    if (book_ids is None) == (query is None):
        raise ValueError("Pass exactly one of book_ids and query")
    limits = {
        name: _limit(name, value)
        for name, value in (
            ("max_books", max_books),
            ("max_tags", max_tags),
            ("max_examples", max_examples),
            ("max_neighbours", max_neighbours),
            ("max_candidates", max_candidates),
        )
    }
    if query is not None:
        selected = tuple(sorted(db.search(query)))
    else:
        selected = _known_book_ids(db, book_ids)
    if len(selected) > limits["max_books"]:
        raise ValueError(
            f"{len(selected)} books selected, more than max_books={max_books}"
        )
    if not selected:
        return ()
    library = _Library(db)
    out = []
    for book_id in selected:
        row = library.rows[book_id]
        candidates = library.candidates(book_id)
        out.append(
            CurationDossier(
                book=_evidence(row),
                precedents=library.precedents(
                    row["authors"],
                    frozenset({book_id}),
                    max_tags,
                    max_examples,
                    row["series"],
                ),
                series=library.placement(book_id, max_neighbours, max_candidates),
                candidate_count=len(candidates),
                candidates=tuple(
                    EditionCandidate(match, evidence, _evidence(library.rows[other]))
                    for match, evidence, other in candidates[:max_candidates]
                ),
            )
        )
    return tuple(out)
