"""Library integrity predicates, promoted from CalibreQuarry's frontend.

The mechanical definitions of "incomplete" — untagged, unrated, coverless,
duplicate, series-gapped — used to live as frontend SQL in CalibreQuarry's
``--audit`` (and were re-implemented again in ``scripts/validate_metadata.py``),
so every consumer had its own slightly different answer. This module is the
one shared definition; the taxonomy-driven opinionated layer stays in
Brandon's library linter.

Everything here is a pure function over the cached rows
(:meth:`cquarry.db.CalibreDB.get_all_books`); there is no SQL in this module.
The cover-file checks and :func:`find_failed_text_extraction` are the
exceptions that prove the rule: a flag over cached rows cannot see the disk,
and the FTS sidecar is a separate database, so since 1.30.0 (issue #31)
the disk predicates resolve in bulk -- :meth:`format_path_index`'s one
query and cover paths joined from the rows' ``books.path`` -- with
:func:`get_image_size` and :meth:`get_text_extractions` respectively.
Every id list is sorted.
"""

from __future__ import annotations

import contextlib
import functools
import os
import re
import uuid
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Literal

from cquarry._db_hydration import _duplicate_title_key, _known_book_ids
from cquarry.helpers import (
    SENTINEL_DATE_PREFIXES,
    _book_directory,
    _book_path_parts,
    _contained_path,
    detect_series_gaps,
    get_image_size,
    isbn_normalize,
    normalize_author_display,
    unpipe_author,
)
from cquarry.search import _LANG_2TO3, _LANG_MAP, _fold

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "INTEGRITY_CHECKS",
    "DuplicateGroup",
    "IntegrityCheck",
    "IntegrityCheckResult",
    "IntegrityFinding",
    "IntegrityReport",
    "LibraryListing",
    "check_library_disk",
    "find_authorless",
    "find_bad_language_codes",
    "find_coverless",
    "find_deprecated_formats",
    "find_duplicate_books",
    "find_duplicate_groups",
    "find_failed_text_extraction",
    "find_formatless",
    "find_identifierless",
    "find_invalid_uuids",
    "find_low_res_covers",
    "find_missing_cover_files",
    "find_missing_format_files",
    "find_sentinel_pubdates",
    "find_series_gaps",
    "find_unrated",
    "find_untagged",
    "run_integrity_checks",
]


def _books(db: CalibreDB) -> list[dict[str, Any]]:
    return db.get_all_books()


def find_untagged(db: CalibreDB) -> list[int]:
    """Books carrying no tags at all."""
    return sorted(b["id"] for b in _books(db) if not b["tags"])


def find_unrated(db: CalibreDB) -> list[int]:
    """Books with no rating (``None`` and ``0`` both read as unrated)."""
    return sorted(
        b["id"] for b in _books(db) if b["rating"] is None or b["rating"] == 0
    )


def find_authorless(db: CalibreDB) -> list[int]:
    """Books with no authors, or only the placeholder ``Unknown``."""
    return sorted(
        b["id"] for b in _books(db) if not b["authors"] or b["authors"] == ["Unknown"]
    )


def find_formatless(db: CalibreDB) -> list[int]:
    """Books with no catalogued format rows (metadata-only entries)."""
    return sorted(b["id"] for b in _books(db) if not b["formats"])


def find_coverless(db: CalibreDB) -> list[int]:
    """Books whose ``has_cover`` flag is unset (the catalogued answer — the
    file question is :func:`find_missing_cover_files`)."""
    return sorted(b["id"] for b in _books(db) if not b["has_cover"])


def _cover_path_for(
    root: str, book_path: str, directories: dict[str, tuple[str, ...]]
) -> str | None:
    """Reuse parsed paths while validating every component from the library root."""
    try:
        parts = directories.get(book_path)
        if parts is None:
            parts = directories[book_path] = _book_path_parts(book_path)
        return _contained_path(root, *parts, "cover.jpg")
    except ValueError:
        return None


def find_missing_cover_files(db: CalibreDB) -> list[int]:
    """Books where the flag says yes but no cover file resolves on disk.

    Deliberately skips books with an empty ``books.path`` — there is nowhere
    to look, so the flag cannot be contradicted. This is the answer to the
    question :func:`find_low_res_covers` excludes. Zero SQL per book since
    1.30.0 (issue #31): the rows already carry ``books.path``.
    """
    out: list[int] = []
    root = os.path.dirname(db.db_path)
    directories: dict[str, tuple[str, ...]] = {}
    for b in _books(db):
        if not b["has_cover"] or not b["path"]:
            continue
        cover_path = _cover_path_for(root, b["path"], directories)
        if cover_path is None or not os.path.exists(cover_path):
            out.append(b["id"])
    return sorted(out)


def _missing_format_files(db: CalibreDB) -> dict[int, list[str]]:
    """``{book_id: [path, ...]}`` for catalogued format files absent on disk."""
    pathless = {b["id"] for b in _books(db) if not b["path"]}
    out: dict[int, list[str]] = {}
    for path, book in db.format_path_index().items():
        if book not in pathless and not os.path.exists(path):
            out.setdefault(book, []).append(path)
    return out


def find_missing_format_files(db: CalibreDB) -> list[int]:
    """Books with a catalogued format whose file is absent on disk.

    Closes the integrity family's last disk hole: :func:`find_formatless`
    catches books with no ``data`` rows, :func:`find_missing_cover_files`
    the cover, and this one the format rows whose file is gone (deleted by
    hand, a moved library, a partial restore) while the catalog keeps
    offering it. Since 1.30.0 (issue #31) the check rides
    :meth:`CalibreDB.format_path_index`'s single bulk query -- the old
    shape called :meth:`CalibreDB.get_format_path` per format, two SQL
    queries each, 200k queries on a 50k-book library. Books with an empty
    ``books.path`` are skipped: there is nowhere to look, so the check
    cannot be contradicted (the same rule as the cover check)."""
    return sorted(_missing_format_files(db))


