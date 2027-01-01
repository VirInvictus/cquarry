"""Calibre-parity search expression engine (stdlib only).

This module ports Calibre's search grammar (``search_query_parser.py``) and the
field-matching semantics of ``calibre/db/search.py`` as closely as the standard
library allows. It powers both ``--search`` and virtual-library (Wing)
resolution.

Coverage:
  - Full grammar: quotes, ``\\`` / ``\\"`` / ``\\(`` / ``\\)`` escapes, parentheses,
    ``or`` / ``and`` / ``not`` and implicit AND, ``location:query`` tokens.
  - Candidate-set boolean evaluation (matches Calibre's and/or/not semantics).
  - Match kinds: contains (default), ``=`` exact, ``~`` regex, ``^`` accent.
  - Exact-match modifiers on every text field: leading ``.`` (subtree) and
    ``..`` (component) matching under ``=``, e.g. ``tags:=..SciFi`` matches
    the ``Fic.SciFi`` component exactly (components are stripped, so
    ``authors:=..Cherryh`` matches ``C.J. Cherryh``'s last component too).
    The component boundary is the location's hierarchy separator (the
    ``categories_hierarchy_separators`` map, provider hook or explicit
    ``SearchEngine(hierarchy_separators=...)``; default dot, issue #147).
  - Multi-valued count operator: ``tags:#>3``, ``authors:#=2``, and
    ``identifiers:#<5`` compare the number of values in a multi-valued field.
  - Field locations: title, title_sort, authors/author, author_sort, series,
    publisher, series_sort, tags/tag (hierarchical), rating, formats/format,
    languages/language/lang (canonicalized: ``languages:English`` matches
    ``eng``, and two-letter codes work: ``languages:ja`` matches ``jpn``),
    pubdate, timestamp/date, last_modified, size (bytes with k/m/g suffixes),
    pages, identifiers/identifier/ids/isbn, comments/comment, annotations (the
    book's concatenated annotation text; presence via ``true``/``false``),
    cover, id, uuid, ``#custom`` columns, ``all``, ``vl:`` and ``search:``.
  - User categories: ``@Name:query`` matches books holding any of the user
    category's member values (exact match on the member's location); a
    leading ``.`` (``@Name:.query``) includes subcategories and ``false``
    inverts — Calibre's ``get_user_category_matches`` semantics. Provider
    hook: ``user_categories()`` (Calibre's ``user_categories`` preference).
  - Grouped search terms: ``GroupName:query`` expands to the union over the
    group's member locations (provider-supplied, from Calibre's
    ``grouped_search_terms`` preference); ``GroupName:false`` inverts. Real
    field names always win over same-named groups.
  - Saved-search interpolation: ``search:"My Saved Search"`` resolves through
    the provider (Calibre stores them in the ``preferences`` table), including
    nested references with cycle detection.
  - Numeric relational (``= > < >= <= !=`` and ``true``/``false``), date
    relational (incl. ``today``/``yesterday``/``thismonth``/``lastmonth``/
    ``thisyear``/``lastyear``/``N daysago``/``N monthsago``/``N yearsago``),
    boolean columns with the tristate keywords (``checked``, ``blank``, ...;
    numeric and date locations take exactly ``true``/``false`` as presence
    words, upstream parity).

Deliberate, documented deviations from Calibre (dependency-bound):
  - ``~`` regex uses the stdlib ``re`` engine, not Calibre's third-party
    ``regex`` module (no ``VERSION1``/``\\X``; otherwise compatible).
  - Accent/contains folding uses ``unicodedata`` (NFKD) rather than ICU
    collation, so punctuation-insensitivity is not reproduced.
  - GPM templates (``@...:``) are tokenized for parse parity but not evaluated.
  - GUI-state locations that only exist inside Calibre's own UI (``marked``,
    ``ondevice``, ``in_tag_browser``) are not implemented.
  - ``tags:`` uses cquarry's anchored hierarchical match (``Foo`` matches ``Foo``
    and ``Foo.*``) rather than Calibre's raw substring default. This is a
    long-standing cquarry invariant; see the project's AGENTS.md.
"""

__all__ = [
    "ACCENT",
    "BOOL_FALSE_WORDS",
    "BOOL_TRUE_WORDS",
    "CONTAINS",
    "DEFAULT_HIERARCHY_SEPARATOR",
    "DT_ALL",
    "DT_BOOL",
    "DT_DATE",
    "DT_FLOAT",
    "DT_HIER",
    "DT_IDENTIFIERS",
    "DT_INT",
    "DT_RATING",
    "DT_TEXT",
    "DT_TEXT_MULTI",
    "DT_VL",
    "EQUALS",
    "REGEXP",
    "SENTINEL_DATE_PREFIXES",
    "CompiledQuery",
    "MetadataProvider",
    "ParseException",
    "SearchEngine",
    "canonical_language",
]

import functools
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Protocol

from cquarry.helpers import (
    DEFAULT_HIERARCHY_SEPARATOR,
    SENTINEL_DATE_PREFIXES,
    hierarchy_components,
)

# --- Match kinds ---
CONTAINS = 0
EQUALS = 1
REGEXP = 2
ACCENT = 3

# --- Field datatypes ---
DT_TEXT = "text"  # single-valued substring text (title, publisher, comments, ...)
DT_TEXT_MULTI = (
    "text_multi"  # multi-valued substring text (authors, formats, languages)
)
DT_HIER = "hier"  # hierarchical multi-valued (tags) — anchored prefix match
DT_RATING = "rating"
DT_INT = "int"
DT_FLOAT = "float"
DT_DATE = "date"
DT_BOOL = "bool"
DT_IDENTIFIERS = "identifiers"
DT_ALL = "all"
DT_VL = "vl"

# Canonical location -> datatype, for the built-in Calibre fields.
_BUILTIN_DATATYPES: dict[str, str] = {
    "title": DT_TEXT,
    "title_sort": DT_TEXT,
    "author_sort": DT_TEXT,
    "series": DT_TEXT,
    "series_sort": DT_TEXT,
    "publisher": DT_TEXT,
    "comments": DT_TEXT,
    "uuid": DT_TEXT,
    "authors": DT_TEXT_MULTI,
    "formats": DT_TEXT_MULTI,
    "languages": DT_TEXT_MULTI,
    "tags": DT_HIER,
    "rating": DT_RATING,
    "series_index": DT_FLOAT,
    "size": DT_FLOAT,  # total bytes across all formats; k/m/g suffixes honored
    "pages": DT_INT,  # sourced from a '#pages' custom column when present
    "id": DT_INT,
    "pubdate": DT_DATE,
    "timestamp": DT_DATE,
    "last_modified": DT_DATE,
    "identifiers": DT_IDENTIFIERS,
    "cover": DT_BOOL,
    "annotations": DT_TEXT,  # concatenated annotation searchable_text (1.4)
    "all": DT_ALL,
    "vl": DT_VL,
}

# Alias -> canonical location.
_ALIASES: dict[str, str] = {
    "author": "authors",
    "tag": "tags",
    "format": "formats",
    "language": "languages",
    "lang": "languages",
    "comment": "comments",
    "date": "timestamp",
    "identifier": "identifiers",
    "ids": "identifiers",
    "isbn": "identifiers",  # shorthand; `original` still routes the isbn special-case
}

# Locations searched when the location is 'all' (un-prefixed terms).
_ALL_FIELDS = (
    "title",
    "authors",
    "author_sort",
    "series",
    "publisher",
    "tags",
    "comments",
)

# Operator prefixes that bind a following quoted word to their location
# token (issue #30). The `=`-ending ones also ride the legacy
# `endswith("=")` rule; listed here so the set reads as the whole table.
_QUOTED_OPERATOR_SUFFIXES = frozenset(
    {
        "=",
        "~",
        "^",
        "\\",
        "=.",
        "=..",
        ">",
        "<",
        ">=",
        "<=",
        "!=",
        "#=",
        "#>",
        "#<",
        "#>=",
        "#<=",
        "#!=",
    }
)

# English language names -> ISO 639-2 codes, mirroring Calibre's
# lang_map so `languages:English` matches books stored with `eng`.
_LANG_MAP: dict[str, str] = {
    "afrikaans": "afr",
    "albanian": "sqi",
    "arabic": "ara",
    "armenian": "hye",
    "basque": "eus",
    "belarusian": "bel",
    "bengali": "ben",
    "bosnian": "bos",
    "bulgarian": "bul",
    "catalan": "cat",
    "chinese": "zho",
    "croatian": "hrv",
    "czech": "ces",
    "danish": "dan",
    "dutch": "nld",
    "english": "eng",
    "esperanto": "epo",
    "estonian": "est",
    "filipino": "fil",
    "finnish": "fin",
    "french": "fra",
    "galician": "glg",
    "georgian": "kat",
    "german": "deu",
    "greek": "ell",
    "hebrew": "heb",
    "hindi": "hin",
    "hungarian": "hun",
    "icelandic": "isl",
    "indonesian": "ind",
    "irish": "gle",
    "italian": "ita",
    "japanese": "jpn",
    "korean": "kor",
    "latin": "lat",
    "latvian": "lav",
    "lithuanian": "lit",
    "macedonian": "mkd",
    "malay": "msa",
    "norwegian": "nor",
    "persian": "fas",
    "polish": "pol",
    "portuguese": "por",
    "romanian": "ron",
    "russian": "rus",
    "serbian": "srp",
    "slovak": "slk",
    "slovenian": "slv",
    "spanish": "spa",
    "swahili": "swa",
    "swedish": "swe",
    "thai": "tha",
    "turkish": "tur",
    "ukrainian": "ukr",
    "urdu": "urd",
    "vietnamese": "vie",
    "welsh": "cym",
    "yiddish": "yid",
}


