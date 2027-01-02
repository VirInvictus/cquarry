"""Pure-stdlib EPUB CFI reading-order sort keys and annotation Markdown/text
rendering (issue #35).

Ports upstream Calibre's CFI parser/sort key
(``calibre/ebooks/epub/cfi/parse.py``) and chapter-grouped annotation
exporter (``calibre/db/annotations.py``) using only Python's standard
library (``re``, ``datetime``, ``urllib.parse``) so consumers can sort
``get_annotations()`` rows in reading order and export highlights/bookmarks
to Markdown or plain text without Calibre installed.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Self
from urllib.parse import quote

__all__ = [
    "NO_CFI",
    "NO_CFI_SORT_KEY",
    "CFISortKey",
    "ChapterGroup",
    "ParsedCFI",
    "annotation_sort_key",
    "annotations_to_markdown",
    "bookmark_sort_key",
    "build_cfi_range",
    "cfi_sort_key",
    "collapse_cfi",
    "format_annotation_timestamp",
    "highlight_sort_key",
    "parse_cfi",
    "render_bookmark_as_text",
    "render_highlight_as_text",
    "sort_annotations",
    "validate_annotation_collection",
]

_COLLECTION_TYPE = "calibre_annotation_collection"
_ANNOTATION_ID_FIELDS = {"bookmark": "title", "highlight": "uuid"}
_ANNOTATION_TEXT_FIELDS = {
    "bookmark": ("pos", "pos_type"),
    "highlight": ("highlighted_text", "notes", "start_cfi", "end_cfi", "spine_name"),
}


def _annotation_datetime(raw: str) -> datetime:
    stamp = datetime.fromisoformat(raw)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(UTC)


def _clean_annotation(raw: object, *, allow_removed: bool = False) -> dict[str, Any]:
    if (
        not isinstance(raw, dict)
        or (raw.get("removed") and not allow_removed)
        or raw.get("type") not in ("bookmark", "highlight")
    ):
        raise ValueError("Expected a live bookmark or highlight")
    kind = raw["type"]
    identity = _ANNOTATION_ID_FIELDS[kind]
    if not isinstance(raw.get(identity), str) or not raw[identity]:
        raise ValueError(f"Missing annotation {identity}")
    if not isinstance(raw.get("timestamp"), str):
        raise TypeError("Expected an annotation timestamp string")
    stamp = _annotation_datetime(raw["timestamp"])
    clean = {
        "type": kind,
        identity: raw[identity],
        "timestamp": stamp.isoformat(
            timespec="microseconds" if stamp.microsecond % 1000 else "milliseconds"
        ).replace("+00:00", "Z"),
    }
    if raw.get("removed"):
        clean["removed"] = True
        return clean
    for key in _ANNOTATION_TEXT_FIELDS[kind]:
        value = raw.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f"Invalid annotation field: {key}")
            clean[key] = value
    if kind == "highlight":
        spine = raw.get("spine_index")
        if spine is not None:
            if type(spine) is not int or spine < 0:
                raise ValueError("Invalid spine index")
            clean["spine_index"] = spine
        style = raw.get("style")
        if style is not None:
            if not isinstance(style, dict) or any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in style.items()
            ):
                raise ValueError("Invalid annotation style")
            clean["style"] = dict(style)
        chapters = raw.get("toc_family_titles")
        if chapters is not None:
            if not isinstance(chapters, list) or any(
                not isinstance(title, str) for title in chapters
            ):
                raise ValueError("Invalid annotation chapter titles")
            clean["toc_family_titles"] = list(chapters)
    return clean


def validate_annotation_collection(
    data: object, fmt: str
) -> tuple[list[dict[str, Any]], int]:
    """Return validated annotations for one format and the count skipped.

    A Calibre v1 import collection describes a single source book and
    supplies annotations from at most one user for the selected format.
    Source book IDs and user names never select the destination.
    """
    if (
        not isinstance(data, dict)
        or data.get("type") != _COLLECTION_TYPE
        or type(data.get("version")) is not int
        or data["version"] != 1
        or not isinstance(data.get("annotations"), list)
    ):
        raise ValueError("Expected a Calibre v1 annotation collection")
    result = []
    users = set()
    book_ids = set()
    skipped = 0
    for position, raw in enumerate(data["annotations"], 1):
        try:
            annotation = _clean_annotation(raw)
            book_id = raw.get("book_id")
            if type(book_id) is not int or book_id <= 0:
                raise ValueError("Missing or invalid source book ID")
            book_ids.add(book_id)
            if len(book_ids) > 1:
                raise ValueError("The collection contains more than one source book")
            source_format = raw.get("format")
            if not isinstance(source_format, str) or not source_format:
                raise ValueError("Missing or invalid annotation format")
            user_type, user = raw.get("user_type"), raw.get("user")
            if (user_type, user) != (None, None) and (
                user_type not in ("local", "web")
                or not isinstance(user, str)
                or not user
            ):
                raise ValueError("Invalid annotation user")
            if source_format.upper() != fmt.upper():
                skipped += 1
                continue
            if user_type is not None:
                users.add((user_type, user))
            result.append(annotation)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError(f"Invalid annotation {position}: {error}") from error
    if len(users) > 1:
        raise ValueError("The collection contains annotations from multiple users")
    return result, skipped


type CFISortKey = tuple[tuple[int, ...], tuple[float, tuple[float, ...], int]]

# Unescaped CFI character class: XML/EPUB allowed characters minus the CFI
# syntax specials `[](),;=^` (mirrors upstream cfi/parse.py's regex subtraction
# without the third-party `regex` module).
_SPECIAL = r"\[\](),;=^"
_UNESCAPED_CHAR = rf"[^\x00-\x08\x0b\x0c\x0e-\x1f{_SPECIAL}\ud800-\udfff\ufffe\uffff]"
_UNESCAPED_NO_SPACE = (
    rf"[^\x00-\x08\x0b\x0c\x0e-\x20{_SPECIAL}\ud800-\udfff\ufffe\uffff]"
)
# Calibre historically escaped hyphens too, so keep recognizing `^-`.
_ESCAPED_CHAR = rf"\^[{_SPECIAL}-]"
_CHARS = rf"(?:{_UNESCAPED_CHAR}|{_ESCAPED_CHAR})+"
_CHARS_NO_SPACE = rf"(?:{_UNESCAPED_NO_SPACE}|{_ESCAPED_CHAR})+"

_INTEGER = r"(?:[1-9][0-9]*|0)"
_FRAC = r"\.[0-9]+"
_NUMBER = rf"(?:[1-9][0-9]*(?:{_FRAC})?|0{_FRAC}|0)"

_STEP_RE = re.compile(rf"/({_INTEGER})")
_ID_ASSERTION_RE = re.compile(rf"\[({_CHARS})\]")
_TEXT_OFFSET_RE = re.compile(rf":({_INTEGER})")
_TEMPORAL_OFFSET_RE = re.compile(rf"~({_NUMBER})")
_SPATIAL_OFFSET_RE = re.compile(rf"@({_NUMBER}):({_NUMBER})")
_ST_OFFSET_RE = re.compile(rf"~({_NUMBER})@({_NUMBER}):({_NUMBER})")
_TA1_RE = re.compile(rf"({_CHARS})(?:,({_CHARS}))?")
_TA2_RE = re.compile(rf",({_CHARS})")
_PARAM_RE = re.compile(rf";({_CHARS_NO_SPACE})=((?:{_CHARS},?)+)")
_CSV_ITEM_RE = re.compile(rf"({_CHARS}),?")
_UNESCAPE_RE = re.compile(rf"\^([{_SPECIAL}-])")

_EMPTY_SORT_KEY: CFISortKey = ((), (0.0, (0.0, 0.0), 0))


# The standalone parser implements EPUB CFI 1.1. The Calibre sort parser
# below remains tolerant of legacy spellings and partial paths.
_CFI_ESCAPE = rf"\^[{_SPECIAL}]"
_CFI_VALUE = rf"(?:{_UNESCAPED_CHAR}|{_CFI_ESCAPE})+"
_CFI_NAME = rf"(?:{_UNESCAPED_NO_SPACE}|{_CFI_ESCAPE})+"
_CFI_ASSERTION_TEXT = re.compile(rf"(?:{_CFI_VALUE}(?:,{_CFI_VALUE})?|,{_CFI_VALUE})")
_CFI_PARAMETER = re.compile(rf";({_CFI_NAME})=({_CFI_VALUE}(?:,{_CFI_VALUE})*)")
_CFI_NUMBER = rf"{_INTEGER}(?:\.[0-9]*[1-9])?"
_CFI_MEDIA = re.compile(
    rf"(?:~(?P<time>{_CFI_NUMBER}))?(?:@(?P<x>{_CFI_NUMBER}):(?P<y>{_CFI_NUMBER}))?"
)


@dataclass(frozen=True)
class ParsedCFI:
    """A point path or the common path and relative endpoints of a range."""

    path: str
    start: str | None = None
    end: str | None = None

    def __str__(self) -> str:
        if self.start is None:
            return f"epubcfi({self.path})"
        return f"epubcfi({self.path},{self.start},{self.end})"


@dataclass(frozen=True)
class _CFISegment:
    text: str
    order: tuple[int | Decimal, ...]
    side_bias: bool = False


def _cfi_assertion(raw: str, at: int) -> tuple[int, bool]:
    if raw[at : at + 1] != "[":
        return at, False
    begin = at + 1
    at = begin
    text = _CFI_ASSERTION_TEXT.match(raw, at)
    if text is not None:
        at = text.end()
    side_bias = False
    while (parameter := _CFI_PARAMETER.match(raw, at)) is not None:
        name, value = parameter.groups()
        if name == "s":
            if side_bias or value not in ("a", "b"):
                raise ValueError("Invalid EPUB CFI side bias")
            side_bias = True
        at = parameter.end()
    if at == begin or raw[at : at + 1] != "]":
        raise ValueError("Invalid EPUB CFI assertion")
    return at + 1, side_bias


def _cfi_path(raw: str, at: int) -> tuple[list[_CFISegment], int]:
    result: list[_CFISegment] = []
    while at < len(raw) and raw[at] != ",":
        begin = at
        marker = raw[at]
        if marker == "!":
            if raw[at + 1 : at + 2] not in ("/", ":", "~", "@"):
                raise ValueError("Invalid EPUB CFI indirection")
            result.append(_CFISegment("!", (3,)))
            at += 1
            continue
        if marker == "/" and (step := _STEP_RE.match(raw, at)):
            at, side_bias = _cfi_assertion(raw, step.end())
            result.append(_CFISegment(raw[begin:at], (1, Decimal(step[1])), side_bias))
            continue
        if marker == ":" and (offset := _TEXT_OFFSET_RE.match(raw, at)):
            at, side_bias = _cfi_assertion(raw, offset.end())
            result.append(
                _CFISegment(raw[begin:at], (0, Decimal(offset[1])), side_bias)
            )
            break
        if (
            marker in ("~", "@")
            and (media := _CFI_MEDIA.match(raw, at))
            and media.end() > at
        ):
            time, x, y = (
                Decimal(value) if value is not None else Decimal(-1)
                for value in media.groups()
            )
            at, side_bias = _cfi_assertion(raw, media.end())
            if x > 100 or y > 100 or (x >= 0 and side_bias):
                raise ValueError("Invalid EPUB CFI spatial offset")
            result.append(_CFISegment(raw[begin:at], (2, time, y, x), side_bias))
            break
        raise ValueError("Invalid EPUB CFI path")
    return result, at


def _validate_cfi_range(
    parent: list[_CFISegment], start: list[_CFISegment], end: list[_CFISegment]
) -> None:
    if not parent or not parent[-1].text.startswith("/") or not end:
        raise ValueError(
            "An EPUB CFI range needs a shared parent step and an end subpath"
        )
    if any(part.side_bias for path in (parent, start, end) for part in path):
        raise ValueError("An EPUB CFI range cannot include side bias")
    if tuple(part.order for part in start) > tuple(part.order for part in end):
        raise ValueError("An EPUB CFI range end precedes its start")


def _parse_cfi(cfi: str) -> tuple[ParsedCFI, list[_CFISegment]]:
    if not isinstance(cfi, str):
        raise TypeError("Expected an EPUB CFI string")
    if not cfi.startswith("epubcfi(/") or not cfi.endswith(")"):
        raise ValueError("Expected a complete epubcfi(...) fragment")
    body = cfi[len("epubcfi(") : -1]
    parent, sep = _cfi_path(body, 0)
    if sep == len(body):
        return ParsedCFI(body), parent
    if body[sep] != ",":
        raise ValueError("Trailing text in EPUB CFI point")
    start, second = _cfi_path(body, sep + 1)
    if body[second : second + 1] != ",":
        raise ValueError("An EPUB CFI range needs two endpoint subpaths")
    end, last = _cfi_path(body, second + 1)
    if last != len(body):
        raise ValueError("Trailing text in EPUB CFI range")
    _validate_cfi_range(parent, start, end)
    return ParsedCFI(body[:sep], body[sep + 1 : second], body[second + 1 :]), parent


def parse_cfi(cfi: str) -> ParsedCFI:
    """Validate a complete EPUB CFI point or range without opening the book."""
    return _parse_cfi(cfi)[0]


def collapse_cfi(cfi: str, *, to_end: bool = False) -> str:
    """Return a point fragment at the selected endpoint of a CFI range."""
    parsed = parse_cfi(cfi)
    endpoint = parsed.end if to_end else parsed.start
    return f"epubcfi({parsed.path}{endpoint if endpoint is not None else ''})"


def build_cfi_range(start_cfi: str, end_cfi: str) -> str:
    """Factor two ordered point CFIs into a range with a shared parent path."""
    start_point, start = _parse_cfi(start_cfi)
    end_point, end = _parse_cfi(end_cfi)
    if start_point.start is not None or end_point.start is not None:
        raise ValueError("EPUB CFI range construction requires two point fragments")
    shared = 0
    for index, (first, last) in enumerate(zip(start, end), 1):
        if first.text != last.text:
            break
        if first.text.startswith("/") and index < len(end):
            shared = index
    parent, start, end = start[:shared], start[shared:], end[shared:]
    _validate_cfi_range(parent, start, end)
    path, first, last = (
        "".join(part.text for part in parts) for parts in (parent, start, end)
    )
    return str(ParsedCFI(path, first, last))


def _unescape(text: str) -> str:
    return _UNESCAPE_RE.sub(r"\1", text)


def _match(pat: re.Pattern[str], raw: str) -> tuple[re.Match[str] | None, str]:
    m = pat.match(raw)
    if m is not None:
        raw = raw[m.end() :]
    return m, raw


def _parse_text_assertion(raw: str, step: dict[str, Any]) -> str:
    orig = raw
    if not raw.startswith("["):
        return orig
    raw = raw[1:]
    ta: dict[str, Any] = {}
    m, raw = _match(_TA1_RE, raw)
    if m is not None:
        before, after = m.groups()
        ta["before"] = _unescape(before)
        if after is not None:
            ta["after"] = _unescape(after)
    else:
        m, raw = _match(_TA2_RE, raw)
        if m is not None:
            ta["after"] = _unescape(m.group(1))

    params: dict[str, tuple[str, ...]] = {}
    while True:
        pm, raw = _match(_PARAM_RE, raw)
        if pm is None:
            break
        pname = pm.group(1)
        pval = pm.group(2)
        params[pname] = tuple(
            _unescape(c.group(1)) for c in _CSV_ITEM_RE.finditer(pval)
        )
    if params:
        ta["params"] = params

    if not raw.startswith("]"):
        return orig
    if ta:
        step["text_assertion"] = ta
    return raw[1:]


def _parse_offset(raw: str, step: dict[str, Any]) -> str | None:
    m, raw = _match(_TEXT_OFFSET_RE, raw)
    if m is not None:
        step["text_offset"] = int(m.group(1))
        return _parse_text_assertion(raw, step)
    m, raw = _match(_ST_OFFSET_RE, raw)
    if m is not None:
        t, x, y = m.groups()
        step["temporal_offset"] = float(t)
        step["spatial_offset"] = (float(x), float(y))
        return raw
    m, raw = _match(_TEMPORAL_OFFSET_RE, raw)
    if m is not None:
        step["temporal_offset"] = float(m.group(1))
        return raw
    m, raw = _match(_SPATIAL_OFFSET_RE, raw)
    if m is not None:
        x, y = m.groups()
        step["spatial_offset"] = (float(x), float(y))
        return raw
    return None


def _parse_path_into(raw: str, out: dict[str, Any]) -> str:
    while True:
        m, raw = _match(_STEP_RE, raw)
        if m is None:
            return raw
        step: dict[str, Any] = {"num": int(m.group(1))}
        out["steps"].append(step)
        m, raw = _match(_ID_ASSERTION_RE, raw)
        if m is not None:
            step["id"] = _unescape(m.group(1))
        if raw.startswith("!"):
            redirect: dict[str, Any] = {"steps": []}
            out["redirect"] = redirect
            return _parse_path_into(raw[1:], redirect)
        remaining = _parse_offset(raw, step)
        if remaining is not None:
            return remaining


def _parse_path(raw: str) -> tuple[dict[str, Any], str]:
    path: dict[str, Any] = {"steps": []}
    raw = _parse_path_into(raw, path)
    if not path["steps"]:
        return {}, raw
    return path, raw


def _parse_epubcfi(
    raw: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
    null: tuple[dict[str, Any], dict[str, Any], dict[str, Any], str] = ({}, {}, {}, raw)
    if not raw or not raw.startswith("epubcfi("):
        return null
    raw = raw[len("epubcfi(") :]
    parent_cfi, raw = _parse_path(raw)
    if not parent_cfi:
        return null
    start_cfi: dict[str, Any] = {}
    end_cfi: dict[str, Any] = {}
    if raw.startswith(","):
        start_cfi, raw = _parse_path(raw[1:])
        if raw.startswith(","):
            end_cfi, raw = _parse_path(raw[1:])
        if not start_cfi or not end_cfi:
            return null
    if not raw.startswith(")"):
        return null
    return parent_cfi, start_cfi, end_cfi, raw[1:]


def _collect_steps(pcfi: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    steps: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = pcfi
    while cur:
        steps.extend(cur.get("steps", ()))
        cur = cur.get("redirect")
    return tuple(steps)


def cfi_sort_key(cfi: str, only_path: bool = True) -> CFISortKey:
    """Compute upstream Calibre's ``CFISortKey`` for one EPUB CFI string.

    ``only_path=True`` parses a path component such as ``/4/2/1:12``;
    ``only_path=False`` parses a full ``epubcfi(...)`` wrapper. Returns
    ``(step_nums, (temporal_offset, reversed(spatial_offset), text_offset))``.
    Malformed or empty CFIs degrade quietly to ``((), (0.0, (0.0, 0.0), 0))``.
    """
    if not isinstance(cfi, str) or not cfi:
        return _EMPTY_SORT_KEY
    try:
        if only_path:
            steps = _collect_steps(_parse_path(cfi)[0])
        else:
            parent, start = _parse_epubcfi(cfi)[:2]
            if not parent:
                # Strict ranges may have local endpoints without a leading step.
                # Collapse them to a point while keeping the legacy sort semantics.
                parent, start = _parse_epubcfi(collapse_cfi(cfi))[:2]
            steps = _collect_steps(parent) + _collect_steps(start)
    except Exception:
        return _EMPTY_SORT_KEY
    if not steps:
        return _EMPTY_SORT_KEY
    step_nums = tuple(int(s.get("num", 0)) for s in steps)
    last = steps[-1] if steps else {}
    spatial = last.get("spatial_offset", (0.0, 0.0))
    offsets: tuple[float, tuple[float, ...], int] = (
        float(last.get("temporal_offset", 0.0)),
        tuple(reversed(spatial)),
        int(last.get("text_offset", 0)),
    )
    return step_nums, offsets


NO_CFI = "/99999999"
NO_CFI_SORT_KEY: CFISortKey = cfi_sort_key(NO_CFI)


def _unwrap_annot(annot: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Accept either a raw Calibre annot_data dict or a get_annotations() row."""
    raw_data = annot.get("annot_data")
    if isinstance(raw_data, dict):
        atype = str(
            annot.get("annot_type")
            or raw_data.get("type")
            or annot.get("kind")
            or "highlight"
        )
        return atype, raw_data
    atype = str(
        annot.get("type") or annot.get("annot_type") or annot.get("kind") or "highlight"
    )
    return atype, annot