def find_deprecated_formats(
    db: CalibreDB, formats: set[str] | list[str] | tuple[str, ...]
) -> list[int]:
    """Books whose entire format set is inside ``formats``.

    ``formats`` is the caller's list of deprecated names (case-insensitive;
    CalibreQuarry curates ``{"MOBI", "LIT", "LRF", "DJVU", "PDB", "AZW"}``).
    cquarry owns only the subset-of mechanism — what counts as deprecated is
    a curation opinion, not a database fact. Formatless books are excluded:
    "no formats at all" is :func:`find_formatless`'s answer, not this one's.
    """
    if isinstance(formats, (str, bytes)):
        raise TypeError("formats must be a collection, not str or bytes")
    deprecated = {f.strip().upper() for f in formats}
    out: list[int] = []
    for b in _books(db):
        fmts = {f.strip().upper() for f in b["formats"]}
        if fmts and fmts.issubset(deprecated):
            out.append(b["id"])
    return sorted(out)


def find_low_res_covers(
    db: CalibreDB, min_dimension: int = 500
) -> dict[int, tuple[int, int]]:
    """``{book_id: (width, height)}`` for covers under ``min_dimension`` px.

    Only books whose cover file actually resolves and parses are judged
    (sniffed JPEG/PNG, header-only); missing cover files are
    :func:`find_missing_cover_files`' answer, and unreadable images are
    skipped rather than guessed at.
    """
    out: dict[int, tuple[int, int]] = {}
    root = os.path.dirname(db.db_path)
    directories: dict[str, tuple[str, ...]] = {}
    for b in _books(db):
        if not b["has_cover"] or not b["path"]:
            continue
        cover = _cover_path_for(root, b["path"], directories)
        if cover is None:
            continue
        if not os.path.exists(cover):
            continue
        size = get_image_size(cover)
        if not size:
            continue
        w, h = size
        if max(w, h) < min_dimension:
            out[b["id"]] = (w, h)
    return out


def find_duplicate_books(
    db: CalibreDB,
) -> dict[tuple[str, str], list[int]]:
    """Groups of books sharing (title, primary author), lowercased.

    Multi-member groups only — a singleton is not a duplicate. Keys are
    ``(title.lower(), primary_author.lower())`` with the primary author
    taken through :func:`cquarry.helpers.normalize_author_display`'s
    ``primary_only`` mode; id lists sorted.
    """
    groups: dict[tuple[str, str], list[int]] = {}
    for b in _books(db):
        title = (b["title"] or "").strip().lower()
        authors = b["authors"] or []
        if not title or not authors:
            continue
        primary = normalize_author_display(
            [unpipe_author(a) for a in authors], primary_only=True
        )
        key = (title, primary.strip().lower())
        groups.setdefault(key, []).append(b["id"])
    return {k: sorted(v) for k, v in groups.items() if len(v) > 1}


@dataclass(frozen=True)
class DuplicateGroup:
    """One ranked cluster of duplicate books detected by :func:`find_duplicate_groups`."""

    rule: str
    key: tuple[str, ...]
    book_ids: tuple[int, ...]
    canonical_id: int


_DUPLICATE_GROUP_RULES = (
    "title_author",
    "fuzzy_title_author",
    "isbn",
    "format_hash",
)
_TIEBREAK_FIELDS = frozenset(
    {
        "completeness",
        "has_cover",
        "formats",
        "format_count",
        "rating",
        "size",
        "pages",
        "id",
        "title",
        "timestamp",
        "pubdate",
    }
)
_TIEBREAK_DEFAULT_DESC = frozenset(
    {"completeness", "has_cover", "formats", "format_count", "rating", "size", "pages"}
)


def _completeness_score(book: dict[str, Any]) -> tuple[int, int, int, int, int]:
    """Metadata completeness vector (higher is better) for default survivor ranking."""
    has_cover = int(bool(book.get("has_cover")))
    format_count = len(book.get("formats") or ())
    pubdate = book.get("pubdate") or ""
    has_pubdate = bool(
        isinstance(pubdate, str)
        and pubdate.strip()
        and not pubdate.startswith(SENTINEL_DATE_PREFIXES)
    )
    core_populated = sum(
        (
            bool((book.get("title") or "").strip()),
            bool(book.get("authors")),
            bool((book.get("series") or "").strip()),
            bool((book.get("publisher") or "").strip()),
            bool(book.get("tags")),
            bool(book.get("languages")),
            has_pubdate,
            bool(book.get("rating")),
        )
    )
    ident_count = len(book.get("identifiers") or {})
    has_rating = int(bool(book.get("rating")))
    return (has_cover, format_count, core_populated, ident_count, has_rating)


def _rank_duplicate_ids(
    ids: list[int],
    by_id: dict[int, dict[str, Any]],
    tiebreak: Sequence[str] | None,
) -> tuple[int, ...]:
    unique_ids = sorted(set(ids))
    if not tiebreak:
        unique_ids.sort(
            key=lambda bid: (
                tuple(-x for x in _completeness_score(by_id[bid])),
                bid,
            )
        )
        return tuple(unique_ids)

    specs: list[tuple[str, bool]] = []
    for raw in tiebreak:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"Invalid tiebreak criterion: {raw!r}")
        token = raw.strip()
        prefix = token[:1]
        if prefix in ("+", "-"):
            field = token[1:].lower()
            desc = prefix == "-"
        else:
            field = token.lower()
            desc = field in _TIEBREAK_DEFAULT_DESC
        if field not in _TIEBREAK_FIELDS:
            raise ValueError(
                f"Unknown tiebreak field {raw!r}. Available: "
                + ", ".join(sorted(_TIEBREAK_FIELDS))
            )
        specs.append((field, desc))

    ranked = list(unique_ids)
    # Final deterministic tie-breaker: lowest book ID wins.
    ranked.sort()

    def _val(book: dict[str, Any], field: str) -> Any:
        if field == "completeness":
            return _completeness_score(book)
        if field == "has_cover":
            return int(bool(book.get("has_cover")))
        if field in ("formats", "format_count"):
            return len(book.get("formats") or ())
        if field == "rating":
            r = book.get("rating")
            return r if r else None
        if field == "size":
            return book.get("size")
        if field == "pages":
            return book.get("pages")
        if field == "id":
            return book["id"]
        if field == "title":
            t = (book.get("title") or "").strip().lower()
            return t or None
        if field in ("timestamp", "pubdate"):
            v = book.get(field)
            if (
                not isinstance(v, str)
                or not v.strip()
                or v.startswith(SENTINEL_DATE_PREFIXES)
            ):
                return None
            return v
        return None

    for field, desc in reversed(specs):
        present = []
        missing = []
        for bid in ranked:
            v = _val(by_id[bid], field)
            if v is None:
                missing.append(bid)
            else:
                present.append((v, bid))
        present.sort(key=lambda item: item[0], reverse=desc)
        ranked = [bid for _, bid in present] + missing
    return tuple(ranked)