_EMPTY_EXPRESSION = "id:true and not id:true"


class ParseException(Exception):
    """Raised for malformed search expressions."""


@dataclass(frozen=True)
class CompiledQuery:
    """Compiled, introspectable Calibre search expression.

    Created by :meth:`SearchEngine.compile` or :meth:`CalibreDB.compile_search`
    without hydrating book rows. Call :meth:`evaluate` to run the compiled tree
    against the full library or a caller-supplied candidate ID subset.
    """

    expression: str
    locations: frozenset[str]
    vl_refs: frozenset[str]
    saved_search_refs: frozenset[str]
    uses_all: bool
    uses_lazy_fields: bool
    _engine: SearchEngine = field(repr=False, compare=False)
    _tree: Any = field(repr=False, compare=False)

    def evaluate(self, candidates: Iterable[int] | None = None) -> set[int]:
        """Evaluate this query against all books or a candidate ID subset."""
        all_ids = self._engine.provider.all_ids()
        if candidates is None:
            cand = set(all_ids)
        else:
            cand = set(candidates) & all_ids
        if self._tree == "EMPTY":
            # The complement of an unfiltered query (issue #258): it
            # matches nothing by construction.
            return set()
        if self._tree is None or not cand:
            return cand if self._tree is None else set()
        try:
            return self._engine._evaluate(self._tree, cand, set())
        except RuntimeError as e:
            raise ParseException(
                f"Failed to parse query, recursion limit reached: {self.expression!r}"
            ) from e

    def _same_engine(self, other: CompiledQuery) -> None:
        if other._engine is not self._engine:
            raise ValueError(
                "Cannot compose queries compiled against different engines"
            )

    def __and__(self, other: CompiledQuery) -> CompiledQuery:
        """Intersect two compiled queries at the AST level (issue #258,
        beets' composable-query shape): no re-parsing, no string
        concatenation. An unfiltered operand is the identity."""
        if not isinstance(other, CompiledQuery):
            return NotImplemented
        self._same_engine(other)
        if self._tree == "EMPTY" or other._tree == "EMPTY":
            tree, expr = "EMPTY", _EMPTY_EXPRESSION
        elif self._tree is None:
            tree, expr = other._tree, other.expression
        elif other._tree is None:
            tree, expr = self._tree, self.expression
        else:
            tree = ("and", self._tree, other._tree)
            expr = f"({self.expression}) and ({other.expression})"
        return CompiledQuery(
            expression=expr,
            locations=self.locations | other.locations,
            vl_refs=self.vl_refs | other.vl_refs,
            saved_search_refs=self.saved_search_refs | other.saved_search_refs,
            uses_all=self.uses_all or other.uses_all,
            uses_lazy_fields=self.uses_lazy_fields or other.uses_lazy_fields,
            _engine=self._engine,
            _tree=tree,
        )

    def __or__(self, other: CompiledQuery) -> CompiledQuery:
        """Union two compiled queries at the AST level (issue #258). An
        unfiltered operand makes the union unfiltered."""
        if not isinstance(other, CompiledQuery):
            return NotImplemented
        self._same_engine(other)
        if self._tree is None or other._tree is None:
            tree, expr = None, ""
        elif self._tree == "EMPTY":
            tree, expr = other._tree, other.expression
        elif other._tree == "EMPTY":
            tree, expr = self._tree, self.expression
        else:
            tree = ("or", self._tree, other._tree)
            expr = f"({self.expression}) or ({other.expression})"
        return CompiledQuery(
            expression=expr,
            locations=self.locations | other.locations,
            vl_refs=self.vl_refs | other.vl_refs,
            saved_search_refs=self.saved_search_refs | other.saved_search_refs,
            uses_all=self.uses_all or other.uses_all,
            uses_lazy_fields=self.uses_lazy_fields or other.uses_lazy_fields,
            _engine=self._engine,
            _tree=tree,
        )

    def __invert__(self) -> CompiledQuery:
        """Complement of a compiled query at the AST level (issue #258):
        candidates minus the operand's matches. The complement of an
        unfiltered query matches nothing (the ``EMPTY`` sentinel), and
        the complement of that matches everything again -- inverting
        EMPTY returns the unfiltered query rather than nesting the
        sentinel into a tree no evaluator could read (issue #258
        review). The introspection metadata stays the operand's (the
        swept locations still decide matching)."""
        if self._tree is None:
            tree, expr = "EMPTY", _EMPTY_EXPRESSION
        elif self._tree == "EMPTY":
            tree, expr = None, ""
        else:
            tree, expr = ("not", self._tree), f"not ({self.expression})"
        return CompiledQuery(
            expression=expr,
            locations=self.locations,
            vl_refs=self.vl_refs,
            saved_search_refs=self.saved_search_refs,
            uses_all=self.uses_all,
            uses_lazy_fields=self.uses_lazy_fields,
            _engine=self._engine,
            _tree=tree,
        )


class MetadataProvider(Protocol):
    """What the engine needs from a data source (CalibreDB implements this)."""

    def all_ids(self) -> set[int]: ...

    def field(self, book_id: int, location: str) -> Any:
        """Return a book's value for a *canonical* location.

        Contract by datatype:
          text / text_multi / hier : List[str]
          rating / int / float     : number or None
          date                     : raw date string or None
          bool                     : bool
          identifiers              : Dict[str, str]
        """
        ...

    def vl_expression(self, name: str) -> str | None:
        """Return a virtual library's search expression, or None if unknown."""
        ...

    def saved_search(self, name: str) -> str | None:
        """Return a saved search's expression, or None if unknown."""
        ...

    def custom_locations(self) -> dict[str, str]:
        """Return {location_token: datatype} for custom columns (e.g. '#read')."""
        ...


# ============================================================================
# Grammar (ported from Calibre's search_query_parser.Parser)
# ============================================================================


