"""The explicit safe projection for reading evidence (#311).

Calibre's own exports are deliberate parity surfaces:
:meth:`~cquarry.db.CalibreDB.export_annotations_markdown` appends captured
text verbatim, and ``export_note_html`` inlines stored note HTML with
attachments. This module is the separate, explicitly safe profile:

- The captured quote and the authored note never merge, and each keeps its
  own SHA-256 witness, so the literal bytes stay provable even though
  every projection escapes.
- Markdown structure in an excerpt or note -- headings, fences, links,
  wiki/transclusion syntax -- is escaped: an exported literal excerpt that
  looks like a transclusion stays text.
- Stored note HTML is rebuilt from a tag allowlist; event handlers,
  script/style content, and remote resources never survive, links are
  flattened to their text, and ``calres://`` attachments are inlined only
  as bounded ``data:`` URIs. Everything dropped is named in the export's
  coverage.

Nothing here writes to the library or the vault, and the legacy exports
are unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import html
import os
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

from cquarry._db_annotations import _NOTE_RESOURCE_URI
from cquarry.observations import AnnotationObservation, CapturedExcerpt

if TYPE_CHECKING:
    from cquarry.db import CalibreDB

__all__ = [
    "NoteCoverage",
    "SafeNoteExport",
    "escape_markdown_literal",
    "render_safe_markdown",
    "render_safe_note_html",
]

_MAX_TEXT = 20000
_DEFAULT_ATTACHMENT_BYTES = 2 * 1024 * 1024
_DEFAULT_TOTAL_ATTACHMENT_BYTES = 16 * 1024 * 1024

# C0 controls except \n and \t, DEL, and the C1 range: made visible as
# ``\xNN`` text so they can neither act nor hide.
_CONTROLS = {
    codepoint: f"\\x{codepoint:02x}"
    for codepoint in [*range(0x09), *range(0x0B, 0x20)]
    + [0x7F]
    + list(range(0x80, 0xA0))
}

# Constructs that become Markdown structure at a line start.
_LINE_START = {
    "#": "\\#",
    ">": "\\>",
    "|": "\\|",
    "`": "\\`",
    "-": "\\-",
    "+": "\\+",
    "*": "\\*",
    "=": "\\=",
}
# `1.` / `1)` at a line start opens an ordered list.
_ORDERED_LIST = re.compile(r"^(\s*)(\d{1,9})([.)])(\s|$)", re.MULTILINE)
_MD_ESCAPE = {
    "\\": "\\\\",
    "`": "\\`",
    "[": "\\[",
    "]": "\\]",
    "!": "\\!",
    "(": "\\(",
    ")": "\\)",
}


def escape_markdown_literal(text: str) -> str:
    """Escape one untrusted text run so Markdown renders it literally.

    Line-start constructs (ATX headings, quotes, bullet and ordered
    lists, fences, tables, setext underlines), the inline specials
    (backslash, backtick, brackets, bang, parens), wikilink and
    transclusion shapes (they start with ``[`` or ``![`` and are covered
    by the bracket escapes), HTML (``&``, ``<``, ``>`` become entities),
    and control characters all lose their powers; the rendered text is
    the literal characters. Newlines and tabs pass through. Line endings
    are not normalized.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    out = text.translate(_CONTROLS)
    out = out.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    out = "".join(_MD_ESCAPE.get(ch, ch) for ch in out)
    lines = out.split("\n")
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped:
            first = stripped[0]
            if first in _LINE_START and first in line:
                head, body = line[: len(line) - len(stripped)], stripped
                lines[index] = head + _LINE_START[first] + body[1:]
    out = "\n".join(lines)

    def _ordered(match: re.Match[str]) -> str:
        head, number, mark, tail = match.groups()
        return f"{head}{number}\\{mark}{tail}"

    return _ORDERED_LIST.sub(_ordered, out)


def _flat(text: str) -> str:
    """One metadata run: flattened to a single line, then escaped.

    Metadata fields are schema-shaped in the happy path, but they are
    populated from stored rows -- a hostile ``kind`` or ``created`` must
    not carry newlines, fences, or HTML into the journal (#311).
    """
    return escape_markdown_literal(" ".join(str(text).split()))


def _witness_line(excerpt: CapturedExcerpt) -> str:
    return f"    witness: sha256-{excerpt.witness_digest}"


def render_safe_markdown(
    observations: Iterable[AnnotationObservation],
    *,
    heading: str | None = None,
) -> str:
    """Render observations as a safe Markdown reading journal (#311).

    Every quote and every note passes through
    :func:`escape_markdown_literal`; the quote keeps its witness digest
    line so the exact bytes stay checkable. Metadata runs (kind, native
    id, time as known) are flattened and escaped too, so nothing stored
    reaches the journal with structure intact. The Calibre parity export
    is a different, unchanged surface.
    """
    if heading is not None and not isinstance(heading, str):
        raise TypeError("heading must be a string or None")
    lines: list[str] = []
    if heading:
        lines.append(escape_markdown_literal(heading))
    count = 0
    for observation in observations:
        if not isinstance(observation, AnnotationObservation):
            raise TypeError("observations must be AnnotationObservation items")
        count += 1
        created = _flat(observation.created or "time unknown")
        kind = _flat(observation.kind)
        native_id = _flat(observation.identity.native_id)
        lines.append("")
        lines.append(f"### {kind} {native_id} ({created})")
        lines.append(
            f"    scope: {_flat(observation.identity.user or '')}"
            f"/{_flat(observation.identity.user_type or '')}"
        )
        excerpt = observation.excerpt
        if excerpt is not None:
            lines.append("")
            for quote_line in escape_markdown_literal(excerpt.text).split("\n"):
                lines.append(f"> {quote_line}")
            lines.append(_witness_line(excerpt))
        if observation.note is not None:
            lines.append("")
            lines.append("    note:")
            for note_line in escape_markdown_literal(observation.note).split("\n"):
                lines.append(f"    {note_line}")
            lines.append(
                "    note witness: sha256-"
                + hashlib.sha256(observation.note.encode("utf-8")).hexdigest()
            )
    if not count:
        lines.append("(no observations)")
    body = "\n".join(lines).strip("\n")
    return body + "\n" if body else ""


@dataclass(frozen=True)
class NoteCoverage:
    """One named thing the safe note render did not keep verbatim."""

    kind: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """Return the coverage as JSON-compatible data."""
        return asdict(self)


@dataclass(frozen=True)
class SafeNoteExport:
    """An inert HTML rendering of one stored note, with its coverage.

    ``html`` is a fragment built only from allowlisted tags: event
    handlers, script/style content, remote resources, and link targets
    are gone, and ``inline_bytes`` counts the attachment bytes that made
    it in as ``data:`` URIs.
    """

    html: str
    inline_bytes: int
    coverage: tuple[NoteCoverage, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the export as JSON-compatible data."""
        return {
            **asdict(self),
            "coverage": [c.to_dict() for c in self.coverage],
        }


_ALLOW_TAGS = {
    "p",
    "br",
    "em",
    "i",
    "strong",
    "b",
    "u",
    "s",
    "code",
    "pre",
    "blockquote",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "li",
    "span",
    "div",
    "img",
    "table",
    "thead",
    "tbody",
    "tr",
    "td",
    "th",
}
_VOID_TAGS = {"br", "img"}
_DROP_CONTENT_TAGS = {"script", "style", "iframe", "object", "embed", "template"}
# `embed` is a void element: it never gets an end tag, so it must not
# enter the drop-depth counter (the rest of the note would vanish).
_VOID_DROP_TAGS = {"embed"}
_ALLOWED_ATTRS = {
    "img": {"src", "alt"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
    "ol": {"start"},
}
_SAFE_DATA_URI_PREFIX = "data:"


class _SafeNoteParser(HTMLParser):
    def __init__(self, db: CalibreDB, max_one: int, max_total: int) -> None:
        super().__init__(convert_charrefs=True)
        self._db = db
        self._max_one = max_one
        self._max_total = max_total
        self.out: list[str] = []
        self.inline_bytes = 0
        self.coverage: list[NoteCoverage] = []
        self._drop_depth = 0
        self._seen: set[tuple[str, str]] = set()
        self._resolved: dict[str, str | None] = {}

    def _note(self, kind: str, detail: str) -> None:
        entry = (kind, detail)
        if entry not in self._seen:
            self._seen.add(entry)
            self.coverage.append(NoteCoverage(kind, detail))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            if tag not in _VOID_DROP_TAGS:
                self._drop_depth += 1
            self._note("active_content_dropped", f"<{tag}>")
            return
        if self._drop_depth:
            return
        if tag not in _ALLOW_TAGS:
            self._note("unknown_tag_flattened", f"<{tag}> kept as text")
            return
        pieces = []
        if tag == "img":
            pieces = self._img_attrs(attrs)
            if pieces is None:
                # No usable src: no broken-image shell either.
                return
        else:
            for name, value in attrs:
                name = name.lower()
                if name in _ALLOWED_ATTRS.get(tag, ()):  # structural only
                    if value is not None and self._safe_number(name, value):
                        pieces.append(f' {name}="{html.escape(value, quote=True)}"')
                    else:
                        self._note("attribute_dropped", f"{tag}/[{name}]")
                else:
                    self._note("attribute_dropped", f"{tag}/[{name}]")
        self.out.append(f"<{tag}{''.join(pieces)}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            self._note("active_content_dropped", f"<{tag}/>")
            return
        if self._drop_depth:
            return
        if tag not in _ALLOW_TAGS:
            self._note("unknown_tag_flattened", f"<{tag}/> kept as text")
            return
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            self._drop_depth = max(0, self._drop_depth - 1)
            return
        if self._drop_depth:
            return
        if tag in _ALLOW_TAGS and tag not in _VOID_TAGS:
            self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._drop_depth:
            return
        if data:
            self.out.append(html.escape(data, quote=False))

    def handle_pi(self, data: str) -> None:
        self._note("markup_dropped", f"processing instruction {data[:24]!r}")

    def unknown_decl(self, decl: str) -> None:
        self._note("markup_dropped", "unknown declaration")

    def handle_comment(self, data: str) -> None:
        self._note("markup_dropped", "comment")

    def handle_decl(self, decl: str) -> None:
        self._note("markup_dropped", f"declaration {decl[:24]!r}")

    def _safe_number(self, name: str, value: str) -> bool:
        return value.isdigit() or (name == "start" and value.lstrip("-").isdigit())

    def _img_attrs(self, attrs: list[tuple[str, str | None]]) -> list[str] | None:
        pieces: list[str] = []
        src_ok = False
        has_src = False
        for name, value in attrs:
            name = name.lower()
            if name == "alt" and value is not None:
                pieces.append(f' alt="{html.escape(value, quote=True)}"')
            elif name == "src" and value is not None:
                has_src = True
                src = self._safe_src(value)
                if src:
                    src_ok = True
                    pieces.append(f' src="{src}"')
            else:
                self._note("attribute_dropped", f"img/[{name}]")
        if has_src and not src_ok:
            return None
        return pieces

    def _safe_src(self, uri: str) -> str | None:
        if uri.startswith(_SAFE_DATA_URI_PREFIX):
            # Pre-inlined by the author: inert in an img context, but it
            # still counts against the byte budget (issue #311).
            if (
                len(uri) > self._max_one
                or self.inline_bytes + len(uri) > self._max_total
            ):
                self._note("attachment_oversize", f"data uri ({len(uri)} chars)")
                return None
            self.inline_bytes += len(uri)
            return html.escape(uri, quote=True)
        if uri.lower().startswith(("http://", "https://", "ftp://", "//")):
            self._note("remote_resource_dropped", uri[:80])
            return None
        # The db's own validator is the contract (it raises ValueError on
        # malformed identifiers, exactly like the parity exporter). The
        # cache keys on the placement-stripped URI: one resource, one
        # charge (#311 dedup attachments).
        key = uri.split("?", 1)[0]
        cached = self._resolved.get(key)
        if cached is not None:
            return cached
        if key in self._resolved:
            return None  # resolved before, and dropped then
        try:
            path = self._db.get_note_resource_path(uri)
        except ValueError:
            self._resolved[key] = None
            self._note("attachment_malformed", uri[:80])
            return None
        if path is None:
            self._resolved[key] = None
            self._note("attachment_missing", uri[:80])
            return None
        match = _NOTE_RESOURCE_URI.fullmatch(uri.split("?", 1)[0])
        if match is not None:
            algorithm, digest = match.groups()
        else:
            # A bare-hash attribute the db accepted: parse the resolved
            # file name instead of guessing at the URI.
            basename = os.path.basename(path)
            algorithm, _, digest = basename.partition("-")
        try:
            with open(path, "rb") as stream:
                payload = stream.read(self._max_one + 1)
        except OSError:
            self._note("attachment_unreadable", uri[:80])
            return None
        if len(payload) > self._max_one:
            self._resolved[key] = None
            self._note("attachment_oversize", f"{uri[:60]} ({self._max_one} cap)")
            return None
        if self.inline_bytes + len(payload) > self._max_total:
            self._note("total_budget_exceeded", f"{self.inline_bytes} inline so far")
            return None
        _filename, mime = self._db._note_resource_metadata(path, algorithm, digest)
        self.inline_bytes += len(payload)
        encoded = base64.b64encode(payload).decode("ascii")
        resolved = html.escape(f"data:{mime};base64,{encoded}", quote=True)
        self._resolved[key] = resolved
        return resolved


def render_safe_note_html(
    db: CalibreDB,
    colname: str,
    item_id: int,
    *,
    max_attachment_bytes: int = _DEFAULT_ATTACHMENT_BYTES,
    max_total_attachment_bytes: int = _DEFAULT_TOTAL_ATTACHMENT_BYTES,
) -> SafeNoteExport | None:
    """Render one stored note as inert HTML with bounded attachments (#311).

    The safe companion to ``export_note_html``: the stored doc is rebuilt
    from the tag allowlist, so nothing in it can activate. ``calres://``
    images inline as ``data:`` URIs only within the byte caps; a missing,
    malformed, oversize, or remote resource is dropped and named in the
    coverage. Returns None when the note is absent, mirroring the parity
    exporter. The parity exporter itself is unchanged.
    """
    notes = db.get_entity_notes(item=int(item_id), colname=str(colname))
    if not notes:
        return None
    doc = str(notes[0].get("doc") or "")
    parser = _SafeNoteParser(db, max_attachment_bytes, max_total_attachment_bytes)
    parser.feed(doc)
    parser.close()
    return SafeNoteExport(
        html="".join(parser.out),
        inline_bytes=parser.inline_bytes,
        coverage=tuple(parser.coverage),
    )
