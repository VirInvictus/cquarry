"""Library analytics derivations, promoted from CalibreQuarry's frontend.

Reading pace, per-author stats, and wing overlap were computed inside
CalibreQuarry's ``--analytics`` mode from pure database data; Hermitage's
stats views and Carrel's collection-pace views would each have re-derived
them. This module is the shared derivation layer — the frontend keeps
formatting. Anything an existing cquarry API already serves
(:meth:`get_format_stats`, :meth:`get_entities`, :meth:`get_tag_counts`)
deliberately does not appear here.

Same shape as :mod:`cquarry.integrity`: pure functions over the cached rows,
no SQL of their own.
"""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any

from cquarry.helpers import (
    DEFAULT_HIERARCHY_SEPARATOR,
    SENTINEL_DATE_PREFIXES,
    _tag_prefixes,
    hierarchy_components,
    normalize_author_display,
    normalize_rating,
    unpipe_author,
)

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "GenreDistribution",
    "addition_timeline",
    "author_stats",
    "genre_distribution",
    "rating_distribution",
    "vl_overlap",
]


def addition_timeline(db: CalibreDB, granularity: str = "month") -> dict[str, int]:
    """Books added per calendar bucket, chronological.

    ``granularity="month"`` (the default) keys ``"YYYY-MM"``; ``"year"``
    keys ``"YYYY"``. Books with no timestamp are skipped — they have no
    bucket to land in. Anything else raises ValueError.
    """
    if granularity not in ("month", "year"):
        raise ValueError(f"granularity must be 'month' or 'year', not {granularity!r}")
    width = 7 if granularity == "month" else 4
    out: dict[str, int] = {}
    for b in db.get_all_books():
        ts = b["timestamp"] or ""
        if not ts or ts.startswith(SENTINEL_DATE_PREFIXES):
            continue
        key = ts[:width]
        if not key[0].isdigit():
            continue
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items()))


def author_stats(db: CalibreDB) -> list[dict[str, Any]]:
    """Per-primary-author rollups, count-descending then name.

    Each entry: ``author`` (primary author via
    :func:`cquarry.helpers.normalize_author_display`'s ``primary_only``
    mode), ``book_count``, ``avg_rating`` (star-scale average over rated
    books only; ``0.0`` when the author has none), ``rated_count`` (how many
    of the author's books carry a rating — renderers need it for
    "(N rated)" and the average alone cannot give it back), and ``formats``
    (sorted distinct format names across the author's books). Authorless
    books are skipped — they have no author to roll up into.
    """
    data: dict[str, dict[str, Any]] = {}
    for b in db.get_all_books():
        if not b["authors"]:
            continue
        author = normalize_author_display(
            [unpipe_author(a) for a in b["authors"]], primary_only=True
        )
        ad = data.setdefault(author, {"count": 0, "ratings": [], "formats": set()})
        ad["count"] += 1
        stars = normalize_rating(b["rating"])
        if stars is not None:
            ad["ratings"].append(stars)
        if b["formats"]:
            ad["formats"].update(f.strip() for f in b["formats"])

    out = []
    for author, ad in sorted(data.items(), key=lambda x: (-x[1]["count"], x[0])):
        ratings = ad["ratings"]
        out.append(
            {
                "author": author,
                "book_count": ad["count"],
                "avg_rating": sum(ratings) / len(ratings) if ratings else 0.0,
                "rated_count": len(ratings),
                "formats": sorted(ad["formats"]),
            }
        )
    return out


class GenreDistribution(dict):
    """The genre report mapping with the synthetic no-tags bucket kept
    separate (issue #214).

    The mapping itself carries the real tag-path nodes in tree order,
    exactly like the pre-2.17.2 plain dict, so existing mapping consumers
    keep working. ``.untagged`` carries the share of books with no tags
    at all (``None`` when every book has tags), and ``.total`` the book
    denominator. The legacy ``"untagged"`` string KEY stays available
    through the migration window: when no real tag holds that path it is
    written with the synthetic share as before, and when a literal
    ``untagged`` tag exists the mapping's ``"untagged"`` value is that
    REAL node's share -- the old behavior overwrote it with the synthetic
    bucket and lost the tag's share, which is exactly what ``.untagged``
    now carries instead.

    Deprecation (issue #228, 2.19.0): the synthetic ``"untagged"`` mapping
    key is scheduled for removal in 3.0.0. Read the synthetic share from
    ``.untagged``; after the removal the mapping carries only real tag
    paths (a literal ``untagged`` tag keeps its own node entry).
    """

    def __init__(
        self,
        nodes: dict[str, float],
        untagged: float | None = None,
        total: int = 0,
    ):
        super().__init__(nodes)
        self.untagged = untagged
        self.total = total


