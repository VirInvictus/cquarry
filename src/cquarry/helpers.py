__all__ = [
    "CALIBRE_RATING_SCALE",
    "DEFAULT_DB_PATHS",
    "DEFAULT_HIERARCHY_SEPARATOR",
    "HIERARCHY_SEPARATORS",
    "IDENTIFIER_LINKS",
    "PER_LANGUAGE_TITLE_SORT_ARTICLES",
    "SENTINEL_DATE_PREFIXES",
    "author_sort_key",
    "author_to_author_sort",
    "construct_book_path",
    "db_uri_ro",
    "detect_series_gap_runs",
    "detect_series_gaps",
    "find_db",
    "format_stars",
    "get_db_path",
    "get_image_size",
    "get_jpeg_size",
    "get_png_size",
    "get_title_sort_pat",
    "hierarchy_components",
    "hierarchy_separators_from_pref",
    "identifier_link",
    "is_safe_book_path",
    "is_safe_file_name",
    "isbn_check_digit_is_valid",
    "isbn_normalize",
    "koreader_partial_md5",
    "normalize_author_display",
    "normalize_rating",
    "safe_data_relpath",
    "set_db_path",
    "sniff_image_format",
    "strip_html",
    "tag_rollup",
    "tags_to_tree",
    "title_sort",
    "to_isbn13",
    "unpipe_author",
]

import contextlib
import functools
import hashlib
import json
import math
import ntpath
import os
import re
import shutil
import struct
import sys
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

from cquarry.config import (
    CALIBRE_RATING_SCALE,
    DEFAULT_DB_PATHS,
    get_db_path,
    set_db_path,
)


def read_preferences_map(conn) -> dict[str, Any]:
    """Decode Calibre's ``preferences`` table into one ``{key: value}`` map.

    Each ``val`` JSON-decodes when it can and degrades to the raw string
    when it cannot, so a corrupt row never crashes a read (issue #259:
    three write modules carried byte-identical copies of this loop).
    """
    values: dict[str, Any] = {}
    for key, raw in conn.execute("SELECT key, val FROM preferences"):
        try:
            values[key] = json.loads(raw)
        except ValueError, TypeError:
            values[key] = raw
    return values


# The undefined-date sentinel pair every Calibre library carries for
# books without a date (the 1.01 ancestor precedes Calibre's own 0101
# form; both compare before every real date).
SENTINEL_DATE_PREFIXES = ("0101-01-01", "0100-01-01")


def db_uri_ro(path: str, *, immutable: bool = False) -> str:
    """Build the read-only SQLite ``file:`` URI for a database path.

    The path must be percent-encoded: '?' and '#' are URI syntax, so a library
    at "Books #2/metadata.db" interpolated raw opens some other file entirely
    and fails later with "no such table: books". quote() leaves '/' alone, so
    path separators survive. ``immutable=True`` adds SQLite's
    ``immutable=1`` (a never-written snapshot read).
    """
    # A leading double slash is a filesystem spelling. Percent-encode
    # its first slash so SQLite does not interpret the path as an authority.
    encoded = "%2F" + quote(path[1:]) if path.startswith("//") else quote(path)
    uri = f"file:{encoded}?mode=ro"
    if immutable:
        uri += "&immutable=1"
    return uri


# Calibre's quote pairs: a title wrapped in a matching pair loses both
# marks before the article move (ebooks/metadata.py ``quote_pairs``).
_QUOTE_PAIRS: dict[str, tuple[str, ...]] = {
    '"': ('"',),
    "'": ("'",),
    "“": ("”", "“"),
    "”": ("”", "”"),
    "„": ("”", "“"),
    "‚": ("’", "‘"),
    "’": ("’", "‘"),
    "‘": ("’", "‘"),
    "‹": ("›",),
    "›": ("‹",),
    "《": ("》",),
    "〈": ("〉",),
    "»": ("«", "»"),
    "«": ("«", "»"),
    "「": ("」",),
    "『": ("』",),
}


# Upstream Calibre's default per_language_title_sort_articles
# (resources/default_tweaks.py:235-288). Keys are ISO 639-2 codes; an empty
# tuple (such as 'pol') explicitly suppresses article stripping for that
# language instead of falling back to English.
PER_LANGUAGE_TITLE_SORT_ARTICLES: dict[str, tuple[str, ...]] = {
    "eng": (r"A\s+", r"The\s+", r"An\s+"),
    "epo": (r"La\s+", r"L'", "L´"),
    "spa": (
        r"El\s+",
        r"La\s+",
        r"Lo\s+",
        r"Los\s+",
        r"Las\s+",
        r"Un\s+",
        r"Una\s+",
        r"Unos\s+",
        r"Unas\s+",
    ),
    "fra": (
        r"Le\s+",
        r"La\s+",
        r"L'",
        "L´",
        "L\u2019",
        r"Les\s+",
        r"Un\s+",
        r"Une\s+",
        r"Des\s+",
        r"De\s+(La\s+)?",
        r"D'",
        "D´",
        "D\u2019",
    ),
    "pol": (),
    "ita": (
        r"Lo\s+",
        r"Il\s+",
        r"L'",
        "L´",
        r"La\s+",
        r"Gli\s+",
        r"I\s+",
        r"Le\s+",
        r"Uno\s+",
        r"Un\s+",
        r"Una\s+",
        r"Un'",
        "Un´",
        r"Dei\s+",
        r"Degli\s+",
        r"Delle\s+",
        r"Del\s+",
        r"Della\s+",
        r"Dello\s+",
        r"Dell'",
        "Dell´",
    ),
    "por": (
        r"A\s+",
        r"O\s+",
        r"Os\s+",
        r"As\s+",
        r"Um\s+",
        r"Uns\s+",
        r"Uma\s+",
        r"Umas\s+",
    ),
    "ron": (r"Un\s+", r"O\s+", r"Ni\u015fte\s+"),
    "deu": (
        r"Der\s+",
        r"Die\s+",
        r"Das\s+",
        r"Den\s+",
        r"Ein\s+",
        r"Eine\s+",
        r"Einen\s+",
        r"Dem\s+",
        r"Des\s+",
        r"Einem\s+",
        r"Eines\s+",
    ),
    "nld": (
        r"De\s+",
        r"Het\s+",
        r"Een\s+",
        r"'n\s+",
        r"'s\s+",
        r"Ene\s+",
        r"Ener\s+",
        r"Enes\s+",
        r"Den\s+",
        r"Der\s+",
        r"Des\s+",
        r"'t\s+",
    ),
    "swe": (r"En\s+", r"Ett\s+", r"Det\s+", r"Den\s+", r"De\s+"),
    "tur": (r"Bir\s+",),
    "afr": (r"'n\s+", r"Die\s+"),
    "ell": (
        r"O\s+",
        r"I\s+",
        r"To\s+",
        r"Ta\s+",
        r"Tus\s+",
        r"Tis\s+",
        r"'Enas\s+",
        r"'Mia\s+",
        r"'Ena\s+",
        r"'Enan\s+",
    ),
    "hun": (r"A\s+", r"Az\s+", r"Egy\s+"),
}