class _Parser:
    OPCODE = 1
    WORD = 2
    QUOTED_WORD = 3
    EOF = 4
    REPLACEMENTS = tuple(("\\" + x, chr(i + 1)) for i, x in enumerate('\\"()'))

    # Upstream's docstring sentinel (search_query_parser.py docstring_sep):
    # a character run that cannot appear in a query naturally, wrapped
    # around the hex-shielded content of a super-quoted span.
    _DOCSTRING_SEP = "\u25a1\u0f00\u0646"
    # Upstream's span regex is (""")(..*?)("""): note the `..*?`, so an
    # EMPTY or one-character span is NOT super-quoted. Quirk kept verbatim.
    _DOCSTRING_RE = re.compile(r'(""")(..*?)(""")', re.DOTALL)

    # Token grammar, tried in order at each position (replaces the old
    # re.Scanner: same semantics, documented API only).
    #   @...:word        GPM template reference (tokenized, not evaluated)
    #   "..."            quoted word (trailing quote must not be escaped)
    #   [^"()\s]+        bare word
    #   [()]             grouping opcode
    _TOKEN_RE = re.compile(
        r'(@.+?:[^")\s]+|".*?(?:(?<!\\)")|[^"()\s]+|[()])', re.DOTALL
    )

    def __init__(self, locations: set[str], *, reference_spans: bool = False):
        self._track_spans = reference_spans
        self._spans: list[tuple[int, int]] = []
        self.references: list[tuple[str, str, int, int]] = []
        self.locations = locations
        self.tokens: list[tuple[int, str]] = []
        self.current = 0

    def _tokenize(self, expr: str) -> list[tuple[int, str]]:
        # Super-quotes """...""" (upstream's documented escape hatch for
        # quote/paren-heavy queries, gui.rst:445): the span's content is
        # hex-shielded behind the sentinel BEFORE the escape/paren
        # replacement cycle, so quotes, parens and escapes inside survive
        # the lexer verbatim; the unescape pass recovers them.
        origins = [(i, i + 1) for i in range(len(expr))] if self._track_spans else []

        def replace(pattern, replacement):
            nonlocal expr, origins
            if self._track_spans:
                positions = []
                out = []
                pos = 0
                for match in pattern.finditer(expr):
                    start, end = match.span()
                    piece = replacement(match)
                    out.extend((expr[pos:start], piece))
                    positions.extend(origins[pos:start])
                    positions.extend(
                        [(origins[start][0], origins[end - 1][1])] * len(piece)
                    )
                    pos = end
                expr = "".join(out) + expr[pos:]
                origins = positions + origins[pos:]
            else:
                expr = pattern.sub(replacement, expr)

        replace(
            self._DOCSTRING_RE,
            lambda m: (
                self._DOCSTRING_SEP
                + m.group(2).encode("utf-8").hex()
                + self._DOCSTRING_SEP
            ),
        )
        for k, v in self.REPLACEMENTS:
            if self._track_spans:
                replace(re.compile(re.escape(k)), lambda _, value=v: value)
            else:
                expr = expr.replace(k, v)
        self._spans.clear()
        tokens: list[tuple[int, str]] = []
        pos = 0
        for m in self._TOKEN_RE.finditer(expr):
            gap = expr[pos : m.start()]
            if gap.strip():
                raise ParseException(f"Could not parse near: {gap!r}")
            if self._track_spans:
                self._spans.append((origins[m.start()][0], origins[m.end() - 1][1]))
            t = m.group(0)
            if t in ("(", ")"):
                tokens.append((self.OPCODE, t))
            elif t.startswith('"'):
                if len(t) < 2 or not t.endswith('"'):
                    raise ParseException(f"Unterminated quoted string near: {t!r}")
                tokens.append((self.QUOTED_WORD, t[1:-1]))
            else:
                tokens.append((self.WORD, t))
            pos = m.end()
        tail = expr[pos:]
        if tail.strip():
            raise ParseException(f"Could not parse near: {tail!r}")

        sep = re.escape(self._DOCSTRING_SEP)

        def unescape(x: str) -> str:
            # Recover the super-quoted spans first (hex -> text), then the
            # escape/paren sentinels -- upstream unescape()'s order.
            x = re.sub(
                f"({sep})(..*?)({sep})",
                lambda m: bytes.fromhex(m.group(2)).decode("utf-8"),
                x,
                flags=re.DOTALL,
            )
            for k, v in self.REPLACEMENTS:
                x = x.replace(v, k[1:])
            return x

        return [(tt, unescape(tv)) for tt, tv in tokens]

    def parse(self, expr: str):
        self.references.clear()
        self.tokens = self._tokenize(expr)
        self.current = 0
        tree = self._or_expr()
        if not self._is_eof():
            raise ParseException("Extra characters at end of search")
        return tree

    # -- token helpers --
    def _is_eof(self) -> bool:
        return self.current >= len(self.tokens)

    def _ttype(self) -> int:
        return self.EOF if self._is_eof() else self.tokens[self.current][0]

    def _token(self, advance: bool = False) -> str | None:
        if self._is_eof():
            return None
        res = self.tokens[self.current][1]
        if advance:
            self.current += 1
        return res

    def _lc(self) -> str | None:
        t = self._token()
        return t.lower() if t is not None else None

    def _advance(self) -> None:
        self.current += 1

    # -- grammar --
    def _or_expr(self):
        lhs = self._and_expr()
        if self._lc() == "or":
            self._advance()
            return ["or", lhs, self._or_expr()]
        return lhs

    def _and_expr(self):
        lhs = self._not_expr()
        if self._lc() == "and":
            self._advance()
            return ["and", lhs, self._and_expr()]
        # implicit AND
        if (
            self._ttype() in (self.WORD, self.QUOTED_WORD) or self._token() == "("
        ) and self._lc() != "or":
            return ["and", lhs, self._and_expr()]
        return lhs

    def _not_expr(self):
        if self._lc() == "not":
            self._advance()
            return ["not", self._not_expr()]
        return self._location_expr()

    def _location_expr(self):
        if self._ttype() == self.OPCODE and self._token() == "(":
            self._advance()
            res = self._or_expr()
            if self._ttype() != self.OPCODE or self._token(advance=True) != ")":
                raise ParseException("missing )")
            return res
        if self._ttype() not in (self.WORD, self.QUOTED_WORD):
            raise ParseException("Invalid syntax. Expected a lookup name or a word")
        return self._base_token()

    def _base_token(self):
        if self._ttype() == self.QUOTED_WORD:
            return ["token", "all", self._token(advance=True)]

        start = self.current
        words = (self._token(advance=True) or "").split(":")
        if len(words) > 1 and (
            words[0].lower() in self.locations
            or (words[0].startswith("@") and len(words[0]) > 1)
        ):
            loc = words[0].lower()
            words = words[1:]
            suffix = ":".join(words)
            # A quoted word right after a location binds to it when the
            # location carries no query yet, a match-kind or relational
            # prefix (issue #30: `title:~"foo bar"` is one regex token),
            # or a trailing colon. The operator survives; upstream drops
            # it and runs a plain contains match (spec §5.10).
            if self._ttype() == self.QUOTED_WORD and (
                not suffix
                or suffix.endswith("=")
                or suffix.endswith(":")
                or suffix in _QUOTED_OPERATOR_SUFFIXES
                or (
                    _ALIASES.get(loc, loc) == "identifiers"
                    and suffix.partition(":")[2] in {"~", "^", "\\", "=.", "=.."}
                )
            ):
                suffix += self._token(advance=True)
            if self._track_spans:
                self.references.append(
                    (
                        loc,
                        suffix,
                        self._spans[start][0],
                        self._spans[self.current - 1][1],
                    )
                )
            return ["token", loc, suffix]
        return ["token", "all", ":".join(words)]


# ============================================================================
# Matching helpers
# ============================================================================


_UNBOUNDED_QUANT = re.compile(r"[*+]|\{\d*,\}")
# One whole quantifier with its lazy or possessive marker. ``?`` and
# ``{m,n}`` vary in width, so a repeated group can split the same text many
# ways around them; ``{n}`` cannot.
_QUANTIFIER = re.compile(
    r"(?:(?P<unbounded>[*+]|\{\d*,\})|(?P<optional>\?)"
    r"|\{(?P<low>\d*),(?P<high>\d+)\}|\{\d+\})[?+]?"
)


def _skip_regex_class(pattern: str, i: int, n: int) -> int:
    """Index just past a ``[...]`` class whose ``[`` sits at ``i - 1``.

    Honors ``re``'s first-position rule (issue #249): a ``]`` immediately
    after ``[`` or ``[^`` is a literal member, so ``([^]a+])+`` is one
    class plus a quantifier, not a class the scanner misreads as open.
    """
    if i < n and pattern[i] == "^":
        i += 1
    if i < n and pattern[i] == "]":
        i += 1
    while i < n and pattern[i] != "]":
        if pattern[i] == "\\":
            i += 1
        i += 1
    return i + 1


_REGEX_FLAGS = re.compile(r"\(\?(?P<on>[aiLmsux]*)(?:-(?P<off>[imsx]+))?(?P<end>[:)])")


@dataclass
class _RegexGroup:
    verbose: bool
    has_repeat: bool = False
    has_alternation: bool = False


def _regex_has_nested_unbounded_quantifier(pattern: str) -> bool:
    """Conservatively screen repeated groups with variable-width contents."""
    end = len(pattern)
    stack = [_RegexGroup(verbose=False)]

    def skip_inline_comment(index: int) -> int:
        index += 3
        while index < end and pattern[index] != ")":
            index += 2 if pattern[index] == "\\" else 1
        return index + 1

    def skip_ignored(index: int) -> int:
        while index < end:
            if pattern.startswith("(?#", index):
                index = skip_inline_comment(index)
            elif stack[-1].verbose and pattern[index] in " \t\n\r\v\f":
                index += 1
            elif stack[-1].verbose and pattern[index] == "#":
                newline = pattern.find("\n", index + 1)
                index = end if newline == -1 else newline + 1
            else:
                break
        return index

    i = 0
    while (i := skip_ignored(i)) < end:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i = _skip_regex_class(pattern, i + 1, end)
            continue
        if ch == "(":
            verbose = stack[-1].verbose
            flags = _REGEX_FLAGS.match(pattern, i)
            if flags is not None:
                verbose = (verbose or "x" in flags["on"]) and "x" not in (
                    flags["off"] or ""
                )
                i = flags.end()
                if flags["end"] == ")":
                    stack[-1].verbose = verbose
                    continue
            else:
                # A "?" opening the group is its header, not a quantifier.
                i += 2 if pattern.startswith("(?", i) else 1
            stack.append(_RegexGroup(verbose))
            continue
        if ch == ")" and len(stack) > 1:
            group = stack.pop()
            following = skip_ignored(i + 1)
            repeat = _UNBOUNDED_QUANT.match(pattern, following) is not None
            if repeat and (group.has_repeat or group.has_alternation):
                return True
            stack[-1].has_repeat |= group.has_repeat or repeat
            stack[-1].has_alternation |= group.has_alternation
        elif ch == "|":
            stack[-1].has_alternation = True
        elif quantifier := _QUANTIFIER.match(pattern, i):
            if (
                quantifier["unbounded"]
                or quantifier["optional"]
                or (
                    quantifier["high"] is not None
                    and int(quantifier["low"] or 0) != int(quantifier["high"])
                )
            ):
                stack[-1].has_repeat = True
            i = quantifier.end()
            continue
        i += 1
    return False


@functools.lru_cache(maxsize=512)
def _compiled_regex(query: str) -> re.Pattern[str]:
    """One compiled pattern per query text (issue #31): the matcher runs
    per candidate book, so compiling inside the loop recompiled the same
    pattern up to once per book. lru_cache does not memoize raises, so an
    invalid pattern re-raises its ParseException on every call."""
    try:
        return re.compile(query, re.IGNORECASE | re.UNICODE)
    except (re.error, ValueError, OverflowError, RecursionError) as e:
        # Incompatible inline flags such as (?a) raise ValueError, and a huge
        # repeat count raises OverflowError (issue #510).
        raise ParseException(f"Invalid regular expression {query!r}: {e}") from e


def _fold(s: str) -> str:
    """Case- and accent-fold a string (approximates Calibre's primary
    match). ASCII strings (the vast majority of catalog text) take the
    lower() fast path: for pure ASCII, lower() is exactly casefold(), and
    the NFKD pass measured ~18x slower (issue #31)."""
    if s.isascii():
        return s.lower()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.casefold()


def _matchkind(query: str) -> tuple[int, str]:
    kind = CONTAINS
    if len(query) > 1:
        if query.startswith("\\"):
            query = query[1:]
        elif query.startswith("="):
            kind = EQUALS
            query = query[1:]
        elif query.startswith("~"):
            kind = REGEXP
            query = query[1:]
        elif query.startswith("^"):
            kind = ACCENT
            query = query[1:]
    return kind, query


_AUTHOR_COMMA_WHITESPACE = re.compile(r"\s*,\s*")


def _exact_author_value(name: str) -> str:
    # Calibre sorts and stores comma-bearing names with both bare and
    # space-delimited separators. Keep the comma and ignore its padding.
    return _AUTHOR_COMMA_WHITESPACE.sub(",", name)