def find_duplicate_groups(
    db: CalibreDB,
    *,
    keys: Sequence[str] = ("title_author",),
    strict: bool = True,
    tiebreak: Sequence[str] | None = None,
) -> list[DuplicateGroup]:
    """Group duplicate books by configurable keys and rank a canonical survivor.

    Supported ``keys``:
      - ``"title_author"``: exact lowercased ``(title, primary_author)``
      - ``"fuzzy_title_author"``: article/subtitle-scrubbed title + folded first author
      - ``"isbn"``: normalized ISBN identifier
      - ``"format_hash"``: size-prefiltered SHA-256 content hash via ``db.format_hash()``

    With ``strict=True`` (default), multi-part keys require every component to
    be populated; with ``strict=False``, partial title/author keys are allowed
    when at least one component is non-empty. Each returned :class:`DuplicateGroup`
    orders ``book_ids`` best-first (defaulting to metadata completeness, then
    lowest ``id``) with ``canonical_id == book_ids[0]``.
    """
    rule_list = [keys] if isinstance(keys, str) else list(keys)
    if not rule_list:
        raise ValueError("keys must contain at least one duplicate rule")
    seen_rules: list[str] = []
    for rule in rule_list:
        if rule not in _DUPLICATE_GROUP_RULES:
            raise ValueError(
                f"Unknown duplicate rule {rule!r}. Available: "
                + ", ".join(_DUPLICATE_GROUP_RULES)
            )
        if rule not in seen_rules:
            seen_rules.append(rule)

    # Validate tiebreak upfront even if zero groups are found.
    books = _books(db)
    by_id = {b["id"]: b for b in books}
    if tiebreak is not None:
        _rank_duplicate_ids([], by_id, tiebreak)

    out: list[DuplicateGroup] = []
    for rule in seen_rules:
        buckets: dict[tuple[str, ...], list[int]] = {}
        if rule == "title_author":
            for b in books:
                title = (b["title"] or "").strip().lower()
                authors = b["authors"] or []
                primary = (
                    normalize_author_display(
                        [unpipe_author(a) for a in authors], primary_only=True
                    )
                    .strip()
                    .lower()
                    if authors
                    else ""
                )
                if strict:
                    if not title or not primary:
                        continue
                elif not title and not primary:
                    continue
                buckets.setdefault((title, primary), []).append(b["id"])
        elif rule == "fuzzy_title_author":
            for b in books:
                title_key = _duplicate_title_key(b["title"] or "")
                authors = b["authors"] or []
                author_key = _fold(unpipe_author(authors[0])) if authors else ""
                if strict:
                    if not title_key or not author_key:
                        continue
                elif not title_key and not author_key:
                    continue
                buckets.setdefault((title_key, author_key), []).append(b["id"])
        elif rule == "isbn":
            for b in books:
                raw_isbn = (b.get("identifiers") or {}).get("isbn")
                norm = isbn_normalize(raw_isbn) if raw_isbn else ""
                if not norm:
                    continue
                buckets.setdefault((norm,), []).append(b["id"])
        elif rule == "format_hash":
            # Pre-filter by (FORMAT_UPPER, uncompressed_size) so SHA-256 reads
            # touch only size-colliding format files across distinct books.
            for (fmt, _size), candidate_books in db._format_size_groups().items():
                distinct = sorted(set(candidate_books))
                if len(distinct) < 2:
                    continue
                for bid in distinct:
                    if bid not in by_id:
                        continue
                    try:
                        digest = db.format_hash(bid, fmt)
                    except FileNotFoundError, OSError, ValueError:
                        continue
                    buckets.setdefault((fmt, digest), []).append(bid)

        for key in sorted(buckets):
            member_ids = sorted(set(buckets[key]))
            if len(member_ids) < 2:
                continue
            ranked = _rank_duplicate_ids(member_ids, by_id, tiebreak)
            out.append(
                DuplicateGroup(
                    rule=rule,
                    key=key,
                    book_ids=ranked,
                    canonical_id=ranked[0],
                )
            )
    return out


def find_identifierless(db: CalibreDB) -> list[int]:
    """Books carrying no identifiers at all (the ISBN/GoodReads/ASIN EAV
    store). The curation-facing opposite of :meth:`CalibreDB.get_identifiers`;
    promoted from Hermitage's inline Insights predicate."""
    return sorted(b["id"] for b in db.get_all_books() if not b["identifiers"])


def _uuid_fault(value: Any) -> str | None:
    """Why a stored book UUID is unusable, or None when it is fine."""
    if not value:
        return "empty"
    try:
        uuid.UUID(value)
    except ValueError, AttributeError, TypeError:
        return "malformed"
    return None


def find_invalid_uuids(db: CalibreDB) -> list[int]:
    """Books whose ``uuid`` is empty or does not parse as a UUID.

    The metadata-quality half of the uuid story: the reader degrades
    pre-``uuid``-column schemas to ``""``, and hand-built rows can carry
    any garbage, so an unparseable id is reported as seen rather than
    assumed away."""
    return sorted(b["id"] for b in _books(db) if _uuid_fault(b.get("uuid")))


def find_sentinel_pubdates(db: CalibreDB) -> list[int]:
    """Books whose ``pubdate`` is the undefined-date sentinel (Calibre's
    ``0101-01-01``, or its ``0100-01-01`` ancestor -- the same pair the
    search engine and the listing sort treat as dateless). A real
    publication date of year 1 would be indistinguishable; nobody has
    one."""
    return sorted(
        b["id"]
        for b in _books(db)
        if isinstance(b.get("pubdate"), str)
        and b["pubdate"].startswith(SENTINEL_DATE_PREFIXES)
    )