_DEFAULT_ENG_TITLE_PAT = re.compile(r"^(A|The|An)\s+", re.IGNORECASE)
_NEVER_MATCH_PAT = re.compile(r"(?!)")


@functools.lru_cache(maxsize=64)
def _compile_article_pat(pats: tuple[str, ...]) -> re.Pattern[str]:
    if not pats:
        return _NEVER_MATCH_PAT
    expr = f"^({'|'.join(pats)})"
    try:
        return re.compile(expr, re.IGNORECASE)
    except re.error:
        return _DEFAULT_ENG_TITLE_PAT


def get_title_sort_pat(
    lang: str | None = None,
    articles: Mapping[str, Sequence[str]] | None = None,
) -> re.Pattern[str]:
    """Compiled leading-article pattern for ``lang`` (upstream
    ``ebooks/metadata/__init__.py:get_title_sort_pat``).

    Accepts ISO 639-2 codes (``'fra'``), ISO 639-1 codes (``'fr'``), or
    English language names (``'French'``). When ``articles`` (e.g. a
    library's ``per_language_title_sort_articles`` preference) supplies an
    entry for the resolved code, it takes precedence over
    :data:`PER_LANGUAGE_TITLE_SORT_ARTICLES`; an empty sequence explicitly
    disables article stripping for that language rather than falling back
    to English. Unknown codes fall back to ``'eng'``.
    """
    code = "eng"
    if lang:
        raw = str(lang).strip()
        if raw:
            low = raw.lower()
            if (
                articles is not None
                and isinstance(articles, Mapping)
                and low in articles
            ) or low in PER_LANGUAGE_TITLE_SORT_ARTICLES:
                code = low
            else:
                from cquarry.search import canonical_language

                code = canonical_language(raw).lower()
    pats: Sequence[str] | None = None
    if isinstance(articles, Mapping):
        cand = articles.get(code)
        if isinstance(cand, (list, tuple, set, frozenset)):
            pats = tuple(str(p) for p in cand)
    if pats is None:
        pats = PER_LANGUAGE_TITLE_SORT_ARTICLES.get(code)
    if pats is None:
        if isinstance(articles, Mapping):
            eng = articles.get("eng")
            if isinstance(eng, (list, tuple, set, frozenset)):
                pats = tuple(str(p) for p in eng)
        if pats is None:
            pats = PER_LANGUAGE_TITLE_SORT_ARTICLES["eng"]
    return _compile_article_pat(tuple(pats))