def genre_distribution(db: CalibreDB, sep: str | None = None) -> GenreDistribution:
    """Share of the library per genre node, tree order, ``"untagged"`` last.

    Genre means the tag-path hierarchy: every node of every tag path
    carries its subtree total (``Fic.Fantasy.Epic`` contributes to
    ``Fic``, ``Fic.Fantasy``, and ``Fic.Fantasy.Epic``), the same rollup
    :func:`cquarry.helpers.tag_rollup` performs on link counts.
    Shares are fractions of every book in the library, not of the tagged
    subset, and a book counts once per node even when several of its tags
    share an ancestor — so a multi-genre book lands in several roots and
    the shares can sum over 1.0; renderers should say so. Nodes come back
    depth-first, parents before children, siblings share-descending then
    name; books with no tags count under the synthetic no-tags bucket
    (``GenreDistribution.untagged``, and the legacy ``"untagged"`` string
    key when no real tag holds that path), last. Unlike
    :meth:`CalibreDB.get_tag_counts` (flat per-tag link counts), this
    owns the rollup, the denominator, and the untagged bucket.

    ``sep`` (issue #183, completing #147's reach) is the tags category's
    hierarchy separator; ``None`` reads the library's
    ``categories_hierarchy_separators`` preference like the engine and
    :meth:`CalibreDB.tag_rollup_ids` do, so a library configured for
    ``" / "`` gets its real tree instead of a dot-mangled flat list.
    """
    if sep is None:
        sep = db.get_hierarchy_separators().get("tags", DEFAULT_HIERARCHY_SEPARATOR)
    counts: dict[str, int] = {}
    total = 0
    untagged = 0
    for b in db.get_all_books():
        total += 1
        if not b["tags"]:
            untagged += 1
            continue
        seen: set[str] = set()
        for tag in b["tags"]:
            seen.update(_tag_prefixes(tag, sep))
        for key in seen:
            counts[key] = counts.get(key, 0) + 1

    if total == 0:
        return GenreDistribution({}, None, 0)
    share = {key: n / total for key, n in counts.items()}
    children: dict[str, list[str]] = {}
    for key in share:
        # Parents come from hierarchy_components, not a raw partition
        # (issue #245, the last #196 survivor): a non-clean tag like
        # "A..B" is one opaque root, so rpartition's "A." parent key
        # existed nowhere and the DFS silently dropped the node.
        parts = hierarchy_components(key, sep)
        parent = sep.join(parts[:-1]) if len(parts) > 1 else ""
        children.setdefault(parent, []).append(key)

    ordered: dict[str, float] = {}

    # Iterative depth-first emission (parents before children, siblings
    # share-descending then name): a hostile tag with thousands of
    # dot-segments must not overflow the interpreter stack, which the
    # recursive form would. Nodes record when POPPED, and kids push in
    # reverse sorted order so the highest-priority sibling pops first,
    # matching the recursive form's ordering exactly.
    stack = [""]
    while stack:
        parent = stack.pop()
        stack.extend(
            sorted(
                children.get(parent, ()),
                key=lambda k: (-share[k], k),
                reverse=True,
            )
        )
        if parent:
            ordered[parent] = share[parent]
    untagged_share: float | None = untagged / total if untagged else None
    if untagged_share is not None and "untagged" not in ordered:
        ordered["untagged"] = untagged_share
    return GenreDistribution(ordered, untagged_share, total)


def rating_distribution(db: CalibreDB) -> dict[float | str, int]:
    """How many books sit at each star rating, ascending, ``"unrated"`` last.

    Keys are star floats on the half-step scale Calibre's 0-10 integers map
    to (``normalize_rating``); books with no rating (``None``/``0``) count
    under the ``"unrated"`` string key.
    """
    out: dict[float | str, int] = {}
    for b in db.get_all_books():
        stars = normalize_rating(b["rating"])
        key: float | str = stars if stars is not None else "unrated"
        out[key] = out.get(key, 0) + 1
    floats = sorted(k for k in out if isinstance(k, float))
    ordered: dict[float | str, int] = {k: out[k] for k in floats}
    if "unrated" in out:
        ordered["unrated"] = out["unrated"]
    return ordered


def vl_overlap(
    db: CalibreDB,
    names: list[str] | tuple[str, ...] | None = None,
    *,
    max_arity: int | None = None,
) -> dict[tuple[str, ...], list[int]]:
    """Books shared by two or more virtual libraries (wings).

    Returns ``{(wing, wing, ...): [ids]}`` for every combination of two or
    more wings that actually overlaps, wing names sorted inside each key.
    ``names`` restricts the wings considered (unknown names raise through
    :meth:`CalibreDB.resolve_vl`); None means every virtual library. Books
    in exactly one wing appear nowhere — single-wing membership is not
    overlap. ``max_arity`` (1.30.0, issue #31) caps the combination size:
    a book sitting in W wings contributes 2^W - W - 1 combos, which a
    20-wing hoarder turns into a million keys per book; ``max_arity=r``
    keeps combinations up to r wings (None, the default, is unbounded and
    matches the pre-1.30 answers).
    """
    if names is None:
        names = sorted(db.get_virtual_libraries())
    ids_by_wing: dict[str, set[int]] = {}
    seen: set[str] = set()
    for name in names:
        key = name.strip().strip('"').strip().lower()
        if key not in seen:
            ids_by_wing[name] = db.resolve_vl(name)
            seen.add(key)

    wings_of: dict[int, list[str]] = {}
    for wing, ids in ids_by_wing.items():
        for book_id in ids:
            wings_of.setdefault(book_id, []).append(wing)

    top = len(ids_by_wing) if max_arity is None else min(max_arity, len(ids_by_wing))
    out: dict[tuple[str, ...], list[int]] = {}
    for book_id, wings in wings_of.items():
        if len(wings) < 2:
            continue
        for r in range(2, min(len(wings), top) + 1):
            for combo in itertools.combinations(sorted(wings), r):
                out.setdefault(combo, []).append(book_id)
    return {k: sorted(v) for k, v in sorted(out.items())}
