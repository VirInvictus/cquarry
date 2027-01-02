"""Minimal read-only composite/template column evaluation (issue #35;
Brandon's recorded 2026-12-01 reversal of spec §7's blanket GPM decline:
the boundary moves to a SCOPED commitment -- this evaluator's surface and
nothing more).

Supported grammar (the subset Calibre's own composite columns use in the
wild):
- ``{field}`` -- one of the hydrated row's fields (title, authors, series,
  publisher, tags, rating (stars), pubdate, timestamp, id, uuid, formats,
  languages), or a custom column by ``#label``.
- ``{field:format}`` -- Python format-spec applied to the value (numbers
  and dates; ``:>04d``-style specs work like Calibre's documented subset).
- ``{identifiers:select(key)}`` -- the value of a single identifier, or
  empty text if the exact key is absent.
- ``{#col}`` -- custom column shorthand, same as ``{#col}`` by label.
- Functions: ``ifempty(a, b)``, ``strcat(a, b, ...)``,
  ``list_union(a, b[, sep])``, ``switch(a, b, c, ...)`` (pairs; an odd tail
  is the else-value).
- Text outside replacements is copied verbatim.

An unsupported call in ``{function(...)}`` or ``{field:function(...)}``
form makes the template render empty.
Multi-valued fields (authors, tags, formats, languages) render
comma-joined. Unknown fields render as the empty string (upstream's
behavior for missing columns). This is deliberately NOT the full GPM
runtime: no Python expressions, no prefixed functions, no nested braces
beyond one level -- the §7 writer boundary stays exactly where it was.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from cquarry._internal import is_iso_datetime
from cquarry.helpers import (
    SENTINEL_DATE_PREFIXES,
    normalize_rating,
    unpipe_author,
)

__all__ = ["TemplateError", "evaluate_template"]


class TemplateError(ValueError):
    """Raised for a template this evaluator cannot parse (unbalanced
    braces). Malformed templates never crash a read."""


_TOKEN_RE = re.compile(
    r"\{(?:(?P<function>ifempty|strcat|list_union|switch)\("
    # Issue #252, review-hardened: the three branches are first-char
    # DISJOINT (quoted literals vs everything else minus quotes and
    # parens and braces). A catch-all that also matched quote characters would let
    # every '' pair decompose two ways -- an ambiguously-quantified
    # alternation, exponential backtracking on failure, the exact shape
    # issue #249 screens for elsewhere in this repo.
    r"(?P<args>(?:'[^']*'|\"[^\"]*\"|[^()'\"{}])*)\)"
    r"|(?P<field>[^{}:]+)(?::(?P<spec>[^{}]*))?)\}"
)
# A prefix may contain multiple colon-delimited format components; each
# component excludes the delimiter, so the repetition cannot backtrack
# over alternative ways to split the same prefix.
_FUNCTION_CALL_RE = re.compile(r"(?:[^():]*:)*\s*[^\W\d][\w.-]*\s*\(")
# One name(...) with nothing but plain text after it can be a date literal,
# such as year(%Y). A prefix, a second call, or a chained one is a function call
# (#581), so the whole spec must match.
_DATE_LITERAL_CALL_RE = re.compile(r"\s*[^\W\d]\w*\s*\([^()]*\)[^():]*")
_DATE_FIELDS = {"pubdate", "timestamp", "last_modified"}
_IDENTIFIER_SELECT_RE = re.compile(r"\s*select\s*\(([^()]+)\)\s*")


def evaluate_template(
    template: str,
    row: dict[str, Any],
    custom: dict[str, Any] | None = None,
) -> str:
    """Evaluate one template against a hydrated book ``row`` (the
    :meth:`CalibreDB.get_all_books` shape) with optional custom-column
    values keyed ``#label``. Returns the rendered string.
    """
    if not template:
        return ""
    custom = custom or {}

    def _field_value(name: str) -> Any:
        name = name.strip()
        if name.startswith("#"):
            if name in custom:
                return custom[name]
            # #label references resolve case-insensitively as a fallback
            # (issue #247): the engine's own custom-column lookups match
            # the label case-insensitively, so {#Shelf} answers for a
            # column stored as "#shelf" instead of silently rendering "".
            folded = name.casefold()
            for key, val in custom.items():
                if key.casefold() == folded:
                    return val
            return None
        value = row.get(name)
        if name == "rating" and isinstance(value, (int, float)):
            return normalize_rating(value)
        if name == "authors":
            if isinstance(value, (list, tuple)):
                return [
                    unpipe_author(str(author)) for author in value if author is not None
                ]
            if isinstance(value, str):
                return unpipe_author(value)
        return value

    def _is_sentinel_date(value: Any) -> bool:
        # The undefined-date sentinels render empty regardless of spec
        # (issue #252): {pubdate} and ifempty probes must agree with
        # {pubdate:%Y}, which already suppressed them. Only values that
        # actually parse as the ISO sentinel strings count -- an ordinary
        # text field that happens to start with the prefix is data.
        return (
            isinstance(value, str)
            and value.startswith(SENTINEL_DATE_PREFIXES)
            and is_iso_datetime(value)
        )

    def _render(value: Any, spec: str | None) -> str:
        if value is None:
            return ""
        if _is_sentinel_date(value):
            return ""
        if isinstance(value, bool):
            value = "1" if value else "0"
        if isinstance(value, (list, tuple)):
            parts = [str(v) for v in value if v is not None]
            rendered = ", ".join(parts)
        elif spec:
            if isinstance(value, str) and "%" in spec:
                try:
                    date = datetime.fromisoformat(value)
                except ValueError:
                    pass
                else:
                    return date.strftime(spec)
            if isinstance(value, float) and value.is_integer() and spec[-1] in "bcdoxX":
                value = int(value)
            try:
                rendered = format(value, spec)
            except ValueError, TypeError:
                rendered = str(value)
        else:
            rendered = str(value)
        return rendered

    # Functions first (their arguments are field names or literals).
    def _argument(text: str) -> Any:
        text = text.strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
            return text[1:-1]
        return _field_value(text)

    def _arg(text: str) -> str:
        return _render(_argument(text), None)

    def _fn_ifempty(args: list[str]) -> str:
        if len(args) < 2:
            raise TemplateError("ifempty requires a value and a fallback")
        rendered = _arg(args[0])
        return rendered if rendered else _arg(args[1])

    def _fn_strcat(args: list[str]) -> str:
        return "".join(_arg(a) for a in args)

    def _fn_list_union(args: list[str]) -> str:
        if len(args) < 2:
            raise TemplateError("list_union requires at least two values")
        values = args[:-1] if len(args) >= 3 else args
        sep = _arg(args[-1]) if len(args) >= 3 else ", "
        if not sep:
            # Issue #274: an empty separator is a malformed template, not
            # a raw ValueError that escapes TemplateError handlers.
            raise TemplateError("list_union separator must not be empty")
        items: list[str] = []
        for a in values:
            value = _argument(a)
            if isinstance(value, (list, tuple)):
                items.extend(
                    str(v)
                    for v in value
                    if v is not None and v != "" and not _is_sentinel_date(v)
                )
            elif isinstance(value, bool):
                items.append("1" if value else "0")
            elif isinstance(value, str):
                if _is_sentinel_date(value):
                    continue
                # String arguments are lists in the engine's comma
                # convention (issue #252): 'sci-fi, fantasy' unions as
                # two items, not one comma-glued literal.
                items.extend(part.strip() for part in value.split(sep) if part.strip())
            elif value is not None and value != "":
                items.append(str(value))
        return sep.join(dict.fromkeys(items))

    def _fn_switch(args: list[str]) -> str:
        value = _arg(args[0])
        pairs = args[1:]
        for i in range(0, len(pairs) - 1, 2):
            if value == _arg(pairs[i]):
                return _arg(pairs[i + 1])
        if len(pairs) % 2 == 1:
            return _arg(pairs[-1])
        return ""

    functions: dict[str, Callable[[list[str]], str]] = {
        "ifempty": _fn_ifempty,
        "strcat": _fn_strcat,
        "list_union": _fn_list_union,
        "switch": _fn_switch,
    }

    def _split_args(arg_text: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        quote_ch: str | None = None
        for ch in arg_text:
            if quote_ch is not None:
                buf.append(ch)
                if ch == quote_ch:
                    quote_ch = None
            elif ch in ("'", '"'):
                quote_ch = ch
                buf.append(ch)
            elif ch == ",":
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        parts.append("".join(buf))
        return parts

    def _append_literal(literal: str) -> None:
        if "{" in literal or "}" in literal:
            raise TemplateError(f"Unbalanced braces in template: {template!r}")
        pieces.append(literal)

    pieces: list[str] = []
    unsupported = False
    end = 0
    for token in _TOKEN_RE.finditer(template):
        _append_literal(template[end : token.start()])
        name = token.group("function")
        if name:
            pieces.append(functions[name](_split_args(token.group("args"))))
        else:
            field = token.group("field")
            spec = token.group("spec")
            # One unsupported call blanks the result, so later fields need no
            # value. Functions still run above, for the errors they raise.
            if unsupported or _FUNCTION_CALL_RE.match(field):
                unsupported = True
                end = token.end()
                continue
            value = _field_value(field)
            if spec and _FUNCTION_CALL_RE.match(spec):
                # Preserve simple date literals such as year(%Y), including
                # absent built-in dates. Complex calls are not date formats.
                if (
                    "%" in spec
                    and _DATE_LITERAL_CALL_RE.fullmatch(spec)
                    and (
                        (isinstance(value, str) and is_iso_datetime(value))
                        or (
                            field.strip() in _DATE_FIELDS
                            and (value is None or value == "")
                        )
                    )
                ):
                    pieces.append(_render(value, spec))
                elif field.strip() == "identifiers" and (
                    select := _IDENTIFIER_SELECT_RE.fullmatch(spec)
                ):
                    key = select[1].strip()
                    selected = (
                        value.get(key) if key and isinstance(value, dict) else None
                    )
                    pieces.append(selected if isinstance(selected, str) else "")
                else:
                    unsupported = True
            else:
                pieces.append(_render(value, spec))
        end = token.end()
    _append_literal(template[end:])
    return "" if unsupported else "".join(pieces)