def title_sort(
    title: str,
    order: str | None = None,
    lang: str | None = None,
    *,
    articles: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Calibre's title sort key: leading articles move to the end.

    Mirrors upstream ``ebooks/metadata/__init__.py:title_sort``. A wrapping
    quote pair is stripped first (``"The Foo"`` sorts as ``Foo, The``),
    ``order='strictly_alphabetic'`` skips article movement, and ``lang``
    selects language-specific articles from ``articles`` (a library's
    ``per_language_title_sort_articles`` preference) or
    :data:`PER_LANGUAGE_TITLE_SORT_ARTICLES` (defaulting to English).
    """
    if not title:
        return ""
    stripped = title.strip()
    if order == "strictly_alphabetic":
        return stripped
    if (
        len(stripped) >= 2
        and stripped[0] in _QUOTE_PAIRS
        and stripped[-1] in _QUOTE_PAIRS[stripped[0]]
    ):
        # Upstream removes the pair without re-stripping; a space left
        # behind simply blocks the article match, exactly as upstream's
        # anchored pattern does.
        stripped = stripped[1:-1]
    pat = get_title_sort_pat(lang, articles)
    m = pat.search(stripped)
    if m:
        prep = m.group(1)
        if prep:
            rest = stripped[len(prep) :]
            return f"{rest}, {prep}".strip()
    return stripped


_DATA_UNSAFE_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


_PATH_LIMIT = 100


_BOOK_ID_PATH_TEMPLATE = " ({})"  # backend.py BOOK_ID_PATH_TEMPLATE


# backend.py BOOK_ID_PATH_TEMPLATE


# backend.py: upstream's union of Windows/macOS/Linux-illegal characters
# plus control characters (calibre/__init__.py _filename_sanitize_unicode).
_FILENAME_ILLEGAL = frozenset('\\|?*<>":+/') | {chr(i) for i in range(32)}


def _ascii_filename(text: str, substitute: str = "_") -> str:
    """Sanitize one path component the way upstream's ``ascii_filename`` +
    ``sanitize_file_name`` chain does, with NFKD diacritic decomposition
    before ASCII encoding (issue #35: ``Le Carré`` -> ``Le Carre`` rather
    than ``Le Carr_``)."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    one = stripped.encode("ascii", "replace").decode("ascii").replace("?", substitute)
    one = "".join(substitute if ch in _FILENAME_ILLEGAL else ch for ch in one)
    one = re.sub(r"\s", " ", one).strip()
    bname, ext = os.path.splitext(one)
    one = re.sub(r"^\.+$", "_", bname)
    one = one.replace("..", substitute)
    one += ext
    # Windows dislikes components ending in a period or space, and Unix
    # hides leading periods; upstream applies both guards unconditionally.
    if one and one[-1] in (".", " "):
        one = one[:-1] + substitute
    if one.startswith("."):
        one = substitute + one[1:]
    return one


def _construct_path_name(book_id: int, title: str, author: str) -> str:
    """The relative ``Author/Title (id)`` directory (backend.py parity)."""
    id_part = _BOOK_ID_PATH_TEMPLATE.format(book_id)
    limit = _PATH_LIMIT - (len(id_part) // 2) - 2
    author = _ascii_filename(author)[:limit]
    title = _ascii_filename(title.lstrip())[:limit].rstrip()
    if not title:
        title = "Unknown"[:limit]
    while author and author[-1] in (" ", "."):
        author = author[:-1]
    if not author:
        author = _ascii_filename("Unknown")
    if author.lower() in _WINDOWS_RESERVED_NAMES:
        author += "w"
    return f"{author}/{title}{id_part}"


def construct_book_path(title: str, authors: Sequence[str], book_id: int) -> str:
    """Return the writer's relative Author/Title (id) directory."""
    author = next(
        (name.strip().replace("|", ",") for name in authors if name.strip()), ""
    )
    return _construct_path_name(book_id, title, author)


def _next_series_number(indices: list[float], pref: object) -> float:
    """Apply Calibre's series numbering policy to the occupied indices."""
    if isinstance(pref, (int, float)) and not isinstance(pref, bool):
        return float(pref)
    occupied = {index for index in indices if math.isfinite(index)}
    if not occupied:
        return 1.0
    if pref == "next":
        return float(math.floor(max(occupied))) + 1
    if pref in ("first_free", "next_free"):
        index = 1 if pref == "first_free" else math.ceil(min(occupied))
        while index in occupied:
            index += 1
        return float(index)
    if pref == "last_free":
        largest = max(occupied)
        for index in range(math.floor(largest), 0, -1):
            if index not in occupied:
                return float(index)
        return float(math.floor(largest) + 1)
    return 1.0


def safe_data_relpath(relpath: str, *, strict: bool = False) -> list[str] | None:
    """Split a ``data/`` relpath into components, returning None when unsafe.

    Absolute spellings, empty components, ``.``, and ``..`` all refuse:
    shared by both ``CalibreDB`` and ``WritableCalibreDB``. When
    ``strict=True`` (used by write verbs), also rejects cross-platform unsafe
    characters (``<>:"|?*`` and ASCII control characters), trailing dots or
    spaces on path components, and Windows reserved device names.
    """
    if not isinstance(relpath, str) or not relpath.strip():
        return None
    normalized = relpath.replace("\\", "/")
    if normalized.startswith("/") or os.path.splitdrive(normalized)[0]:
        return None
    parts = list(normalized.split("/"))
    if any(p in ("", ".", "..") for p in parts):
        return None
    if strict:
        for part in parts:
            if any(ch in _DATA_UNSAFE_CHARS or ord(ch) < 32 for ch in part):
                return None
            if part.endswith((".", " ")):
                return None
            stem = part.split(".", 1)[0].strip().lower()
            if stem in _WINDOWS_RESERVED_NAMES:
                return None
    return parts


# The hierarchy-separator vocabulary (upstream Calibre 9.21,
# 336434912a): a few strings rare in names, none containing the comma that
# separates multi-value items or a character special in searches. The
# spaced forms allow values such as "FICTION / Fantasy / Urban".
DEFAULT_HIERARCHY_SEPARATOR = "."
HIERARCHY_SEPARATORS = (".", "/", " / ", ">", " > ", "|", " | ")


def hierarchy_separators_from_pref(val: object) -> dict[str, str]:
    """The valid entries of the ``categories_hierarchy_separators``
    preference: string keys whose value is a vocabulary separator other
    than the default (upstream's ``hierarchy_separators_from_pref``)."""
    if not isinstance(val, dict):
        return {}
    return {
        k: v
        for k, v in val.items()
        if isinstance(k, str)
        and v in HIERARCHY_SEPARATORS
        and v != DEFAULT_HIERARCHY_SEPARATOR
    }


def hierarchy_components(
    name: str, sep: str = DEFAULT_HIERARCHY_SEPARATOR
) -> list[str]:
    """Split one hierarchical value into its levels.

    A value that does not form a clean hierarchy under ``sep`` (leading or
    trailing separator, empty levels, or a round-trip mismatch) is one
    single level (upstream's ``hierarchy_components``)."""
    components = [t.strip() for t in name.split(sep) if t.strip()]
    if not components or sep.join(components) != name:
        return [name]
    return components


def is_safe_book_path(path: object) -> bool:
    """True when ``path`` is a relative path that stays inside the folder it
    is joined to on every platform (upstream's ``is_safe_book_path``,
    Calibre 9.21 ``tables.py``): no absolute or drive spellings, no ``\\0``,
    and no empty, ``.`` or ``..`` components under either separator. A
    catalogued ``books.path`` failing this can only come from a damaged or
    malicious metadata.db (#143)."""
    if (
        not isinstance(path, str)
        or not path
        or "\x00" in path
        or path[0] in "/\\"
        or ntpath.splitdrive(path)[0]
    ):
        return False
    return not any(
        part in ("", ".", "..") for part in path.replace("\\", "/").split("/")
    )


def is_safe_file_name(name: object) -> bool:
    """True when ``name`` is a single path component on every platform
    (upstream's ``is_safe_file_name``)."""
    return (
        isinstance(name, str)
        and is_safe_book_path(name)
        and "/" not in name
        and "\\" not in name
    )


_NOTE_RESOURCE_HASH = re.compile(r"([A-Za-z0-9]+):([A-Fa-f0-9]{2,})")


def _contained_path(base: str, *parts: str) -> str:
    """Join validated components without following links beneath the base."""
    root = Path(base).absolute()
    child = root
    for part in parts:
        child /= part
        if child.is_symlink() or child.is_junction():
            raise ValueError(f"Linked path is not allowed: {child}")
    if not child.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Path is outside its directory: {child}")
    return os.fspath(child)


def _note_resource_path(library: str, algorithm: str, digest: str) -> str:
    return _contained_path(
        library, ".calnotes", "resources", digest[:2], f"{algorithm}-{digest}"
    )


def _book_path_parts(book_path: str) -> tuple[str, ...]:
    parts = safe_data_relpath(book_path)
    if parts is None or any(ntpath.splitdrive(p)[0] or "\x00" in p for p in parts):
        raise ValueError(f"Invalid library book directory: {book_path!r}")
    return tuple(parts)


def _book_directory(library: str, book_path: str) -> str:
    """Resolve a catalogued book directory under its original library."""
    return _contained_path(library, *_book_path_parts(book_path))


def _book_file(library: str, book_path: str, filename: str) -> str:
    return _contained_path(_book_directory(library, book_path), filename)


def _publish_no_clobber(source: str, target: str) -> None:
    """Install one staged file at a verified-absent target, never clobbering.

    The ``os.link`` fast path is atomic. Filesystems without hard links
    (exFAT, SMB, FUSE -- issue #220, the publication cousins of #173's
    format-write fallback) fall back to an exclusive-create copy: still
    no-clobber, a late appearance at the target refuses through the "xb"
    open, but visibility is not atomic against a concurrent creator."""
    try:
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError:
        try:
            with open(target, "xb") as output, open(source, "rb") as fin:
                shutil.copyfileobj(fin, output, length=1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            shutil.copystat(source, target)
        except FileExistsError:
            # A concurrent creator landed the target after the failed
            # link (the exclusive open refused it): foreign, complete
            # data the call never wrote -- re-raised without cleanup,
            # exactly like the link arm above.
            raise
        except BaseException:
            # A partial copy must never survive (the #220 review pass):
            # callers register their compensation only after a clean
            # return, so residue here would block the retry with a false
            # collision -- and a recovery retry would back up the garbage.
            with contextlib.suppress(OSError):
                os.unlink(target)
            raise


def _format_file_path(directory: str, name: str, fmt: str) -> str:
    """Resolve a format filename from separate, single-component fields."""
    for part in (name, fmt):
        if (
            not isinstance(part, str)
            or not part.strip()
            or part in (".", "..")
            or any(char in part for char in "/\\\x00:")
        ):
            raise ValueError(f"Invalid catalogued format path: {name!r}, {fmt!r}")
    return _contained_path(directory, f"{name}.{fmt.lower()}")


def _data_directory(library: str, book_path: str) -> str:
    return _book_file(library, book_path, "data")


# SOF markers that carry frame dimensions (baseline, progressive, lossless, ...).
# DHP (0xC4), DAC (0xCC) and the RST/SOI/EOI markers are deliberately excluded.
_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)


def _jpeg_size_from_stream(f: BinaryIO) -> tuple[int, int] | None:
    """Read JPEG markers after the SOI signature."""
    while True:
        byte = f.read(1)
        if not byte:
            return None
        if byte != b"\xff":
            continue
        # Skip any fill 0xff bytes to land on the marker code.
        marker = f.read(1)
        while marker == b"\xff":
            marker = f.read(1)
        if not marker:
            return None
        m = marker[0]
        # The frame must precede the first scan, EOI or another image.
        if m in (0xDA, 0xD9, 0xD8):
            return None
        if m == 0x01 or 0xD0 <= m <= 0xD7:
            continue
        seg = f.read(2)
        if len(seg) < 2:
            return None
        length = struct.unpack(">H", seg)[0]
        if length < 2:
            return None
        if m in _JPEG_SOF_MARKERS:
            if length < 7:  # two length bytes plus precision, height and width
                return None
            payload = f.read(5)  # precision(1) + height(2) + width(2)
            if len(payload) < 5:
                return None
            height, width = struct.unpack(">HH", payload[1:5])
            return (width, height) if width and height else None
        f.seek(length - 2, os.SEEK_CUR)


def _png_size_from_stream(f: BinaryIO) -> tuple[int, int] | None:
    """Read the PNG IHDR after the signature."""
    chunk = f.read(8)  # length(4) + type(4)
    if chunk != b"\x00\x00\x00\x0dIHDR":
        return None
    wh = f.read(8)
    if len(wh) < 8:
        return None
    width, height = struct.unpack(">II", wh)
    return (width, height) if width and height else None


def get_jpeg_size(filepath: str) -> tuple[int, int] | None:
    """Return JPEG dimensions by reading only its segment headers."""
    try:
        with open(filepath, "rb") as f:
            if f.read(2) == b"\xff\xd8":
                return _jpeg_size_from_stream(f)
    except Exception:
        return None
    return None


def get_png_size(filepath: str) -> tuple[int, int] | None:
    """Return a PNG's (width, height) from its IHDR chunk."""
    try:
        with open(filepath, "rb") as f:
            if f.read(8) == b"\x89PNG\r\n\x1a\n":
                return _png_size_from_stream(f)
    except Exception:
        return None
    return None


# KOReader frontend/util.lua partialMD5, including LuaJIT's initial shift to 0.
_KOREADER_SAMPLE_OFFSETS = (0, *(1024 << (2 * i) for i in range(11)))


def koreader_partial_md5(path: str | os.PathLike[str]) -> str:
    """Return KOReader's lookup fingerprint for a caller-supplied file.

    This samples at most 12 KiB. Use full-file SHA-256 for fixity.
    File and I/O errors propagate from the underlying read.
    """
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as stream:
        for offset in _KOREADER_SAMPLE_OFFSETS:
            stream.seek(offset)
            block = stream.read(1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def get_image_size(filepath: str) -> tuple[int, int] | None:
    """Read dimensions from the same stream used to identify a JPEG or PNG."""
    try:
        with open(filepath, "rb") as f:
            sig = f.read(8)
            if sig.startswith(b"\xff\xd8"):
                f.seek(2)
                return _jpeg_size_from_stream(f)
            if sig == b"\x89PNG\r\n\x1a\n":
                return _png_size_from_stream(f)
    except Exception:
        return None
    return None


def sniff_image_format(data: bytes) -> str | None:
    """Identify image bytes by signature: ``'jpg'``, ``'png'``, or None.

    The bytes-level sibling of :func:`get_image_size` (same signatures, no
    file needed); ``add_book``'s cover sniff-or-raise builds on it so the
    write path never catalogues an unparseable cover.
    """
    if data[:2] == b"\xff\xd8":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    return None


def normalize_rating(rating: int | None) -> float | None:
    """Convert Calibre's internal rating (0-10) to stars (0-5)."""
    if rating is None or rating == 0:
        return None
    return rating / CALIBRE_RATING_SCALE


def strip_html(html: str | None) -> str:
    """Reduce a Calibre ``comments`` HTML payload to readable plain text.

    Drops tags, unescapes entities, and collapses whitespace so raw markup
    never leaks into terminals or GTK labels. ``<br>``/block boundaries become
    newlines; everything else is joined with single spaces.
    """
    if not html:
        return ""
    from html import unescape

    text = re.sub(r"(?s)<!--.*?(?:-->|\Z)", " ", html)
    text = re.sub(r"(?is)<(script|style)\b.*?>.*?</\1\s*>", " ", text)
    # Malformed converter HTML: an unterminated script/style block leaks its
    # whole body if only the paired-tag form is removed.
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*\Z", " ", text)
    text = re.sub(r"(?i)<\s*(br|/p|/div|/h[1-6]|/li|/tr)\s*/?\s*>", "\n", text)
    # A tag NAME is required (issue #195): the old <[^>]+> treated a
    # literal "<" as markup opener and dropped the text through the next
    # ">" ("I <3 this book" lost "3 this"). A real tag starts with a
    # letter, /, !, or ? -- anything else is text and survives, the way
    # a browser renders it.
    text = re.sub(r"</?[a-zA-Z!][^>]*>|<\?[^>]*>", " ", text)
    text = unescape(text)
    # Calibre comments sometimes embed literal <br> as text or bare &nbsp;
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def tags_to_tree(tags: list[str], sep: str = ".") -> dict[str, Any]:
    """Build a nested tree from hierarchical tags.

    ``["Fiction.Science Fiction.Space", "Fiction.Fantasy", "NonFic"]`` becomes
    ``{"Fiction": {"Science Fiction": {"Space": {}}, "Fantasy": {}},
      "NonFic": {}}`` — ready for TreeView rendering or pretty printing.
    ``sep`` (since 2.12.0, issue #147) is the category's hierarchy
    separator; the default keeps the dot shape every consumer ships.
    """
    tree: dict[str, Any] = {}
    for tag in tags or []:
        node = tree
        # The clean-hierarchy rule (issue #196): a value that does not
        # form a clean hierarchy under sep is one opaque node, exactly
        # what hierarchy_components (the shared splitter) returns.
        parts = hierarchy_components(str(tag), sep)
        for part in parts:
            node = node.setdefault(part, {})
    return tree


def _tag_prefixes(tag: str, sep: str = ".") -> Iterator[str]:
    parts = hierarchy_components(str(tag), sep)
    for end in range(1, len(parts) + 1):
        yield sep.join(parts[:end])


def tag_rollup(counts: dict[str, int], sep: str = ".") -> dict[str, int]:
    """Roll up leaf/partial path counts into subtree totals.

    Every node in the output carries its own count plus everything below it,
    the subtree total sidebars display: ``{"Fic.Fantasy": 3,
    "Fic.Fantasy.Epic": 2}`` becomes ``{"Fic": 5, "Fic.Fantasy": 5,
    "Fic.Fantasy.Epic": 2}``. This matches Hermitage's ``_total_count`` and
    Carrel's category union rule, so adopting the helper is render-identical
    for both. (The Phase 9 roadmap's example showed the keyed node keeping
    its bare 3; that example was corrected when this shipped.) The tree
    itself stays with :func:`tags_to_tree`. ``sep`` (since 2.12.0,
    issue #147) is the category's hierarchy separator; the default keeps
    the dot shape.
    """
    out: dict[str, int] = {}
    for path, n in (counts or {}).items():
        for key in _tag_prefixes(path, sep):
            out[key] = out.get(key, 0) + n
    return out


def isbn_normalize(raw: str | None) -> str:
    """Strip separators and uppercase an ISBN, keeping a trailing ``X``.

    Returns ``""`` for empty input. No validity judgement is made: callers
    who want strictness pair this with :func:`isbn_check_digit_is_valid`.
    """
    if not raw:
        return ""
    return re.sub(r"[^0-9Xx]", "", str(raw)).upper()


def isbn_check_digit_is_valid(isbn: str | None) -> bool:
    """Validate an ISBN-10 (mod 11) or ISBN-13 (EAN) check digit.

    Separators are tolerated (normalized first). Anything that is not a 10-
    or 13-character number after normalization — or an ISBN-10 whose check
    slot is neither a digit nor ``X`` — is invalid rather than an error.
    """
    s = isbn_normalize(isbn)
    if len(s) == 10 and s[:9].isdigit() and (s[9].isdigit() or s[9] == "X"):
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
        return total % 11 == 0
    if len(s) == 13 and s.isdigit():
        total = sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(s))
        return total % 10 == 0
    return False


def to_isbn13(raw: str | None) -> str | None:
    """Convert an ISBN-10 to ISBN-13 (978 prefix, recomputed check digit).

    A 13-digit input passes through unchanged and any other length returns
    ``None``. Deliberately NO source check-digit validation — matching the
    LibraryThing exporter's contract this was mined from; callers who want
    strictness pair the result with :func:`isbn_check_digit_is_valid`.
    """
    s = isbn_normalize(raw)
    if len(s) == 13 and s.isdigit():
        return s
    if len(s) != 10 or not s[:9].isdigit():
        return None
    core = "978" + s[:9]
    total = sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(core))
    return core + str((10 - total % 10) % 10)


def format_stars(rating: float | None) -> str:
    if rating is None:
        return ""
    rating = max(0.0, min(5.0, rating))
    full = int(rating)
    half = rating - full >= 0.5
    empty = 5 - full - (1 if half else 0)
    # Half stars use the Latin-1 fraction glyph (U+00BD) rather than another
    # outline star, so a 2.5 reads as \u2605\u2605\u00bd\u2606\u2606 and is visibly distinct from 2.0.
    # U+00BD is universally available; a dedicated half-star glyph is not.
    s = "\u2605" * full
    if half:
        s += "\u00bd"
    s += "\u2606" * empty
    return f" [{s} {rating:.1f}/5]"


def normalize_author_display(
    authors: str | list[str] | None, primary_only: bool = False
) -> str:
    """Format author string for display.

    Accepts either a comma-joined string or the native ``list[str]`` that
    :meth:`cquarry.db.CalibreDB.get_all_books` exposes.
    """
    if not authors:
        return "Unknown Author"
    if isinstance(authors, str):
        parts = [a.strip() for a in authors.split(",")]
    else:
        parts = [str(a).strip() for a in authors]
    parts = [p for p in parts if p]
    if not parts:
        return "Unknown Author"
    if primary_only:
        return parts[0]
    return " & ".join(parts)


def author_sort_key(author_sort: str | None, primary_only: bool = False) -> str:
    key = (author_sort or "").lower()
    if primary_only:
        key = key.split("&")[0].strip()
    return key


# Upstream's default tweaks (resources/default_tweaks.py) behind
# author_to_author_sort -- cquarry reads no tweaks file, so these ARE the
# behavior; a consumer wanting tweak-driven sorts pre-computes author_sort
# and writes it through the passthrough setter.
_AUTHOR_SORT_COPY_METHOD = "comma"
_AUTHOR_NAME_SUFFIXES = (
    "Jr",
    "Sr",
    "Inc",
    "Ph.D",
    "Phd",
    "MD",
    "M.D",
    "I",
    "II",
    "III",
    "IV",
    "Junior",
    "Senior",
)
_AUTHOR_NAME_PREFIXES = ("Mr", "Mrs", "Ms", "Dr", "Prof")
_AUTHOR_NAME_COPYWORDS = (
    "Agency",
    "Corporation",
    "Company",
    "Co.",
    "Council",
    "Committee",
    "Inc.",
    "Institute",
    "National",
    "Society",
    "Club",
    "Team",
    "Software",
    "Games",
    "Entertainment",
    "Media",
    "Studios",
)
_AUTHOR_USE_SURNAME_PREFIXES = False
_AUTHOR_SURNAME_PREFIXES = ("da", "de", "di", "la", "le", "van", "von")


def _remove_bracketed_text(src: str) -> str:
    """Upstream remove_bracketed_text: drop balanced (...)/[...]/{...}
    spans (nesting tracked per bracket kind), keep everything else."""
    counts: dict[str, int] = {}
    total = 0
    buf: list[str] = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    rmap = {v: k for k, v in pairs.items()}
    for char in src:
        if char in pairs:
            counts[char] = counts.get(char, 0) + 1
            total += 1
        elif char in rmap:
            idx = rmap[char]
            if counts.get(idx, 0) > 0:
                counts[idx] -= 1
                total -= 1
        elif total < 1:
            buf.append(char)
    return "".join(buf)


def author_to_author_sort(author: str | None) -> str:
    """Upstream's author_to_author_sort under its default tweaks
    (``author_sort_copy_method = 'comma'``): an author already carrying a
    comma sorts verbatim; otherwise the surname-prefixed tokens flip to
    the front ("Ann Leckie" -> "Leckie, Ann"), honoring the default
    prefixes/suffixes/copywords tables. Non-flippable authors (one token,
    copywords like "Institute", all-prefix strings) sort verbatim. The
    flipped assembly puts the comma ONLY after the surname token and
    single-spaces the rest ("Paul S. Kemp" -> "Kemp, Paul S.", suffixes
    riding behind it: "Carlton Egremont III" -> "Egremont, Carlton III");
    a lone usable token sorts as itself with its prefixes dropped ("Dr
    Plato" -> "Plato"), like upstream. This is what upstream applies when
    a NEW author row is created (1.26 adopts it there; the
    1.25-and-earlier verbatim default was the audit's D5 divergence).
    """
    if not author:
        return ""
    if _AUTHOR_SORT_COPY_METHOD == "copy":
        return author

    sauthor = _remove_bracketed_text(author).strip()
    if _AUTHOR_SORT_COPY_METHOD == "comma" and "," in sauthor:
        return author

    tokens = sauthor.split()
    if len(tokens) < 2:
        return author

    ltoks = frozenset(x.lower() for x in tokens)
    copy_words = frozenset(x.lower() for x in _AUTHOR_NAME_COPYWORDS)
    if ltoks.intersection(copy_words):
        return author

    use_surname_prefixes = _AUTHOR_USE_SURNAME_PREFIXES
    surname_prefixes = frozenset(x.lower() for x in _AUTHOR_SURNAME_PREFIXES)
    if (
        use_surname_prefixes
        and len(tokens) == 2
        and tokens[0].lower() in surname_prefixes
    ):
        return author

    prefixes = {y.lower() for y in _AUTHOR_NAME_PREFIXES}
    prefixes |= {y + "." for y in prefixes}

    first = len(tokens)
    for i, tok in enumerate(tokens):
        if tok.lower() not in prefixes:
            first = i
            break
    else:
        return author

    suffixes = {y.lower() for y in _AUTHOR_NAME_SUFFIXES}
    suffixes |= {y + "." for y in suffixes}

    last = first - 1
    for i in range(len(tokens) - 1, first - 1, -1):
        if tokens[i].lower() not in suffixes:
            last = i
            break
    else:
        return author

    suffix = " ".join(tokens[last + 1 :])

    if (
        use_surname_prefixes
        and last > first
        and tokens[last - 1].lower() in surname_prefixes
    ):
        tokens[last - 1] += " " + tokens[last]
        last -= 1

    # Upstream's assembly verbatim: the comma rides the surname token
    # alone and the rest single-space joins; the token count that gates it
    # is taken BEFORE the suffix joins (issue #11: a ", "-join of every
    # token wrote "Kemp, Paul, S." where upstream writes "Kemp, Paul S.",
    # and the old num_toks<2 verbatim return leaked prefixes like "Dr").
    atokens = tokens[last : last + 1] + tokens[first:last]
    num_toks = len(atokens)
    if suffix:
        atokens.append(suffix)
    if num_toks > 1:
        atokens[0] += ","
    return " ".join(atokens)


def unpipe_author(name: str | None) -> str:
    """Resolve Calibre's legacy pipe separator in one author display name.

    Old Calibre stored multi-author strings pipe-joined and migrations left
    pipes inside single author rows; every consumer display site needs the
    same ``"|" -> ","`` flattening (the promoted helper, 1.25: the
    ``replace("|", ",")`` copies across Carrel and Hermitage). Render-identical
    with those copies -- a bare comma, no space -- so switching call sites is
    not a visual change. None-safe: "" in, "" out.
    """
    if not name:
        return ""
    return str(name).replace("|", ",")


# The identifier-to-link table (1.25, Brandon's 2026-09-29 canonical call):
# display label first, URL template second. ISBN resolves to Open Library --
# the canonical choice -- not Carrel's old WorldCat mapping. The formatter
# receives the raw value with no escaping (every site linked uses opaque ids
# or already-encoded paths). Types Calibre's own set_identifier cleaning
# produces are lowercase; lookups normalize defensively anyway.
IDENTIFIER_LINKS: dict[str, tuple[str, str]] = {
    "isbn": ("Open Library", "https://openlibrary.org/isbn/{}"),
    "goodreads": ("Goodreads", "https://www.goodreads.com/book/show/{}"),
    "google": ("Google Books", "https://books.google.com/books?id={}"),
    "amazon": ("Amazon", "https://www.amazon.com/dp/{}"),
    "asin": ("Amazon", "https://www.amazon.com/dp/{}"),
    "mobi-asin": ("Amazon", "https://www.amazon.com/dp/{}"),
    "barnesnoble": ("Barnes & Noble", "https://www.barnesandnoble.com/s/{}"),
    "storygraph": ("StoryGraph", "https://app.thestorygraph.com/books/{}"),
    "hardcover": ("Hardcover", "https://hardcover.app/books/{}"),
    "fictiondb": ("FictionDB", "https://www.fictiondb.com/title/{}"),
    "doi": ("DOI", "https://doi.org/{}"),
    "url": ("Link", "{}"),
    "uri": ("Link", "{}"),
}


def identifier_link(id_type: str, value: str | None) -> tuple[str, str] | None:
    """``(label, url)`` for a known identifier type, None when unknown.

    The consumer-facing half of :data:`IDENTIFIER_LINKS`: the type is
    normalized (stripped, lowercased) before lookup and the raw value is
    substituted into the URL template unescaped. An unknown type answers
    None -- the caller hides the link button, which is exactly what the
    canonical Hermitage table's consumer does.
    """
    entry = IDENTIFIER_LINKS.get(str(id_type or "").strip().lower())
    if entry is None:
        return None
    label, template = entry
    return (label, template.format(value or ""))


_SERIES_GAP_CAP = 1000


def detect_series_gap_runs(
    indices_str: str, max_index: float | None
) -> list[tuple[int, int]]:
    """The compact truth behind :func:`detect_series_gaps` (issue #184):
    ``[(start, end)]`` missing runs, ascending, end inclusive.

    A series with indices "1,10000000" reports ``[(2, 9999999)]`` --
    two integers -- where the list form caps at :data:`1000` entries and
    the old walk materialized every integer between. The walk itself
    never expands a range: runs accumulate as pairs, so even a
    pathological index costs O(present indices) work. The below-range
    run (indices below the lowest present index) is not a gap: a
    year-indexed lone book reports nothing. A non-finite ``max_index``
    returns no runs (issue #31's shape), and present indices above the
    declared max stay ignored.
    """
    if not indices_str or max_index is None:
        return []
    if isinstance(max_index, float) and not math.isfinite(max_index):
        return []
    indices = set()
    for s in indices_str.split(","):
        try:
            idx = float(s)
            if idx == int(idx):
                indices.add(int(idx))
        except ValueError, OverflowError:
            continue
    top = int(max_index)
    runs: list[tuple[int, int]] = []
    expect = 1
    for idx in sorted(indices):
        if idx > top:
            # Present indices above the declared max are outside the
            # range; the old expected-set subtraction ignored them too
            # (review pass: the walk must not report gaps past the top).
            continue
        if idx > expect:
            runs.append((expect, idx - 1))
        expect = max(expect, idx + 1)
    if top >= expect:
        runs.append((expect, top))
    return runs


def detect_series_gaps(
    indices_str: str, max_index: float | None, *, cap: int = _SERIES_GAP_CAP
) -> list[int]:
    """Detect missing entries in a series based on index numbers.

    The gaps come from walking the sorted present indices (issue #31):
    the old `set(range(1, max + 1))` materialized the whole expected set
    up front, which a year-indexed series (2025.0) turned into a 2000-
    entry set and bad metadata (99999999.0) into a hundred-million-entry
    one, and a non-finite max_index crashed int(). The walk allocates
    runs as pairs (issue #184): the returned list is the flattened runs
    CAPPED at ``cap`` entries -- 1000 by default -- because one bad row
    (a lone book at 99999999) used to build a 3.75 GB list before any
    consumer touched it. A ``cap`` of zero or less returns no entries.
    Callers that need the compact truth take
    :func:`detect_series_gap_runs`; :func:`cquarry.integrity.
    find_series_gaps` reports the runs form alongside. A non-finite
    max_index returns no gaps rather than crashing (there is no finite
    top to compare against).
    """
    missing: list[int] = []
    if cap <= 0:
        return missing
    for start, end in detect_series_gap_runs(indices_str, max_index):
        # Cut the run before expanding it (issue #322): one bad index must
        # not materialize millions of integers that the cap then drops.
        missing.extend(range(start, min(end + 1, start + cap - len(missing))))
        if len(missing) >= cap:
            break
    return missing


def _resolve_path(path: str | os.PathLike[str]) -> str | None:
    """Expand and validate a path to metadata.db. Returns None if not found."""
    path = os.path.expanduser(path)
    if os.path.isdir(path):
        path = os.path.join(path, "metadata.db")
    if os.path.isfile(path):
        return os.path.abspath(path)
    return None


def _try_save_db_path(path: str) -> bool:
    try:
        set_db_path(path)
    except OSError as e:
        print(f"NOTE: could not save database path {path!r}: {e}", file=sys.stderr)
        return False
    return True


def find_db(explicit: str | os.PathLike[str] | None = None) -> str:
    """Locate metadata.db.

    Resolution order:
      1. Explicit --db argument
      2. Saved config (~/.config/cquarry/config.json)
      3. Default paths (./metadata.db, ~/Calibre Library/metadata.db, etc.)
      4. Interactive prompt (if stdin is a TTY)

    If saving a discovered or prompted path fails with an OSError, report it
    on stderr and use the path for the current invocation.
    """
    # 1. Explicit argument
    if explicit:
        resolved = _resolve_path(explicit)
        if resolved:
            return resolved
        raise FileNotFoundError(f"Database not found: {explicit}")

    # 2. Saved config
    saved = get_db_path()
    if isinstance(saved, str) and saved and (resolved := _resolve_path(saved)):
        return resolved

    # 3. Default paths
    for p in DEFAULT_DB_PATHS:
        if os.path.isfile(p):
            path = os.path.abspath(p)
            _try_save_db_path(path)
            return path

    # 4. Interactive prompt (TTY only)
    if sys.stdin.isatty():
        print("First run: no Calibre database configured.")
        try:
            raw = input("  Path to metadata.db (or directory containing it): ").strip()
        except EOFError, KeyboardInterrupt:
            # Deliberate translation: an aborted prompt means "no DB found",
            # and the EOFError/KeyboardInterrupt context is noise there.
            raise FileNotFoundError(
                "Could not find metadata.db. Specify with --db /path/to/metadata.db"
            ) from None
        if raw:
            resolved = _resolve_path(raw)
            if resolved:
                if _try_save_db_path(resolved):
                    print(f"  Saved: {resolved}")
                return resolved
            raise FileNotFoundError(f"Database not found: {raw}")

    raise FileNotFoundError(
        "Could not find metadata.db. Specify with --db /path/to/metadata.db"
    )