def _identifier_pair(location: str, query: str) -> tuple[str, str]:
    if location == "isbn":
        return "=isbn", query.strip()
    key, sep, value = query.partition(":")
    return (key.strip(), value.strip()) if sep else ("", key.strip())


def _match_equals_folded(
    query: str, value: str, sep: str = DEFAULT_HIERARCHY_SEPARATOR
) -> bool:
    if query.startswith(".."):
        return value == query[1:] or query[2:] in (
            part.strip() for part in value.split(sep) if part.strip()
        )
    if query.startswith("."):
        root = query[1:]
        if len(hierarchy_components(value, sep)) == 1 and value != root:
            # The clean-hierarchy rule (issue #196): a value that does not
            # form a clean hierarchy under the separator is one opaque
            # node and a child of nothing -- "A..B" never merges into
            # "A"'s or "A.B"'s subtree, agreeing with hierarchy_components
            # and the rollup helpers (documented spec section 5 deviation:
            # upstream's raw startswith would count it a child of "A").
            return False
        return value == root or value.startswith(root + sep)
    return value == query


def _match_text(
    query: str,
    values: list[str],
    kind: int,
    *,
    folded_query: str | None = None,
    sep: str = DEFAULT_HIERARCHY_SEPARATOR,
) -> bool:
    """Match a (single- or multi-valued) plain text field.

    Under ``=`` exact match, Calibre's leading-dot modifiers apply to every
    text field: ``.foo`` matches the subtree rooted at ``foo`` and ``..foo``
    matches a single *component* exactly, where the component boundary is
    the field's hierarchy separator (the default dot, or the category's
    ``categories_hierarchy_separators`` entry, issue #147).
    """
    if kind == REGEXP:
        pat = _compiled_regex(query)
        return any(pat.search(v) is not None for v in values)

    q = _fold(query) if folded_query is None else folded_query
    for v in values:
        fv = _fold(v)
        if kind == EQUALS:
            if _match_equals_folded(q, fv, sep):
                return True
        else:  # CONTAINS / ACCENT both fold accents here
            if q in fv:
                return True
    return False


def _match_hier(
    query: str,
    values: list[str],
    kind: int,
    *,
    folded_query: str | None = None,
    sep: str = DEFAULT_HIERARCHY_SEPARATOR,
) -> bool:
    """Match a hierarchical tag field.

    Default (contains): anchored — ``Foo`` matches ``Foo`` and its
    subcategories, where the child boundary is the field's hierarchy
    separator (issue #147), and a value that is not a clean hierarchy
    under the separator is one opaque node, a child of nothing (issue
    #245: raw ``startswith`` let ``tags:A`` answer for ``A..B`` while
    ``tags:=.A``, the rollup helpers, and ``get_entity_book_ids`` all
    refused it). ``=`` exact: strict equality, with Calibre's
    leading-``.`` / ``..`` rules over the same separator. ``~`` regex /
    ``^`` accent: applied to the tag name directly.
    """
    if kind == REGEXP:
        pat = _compiled_regex(query)
        return any(pat.search(v) is not None for v in values)

    q = _fold(query) if folded_query is None else folded_query
    qparts = hierarchy_components(q, sep)
    for v in values:
        fv = _fold(v)
        if kind == EQUALS:
            if _match_equals_folded(q, fv, sep):
                return True
        elif kind == ACCENT:
            if q in fv:
                return True
        else:  # CONTAINS -> anchored hierarchical (cquarry invariant)
            fparts = hierarchy_components(fv, sep)
            if fparts[: len(qparts)] == qparts:
                return True
    return False


_NUM_RELOPS = (
    ("!=", lambda a, b: a != b),
    (">=", lambda a, b: a >= b),
    ("<=", lambda a, b: a <= b),
    ("=", lambda a, b: a == b),
    (">", lambda a, b: a > b),
    ("<", lambda a, b: a < b),
)
_SIZE_MULT = {"k": 1024.0, "m": 1024.0**2, "g": 1024.0**3}


def _num_predicate(query: str, datatype: str):
    """Return a value predicate for a numeric query.

    Exactly 'true'/'false' test value presence/absence (upstream
    NumericSearch, DS:245-290: the wider tristate vocabulary is a bool-only
    thing, and a non-numeric word is a ParseException, never a lenient
    match); otherwise a relational comparison against the parsed number.
    """
    if query == "true":
        return lambda v: v is not None and (datatype != DT_RATING or v > 0)
    if query == "false":
        return lambda v: v is None or (datatype == DT_RATING and not v)

    op = _NUM_RELOPS[3][1]  # '='
    for k, f in _NUM_RELOPS:
        if query.startswith(k):
            op = f
            query = query[len(k) :]
            break

    mult = 1.0
    scaled = False
    if len(query) > 1 and query[-1].lower() in _SIZE_MULT:
        mult = _SIZE_MULT[query[-1].lower()]
        query = query[:-1]
        scaled = True

    # Category expressions use fractional stars. Keep integer operands exact.
    cast = float if datatype in (DT_FLOAT, DT_RATING) else int
    try:
        q = cast(query)
    except (ValueError, TypeError) as e:
        raise ParseException(f"Non-numeric value in query: {query!r}") from e
    if scaled:
        # A suffix scales through float (10m = 10485760.0), and a huge
        # integer operand overflows that int->float conversion. Upstream
        # converts every conversion failure to ParseException
        # (NumericSearch's bare `except Exception`), so the leak-free
        # contract matches even where the unscaled integer path below is
        # cquarry's own exactness tightening (issue #32; spec §5.19).
        try:
            q = q * mult
        except OverflowError as e:
            raise ParseException(
                f"Numeric value out of range in query: {query!r}"
            ) from e
    # Scaling can also turn a finite operand into infinity.
    if isinstance(q, float) and not math.isfinite(q):
        raise ParseException(f"Non-numeric value in query: {query!r}")
    return lambda v: v is not None and op(v, q)


_COUNT_RE = re.compile(r"^#(!=|>=|<=|=|>|<)?(\d+)$")


def _count_predicate(query: str):
    """Parse a multi-valued count query like ``#>3`` into a len() predicate."""
    m = _COUNT_RE.match(query.strip())
    if not m:
        raise ParseException(
            f"Invalid count operator in query: {query!r} (expected #<relop><n>)"
        )
    opname = m.group(1) or "="
    try:
        count = int(m.group(2))
    except ValueError as e:
        # Python's int-string conversion limit: a digit run past 4300
        # raises ValueError, and upstream converts every conversion
        # failure to ParseException (#358), so a huge count is a parse
        # error, never a raw leak.
        raise ParseException(
            f"Invalid count operator in query: {query!r} (count out of range)"
        ) from e
    op = dict(_NUM_RELOPS)[opname]
    return lambda n: op(n, count)


def _canonical_languages(query: str) -> str:
    """Canonicalize English language names to their ISO 639-2 codes.

    ``languages:English`` must match books stored with ``eng``, mirroring
    Calibre's internal lang_map. Unknown tokens pass through untouched so raw
    codes and free text keep working.
    """
    if ":" in query or not query:
        return query
    prefix = query[0] if query[0] in "=~^\\" else ""
    token = query[len(prefix) :]
    canonical = canonical_language(token)
    return prefix + canonical if canonical != token.strip() else query


# ISO 639-1 two-letter codes for the same languages as _LANG_MAP: upstream
# canonicalizes two-letter input too (canonicalize_lang), so `languages:ja`
# matches books stored with `jpn`.
_LANG_2TO3: dict[str, str] = {
    "af": "afr",
    "sq": "sqi",
    "ar": "ara",
    "hy": "hye",
    "eu": "eus",
    "be": "bel",
    "bn": "ben",
    "bs": "bos",
    "bg": "bul",
    "ca": "cat",
    "zh": "zho",
    "hr": "hrv",
    "cs": "ces",
    "da": "dan",
    "nl": "nld",
    "en": "eng",
    "eo": "epo",
    "et": "est",
    "fi": "fin",
    "fr": "fra",
    "gl": "glg",
    "ka": "kat",
    "de": "deu",
    "el": "ell",
    "he": "heb",
    "hi": "hin",
    "hu": "hun",
    "is": "isl",
    "id": "ind",
    "ga": "gle",
    "it": "ita",
    "ja": "jpn",
    "ko": "kor",
    "la": "lat",
    "lv": "lav",
    "lt": "lit",
    "mk": "mkd",
    "ms": "msa",
    "no": "nor",
    "fa": "fas",
    "pl": "pol",
    "pt": "por",
    "ro": "ron",
    "ru": "rus",
    "sr": "srp",
    "sk": "slk",
    "sl": "slv",
    "es": "spa",
    "sw": "swa",
    "sv": "swe",
    "th": "tha",
    "tr": "tur",
    "uk": "ukr",
    "ur": "urd",
    "vi": "vie",
    "cy": "cym",
    "yi": "yid",
}


def canonical_language(name: str) -> str:
    """Canonicalize one language name to its ISO 639-2 code.

    Public wrapper over the search engine's lang map (``English`` ->
    ``eng``); unknown tokens pass through untouched. Used by the write path
    (``set_languages``) so reads and writes agree on codes.
    """
    low = name.strip().lower()
    if not low:
        return name
    mapped = _LANG_MAP.get(low)
    if mapped is None and low.startswith("="):
        mapped = _LANG_MAP.get(low[1:])
    if mapped is None and len(low) == 2:
        mapped = _LANG_2TO3.get(low)
    return mapped if mapped is not None else name.strip()