def _placed(key: CFISortKey) -> CFISortKey:
    """Sort an unparseable CFI last instead of before chapter 0 (issue #332)."""
    return NO_CFI_SORT_KEY if key == _EMPTY_SORT_KEY else key


def _spine_index(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        index = int(value)
    except TypeError, ValueError, OverflowError:
        return None
    return index if index >= 0 else None


def bookmark_sort_key(bookmark: dict[str, Any]) -> CFISortKey:
    """Reading-order sort key for a bookmark (raw annot_data or DB row)."""
    _atype, data = _unwrap_annot(bookmark)
    if data.get("pos_type") == "epubcfi":
        pos = data.get("pos")
        if isinstance(pos, str) and pos:
            return _placed(cfi_sort_key(pos, only_path=False))
    return NO_CFI_SORT_KEY


def highlight_sort_key(highlight: dict[str, Any]) -> CFISortKey:
    """Reading-order sort key for a highlight (raw annot_data or DB row)."""
    _atype, data = _unwrap_annot(highlight)
    cfi = data.get("start_cfi")
    if isinstance(cfi, str) and cfi:
        if cfi.startswith("epubcfi("):
            return _placed(cfi_sort_key(cfi, only_path=False))
        if data.get("spine_index") is None:
            return _placed(cfi_sort_key(NO_CFI + cfi, only_path=True))
        index = _spine_index(data["spine_index"])
        if index is not None:
            return _placed(cfi_sort_key(f"/{index}{cfi}", only_path=True))
    return NO_CFI_SORT_KEY


def annotation_sort_key(annot: dict[str, Any]) -> CFISortKey:
    """Reading-order sort key dispatching on bookmark vs highlight."""
    atype, _data = _unwrap_annot(annot)
    if atype == "bookmark":
        return bookmark_sort_key(annot)
    if atype == "highlight":
        return highlight_sort_key(annot)
    return NO_CFI_SORT_KEY


def sort_annotations(annots: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a new list of annotations sorted in EPUB CFI reading order."""
    return sorted(annots, key=annotation_sort_key)


def format_annotation_timestamp(ts: str, *, local: bool = False) -> str:
    """Format an annotation's ISO-8601 timestamp as ``YYYY-MM-DD HH:MM``.

    Defaults to UTC for deterministic cross-environment output; pass
    ``local=True`` to convert to the system's local timezone like Calibre's
    GUI renderer. Invalid strings pass through unchanged.
    """
    if not isinstance(ts, str) or not ts.strip():
        return "" if ts is None else str(ts)
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    dt = dt.astimezone() if local else dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%d %H:%M")


def _highlight_link_cfi(cfi: str, spine: Any) -> str | None:
    if cfi.startswith("epubcfi(") and cfi.endswith(")"):
        return cfi
    index = _spine_index(spine)
    return None if index is None else f"epubcfi(/{(index + 1) * 2}{cfi})"


def render_highlight_as_text(
    hl: dict[str, Any],
    lines: list[str],
    render_timestamp: Callable[[str], str] = format_annotation_timestamp,
    *,
    as_markdown: bool = False,
    link_prefix: str | None = None,
) -> None:
    """Append one highlight in upstream ``render_highlight_as_text`` format."""
    _atype, data = _unwrap_annot(hl)
    lines.append(str(data.get("highlighted_text") or ""))
    date = render_timestamp(str(data.get("timestamp") or ""))
    if as_markdown and link_prefix:
        cfi = data.get("start_cfi")
        if isinstance(cfi, str) and cfi:
            target = _highlight_link_cfi(cfi, data.get("spine_index"))
            if target is not None:
                link = (link_prefix + quote(target)).replace(")", "%29")
                date = f"[{date}]({link})"
    if as_markdown:
        date = f"*{date}*"
    lines.append(date)
    notes = data.get("notes")
    if notes:
        lines.append("")
        lines.append(str(notes))
    lines.append("")
    lines.append("-" * 20 if as_markdown else "───")
    lines.append("")


def render_bookmark_as_text(
    bookmark: dict[str, Any],
    lines: list[str],
    render_timestamp: Callable[[str], str] = format_annotation_timestamp,
    *,
    as_markdown: bool = False,
    link_prefix: str | None = None,
) -> None:
    """Append one bookmark in upstream ``render_bookmark_as_text`` format."""
    _atype, data = _unwrap_annot(bookmark)
    lines.append(str(data.get("title") or ""))
    date = render_timestamp(str(data.get("timestamp") or ""))
    if (
        as_markdown
        and link_prefix
        and data.get("pos_type") == "epubcfi"
        and data.get("pos")
    ):
        link = (link_prefix + quote(str(data["pos"]))).replace(")", "%29")
        date = f"[{date}]({link})"
    lines.append(date)
    lines.append("")
    lines.append("-" * 20 if as_markdown else "───")
    lines.append("")


class ChapterGroup:
    """Group annotations by their ``toc_family_titles`` chapter tree for export.

    Mirrors upstream ``calibre.db.annotations.ChapterGroup``. Accepts either
    raw Calibre ``annot_data`` dicts or :meth:`CalibreDB.get_annotations` rows.
    """

    def __init__(self, title: str = "", level: int = 0) -> None:
        self.title = title
        self.subgroups: dict[str, Self] = {}
        self.annotations: list[dict[str, Any]] = []
        self.level = level

    def render_timestamp(self, ts: str) -> str:
        return format_annotation_timestamp(ts)

    def add_annot(self, annot: dict[str, Any]) -> None:
        atype, data = _unwrap_annot(annot)
        titles = data.get("toc_family_titles")
        if not titles or not isinstance(titles, (list, tuple)):
            titles = ("Unknown chapter",)
        node: ChapterGroup = self
        for title in titles:
            node = node.group_for_title(str(title))
        entry = dict(data)
        entry.setdefault("type", atype)
        node.annotations.append(entry)

    def group_for_title(self, title: str) -> Self:
        ans = self.subgroups.get(title)
        if ans is None:
            ans = self.__class__(title, self.level + 1)
            self.subgroups[title] = ans
        return ans

    def render_as_text(
        self,
        lines: list[str],
        as_markdown: bool = True,
        link_prefix: str | None = None,
    ) -> None:
        if self.title:
            lines.append("#" * self.level + " " + self.title)
            lines.append("")
        for annot in self.annotations:
            atype = annot.get("type", "highlight")
            if atype == "bookmark":
                render_bookmark_as_text(
                    annot,
                    lines,
                    self.render_timestamp,
                    as_markdown=as_markdown,
                    link_prefix=link_prefix,
                )
            else:
                render_highlight_as_text(
                    annot,
                    lines,
                    self.render_timestamp,
                    as_markdown=as_markdown,
                    link_prefix=link_prefix,
                )
        for sg in self.subgroups.values():
            sg.render_as_text(lines, as_markdown=as_markdown, link_prefix=link_prefix)


def annotations_to_markdown(
    annots: Iterable[dict[str, Any]],
    *,
    as_markdown: bool = True,
    link_prefix: str | None = None,
    sort_by_cfi: bool = True,
    include_removed: bool = False,
) -> str:
    """Render annotations into chapter-grouped Markdown (or plain text).

    Skips removed tombstones unless ``include_removed=True`` and sorts in
    EPUB CFI reading order unless ``sort_by_cfi=False``.
    """
    items: list[dict[str, Any]] = []
    for raw in annots:
        _atype, data = _unwrap_annot(raw)
        if data.get("removed") and not include_removed:
            continue
        items.append(raw)
    if sort_by_cfi:
        items.sort(key=annotation_sort_key)
    root = ChapterGroup()
    for item in items:
        root.add_annot(item)
    lines: list[str] = []
    root.render_as_text(lines, as_markdown=as_markdown, link_prefix=link_prefix)
    return "\n".join(lines)
