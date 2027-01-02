"""Read and render portable Calibre OPF 2.0 sidecars."""

from __future__ import annotations

__all__ = [
    "DC",
    "OPF",
    "OPFContributor",
    "contributor_authors",
    "metadata_to_opf",
    "parse_opf",
]


import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree

from cquarry.helpers import unpipe_author

OPF = "http://www.idpf.org/2007/opf"
DC = "http://purl.org/dc/elements/1.1/"

# XML 1.0 forbids control characters below 0x20 except tab/LF/CR, plus
# the non-characters U+FFFE/U+FFFF and every surrogate. ElementTree
# happily serializes them anyway, producing a sidecar no XML parser can
# re-open, so metadata_to_opf strips them before writing (issue #238;
# mirrors upstream's prepare_string_for_xml control filter).
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _sanitize_xml_text(value: object) -> str:
    """Every string metadata_to_opf writes, text nodes and attributes
    alike, passes through here: the output is guaranteed well-formed
    XML 1.0 while valid whitespace (\\t \\n \\r), astral characters,
    and NBSP are preserved verbatim."""
    return _XML_ILLEGAL.sub("", str(value))


def _opf_localname(tag: str) -> str:
    """Local name of an ElementTree tag, namespaces stripped."""
    return tag.rpartition("}")[2]


@dataclass(frozen=True)
class OPFContributor:
    """One creator or contributor element from a Calibre metadata sidecar."""

    name: str
    element: str
    namespace: str | None
    locator: str
    role: str | None
    effective_role: str | None
    role_defaulted: bool
    file_as: str | None
    element_id: str | None
    attributes: tuple[tuple[str, str], ...]
    issues: tuple[str, ...]


def _valid_role(role: str) -> bool:
    """One nonblank token, optionally padded."""
    return len(role.split()) == 1


def _contributor_attributes(row: OPFContributor) -> dict[str, str]:
    """Validated output attributes for one contributor row (issue #320).

    Parsed rows keep their exact spellings. A row built without attributes
    gets the standard ones from its structured fields; when both are given
    they must agree, so no field is dropped silently.
    """
    attrs: dict[str, str] = {}
    for key, value in row.attributes:
        if key.startswith(f"{{{OPF}}}"):
            key = "opf:" + _opf_localname(key)
        elif key == "{http://www.w3.org/XML/1998/namespace}id":
            key = "xml:id"
        if key not in {"role", "opf:role", "file-as", "opf:file-as", "id", "xml:id"}:
            raise ValueError(f"Unsupported contributor attribute: {key!r}")
        if key in attrs:
            raise ValueError(f"Duplicate contributor attribute: {key!r}")
        attrs[key] = _sanitize_xml_text(value)
    for value, first, second, default in (
        (row.role, "role", "opf:role", "opf:role"),
        (row.file_as, "opf:file-as", "file-as", "opf:file-as"),
        (row.element_id, "id", "xml:id", "id"),
    ):
        if value is None:
            continue
        value = _sanitize_xml_text(value)
        if not row.attributes:
            attrs[default] = value
        elif attrs.get(first, attrs.get(second)) != value:
            raise ValueError(f"Contributor {first} disagrees with its attributes")
    roles = {attrs[key] for key in ("role", "opf:role") if key in attrs}
    if len(roles) > 1 or not all(map(_valid_role, roles)):
        raise ValueError(f"Invalid contributor role: {sorted(roles)!r}")
    return attrs