def _months_ago(today: date, num: int) -> date:
    """Upstream 9.18's months_ago: the first day of the month ``num``
    months before ``today``'s month (``Nyearsago`` passes 12 * num and
    compares at year precision)."""
    year, month = divmod(today.year * 12 + today.month - 1 - num, 12)
    return today.replace(year=year, month=month + 1, day=1)


class _DateQuery:
    """Parsed date query: a comparison operator plus a target with precision."""

    _RELOPS = ("!=", ">=", "<=", "=", ">", "<")

    def __init__(self, query: str):
        op = "="
        for k in self._RELOPS:
            if query.startswith(k):
                op = k
                query = query[len(k) :]
                break
        self.op = op
        self.target, self.field_count = self._parse_target(query.strip())

    @staticmethod
    def _parse_target(q: str) -> tuple[date, int]:
        today = date.today()
        ql = q.lower()
        if ql in ("today", "_today"):
            return today, 3
        if ql in ("yesterday", "_yesterday"):
            return today - timedelta(days=1), 3
        if ql in ("thismonth", "_thismonth"):
            return today.replace(day=1), 2
        if ql in ("lastmonth", "_lastmonth"):
            # Calibre 9.18's vocabulary: previous calendar month, compared
            # at month precision (year + month), like thismonth.
            return _months_ago(today, 1), 2
        if ql in ("thisyear", "_thisyear"):
            return today, 1
        if ql in ("lastyear", "_lastyear"):
            return _months_ago(today, 12), 1
        m = re.match(r"^(\d+)\s*(?:days?ago|_daysago)$", ql)
        if m:
            try:
                return today - timedelta(days=int(m.group(1))), 3
            except OverflowError as e:
                # A gigantic day count underflows date's supported range;
                # the module's error contract is ParseException, never a
                # raw OverflowError escaping the parser.
                raise ParseException(f"Date out of range in query: {q!r}") from e
        for pat, back, fc in (
            (r"^(\d+)\s*(?:monthsago|_monthsago)$", 1, 2),
            (r"^(\d+)\s*(?:yearsago|_yearsago)$", 12, 1),
        ):
            # Calibre 9.18's Nmonthsago / Nyearsago: month- and year-
            # precision boundaries from the first of the month N months
            # back (plural-only spellings, exactly like upstream).
            m = re.match(pat, ql)
            if m:
                try:
                    return _months_ago(today, int(m.group(1)) * back), fc
                except (OverflowError, ValueError) as e:
                    raise ParseException(f"Date out of range in query: {q!r}") from e
        # Calibre also accepts slashes as date separators: 2024/06/15.
        parts = q.replace("/", "-").split("-")
        try:
            if len(parts) == 1:
                return date(int(parts[0]), 1, 1), 1
            if len(parts) == 2:
                return date(int(parts[0]), int(parts[1]), 1), 2
            year, month, day = (int(part) for part in parts)
            return date(year, month, day), 3
        except (ValueError, IndexError, OverflowError) as e:
            # OverflowError: a component past date's C-int range fails in
            # the constructor before calendar validation ever runs (issue
            # #33, same contract as the relative-date branches above).
            raise ParseException(f"Invalid date in query: {q!r}") from e

    def matches(self, value: date | None) -> bool:
        if value is None:
            return False
        op, q, fc = self.op, self.target, self.field_count
        if op == "=":
            return self._eq(value, q, fc)
        if op == "!=":
            return not self._eq(value, q, fc)
        if op == ">":
            return self._gt(value, q, fc)
        if op == "<":
            return self._lt(value, q, fc)
        if op == ">=":
            return self._gt(value, q, fc) or self._eq(value, q, fc)
        if op == "<=":
            return self._lt(value, q, fc) or self._eq(value, q, fc)
        return False

    @staticmethod
    def _eq(v: date, q: date, fc: int) -> bool:
        if v.year != q.year:
            return False
        if fc == 1:
            return True
        if v.month != q.month:
            return False
        if fc == 2:
            return True
        return v.day == q.day

    @staticmethod
    def _gt(v: date, q: date, fc: int) -> bool:
        if v.year > q.year:
            return True
        if fc > 1 and v.year == q.year:
            if v.month > q.month:
                return True
            return fc == 3 and v.month == q.month and v.day > q.day
        return False

    @staticmethod
    def _lt(v: date, q: date, fc: int) -> bool:
        if v.year < q.year:
            return True
        if fc > 1 and v.year == q.year:
            if v.month < q.month:
                return True
            return fc == 3 and v.month == q.month and v.day < q.day
        return False


def _parse_date(raw: str | None) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    # Calibre's undefined-date sentinel
    if s.startswith(SENTINEL_DATE_PREFIXES):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


# The boolean (tristate) query vocabulary, upstream's yes/no/checked family
# plus the `_`-prefixed variants. Shared with the write module so a word the
# engine reads as false never raises in a setter (and vice versa).
BOOL_TRUE_WORDS = frozenset({"true", "yes", "checked", "_true", "_yes", "_checked"})
BOOL_FALSE_WORDS = frozenset(
    {
        "false",
        "no",
        "unchecked",
        "blank",
        "empty",
        "_false",
        "_no",
        "_unchecked",
        "_blank",
        "_empty",
    }
)


# ============================================================================
# Engine
# ============================================================================


def _present(value: Any) -> bool:
    """Upstream's bare true/false presence test over a raw field value
    (DS:849-855): truthy, and a non-blank string when it is a string."""
    if value is None:
        return False
    if isinstance(value, dict):
        return bool(value)
    if isinstance(value, (list, tuple)):
        return any(str(v).strip() for v in value)
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