def _is_language_code(code: Any) -> bool:
    return (
        isinstance(code, str)
        and len(code) == 3
        and code.isascii()
        and code.isalpha()
        and code.islower()
    )


_KNOWN_LANGUAGES = frozenset({*_LANG_MAP.values(), *_LANG_2TO3.values()})


def _suggested_language(code: Any) -> str | None:
    """The code a bad one stands for, when the language map knows it.

    Not ``canonical_language()``: that reads a search term, so it drops a
    leading ``=`` and returns an unknown name unchanged (#590).
    """
    if not isinstance(code, str):
        return None
    name = code.strip().lower()
    if name in _KNOWN_LANGUAGES:
        return name
    return _LANG_MAP.get(name) or _LANG_2TO3.get(name)


def find_bad_language_codes(db: CalibreDB) -> list[int]:
    """Books linked to a language code that is not an ISO 639-2 code.

    Calibre stores three-letter lowercase codes in ``languages.lang_code``;
    a bare name (``English``), a two-letter code, or an empty string is
    the data-quality smell the OPF linters flag. Shape check only: the
    code must be exactly three ASCII letters (no registry, so a valid
    but rare code never false-positives)."""
    return sorted(
        b["id"]
        for b in _books(db)
        if not all(map(_is_language_code, b.get("languages") or []))
    )


def find_failed_text_extraction(db: CalibreDB) -> dict[int, dict[str, str]]:
    """``{book_id: {FORMAT: err_msg}}`` for formats whose extraction failed.

    Reads the FTS sidecar's extraction status via
    :meth:`CalibreDB.get_text_extractions` and keeps the rows with a
    non-empty ``err_msg`` -- Calibre records scans, DRM, and corrupt files
    there when it indexes book contents. The third sanctioned SQL ride in
    this module (after the two cover-file checks): the sidecar is a separate
    database the cached rows cannot see. Empty dict when the sidecar is
    absent (nothing was ever extracted).
    """
    failed: dict[int, dict[str, str]] = {}
    rows = sorted(db.get_text_extractions(), key=lambda r: (r["book"], r["format"]))
    for row in rows:
        msg = row.get("err_msg") or ""
        if msg.strip():
            failed.setdefault(row["book"], {})[row["format"]] = msg
    return failed


def find_series_gaps(db: CalibreDB) -> dict[str, list[int]]:
    """``{series_name: [missing_indices]}`` for every gapped series.

    Composes :meth:`CalibreDB.get_all_series` with
    :func:`cquarry.helpers.detect_series_gaps`; empty for fully collected or
    singleton series. The lists are CAPPED at 1000 entries per series
    (issue #184): one bad row used to build a hundred-million-entry list
    here; :func:`cquarry.helpers.detect_series_gap_runs` carries the
    compact ``(start, end)`` runs for callers that need the full truth.
    """
    out: dict[str, list[int]] = {}
    for s in db.get_all_series():
        gaps = detect_series_gaps(s["indices"], s["max_index"])
        if gaps:
            out[s["name"]] = gaps
    return out


# ---------------------------------------------------------------------------
# The check_library walk (1.24, Phase 15): the extra side of the disk story.
# find_missing_format_files / find_missing_cover_files above answer "the
# catalog points at files that are gone"; this walk answers the mirror image,
# upstream `calibre/utils/check_library.py` shape: files and directories the
# catalog does not know about, paths that stopped matching, and folders that
# could not be read at all. One pass over the library tree, categorized.
# ---------------------------------------------------------------------------

# Files every Calibre book directory may legitimately hold (cover.png is
# legacy only: pre-1.28.3 set_cover wrote it and issue #10 stopped that, but
# unhealed book dirs may still carry one -- tolerated, never written, never
# resolved as THE cover).
_BOOK_DIR_NORMALS = frozenset({"metadata.opf", "cover.jpg", "cover.png", "data"})

# Library-root entries that are not book directories (upstream
# IGNORE_AT_TOP_LEVEL, plus the retired-DB backup spellings).
_TOP_LEVEL_IGNORES = frozenset(
    {
        "metadata.db",
        "metadata_db_prefs_backup.json",
        "metadata_pre_restore.db",
        "full-text-search.db",
        ".caltrash",
        ".calnotes",
        # CalibreQuarry's EPUB quality reports and repair drafts.
        ".cq-quality-cache",
        ".cq-quality-work",
        # Mirror relations.SIDECAR_DIR without importing the relation store.
        ".calrelations",
        # cquarry's own crash-durable write journal (issue #303; the literal
        # mirrors JOURNAL_DIR in _write_recovery without a write-side import).
        # Recovery keeps it in place after converging, and acknowledge_held()
        # retains *.acknowledged records inside it, so it is legitimate
        # top-level state, never an author directory (issue #352).
        ".cquarry-journal",
    }
)

# Extensions that are never ebook formats (upstream restore.py
# NON_EBOOK_EXTENSIONS); everything else with a plausible token extension
# reads as a format file.
_NON_EBOOK_EXTENSIONS = frozenset(
    {"jpg", "jpeg", "gif", "png", "bmp", "opf", "swp", "swo"}
)

# upstream's `^.* \((\d+)\)$`: the book id rides the title dir in
# parentheses.
_BOOK_DIR_ID_RE = re.compile(r"^.* \((\d+)\)$")

_PLAGIBLE_EXT_RE = re.compile(r"^[a-z0-9_]+$")


def _looks_like_ebook_file(filename: str) -> bool:
    """Structural format-file classifier: a plausible token extension that
    is not an image/OPF/junk suffix.

    Deliberately NOT upstream's curated ``BOOK_EXTENSIONS`` list (stdlib
    has none): a ``.foo`` data file reads as a format candidate here where
    upstream would call it an unknown file. Callers filter with
    ``extension_ignores``; ``ORIGINAL_<FMT>`` save copies classify as
    formats, exactly like upstream's ``removeprefix("original_")``."""
    stem, dot, ext = filename.rpartition(".")
    if not dot or not stem or not ext:
        return False
    ext = ext.lower().removeprefix("original_")
    if ext in _NON_EBOOK_EXTENSIONS:
        return False
    return _PLAGIBLE_EXT_RE.fullmatch(ext) is not None