def _contributor_evidence(metadata: ElementTree.Element) -> tuple[OPFContributor, ...]:
    out = []
    for index, element in enumerate(metadata, 1):
        tag = _opf_localname(element.tag)
        if tag not in {"creator", "contributor"}:
            continue
        namespace = (
            element.tag[1:].partition("}")[0] if element.tag.startswith("{") else None
        )
        name = "".join(element.itertext()).strip()
        bare_role, opf_role = element.get("role"), element.get(f"{{{OPF}}}role")
        role = bare_role if bare_role is not None else opf_role
        issues = []
        if not name:
            issues.append("empty-name")
        if namespace not in (None, DC):
            issues.append("foreign-namespace")
        if len(element):
            issues.append("nested-markup")
        if bare_role is not None and opf_role is not None and bare_role != opf_role:
            issues.append("conflicting-role-attributes")
        if role is not None and not _valid_role(role):
            issues.append("invalid-role")
        defaulted = role is None and tag == "creator" and namespace in (None, DC)
        out.append(
            OPFContributor(
                name,
                tag,
                namespace,
                f"metadata/*[{index}]",
                role,
                "aut" if defaulted else role.strip() if role is not None else None,
                defaulted,
                element.get(f"{{{OPF}}}file-as", element.get("file-as")),
                element.get(
                    "id", element.get("{http://www.w3.org/XML/1998/namespace}id")
                ),
                tuple(sorted(element.attrib.items())),
                tuple(issues),
            )
        )
    return tuple(out)


def contributor_authors(
    evidence: Iterable[OPFContributor], *, select: Iterable[int]
) -> tuple[str, ...]:
    """Project explicitly selected zero-based evidence rows to author names."""
    rows = tuple(evidence)
    names = []
    seen = set()
    for index in select:
        if type(index) is not int or not 0 <= index < len(rows):
            raise ValueError(f"Invalid contributor selection: {index!r}")
        row = rows[index]
        if (
            not isinstance(row, OPFContributor)
            or not _sanitize_xml_text(row.name).strip()
            or row.issues
        ):
            raise ValueError(f"Invalid contributor evidence at index {index}")
        key = row.name.lower()
        if key not in seen:
            seen.add(key)
            names.append(row.name)
    if not names:
        raise ValueError("Select at least one contributor to map to authors")
    return tuple(names)


