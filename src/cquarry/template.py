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
- ``{#col}`` -- custom column shorthand, same as ``{#col}`` by label.
- Functions: ``ifempty(a, b)``, ``strcat(a, b, ...)``,
  ``list_union(a, b, sep)``, ``switch(a, b, c, ...)`` (pairs; an odd tail
  is the else-value).
- Everything else in a template is literal text.

Multi-valued fields (authors, tags, formats, languages) render
comma-joined. Unknown fields render as the empty string (upstream's
behavior for missing columns). This is deliberately NOT the full GPM
runtime: no Python expressions, no prefixed functions, no nested braces
beyond one level -- the §7 writer boundary stays exactly where it was.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

__all__ = ["TemplateError", "evaluate_template"]


class TemplateError(ValueError):
    """Raised for a template this evaluator cannot parse (unbalanced
    braces). Malformed templates never crash a read."""


_FIELD_RE = re.compile(r"\{([^{}:]+)(?::([^{}]*))?\}")
_FUNC_RE = re.compile(r"\{(ifempty|strcat|list_union|switch)\(([^()]*)\)\}")

_LIST_FIELDS = ("authors", "tags", "formats", "languages")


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
    result = template

    def _field_value(name: str) -> Any:
        name = name.strip()
        if name.startswith("#"):
            return custom.get(name)
        return row.get(name)

    def _render(value: Any, spec: str | None) -> str:
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            parts = [str(v) for v in value if v is not None]
            rendered = ", ".join(parts)
        elif isinstance(value, bool):
            rendered = "1" if value else "0"
        elif spec:
            try:
                rendered = format(value, spec)
            except ValueError, TypeError:
                rendered = str(value)
        else:
            rendered = str(value)
        return rendered

    # Functions first (their arguments are field names or literals).
    def _arg(text: str) -> str:
        text = text.strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
            return text[1:-1]
        return _render(_field_value(text), None)

    def _fn_ifempty(args: list[str]) -> str:
        rendered = _arg(args[0])
        return rendered if rendered else _arg(args[1])

    def _fn_strcat(args: list[str]) -> str:
        return "".join(_arg(a) for a in args)

    def _fn_list_union(args: list[str]) -> str:
        sep = _arg(args[-1]) if len(args) >= 3 else ", "
        items: list[str] = []
        for a in args[:-1]:
            value = _field_value(a.strip())
            if isinstance(value, (list, tuple)):
                items.extend(str(v) for v in value if v is not None)
            elif value is not None:
                items.append(str(value))
        seen: set[str] = set()
        unique = [x for x in items if not (x in seen or seen.add(x))]
        return sep.join(unique)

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

    def _substitute_function(m: re.Match) -> str:
        name, arg_text = m.group(1), m.group(2)
        args = _split_args(arg_text)
        return functions[name](args)

    result = _FUNC_RE.sub(_substitute_function, result)
    result = _FIELD_RE.sub(
        lambda m: _render(_field_value(m.group(1)), m.group(2)), result
    )
    if "{" in result or "}" in result:
        raise TemplateError(f"Unbalanced braces in template: {template!r}")
    return result