class LibraryListing:
    """Folder listings of one library, each read from disk at most once.

    Pass one listing to :func:`check_library_disk` and read the same object
    from your own checks, so they share a single walk (issue #504). A folder
    is listed on first use. A failed read is remembered too, and every later
    request raises the same :class:`OSError`. Nothing expires: make a new
    listing after the library changes.
    """

    def __init__(self, db: CalibreDB) -> None:
        self.root = os.path.dirname(os.path.abspath(db.db_path))
        self._folders: dict[
            tuple[str, ...], tuple[os.DirEntry[str], ...] | OSError
        ] = {}

    def entries(self, path: str = "") -> tuple[os.DirEntry[str], ...]:
        """The entries of one folder, sorted by name.

        ``path`` is relative to the library root with ``/`` separators, like
        ``books.path``; ``""`` is the root itself. An absolute path or one
        with ``..`` raises ``ValueError``. A linked folder is followed, as
        :func:`os.scandir` does, so check for links first when that matters.
        """
        parts = _book_path_parts(path) if path else ()
        found = self._folders.get(parts)
        if found is None:
            try:
                with os.scandir(os.path.join(self.root, *parts)) as scan:
                    found = tuple(sorted(scan, key=lambda entry: entry.name))
            except OSError as error:
                found = error
            self._folders[parts] = found
        if isinstance(found, OSError):
            raise found.with_traceback(None)
        return found