def parse_opf(
    xml: str | bytes, *, include_contributors: bool = False
) -> dict[str, Any]:
    """Read Calibre metadata from an OPF 2.0 document."""
    try:
        root = ElementTree.fromstring(xml)
    except (ElementTree.ParseError, LookupError) as error:
        raise ValueError(f"Invalid OPF: {error}") from error
    metadata = None
    for el in root.iter():
        if _opf_localname(el.tag) == "metadata":
            metadata = el
            break
    if metadata is None:
        raise ValueError("No <metadata> element in OPF")

    def _text_of(localname: str) -> str | None:
        for el in metadata:
            if _opf_localname(el.tag) == localname:
                text = "".join(el.itertext()).strip()
                return text or None
        return None

    def _meta_content(name: str) -> str | None:
        for el in metadata:
            if _opf_localname(el.tag) == "meta" and el.get("name") == name:
                content = (el.get("content") or "").strip()
                return content or None
        return None

    def _float_or_none(raw: str | None) -> float | None:
        if raw is None:
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        # Non-finite series indexes ("nan"/"inf") fail set_series() and
        # crash a restore's books.series_index insert (issue #243).
        return value if math.isfinite(value) else None

    out: dict[str, Any] = {
        "title": _text_of("title"),
        "title_sort": _meta_content("calibre:title_sort"),
        "authors": [],
        "author_sorts": {},
        "author_sort": _meta_content("calibre:author_sort"),
        "tags": [],
        "identifiers": {},
        "calibre_book_id": None,
        "uuid": None,
        "comments": _text_of("description"),
        "publisher": _text_of("publisher"),
        "languages": [],
        "pubdate": _text_of("date"),
        "timestamp": _meta_content("calibre:timestamp"),
        "series": _meta_content("calibre:series"),
        "series_index": _float_or_none(_meta_content("calibre:series_index")),
        "rating": None,
    }
    seen_authors: set[str] = set()
    for el in metadata:
        if _opf_localname(el.tag) != "creator":
            continue
        # Real Calibre sidecars qualify the role in the OPF namespace
        # (opf:role="edt"); ElementTree stores it under the Clark key,
        # so the bare probe alone defaulted every creator to "aut" and
        # promoted editors and translators to authors (issue #17). The
        # identifier scheme resolves the same pair of spellings below.
        role = (
            (el.get("role") or el.get("{http://www.idpf.org/2007/opf}role") or "aut")
            .strip()
            .lower()
        )
        if role not in ("aut", "author"):
            continue
        name = "".join(el.itertext()).strip()
        if name and name.lower() not in seen_authors:
            seen_authors.add(name.lower())
            out["authors"].append(name)
            file_as = el.get(f"{{{OPF}}}file-as") or el.get("file-as")
            if file_as:
                out["author_sorts"][name] = file_as
    if not out["author_sort"] and out["author_sorts"]:
        distinct = set(out["author_sorts"].values())
        if len(distinct) == 1:
            out["author_sort"] = next(iter(distinct))
            if len(out["authors"]) > 1:
                # Calibre writes the combined sort to every creator.
                out["author_sorts"].clear()
    for el in metadata:
        if _opf_localname(el.tag) != "subject":
            continue
        name = "".join(el.itertext()).strip()
        if name:
            out["tags"].append(name)
    for el in metadata:
        if _opf_localname(el.tag) != "identifier":
            continue
        scheme = (
            el.get("scheme") or el.get("{http://www.idpf.org/2007/opf}scheme") or ""
        ).strip()
        value = "".join(el.itertext()).strip()
        if not value:
            continue
        if scheme.lower() == "uuid":
            out["uuid"] = value
        elif scheme.lower() == "calibre":
            # Calibre's own restore matches sidecars by this id (issue
            # #211): expose it so the recovery scan can detect a copied
            # sidecar whose folder suffix disagrees.
            out["calibre_book_id"] = value
        elif scheme and scheme.lower() != "calibre":
            out["identifiers"][scheme.lower()] = value
    for el in metadata:
        if _opf_localname(el.tag) != "language":
            continue
        code = "".join(el.itertext()).strip()
        # A bare "C" is the Qt-locale artifact older sidecars carried
        # for language-less books (issue #243): it parses as a language
        # but integrity's bad-code check flags it, so the parse treats
        # it as the absence it was.
        if code and code != "C":
            out["languages"].append(code)
    raw_rating = _meta_content("calibre:rating")
    if raw_rating is not None:
        try:
            out["rating"] = int(float(raw_rating))
        except ValueError, OverflowError:
            pass

    def load_object(value):
        try:
            decoded = json.loads(value)
        except ValueError, TypeError:
            return {}
        return decoded if isinstance(decoded, dict) else {}

    out["custom_columns"] = {}
    out["annotations"] = []
    out["user_categories"] = load_object(_meta_content("calibre:user_categories"))
    out["link_maps"] = load_object(
        _meta_content("calibre:link_maps") or _meta_content("link_maps")
    )
    author_links = load_object(_meta_content("calibre:author_link_map"))
    if author_links and "authors" not in out["link_maps"]:
        out["link_maps"]["authors"] = author_links
    out["cover_href"] = None
    for el in root.iter():
        tag = _opf_localname(el.tag)
        name = el.get("name", "")
        if tag == "meta" and name.startswith("calibre:user_metadata:#"):
            label = name.removeprefix("calibre:user_metadata:")
            if value := load_object(el.get("content")):
                out["custom_columns"][label] = value
        elif tag == "meta" and name == "calibre:annotation":
            if annotation := load_object(el.get("content")):
                out["annotations"].append(annotation)
        elif tag == "reference" and el.get("type") == "cover":
            out["cover_href"] = el.get("href")
    # Every <metadata> child the parser did not consume, by name (issue
    # #257, Rulibre's unrecognized scan): new Calibre calibre:* fields,
    # plugin <meta> entries, and non-author <dc:creator> roles land
    # here, so recovery and downstream tools can see what will not
    # survive a round-trip (the author filter silently drops editors
    # and translators; the role lands in the scan so the loss is at
    # least visible). Recognized: the dc:* set below, author-role
    # creators, and the supported Calibre <meta> names.
    recognized_meta = {
        "calibre:title_sort",
        "calibre:author_sort",
        "calibre:timestamp",
        "calibre:series",
        "calibre:series_index",
        "calibre:rating",
        "calibre:user_categories",
        "calibre:link_maps",
        "calibre:author_link_map",
        "calibre:annotation",
        "link_maps",
    }
    recognized_dc = {
        "title",
        "creator",
        "description",
        "publisher",
        "date",
        "identifier",
        "language",
        "subject",
    }
    unrecognized: list[str] = []
    for el in metadata:
        local = _opf_localname(el.tag)
        if local == "meta":
            name = el.get("name", "")
            if name not in recognized_meta and not name.startswith(
                "calibre:user_metadata:#"
            ):
                label = name or el.get("property")
                unrecognized.append(f"meta:{label}" if label else "meta")
        elif local == "creator":
            role = el.get("role") or el.get(f"{{{OPF}}}role") or "aut"
            if str(role).strip().lower() not in ("aut", "author"):
                unrecognized.append(f"dc:creator (role={role})")
        elif local in recognized_dc:
            continue
        elif el.tag.startswith(f"{{{DC}}}"):
            unrecognized.append(f"dc:{local}")
        else:
            unrecognized.append(local)
    out["unrecognized"] = sorted(set(unrecognized))
    if include_contributors:
        out["contributors"] = _contributor_evidence(metadata)
    return out