class SearchEngine:
    """Evaluate Calibre search expressions against a MetadataProvider."""

    def __init__(
        self,
        provider: MetadataProvider,
        hierarchy_separators: dict[str, str] | None = None,
        safe_regex: bool = False,
    ):
        self.provider = provider
        # The opt-in regex screen (issue #169): when set, a quoted ~
        # pattern with an unbounded quantifier nested inside another
        # unbounded quantifier raises ParseException instead of running
        # unbounded. Off by default: parity with Calibre's own unguarded
        # in-process regex is untouched.
        self._safe_regex = bool(safe_regex)
        self._custom = provider.custom_locations()
        # Per-category hierarchy separators (Calibre 9.21's
        # categories_hierarchy_separators preference, issue #147): the
        # level separator each hierarchical category's values use, read
        # from the optional provider hook like the preference maps above;
        # an explicit map overrides. Locations outside the map keep the
        # default dot behavior, so every existing query is unchanged.
        if hierarchy_separators is not None:
            seps = hierarchy_separators
        else:
            hook = getattr(provider, "hierarchy_separators", None)
            seps = hook() if callable(hook) else {}
        self._hierarchy_separators: dict[str, str] = (
            {
                str(k): v
                for k, v in seps.items()
                if isinstance(k, str) and isinstance(v, str) and v
            }
            if isinstance(seps, dict)
            else {}
        )
        # Grouped search terms (Calibre's preferences key of the same name):
        # group name -> member locations. Optional provider hook — standalone
        # providers simply don't define it and get no groups.
        gst = getattr(provider, "grouped_search_terms", None)
        raw = gst() if callable(gst) else {}
        self._grouped: dict[str, list[str]] = {}
        if isinstance(raw, dict):
            for name, members in raw.items():
                if isinstance(members, list) and members:
                    self._grouped[str(name).lower()] = [
                        self._canonical(str(m)) for m in members
                    ]
        # User-defined tag-browser categories (Calibre's user_categories
        # preference): searched as '@Name'. Optional provider hook — members
        # are raw [value, location, ...] entries per Calibre's pref format.
        uc = getattr(provider, "user_categories", None)
        raw_uc = uc() if callable(uc) else {}
        self._user_cats: dict[str, list[tuple[str, str]]] = {}
        if isinstance(raw_uc, dict):
            for name, members in raw_uc.items():
                if not isinstance(members, list):
                    continue
                parsed = [
                    (str(m[0]), self._canonical(str(m[1])))
                    for m in members
                    if isinstance(m, (list, tuple)) and len(m) >= 2
                ]
                if parsed:
                    self._user_cats[str(name).lower()] = parsed
        lazy = getattr(provider, "lazy_locations", None)
        self._lazy_locations: frozenset[str] = (
            frozenset(str(loc).lower() for loc in lazy())
            if callable(lazy)
            else frozenset({"comments", "annotations"})
        )
        self.locations = (
            set(_BUILTIN_DATATYPES)
            | set(_ALIASES)
            | {"isbn", "search", "template"}
            | set(self._custom)
            | set(self._grouped)
            | {f"@{name}" for name in self._user_cats}
        )

    def hierarchy_separator(self, location: str) -> str:
        """The level separator one location's hierarchical values use.

        Locations outside the separator map keep the default dot, exactly
        like upstream's ``hierarchy_separator`` (issue #147)."""
        return self._hierarchy_separators.get(location, DEFAULT_HIERARCHY_SEPARATOR)

    def _screen_regex(self, query: str) -> None:
        """The safe_regex gate (issue #169): raise when the pattern is the
        catastrophic shape. Validation-time, so both match paths (text and
        hierarchical) are covered by construction."""
        if self._safe_regex and _regex_has_nested_unbounded_quantifier(query):
            raise ParseException(
                "Unsafe regex rejected by safe_regex: an unbounded group "
                "contains another unbounded repeat or an alternation. "
                "Use a simpler pattern."
            )

    def compile(self, expr: str) -> CompiledQuery:
        """Parse and statically validate a search expression without hydrating books."""
        return self._compile_with_seen(expr, frozenset())

    def _compile_with_seen(
        self, expr: str, initial_seen: frozenset[str]
    ) -> CompiledQuery:
        cleaned = (expr or "").strip()
        if not cleaned:
            return CompiledQuery(
                expression="",
                locations=frozenset(),
                vl_refs=frozenset(),
                saved_search_refs=frozenset(),
                uses_all=False,
                uses_lazy_fields=False,
                _engine=self,
                _tree=None,
            )
        try:
            tree = _Parser(self.locations).parse(cleaned)
            locs: set[str] = set()
            vl_refs: set[str] = set()
            ss_refs: set[str] = set()
            uses_all = False
            uses_lazy = False

            def _validate(
                node: Any, seen: frozenset[str], *, allow_groups: bool = True
            ) -> None:
                nonlocal uses_all, uses_lazy
                op = node[0]
                if op in ("and", "or"):
                    _validate(node[1], seen, allow_groups=allow_groups)
                    _validate(node[2], seen, allow_groups=allow_groups)
                    return
                if op == "not":
                    _validate(node[1], seen, allow_groups=allow_groups)
                    return
                _, raw_loc, raw_query = node
                original = raw_loc.lower().strip()
                canonical = self._canonical(raw_loc)
                if not (raw_query or "").strip():
                    locs.add(original if original.startswith("@") else canonical)
                    return

                if canonical == "vl":
                    locs.add("vl")
                    vl_name = raw_query.strip().strip('"').strip()
                    key = "vl:" + vl_name.lower()
                    if key in seen:
                        raise ParseException(
                            f"Recursive virtual library reference: {raw_query!r}"
                        )
                    sub_expr = self.provider.vl_expression(raw_query)
                    if sub_expr is not None and not isinstance(sub_expr, str):
                        raise ParseException(
                            f"Invalid virtual library expression: {raw_query!r}"
                        )
                    if not sub_expr:
                        raise ParseException(f"Unknown virtual library: {raw_query!r}")
                    vl_refs.add(vl_name)
                    if sub_expr.strip():
                        sub_tree = _Parser(self.locations).parse(sub_expr.strip())
                        _validate(sub_tree, seen | {key}, allow_groups=True)
                    return

                if canonical == "search":
                    locs.add("search")
                    ss_name = raw_query.strip().removeprefix("=").strip().strip('"')
                    key = "ss:" + ss_name.lower()
                    if key in seen:
                        raise ParseException(
                            f"Recursive saved search reference: {ss_name!r}"
                        )
                    sub_expr = self.provider.saved_search(ss_name)
                    if sub_expr is None:
                        raise ParseException(f"Unknown saved search: {ss_name!r}")
                    if not isinstance(sub_expr, str):
                        raise ParseException(
                            f"Invalid saved search expression: {ss_name!r}"
                        )
                    ss_refs.add(ss_name)
                    sub_tree = _Parser(self.locations).parse(sub_expr.strip())
                    _validate(sub_tree, seen | {key}, allow_groups=True)
                    return

                if canonical == "template":
                    raise ParseException(
                        "Template searches (template:) are not supported: they "
                        "require Calibre's template engine (out of scope)"
                    )

                if canonical == "all":
                    locs.add("all")
                    uses_all = True
                    uses_lazy = True
                    kind, q = _matchkind(raw_query)
                    if kind == REGEXP:
                        self._screen_regex(q)
                        _compiled_regex(q)
                    return

                datatype = self._datatype(canonical)
                if datatype is None:
                    group_key = original.removeprefix("@")
                    members = self._grouped.get(group_key)
                    if members is None:
                        if original.startswith("@") and len(original) > 1:
                            locs.add(original)
                            cat_name = original[1:]
                            q_body = raw_query
                            check_subcats = q_body.startswith(".")
                            for ucat_key, ucat_members in self._user_cats.items():
                                if ucat_key == cat_name or (
                                    check_subcats
                                    and ucat_key.startswith(cat_name + ".")
                                ):
                                    for _, member_loc in ucat_members:
                                        if member_loc in self._lazy_locations:
                                            uses_lazy = True
                        else:
                            locs.add(canonical)
                        return
                    if not allow_groups:
                        raise ParseException(
                            f"Recursive query group detected: {group_key}"
                        )
                    invert = raw_query.strip().lower() == "false"
                    member_query = "true" if invert else raw_query
                    for member in members:
                        _validate(
                            ["token", member, member_query],
                            seen,
                            allow_groups=False,
                        )
                    return

                locs.add(canonical)
                if canonical in self._lazy_locations:
                    uses_lazy = True

                if (
                    len(raw_query) > 1
                    and raw_query[0] == "#"
                    and raw_query[1] in "=<>!"
                    and datatype in (DT_TEXT_MULTI, DT_HIER, DT_IDENTIFIERS)
                ):
                    _count_predicate(raw_query)
                    return

                if datatype == DT_IDENTIFIERS:
                    self._validate_identifier_regexes(original, raw_query)
                    return

                if datatype == DT_BOOL:
                    ql = raw_query.lower().strip()
                    if canonical == "cover":
                        if ql not in ("true", "false"):
                            _num_predicate(ql, DT_INT)
                        return
                    if ql not in BOOL_TRUE_WORDS and ql not in BOOL_FALSE_WORDS:
                        raise ParseException(f'Invalid boolean query "{ql}"')
                    return

                if datatype in (DT_RATING, DT_INT, DT_FLOAT):
                    _num_predicate(raw_query.lower().strip(), datatype)
                    return

                if datatype == DT_DATE:
                    ql = raw_query.lower().strip()
                    if ql not in ("true", "false"):
                        _DateQuery(ql)
                    return

                q_text = (
                    _canonical_languages(raw_query)
                    if canonical == "languages"
                    else raw_query
                )
                kind, q = _matchkind(q_text)
                if kind == REGEXP:
                    self._screen_regex(q)
                    _compiled_regex(q)

            _validate(tree, initial_seen, allow_groups=True)
        except RuntimeError as e:
            raise ParseException(
                f"Failed to parse query, recursion limit reached: {cleaned!r}"
            ) from e
        return CompiledQuery(
            expression=cleaned,
            locations=frozenset(locs),
            vl_refs=frozenset(vl_refs),
            saved_search_refs=frozenset(ss_refs),
            uses_all=uses_all,
            uses_lazy_fields=uses_lazy,
            _engine=self,
            _tree=tree,
        )

    def search(self, expr: str, *, candidates: Iterable[int] | None = None) -> set[int]:
        return self.compile(expr).evaluate(candidates)

    # -- boolean evaluation with candidate-set semantics --
    def _evaluate(self, node, candidates: set[int], seen: set[str]) -> set[int]:
        op = node[0]
        if op == "and":
            left = self._evaluate(node[1], candidates, seen)
            return left & self._evaluate(node[2], left, seen)
        if op == "or":
            left = self._evaluate(node[1], candidates, seen)
            return left | self._evaluate(node[2], candidates - left, seen)
        if op == "not":
            return candidates - self._evaluate(node[1], candidates, seen)
        # token
        return self._get_matches(node[1], node[2], candidates, seen)

    # -- per-location matching --
    def _canonical(self, location: str) -> str:
        location = location.lower().strip()
        return _ALIASES.get(location, location)

    def _datatype(self, location: str) -> str | None:
        if location in _BUILTIN_DATATYPES:
            return _BUILTIN_DATATYPES[location]
        if location in self._custom:
            return self._custom[location]
        return None

    def _get_matches(
        self,
        location: str,
        query: str,
        candidates: set[int],
        seen: set[str],
        allow_groups: bool = True,
    ) -> set[int]:
        if not candidates or not (query or "").strip():
            # Upstream parity: `title:` (an empty query after ANY location,
            # vl: and search: included) matches nothing, not everything.
            return set()

        original = location.lower().strip()
        location = self._canonical(location)

        if location == "vl":
            return self._match_vl(query, candidates, seen)

        if location == "search":
            return self._match_saved_search(query, candidates, seen)

        if location == "template":
            # Upstream evaluates template: searches inside its GUI and
            # raises TemplatesNotAllowed where templates are disallowed
            # (DS:715-717); the template engine is out of scope here (spec
            # §7), so the location is a clear parse error, never a silent
            # empty match.
            raise ParseException(
                "Template searches (template:) are not supported: they "
                "require Calibre's template engine (out of scope)"
            )

        if location == "all":
            return self._match_all(query, candidates)

        datatype = self._datatype(location)
        if datatype is None:
            # Grouped search term (Calibre parity): "GroupName:query" expands
            # to the union of its member locations; "GroupName:false" matches
            # books where NO member matches. Real fields always win over a
            # same-named group; '@Name' spellings route to user categories
            # when the name is not a group. Nesting a group inside a group is
            # a ParseException, mirroring upstream's recursion guard.
            group_key = original.removeprefix("@")
            members = self._grouped.get(group_key)
            if members is None:
                # User-defined tag-browser category ('@Name' form). Real
                # fields and groups win over same-named categories, mirroring
                # upstream's check order; unknown names match nothing.
                if original.startswith("@") and len(original) > 1:
                    return self._match_user_category(original[1:], query, candidates)
                return set()  # unsupported location -> no matches
            if not allow_groups:
                raise ParseException(f"Recursive query group detected: {group_key}")
            invert = query.strip().lower() == "false"
            member_query = "true" if invert else query
            matches: set[int] = set()
            for member in members:
                found = self._get_matches(
                    member,
                    member_query,
                    candidates - matches,
                    seen,
                    allow_groups=False,
                )
                matches |= found
            if invert:
                # Scoped to the candidates like every other matcher
                # (issue #30): the evaluator's and/or re-intersect and
                # re-union the result, so this is result-neutral today
                # (upstream's own all_book_ids subtraction reduces the
                # same way through its candidate loop), and honest the
                # day a restricted search calls in.
                return candidates - matches
            return matches

        # Multi-valued count operator: tags:#>3, authors:#=2, identifiers:#<5.
        # A bare '#N' (no relop) is literal text, exactly like upstream's
        # query[1] in '=<>!' gate.
        if (
            len(query) > 1
            and query[0] == "#"
            and query[1] in "=<>!"
            and datatype in (DT_TEXT_MULTI, DT_HIER, DT_IDENTIFIERS)
        ):
            pred = _count_predicate(query)
            out = set()
            for b in candidates:
                if datatype == DT_IDENTIFIERS:
                    n = len(self.provider.field(b, "identifiers") or {})
                else:
                    n = len(self._values(b, location))
                if pred(n):
                    out.add(b)
            return out

        if datatype == DT_IDENTIFIERS:
            return self._match_identifiers(original, query, candidates)
        if datatype == DT_BOOL:
            if location == "cover":
                # Upstream's cover branch (DS:273-292): the bool flag is
                # special-cased for exactly true/false; every other value
                # routes into the NUMERIC machinery (cover has datatype
                # 'int' in upstream's field metadata), so `cover:1` works
                # and `cover:yes` raises. cquarry 1.18-1.25 ran cover
                # through the full boolean vocabulary instead.
                ql = query.lower().strip()
                if ql == "true":
                    return {
                        b for b in candidates if bool(self.provider.field(b, "cover"))
                    }
                if ql == "false":
                    return {
                        b
                        for b in candidates
                        if not bool(self.provider.field(b, "cover"))
                    }
                return self._match_numeric(location, DT_INT, query, candidates)
            return self._match_bool(location, query, candidates)
        if datatype in (DT_RATING, DT_INT, DT_FLOAT):
            return self._match_numeric(location, datatype, query, candidates)
        if datatype == DT_DATE:
            return self._match_date(location, query, candidates)
        if location == "languages":
            query = _canonical_languages(query)
        # text-like
        return self._match_textlike(location, datatype, query, candidates)

    def _values(self, book_id: int, location: str) -> list[str]:
        v = self.provider.field(book_id, location)
        if v is None:
            return []
        if isinstance(v, list):
            values = [str(x) for x in v if x is not None and str(x) != ""]
        else:
            s = str(v)
            values = [s] if s else []
        if location == "languages":
            # Value-side canonicalization (issue #193, completing the
            # Option A bucketing): upstream canonicalizes language codes
            # at WRITE time, so its stores never hold non-canonical
            # spellings and this compare is vacuous upstream; a
            # third-party-written "en" here must join the eng node's
            # answer the same way the query side does (#60).
            values = [_canonical_languages(value) for value in values]
        return values

    def _match_textlike(self, location, datatype, query, candidates) -> set[int]:
        kind, q = _matchkind(query)
        # the bare true/false presence test (Calibre's contains special
        # case, DS:849-855: exactly these two words; 'yes'/'checked' etc.
        # stay ordinary text to match)
        if (
            kind == CONTAINS
            and not query.startswith("\\")
            and q.lower() in ("true", "false")
        ):
            want = q.lower() == "true"
            # Whitespace-only values are absent, exactly like upstream's
            # val.strip() check.
            return {
                b
                for b in candidates
                if any(v.strip() for v in self._values(b, location)) == want
            }
        if location == "authors" and kind == EQUALS:
            q = _exact_author_value(q)
            folded = _fold(q)
            sep = self.hierarchy_separator(location)
            return {
                book
                for book in candidates
                if _match_text(
                    q,
                    [
                        _exact_author_value(name)
                        for name in self._values(book, location)
                    ],
                    kind,
                    folded_query=folded,
                    sep=sep,
                )
            }
        matcher = _match_hier if datatype == DT_HIER else _match_text
        folded = _fold(q) if kind != REGEXP else None
        # The location's hierarchy separator (issue #147): the level
        # boundary for the =./=.. exact forms and the anchored child rule.
        sep = self.hierarchy_separator(location)
        return {
            b
            for b in candidates
            if matcher(q, self._values(b, location), kind, folded_query=folded, sep=sep)
        }

    def _match_numeric(self, location, datatype, query, candidates) -> set[int]:
        if not query.strip():
            # Upstream NumericSearch: an empty query matches nothing rather
            # than raising on the failed number parse.
            return set()
        pred = _num_predicate(query.lower().strip(), datatype)
        exact_int = datatype == DT_INT
        out = set()
        for b in candidates:
            val = self.provider.field(b, location)
            if val is not None:
                try:
                    # Integer locations compare as ints (issue #32): the
                    # float round-trip rounded adjacent SQLite ids to the
                    # same double, so one exact query matched both. Float
                    # and rating keep the float comparison (ratings arrive
                    # as stars, series_index/size are real floats).
                    val = int(val) if exact_int else float(val)
                except ValueError, TypeError, OverflowError:
                    continue
            if pred(val):
                out.add(b)
        return out

    def _match_date(self, location, query, candidates) -> set[int]:
        q = query.lower().strip()
        # Upstream's DateSearch knows exactly 'true'/'false' as presence
        # words and takes no match-kind prefixes (DS:153-176); everything
        # else must parse as a date or the query is a ParseException, like
        # upstream's "Date conversion error". (Pre-1.18 this accepted the
        # wider tristate vocabulary and stripped ~/^/= prefixes.)
        if q == "false":
            return {
                b
                for b in candidates
                if _parse_date(self.provider.field(b, location)) is None
            }
        if q == "true":
            return {
                b
                for b in candidates
                if _parse_date(self.provider.field(b, location)) is not None
            }
        dq = _DateQuery(q)
        return {
            b
            for b in candidates
            if dq.matches(_parse_date(self.provider.field(b, location)))
        }

    def _match_bool(self, location, query, candidates) -> set[int]:
        q = query.lower().strip()
        if q in BOOL_TRUE_WORDS:
            return {b for b in candidates if bool(self.provider.field(b, location))}
        if q in BOOL_FALSE_WORDS:
            return {b for b in candidates if not bool(self.provider.field(b, location))}
        # Upstream raises instead of silently matching nothing.
        raise ParseException(f'Invalid boolean query "{q}"')

    def _match_identifiers(self, original, query, candidates) -> set[int]:
        # Mirrors Calibre's keypair_search. `isbn:X` is shorthand for an exact
        # `identifiers:=isbn:X` lookup. A bare `identifiers:foo` (no colon)
        # matches identifier *values*; use `identifiers:type:true` for presence.
        keyq_raw, valq_raw = _identifier_pair(original, query)
        keyq_kind, keyq = _matchkind(keyq_raw)
        valq_kind, valq = _matchkind(valq_raw)
        folded_key = _fold(keyq) if keyq_kind != REGEXP else None
        folded_value = _fold(valq) if valq_kind != REGEXP else None

        # Upstream's keypair search: only the exact words 'true'/'false'
        # are presence tests (the wider yes/no/checked vocabulary does not
        # leak into identifier values). Upstream lowercases the query inside
        # _matchkind and reuses that one value for both the gate and the
        # selection (DS:424-430); gating on the folded value while selecting
        # on the raw one used to invert identifiers:KEY:TRUE/FALSE on
        # uppercase, returning the complement of the right answer.
        valq_l = valq.lower()
        if (
            valq_kind == CONTAINS
            and not valq_raw.startswith("\\")
            and valq_l in ("true", "false")
        ):
            found = set()
            for b in candidates:
                ids = self.provider.field(b, "identifiers") or {}
                if keyq:
                    if any(
                        _match_text(keyq, [k], keyq_kind, folded_query=folded_key)
                        for k in ids
                    ):
                        found.add(b)
                elif ids:
                    found.add(b)
            return found if valq_l == "true" else (candidates - found)

        out = set()
        for b in candidates:
            ids = self.provider.field(b, "identifiers") or {}
            for k, v in ids.items():
                if keyq and not _match_text(
                    keyq, [k], keyq_kind, folded_query=folded_key
                ):
                    continue
                if valq and not _match_text(
                    valq, [v], valq_kind, folded_query=folded_value
                ):
                    continue
                out.add(b)
                break
        return out

    # The numeric fields upstream's bare-term sweep compares by exact
    # equality (DS:857-877): series_index, rating, pages, size. Upstream
    # excludes `id` from the sweep (DS:811) and cover joins only through
    # the true/false presence branch, so neither is probed numerically.
    _ALL_NUMERIC_FIELDS = ("series_index", "rating", "pages", "size")

    def _match_all(self, query, candidates) -> set[int]:
        kind, q = _matchkind(query)
        fields = list(_ALL_FIELDS) + ["formats", "languages"]
        # Calibre's bare-term search sweeps every searchable user column
        # (issue #34.4, upstream DS:884-978): text columns join the text
        # sweep below, int/float/rating columns join the numeric
        # exact-equality probes, and int/float/rating/bool/datetime columns
        # all join the true/false presence sweep -- the old text-only
        # restriction skipped them entirely.
        fields += [
            loc
            for loc, dt in self._custom.items()
            if dt in (DT_TEXT, DT_TEXT_MULTI, DT_HIER)
        ]
        numeric_custom = [
            loc
            for loc, dt in self._custom.items()
            if dt in (DT_INT, DT_FLOAT, DT_RATING)
        ]
        presence_extra = numeric_custom + [
            loc for loc, dt in self._custom.items() if dt in (DT_BOOL, DT_DATE)
        ]
        # The bare true/false presence branch (upstream DS:849-866): with
        # contains semantics, exactly these words test field PRESENCE across
        # the sweep instead of matching text. The sweep's identifiers store
        # and cover flag live only here -- a non-empty identifier dict or a
        # set cover flag counts as present. (The old comment here claimed
        # upstream never text-matches identifier keys in the sweep: wrong --
        # the 1.26 audit traced upstream's chain and its matcher iterates
        # the identifiers dict, i.e. the keys. The text loop below now does
        # the same; only the VALUES stay unswept.)
        ql = q.lower()
        if kind == CONTAINS and not query.startswith("\\") and ql in ("true", "false"):
            # Upstream's sequential loop (DS:848-866): per swept location,
            # the still-standing candidates are probed and the pool shrinks
            # by everything matched so far. `true` accumulates the present
            # (any-field-present, as 1.18-1.25 answered); `false`
            # accumulates the still-standing ABSENT -- i.e. books missing
            # AT LEAST ONE swept field, which is nearly every book. The
            # 1.18-1.25 `false` answer (missing every swept field, i.e.
            # almost nothing) was an over-simplification of this loop; the
            # 1.26 audit corrected it (single-field `X:false` already
            # agreed and is unchanged).
            matches: set[int] = set()
            current = set(candidates)
            for loc in fields + presence_extra + ["identifiers", "cover"]:
                current -= matches
                present = {b for b in current if _present(self.provider.field(b, loc))}
                if ql == "true":
                    matches |= present
                else:
                    matches |= current - present
            return matches
        # Bare terms reach numeric fields as exact-equality probes (upstream
        # parity); languages are canonicalized in the sweep like any other
        # path.
        lang_q = _canonical_languages(q)
        q_folded = _fold(q) if kind != REGEXP else None
        lang_folded = (
            _fold(lang_q) if q_folded is not None and lang_q != q else q_folded
        )
        try:
            n = float(q)
        except ValueError:
            n = None
        try:
            ni = int(q)
        except ValueError:
            ni = int(n) if n is not None and n.is_integer() else None
        int_locs = {"pages", *(loc for loc, dt in self._custom.items() if dt == DT_INT)}
        numeric_locs = (*self._ALL_NUMERIC_FIELDS, *numeric_custom)
        out = set()
        # The hierarchy separators are fixed for the whole call: resolve
        # them once per field instead of once per (candidate, field)
        # inner-loop dictionary lookup (#415).
        field_seps = {loc: self.hierarchy_separator(loc) for loc in fields}
        for b in candidates:
            for loc in fields:
                if loc == "languages":
                    vals = self._values(b, loc)
                    if _match_text(lang_q, vals, kind, folded_query=lang_folded):
                        out.add(b)
                        break
                    continue
                vals = self._values(b, loc)
                # 'all' treats every field as plain substring text; the
                # =./=.. forms still follow the location's hierarchy
                # separator (upstream's ub_match passes it per location,
                # issue #147).
                if _match_text(
                    q,
                    vals,
                    kind,
                    folded_query=q_folded,
                    sep=field_seps[loc],
                ):
                    out.add(b)
                    break
            else:
                # The loop completed unmatched: identifier KEYS join the
                # text sweep (upstream: the identifiers dict iterates as
                # its keys -- DS:73-75 over fields.py:637-642); values
                # stay unswept. Then the numeric exact-equality probes.
                ids = self.provider.field(b, "identifiers") or {}
                if any(_match_text(q, [k], kind, folded_query=q_folded) for k in ids):
                    out.add(b)
                    continue
                if n is not None or ni is not None:
                    for loc in numeric_locs:
                        val = self.provider.field(b, loc)
                        if val is None:
                            continue
                        if loc in int_locs:
                            if ni is not None and val == ni:
                                out.add(b)
                                break
                            continue
                        try:
                            fv = float(val)
                        except TypeError, ValueError:
                            continue
                        if fv == n:
                            out.add(b)
                            break
        return out

    def _match_user_category(
        self, name: str, query: str, candidates: set[int]
    ) -> set[int]:
        # Mirrors Calibre's get_user_category_matches: a category matches the
        # books holding any of its member values, each probed as an exact
        # ('=' + item) match on the member's own location. A leading '.' in
        # the query includes subcategories (name + '.'); 'false' inverts. Any
        # other query text is ignored, exactly as upstream (the GUI always
        # writes '@Name:true'). Queries shorter than two characters match
        # nothing, also as upstream.
        matches: set[int] = set()
        if len(query) < 2:
            return matches
        check_subcats = query.startswith(".")
        if check_subcats:
            query = query[1:]
        c = set(candidates)
        for key, members in self._user_cats.items():
            if key != name and not (check_subcats and key.startswith(name + ".")):
                continue
            for item, category in members:
                found = self._get_matches(category, "=" + item, c, set())
                c -= found
                matches |= found
        if query.strip().lower() == "false":
            return candidates - matches
        return matches

    def _reference_can_narrow(self, node, *, can_skip: bool = False) -> bool:
        op = node[0]
        if op == "not":
            return self._reference_can_narrow(node[1], can_skip=can_skip)
        if op in ("and", "or"):
            return self._reference_can_narrow(
                node[1], can_skip=can_skip
            ) and self._reference_can_narrow(node[2], can_skip=True)
        _, location, query = node
        location = self._canonical(location)
        if not query.strip():
            return True
        if location in ("vl", "search", "template"):
            return not can_skip
        kind, _ = _matchkind(query)
        if kind == REGEXP:
            return False
        if location == "all":
            return True
        datatype = self._datatype(location)
        if datatype is None or datatype == DT_IDENTIFIERS:
            return False
        if datatype in (DT_TEXT, DT_HIER, DT_TEXT_MULTI):
            return not can_skip or query[:2] not in ("#=", "#<", "#>", "#!")
        return not can_skip

    def _validate_identifier_regexes(self, location: str, query: str) -> None:
        for operand in _identifier_pair(location, query):
            kind, pattern = _matchkind(operand)
            if kind == REGEXP:
                self._screen_regex(pattern)
                _compiled_regex(pattern)

    def _screen_tree_regexes(self, tree: Any) -> None:
        """Screen every REGEXP operand of one parsed tree (issue #235).

        The stored-body half of the safe_regex contract: an expanded
        saved-search or virtual-library body passes through the same
        operand-level screen a typed expression gets. Screening the RAW
        body text would false-positive quoted literals that merely look
        like patterns (`title:"(a|b)+"`), so this walks the parsed tree
        exactly like the compile walk's `_validate`; nested reference
        bodies screen through their own `_evaluate_reference` call.
        """
        op = tree[0]
        if op in ("and", "or"):
            self._screen_tree_regexes(tree[1])
            self._screen_tree_regexes(tree[2])
            return
        if op == "not":
            self._screen_tree_regexes(tree[1])
            return
        _, location, query = tree
        if self._canonical(location) == "identifiers":
            self._validate_identifier_regexes(location, query or "")
        else:
            kind, pattern = _matchkind(query or "")
            if kind == REGEXP:
                self._screen_regex(pattern)

    def _evaluate_reference(
        self, expr: str, candidates: set[int], seen: set[str]
    ) -> set[int]:
        tree = _Parser(self.locations).parse(expr.strip())
        if self._safe_regex:
            self._screen_tree_regexes(tree)
        if self._reference_can_narrow(tree):
            return self._evaluate(tree, candidates, seen)
        # A narrower set can skip a fallible branch that ran on the whole
        # library before optimization. Keep its original error behavior.
        return candidates & self._evaluate(tree, self.provider.all_ids(), seen)

    def _match_vl(self, name: str, candidates: set[int], seen: set[str]) -> set[int]:
        key = "vl:" + name.strip().strip('"').strip().lower()
        if key in seen:
            raise ParseException(f"Recursive virtual library reference: {name!r}")
        expr = self.provider.vl_expression(name)
        if expr is not None and not isinstance(expr, str):
            raise ParseException(f"Invalid virtual library expression: {name!r}")
        if not expr:
            # Upstream's falsy probe: an EMPTY stored expression is "no
            # such virtual library" (db/search.py:672-675), while a
            # whitespace-only one drops the blank search restriction and
            # matches everything (_do_search:1224,1242) -- issue #30.
            raise ParseException(f"Unknown virtual library: {name!r}")
        if not expr.strip():
            return set(candidates)
        try:
            return self._evaluate_reference(expr, candidates, seen | {key})
        except RuntimeError as e:
            # Deep vl: chains overflow through the recursion guard's own
            # recursion; upstream converts at its VL site too (db/search.py:
            # "Virtual library search is recursive").
            raise ParseException(f"Virtual library search is recursive: {name}") from e

    def _match_saved_search(
        self, name: str, candidates: set[int], seen: set[str]
    ) -> set[int]:
        name = name.strip().removeprefix("=").strip().strip('"')
        key = "ss:" + name.lower()
        if key in seen:
            raise ParseException(f"Recursive saved search reference: {name!r}")
        expr = self.provider.saved_search(name)
        if expr is None:
            raise ParseException(f"Unknown saved search: {name!r}")
        if not isinstance(expr, str):
            raise ParseException(f"Invalid saved search expression: {name!r}")
        # An empty/whitespace stored expression falls through to the
        # parse below and raises ParseException there, exactly like
        # upstream's evaluate_token -> _parse("") (issue #30).
        try:
            return self._evaluate_reference(expr, candidates, seen | {key})
        except RuntimeError as e:
            raise ParseException(
                f"Saved search chain is too deep to evaluate: {name}"
            ) from e