def check_library_disk(
    db: CalibreDB,
    *,
    name_ignores: set[str] | list[str] | tuple[str, ...] = (),
    extension_ignores: set[str] | list[str] | tuple[str, ...] = (),
    parity: bool = False,
    listing: LibraryListing | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """The extra-side disk checks of upstream's ``check_library`` (1.24).

    One walk over the library tree beside ``metadata.db``, returning
    categorized findings as ``{category: [entry]}``; every entry is
    ``{"book_id": int, "title_dir": str, "path": str}`` (``book_id`` 0 when
    the finding belongs to no catalogued book; ``failed_folders`` entries
    add ``{"error": traceback}``):

    - ``extra_titles``: directories whose ``Title (id)`` id is unknown, or
      whose canonical row already has its own directory on disk.
    - ``extra_authors``: author directories holding no recognized title.
    - ``malformed_paths``: a directory carrying a live book's id under a
      spelling ``books.path`` does not say (the canonical directory is
      missing, so this dir is the book's files under the wrong name).
    - ``extra_formats``: format-like files on disk no ``data`` row names.
    - ``extra_files``: non-format unknown files in book directories
      (anything outside the catalog, the covers, ``metadata.opf``, and the
      ``data/`` extras dir).
    - ``extra_covers``: a cover file on disk while ``has_cover`` is unset
      (the mirror of :func:`find_missing_cover_files`).
    - ``failed_folders``: directories that raised while being read.

    The missing side is deliberately not re-answered here:
    :func:`find_missing_format_files` and :func:`find_missing_cover_files`
    are the predicates for "catalogued but gone". Names in
    ``name_ignores`` (exact) and extensions in ``extension_ignores``
    (``"jpg"`` or ``".jpg"``) are skipped during the walk, upstream's
    fnmatch shape narrowed to the common case. POSIX case sensitivity is
    assumed (the ecosystem's target; upstream branches on
    ``is_case_sensitive``).
    With ``parity=True``, return all twelve Calibre categories and apply
    case-sensitive glob matching to ignored names.

    ``listing`` reuses a caller's :class:`LibraryListing` instead of reading
    the folders again. Findings are the same either way, and the path-safety
    and missing-file checks still ask the disk. A listing of a different
    library raises ``ValueError``.
    """
    root = os.path.dirname(os.path.abspath(db.db_path))
    if listing is not None and os.path.realpath(listing.root) != os.path.realpath(root):
        raise ValueError(
            f"The listing is for a different library: {listing.root!r}, not {root!r}"
        )

    def names_in(rel: str, path: str) -> list[str]:
        if listing is None:
            return os.listdir(path)
        return [entry.name for entry in listing.entries(rel)]

    rows = db.get_all_books()
    row_by_id = {b["id"]: b for b in rows}
    books_by_path = {b["path"]: b for b in rows if b["path"]}
    # One bulk query replaces the per-book get_formats probe (issue #31):
    # the index builds each path exactly as get_format_path does, so the
    # basenames grouped per book are the catalogued `name.ext` strings.
    catalogued_by_book: dict[int, set[str]] = {}
    format_index = db.format_path_index()
    for indexed_path, indexed_book in format_index.items():
        basename = os.path.basename(indexed_path)
        if basename.startswith("."):
            # check_library_disk's own old comprehension skipped falsy
            # data.name rows; the index's "<empty stem>.<ext>" basename
            # filter mirrors exactly that corner (review pass).
            continue
        catalogued_by_book.setdefault(indexed_book, set()).add(basename)
    ignores = frozenset(name_ignores)

    def ignored(name: str) -> bool:
        return (
            any(fnmatchcase(name, pattern) for pattern in ignores)
            if parity
            else name in ignores
        )

    ext_ignores = {"." + str(e).lower().lstrip(".") for e in extension_ignores}
    out: dict[str, list[dict[str, Any]]] = {
        key: []
        for key in (
            "extra_authors",
            "extra_titles",
            "malformed_paths",
            "malformed_formats",
            "extra_formats",
            "extra_files",
            "extra_covers",
            "failed_folders",
        )
    }
    if parity:
        out.update(
            (key, [])
            for key in (
                "invalid_authors",
                "invalid_titles",
                "missing_formats",
                "missing_covers",
            )
        )
        for path, book_id in sorted(format_index.items()):
            row = row_by_id.get(book_id)
            if row is None:
                continue
            name = os.path.basename(path)
            if (
                not os.path.isfile(path)
                and not ignored(name)
                and os.path.splitext(name)[1].lower() not in ext_ignores
            ):
                out["missing_formats"].append(
                    {
                        "book_id": book_id,
                        "title_dir": os.path.basename(row["path"]),
                        "path": os.path.relpath(path, root),
                    }
                )
        directories: dict[str, tuple[str, ...]] = {}
        for row in rows:
            if row["has_cover"] and row["path"] and not ignored("cover.jpg"):
                cover = _cover_path_for(root, row["path"], directories)
                if cover is None or not os.path.isfile(cover):
                    out["missing_covers"].append(
                        {
                            "book_id": row["id"],
                            "title_dir": os.path.basename(row["path"]),
                            "path": row["path"] + "/cover.jpg",
                        }
                    )
    book_dirs: list[tuple[str, str, int, dict[str, Any]]] = []

    try:
        author_dirs = sorted(names_in("", root))
    except OSError as error:
        out["failed_folders"].append(
            {"book_id": 0, "title_dir": "", "path": ".", "error": str(error)}
        )
        return out

    for auth_dir in author_dirs:
        if (
            ignored(auth_dir)
            or auth_dir in _TOP_LEVEL_IGNORES
            or (
                parity
                and auth_dir
                in (
                    "metadata.db-journal",
                    "metadata.db-wal",
                    "metadata.db-shm",
                    "full-text-search.db-journal",
                    "full-text-search.db-wal",
                    "full-text-search.db-shm",
                )
            )
        ):
            continue
        try:
            auth_path = _book_directory(root, auth_dir)
        except ValueError as error:
            out["failed_folders"].append(
                {
                    "book_id": 0,
                    "title_dir": auth_dir,
                    "path": auth_dir,
                    "error": str(error),
                }
            )
            continue
        if not os.path.isdir(auth_path):
            if parity:
                out["invalid_authors"].append(
                    {"book_id": 0, "title_dir": auth_dir, "path": auth_dir}
                )
            continue
        found_titles = False
        try:
            for title_dir in sorted(names_in(auth_dir, auth_path)):
                if ignored(title_dir):
                    continue
                rel = auth_dir + "/" + title_dir
                try:
                    title_path = _book_directory(root, rel)
                except ValueError as error:
                    out["failed_folders"].append(
                        {
                            "book_id": 0,
                            "title_dir": title_dir,
                            "path": rel,
                            "error": str(error),
                        }
                    )
                    continue
                m = _BOOK_DIR_ID_RE.fullmatch(title_dir)
                if m is None or not os.path.isdir(title_path):
                    category = "invalid_titles" if parity else "extra_titles"
                    out[category].append(
                        {
                            "book_id": 0,
                            "title_dir": title_dir,
                            "path": auth_dir + "/" + title_dir,
                        }
                    )
                    continue
                book_id = int(m.group(1))
                row = books_by_path.get(rel)
                if row is None:
                    row = row_by_id.get(book_id)
                    canonical = row.get("path") if row is not None else None
                    existing = False
                    if canonical:
                        with contextlib.suppress(ValueError, OSError):
                            existing = os.path.isdir(_book_directory(root, canonical))
                    if row is None or existing:
                        # Unknown id, or the id's real directory exists
                        # elsewhere: a stale directory nobody owns.
                        out["extra_titles"].append(
                            {"book_id": book_id, "title_dir": title_dir, "path": rel}
                        )
                        continue
                    # A live book's id under the wrong spelling, with no
                    # canonical directory on disk: the files are the book's,
                    # the path is wrong.
                    out["malformed_paths"].append(
                        {"book_id": book_id, "title_dir": title_dir, "path": rel}
                    )
                found_titles = True
                book_dirs.append((rel, title_dir, book_id, row))
        except OSError as error:
            out["failed_folders"].append(
                {
                    "book_id": 0,
                    "title_dir": auth_dir,
                    "path": auth_dir,
                    "error": str(error),
                }
            )
            continue
        if not found_titles:
            out["extra_authors"].append(
                {"book_id": 0, "title_dir": auth_dir, "path": auth_dir}
            )

    for rel, title_dir, book_id, row in book_dirs:
        try:
            book_path = _book_directory(root, rel)
            filenames = {
                f
                for f in names_in(rel, book_path)
                if not ignored(f)
                and (
                    os.path.splitext(f)[1].lower() not in ext_ignores
                    or f in ("cover.jpg", "cover.png")
                )
            }
        except (OSError, ValueError) as error:
            out["failed_folders"].append(
                {
                    "book_id": book_id,
                    "title_dir": title_dir,
                    "path": rel,
                    "error": str(error),
                }
            )
            continue
        on_disk_formats = {f for f in filenames if _looks_like_ebook_file(f)}
        catalogued = catalogued_by_book.get(book_id, set())
        # upstream's case-sensitive shape: an on-disk format file the
        # catalog names only under a different case is malformed; one it
        # does not name at all is extra.
        missing_lower = {c.lower() for c in catalogued - on_disk_formats}
        for name in sorted(on_disk_formats - catalogued - _BOOK_DIR_NORMALS):
            entry = {
                "book_id": book_id,
                "title_dir": title_dir,
                "path": rel + "/" + name,
            }
            if name.lower() in missing_lower:
                out["malformed_formats"].append(entry)
            else:
                out["extra_formats"].append(entry)
        # Unknown non-format files (the catalogued unknown-extension names
        # and the data/ extras dir aside).
        for name in sorted(filenames - on_disk_formats - _BOOK_DIR_NORMALS):
            if name in catalogued:
                continue
            out["extra_files"].append(
                {"book_id": book_id, "title_dir": title_dir, "path": rel + "/" + name}
            )
        # Extra covers: files on disk, flag down (the missing side is
        # find_missing_cover_files).
        if not row.get("has_cover"):
            for cover in ("cover.jpg", "cover.png"):
                if cover in filenames:
                    out["extra_covers"].append(
                        {
                            "book_id": book_id,
                            "title_dir": title_dir,
                            "path": rel + "/" + cover,
                        }
                    )
    return out


# ---------------------------------------------------------------------------
# One runner over the predicates above (issue #339).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IntegrityCheck:
    """One named check. ``default`` checks run when none are selected.

    ``remediation`` names the :class:`~cquarry.write.WritableCalibreDB` methods
    that can settle some or all of what the check reports. They are names only,
    because this module never writes, and a person still decides whether and how
    to use one. It is empty when no method can.
    """

    name: str
    category: Literal["metadata", "sidecar", "disk"]
    description: str
    default: bool = True
    remediation: tuple[str, ...] = ()


INTEGRITY_CHECKS: tuple[IntegrityCheck, ...] = (
    IntegrityCheck(
        "untagged",
        "metadata",
        "Books with no tags",
        remediation=("set_tags", "add_tag"),
    ),
    IntegrityCheck(
        "unrated", "metadata", "Books with no rating", remediation=("set_rating",)
    ),
    IntegrityCheck(
        "authorless",
        "metadata",
        "Books with no author, or only Unknown",
        remediation=("set_authors",),
    ),
    IntegrityCheck(
        "formatless",
        "metadata",
        "Books with no catalogued format",
        remediation=("add_format_file",),
    ),
    IntegrityCheck(
        "coverless",
        "metadata",
        "Books without the cover flag",
        remediation=("set_cover",),
    ),
    IntegrityCheck(
        "identifierless",
        "metadata",
        "Books with no identifiers",
        remediation=("set_identifier",),
    ),
    IntegrityCheck("invalid_uuids", "metadata", "Books with an unusable UUID"),
    IntegrityCheck(
        "sentinel_pubdates",
        "metadata",
        "Books with an undefined publication date",
        remediation=("set_pubdate",),
    ),
    IntegrityCheck(
        "bad_language_codes",
        "metadata",
        "Books with a malformed language code",
        remediation=("set_languages",),
    ),
    IntegrityCheck(
        "deprecated_formats",
        "metadata",
        "Books held only in the caller's deprecated formats",
        default=False,
        remediation=("add_format_file", "remove_format"),
    ),
    IntegrityCheck(
        "duplicate_books",
        "metadata",
        "Books sharing a title and first author",
        remediation=("merge_books",),
    ),
    IntegrityCheck(
        "duplicate_groups",
        "metadata",
        "Ranked duplicates by title and first author",
        default=False,
        remediation=("merge_books",),
    ),
    IntegrityCheck(
        "series_gaps",
        "metadata",
        "Series with missing whole numbers",
        remediation=("set_series_index", "set_series"),
    ),
    IntegrityCheck(
        "failed_text_extraction",
        "sidecar",
        "Formats Calibre could not index",
        remediation=("fts_reindex_book", "replace_format_file"),
    ),
    IntegrityCheck(
        "missing_cover_files",
        "disk",
        "Flagged covers absent on disk",
        default=False,
        remediation=("set_cover", "set_has_cover"),
    ),
    IntegrityCheck(
        "missing_format_files",
        "disk",
        "Catalogued formats absent on disk",
        default=False,
        remediation=("remove_format",),
    ),
    IntegrityCheck(
        "low_res_covers",
        "disk",
        "Covers below the minimum size",
        default=False,
        remediation=("set_cover",),
    ),
    IntegrityCheck(
        "library_disk",
        "disk",
        "Files the catalogue does not know",
        default=False,
        remediation=("add_format_file", "set_has_cover"),
    ),
)


@dataclass(frozen=True)
class IntegrityFinding:
    """One problem and every book it involves.

    ``detail`` holds sorted ``(name, value)`` pairs of JSON-compatible values
    that say why the finding was made. It is empty when the check's description
    already says everything, such as a book with no tags.
    """

    check: str
    book_ids: tuple[int, ...]
    detail: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class IntegrityCheckResult:
    """The findings of one completed check, in a stable order."""

    check: str
    category: Literal["metadata", "sidecar", "disk"]
    findings: tuple[IntegrityFinding, ...]

    @property
    def book_ids(self) -> tuple[int, ...]:
        """Every book named by a finding, sorted."""
        return tuple(sorted({i for f in self.findings for i in f.book_ids}))


@dataclass(frozen=True)
class IntegrityReport:
    """Results in registry order. ``scope`` is None for the whole library."""

    scope: tuple[int, ...] | None
    results: tuple[IntegrityCheckResult, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the report as JSON-compatible lists and dictionaries."""
        return {
            "scope": None if self.scope is None else list(self.scope),
            "results": [
                {
                    "check": result.check,
                    "category": result.category,
                    "findings": [
                        {
                            "book_ids": list(finding.book_ids),
                            "detail": {
                                name: list(value) if isinstance(value, tuple) else value
                                for name, value in finding.detail
                            },
                        }
                        for finding in result.findings
                    ],
                }
                for result in self.results
            ],
        }


class _ScopedRows:
    """The reads the per-book predicates use, limited to the selected books.

    Each read is filtered once; one instance serves one integrity run (#592).
    """

    def __init__(self, db: CalibreDB, scope: frozenset[int]) -> None:
        self._db = db
        self._scope = scope
        self.db_path = db.db_path

    @functools.cached_property
    def _rows(self) -> list[dict[str, Any]]:
        return [b for b in self._db.get_all_books() if b["id"] in self._scope]

    @functools.cached_property
    def _paths(self) -> dict[str, int]:
        index = self._db.format_path_index()
        return {path: book for path, book in index.items() if book in self._scope}

    @functools.cached_property
    def _extractions(self) -> list[dict[str, Any]]:
        return [r for r in self._db.get_text_extractions() if r["book"] in self._scope]

    def get_all_books(self) -> list[dict[str, Any]]:
        return self._rows

    def format_path_index(self) -> dict[str, int]:
        return self._paths

    def get_text_extractions(self) -> list[dict[str, Any]]:
        return self._extractions


_FLAG_CHECKS = {
    "untagged": find_untagged,
    "unrated": find_unrated,
    "authorless": find_authorless,
    "formatless": find_formatless,
    "coverless": find_coverless,
    "identifierless": find_identifierless,
    "invalid_uuids": find_invalid_uuids,
    "sentinel_pubdates": find_sentinel_pubdates,
    "bad_language_codes": find_bad_language_codes,
    "missing_cover_files": find_missing_cover_files,
}


def _shown(value: Any) -> Any:
    """A stored value as JSON can hold it; a damaged row may hold bytes."""
    return repr(value) if isinstance(value, bytes) else value


def _flag_detail(name: str, book: dict[str, Any]) -> dict[str, Any]:
    """The stored values that made a flag check report this book, if any."""
    if name == "invalid_uuids":
        value = book.get("uuid") or ""
        return {"reason": _uuid_fault(value), "uuid": _shown(value)}
    if name == "sentinel_pubdates":
        return {"pubdate": book["pubdate"]}
    if name == "bad_language_codes":
        bad = tuple(c for c in book["languages"] if not _is_language_code(c))
        return {
            "codes": tuple(map(_shown, bad)),
            "suggested": tuple(map(_suggested_language, bad)),
        }
    return {}


def _integrity_findings(
    name: str,
    db: CalibreDB,
    rows: Any,
    min_cover_dimension: int,
    deprecated_formats: Collection[str],
) -> Iterator[tuple[tuple[int, ...], dict[str, Any]]]:
    if name in _FLAG_CHECKS:
        flagged = _FLAG_CHECKS[name](rows)
        by_id = {b["id"]: b for b in _books(rows)} if flagged else {}
        for book_id in flagged:
            yield (book_id,), _flag_detail(name, by_id[book_id])
    elif name == "missing_format_files":
        root = os.path.normcase(os.path.dirname(os.path.abspath(rows.db_path)))
        for book_id, paths in sorted(_missing_format_files(rows).items()):
            files = sorted(os.path.relpath(p, root).replace(os.sep, "/") for p in paths)
            formats = tuple(file.rpartition(".")[2].upper() for file in files)
            yield (book_id,), {"formats": formats, "paths": tuple(files)}
    elif name == "deprecated_formats":
        for book_id in find_deprecated_formats(rows, tuple(deprecated_formats)):
            yield (book_id,), {}
    elif name == "low_res_covers":
        for book_id, (width, height) in sorted(
            find_low_res_covers(rows, min_cover_dimension).items()
        ):
            yield (book_id,), {"height": height, "width": width}
    elif name == "failed_text_extraction":
        for book_id, errors in find_failed_text_extraction(rows).items():
            for fmt, message in errors.items():
                yield (book_id,), {"error": message, "format": fmt}
    elif name == "duplicate_books":
        for (title, author), ids in sorted(find_duplicate_books(db).items()):
            yield tuple(ids), {"author": author, "title": title}
    elif name == "duplicate_groups":
        for group in find_duplicate_groups(db):
            yield (
                group.book_ids,
                {
                    "canonical_id": group.canonical_id,
                    "key": group.key,
                    "rule": group.rule,
                },
            )
    elif name == "series_gaps":
        members: dict[str, list[int]] = {}
        for book in _books(db):
            if book["series"]:
                members.setdefault(book["series"], []).append(book["id"])
        for series, missing in find_series_gaps(db).items():
            yield (
                tuple(sorted(members[series])),
                {"missing": tuple(missing), "series": series},
            )
    else:
        for kind, entries in check_library_disk(db).items():
            for entry in sorted(entries, key=lambda e: (e["path"], e["book_id"])):
                detail = {k: v for k, v in entry.items() if k != "book_id"}
                ids = (entry["book_id"],) if entry["book_id"] else ()
                yield ids, {"kind": kind, **detail}


def run_integrity_checks(
    db: CalibreDB,
    *,
    checks: Iterable[str] | None = None,
    book_ids: Iterable[int] | None = None,
    min_cover_dimension: int = 500,
    deprecated_formats: Collection[str] = (),
) -> IntegrityReport:
    """Run named checks and return their findings in one shape.

    With no ``checks``, every default entry of :data:`INTEGRITY_CHECKS` runs,
    plus ``deprecated_formats`` when that argument is given. Checks that read
    files run only when named. An unknown name raises ``ValueError``.

    ``book_ids`` limits the report. A check about one book looks at only those
    books. Duplicates, series gaps, and the disk walk look at the whole
    library and keep a finding when it involves a selected book, so a finding
    can also name books outside the selection. An ID that is not in the
    library raises ``ValueError``.
    """
    if isinstance(deprecated_formats, str):
        raise TypeError("deprecated_formats must be a collection of names")
    if deprecated_formats is not None:
        for name in deprecated_formats:
            if not isinstance(name, str) or not name.strip():
                # A blank format name can never match a real extension;
                # whitespace entries meant a caller bug (#363).
                raise ValueError(
                    f"deprecated_formats entries must be non-empty names: {name!r}"
                )
    if (
        isinstance(min_cover_dimension, bool)
        or not isinstance(min_cover_dimension, int)
        or min_cover_dimension <= 0
    ):
        # True, 0, and negatives would flag every cover or none (#363).
        raise ValueError("min_cover_dimension must be a positive integer")
    if checks is None:
        selected = {c.name for c in INTEGRITY_CHECKS if c.default}
        if deprecated_formats:
            selected.add("deprecated_formats")
    else:
        selected = {checks} if isinstance(checks, str) else set(checks)
        unknown = selected - {c.name for c in INTEGRITY_CHECKS}
        if unknown:
            raise ValueError(
                f"Unknown integrity checks: {', '.join(sorted(map(repr, unknown)))}. "
                f"Available: {', '.join(c.name for c in INTEGRITY_CHECKS)}"
            )
        if "deprecated_formats" in selected and not deprecated_formats:
            raise ValueError(
                "The deprecated_formats check needs the deprecated_formats argument"
            )
    scope = None if book_ids is None else _known_book_ids(db, book_ids)
    if scope == ():
        # An empty selection names no books: no finding can involve one,
        # so the predicates do not run at all (#363).
        return IntegrityReport((), ())
    rows: Any = db if scope is None else _ScopedRows(db, frozenset(scope))
    results = []
    for check in INTEGRITY_CHECKS:
        if check.name not in selected:
            continue
        findings = tuple(
            IntegrityFinding(check.name, ids, tuple(sorted(detail.items())))
            for ids, detail in _integrity_findings(
                check.name, db, rows, min_cover_dimension, deprecated_formats
            )
            if scope is None or not set(scope).isdisjoint(ids)
        )
        results.append(IntegrityCheckResult(check.name, check.category, findings))
    return IntegrityReport(scope, tuple(results))