def metadata_to_opf(
    book_dossier: Mapping[str, Any],
    *,
    custom_column_defs: Mapping[str, Mapping[str, Any]] | None = None,
    cover_href: str | None = "cover.jpg",
    link_maps: Mapping[str, Any] | None = None,
    user_categories: Mapping[str, Any] | None = None,
    annotations: Iterable[Mapping[str, Any]] | None = None,
    contributors: Iterable[OPFContributor] | None = None,
) -> str:
    """Render the core metadata, custom fields, and optional annotations."""
    book = book_dossier.get("book", book_dossier)
    package = ElementTree.Element(
        "package",
        {
            "xmlns": OPF,
            "version": "2.0",
            "unique-identifier": "uuid_id" if book.get("uuid") else "calibre_id",
        },
    )
    metadata = ElementTree.SubElement(
        package, "metadata", {"xmlns:dc": DC, "xmlns:opf": OPF}
    )

    def dc(tag, value, **attrs):
        if value is not None and value != "":
            element = ElementTree.SubElement(
                metadata,
                f"dc:{tag}",
                {key: _sanitize_xml_text(val) for key, val in attrs.items()},
            )
            element.text = _sanitize_xml_text(value)

    def meta(name, value):
        if value is not None and value != "":
            ElementTree.SubElement(
                metadata,
                "meta",
                {"name": name, "content": _sanitize_xml_text(value)},
            )

    def meta_json(name, data):
        if data:
            meta(name, json.dumps(data, ensure_ascii=False))

    dc("identifier", book.get("id"), id="calibre_id", **{"opf:scheme": "calibre"})
    dc("identifier", book.get("uuid"), id="uuid_id", **{"opf:scheme": "uuid"})
    dc("title", book.get("title") or "Unknown")
    if contributors is None:
        sorts = book.get("author_sorts") or []
        for position, author in enumerate(book.get("authors", [])):
            attrs = {"opf:role": "aut"}
            if position < len(sorts) and sorts[position]:
                attrs["opf:file-as"] = sorts[position]
            dc("creator", unpipe_author(author), **attrs)
    else:
        ids = {"calibre_id", "uuid_id"}
        for row in contributors:
            if (
                not isinstance(row, OPFContributor)
                or not _sanitize_xml_text(row.name).strip()
                or row.issues
                or row.element not in {"creator", "contributor"}
                or row.namespace not in (DC, None)
            ):
                raise ValueError("Cannot render invalid contributor evidence")
            attrs = _contributor_attributes(row)
            for element_id in {attrs.get(key) for key in ("id", "xml:id")} - {None}:
                if element_id in ids:
                    raise ValueError(f"Duplicate OPF id: {element_id!r}")
                ids.add(element_id)
            tag = f"dc:{row.element}" if row.namespace == DC else row.element
            if row.namespace is None:
                attrs["xmlns"] = ""
            element = ElementTree.SubElement(metadata, tag, attrs)
            element.text = _sanitize_xml_text(row.name)
    comments = book_dossier.get("comments", book.get("comments"))
    dc(
        "description",
        comments.get("html") if isinstance(comments, Mapping) else comments,
    )
    dc("publisher", book.get("publisher"))
    dc("date", book.get("pubdate"))
    for key, value in (book.get("identifiers") or {}).items():
        if key.lower() not in ("uuid", "calibre"):
            dc("identifier", value, **{"opf:scheme": key.upper()})
    # Language-less books emit no dc:language at all (issue #243,
    # Brandon's option): the old `or ["C"]` fallback planted a bogus
    # language that survived round-trips into the languages table,
    # where integrity's bad-code check flagged the book. Upstream's own
    # writer omits the element for language-less books too.
    for lang in book.get("languages") or ():
        dc("language", lang)
    for tag in book.get("tags", []):
        dc("subject", tag)
    for key, value in (
        ("author_sort", book.get("author_sort")),
        ("title_sort", book.get("title_sort") or book.get("sort")),
        ("series", book.get("series")),
        ("series_index", book.get("series_index") if book.get("series") else None),
        ("rating", book.get("rating")),
        ("timestamp", book.get("timestamp")),
    ):
        meta(f"calibre:{key}", value)
    links = link_maps if link_maps is not None else book_dossier.get("link_maps", {})
    meta_json("link_maps", links)
    if links.get("authors"):
        meta_json("calibre:author_link_map", links["authors"])
    meta_json(
        "calibre:user_categories",
        user_categories
        if user_categories is not None
        else book_dossier.get("user_categories"),
    )
    values = book_dossier.get("custom_columns") or {}
    definitions = custom_column_defs or {}
    # Both maps normalize to bare labels BEFORE dedup and lookup
    # (issue #243): a "#shelf" key against a "shelf" key used to emit
    # two <meta> tags for one column or silently drop the value.
    norm_definitions = {key.lstrip("#"): defn for key, defn in definitions.items()}
    norm_values = {key.lstrip("#"): val for key, val in values.items()}
    for raw_label in dict.fromkeys((*norm_definitions, *norm_values)):
        label = "#" + raw_label
        definition = dict(norm_definitions.get(raw_label) or {})
        stored = norm_values.get(raw_label)
        if isinstance(stored, Mapping):
            definition.setdefault("name", stored.get("name") or label[1:])
            definition.setdefault("datatype", stored.get("datatype") or "text")
            value, extra = stored.get("value"), stored.get("extra")
        else:
            value, extra = stored, None
        dtype = definition.get("datatype", "text")
        colnum = definition.get("colnum", definition.get("id"))
        display = definition.get("display") or {}
        separator = "&" if display.get("is_names") else ","
        multiple = (
            {
                "cache_to_list": separator,
                "ui_to_list": separator,
                "list_to_ui": f"{separator} ",
            }
            if definition.get("is_multiple")
            else None
        )
        field = {
            "label": label[1:],
            "name": definition.get("name") or label[1:],
            "datatype": dtype,
            "display": display,
            "colnum": colnum,
            "is_multiple": multiple,
            "is_multiple2": multiple or {},
            "is_custom": True,
            "is_editable": bool(
                definition.get("editable", definition.get("is_editable", True))
            ),
            "kind": "field",
            "search_terms": [label],
            "table": f"custom_column_{colnum}" if colnum is not None else "",
            "column": "value",
            "link_column": "value",
            "category_sort": "value",
            "is_category": dtype in ("text", "series", "enumeration", "rating"),
            "is_csp": False,
            "#value#": value * 2
            if dtype == "rating" and isinstance(value, (int, float))
            else value,
            "#extra#": extra,
        }
        meta_json(f"calibre:user_metadata:{label}", field)
    for annotation in annotations or ():
        meta_json("calibre:annotation", annotation)
    if cover_href:
        guide = ElementTree.SubElement(package, "guide")
        ElementTree.SubElement(
            guide,
            "reference",
            {
                "type": "cover",
                "title": "Cover",
                "href": _sanitize_xml_text(cover_href),
            },
        )
    ElementTree.indent(package, "    ")
    return (
        ElementTree.tostring(package, encoding="utf-8", xml_declaration=True).decode(
            "utf-8"
        )
        + "\n"
    )
