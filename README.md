<div align="center">
  <img src="https://raw.githubusercontent.com/VirInvictus/cquarry/main/logo.svg" width="96" height="96" alt="cquarry logo"/>
  <h1>cquarry</h1>
  <p>Canonical Calibre database layer and search grammar engine for Calibre libraries.</p>
  <p><a href="https://pypi.org/project/cquarry/"><img alt="PyPI" src="https://img.shields.io/pypi/v/cquarry"></a>
     <a href="https://pypi.org/project/cquarry/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/cquarry"></a>
     <a href="https://github.com/VirInvictus/cquarry/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/VirInvictus/cquarry/actions/workflows/ci.yml/badge.svg"></a>
     <a href="https://github.com/VirInvictus/cquarry/blob/main/LICENSE"><img alt="MIT License" src="https://img.shields.io/pypi/l/cquarry"></a>
     <img alt="zero dependencies" src="https://img.shields.io/badge/dependencies-zero-39ace0"></p>
</div>

This library powers [CalibreQuarry](https://github.com/VirInvictus/CalibreQuarry) (CLI/TUI), [Hermitage](https://github.com/VirInvictus/Hermitage) (GTK4 gallery), [Carrel-calibre-web](https://github.com/VirInvictus/Carrel-calibre-web) (web reader), [cquarry-plugins](https://github.com/VirInvictus/cquarry-plugins), and [bindery-cli](https://github.com/VirInvictus/bindery-cli) (EPUB repair & audit). By centralizing the search grammar parser and metadata access, cquarry evaluates virtual library definitions and search queries consistently across frontends.

Not sure which of these a job needs? [Which Calibre tool do I need?](https://virinvictus.github.io/calibre-tools/) compares them.

## Installation

Requires Python 3.14 or newer. The `cquarry` package is a Python library. Install `calibrequarry` for the
`cquarry` CLI. In a virtual environment:

```sh
python -m pip install cquarry
```

## Usage

### Read a catalogue

Save this as `read_example.py` and run
`python read_example.py "/path/to/metadata.db"`. The path is the catalogue
file inside your Calibre library.

```python
import sys
from pathlib import Path

import cquarry
from cquarry.db import CalibreDB

path = Path(sys.argv[1]).expanduser()
if not path.is_file():
    raise SystemExit(f"Catalogue not found: {path}")

with CalibreDB(path) as db:
    ids = db.search("tags:Fiction", safe_regex=True)
    books = db.list_books(ids=ids, sort="title", limit=10)
    if books:
        for book in books:
            print(f"{book['id']}  {book['title']}")
    else:
        print("No matching books.")
    print(f"Virtual libraries: {sorted(db.get_virtual_libraries())}")
    print(f"Saved searches: {sorted(db.get_saved_searches())}")
    print(
        f"Custom columns: {sorted(col['label'] for col in db.get_custom_columns().values())}"
    )

print(f"cquarry {cquarry.VERSION}")
```

The installed version printed above names its GitHub release tag. Use that
tag when opening `API.md` or `spec.md` to read the contract for your
installation. The [integration guide](https://github.com/VirInvictus/cquarry/blob/main/docs/integration.md)
indexes common calls, exceptions, and write boundaries.

### Try a write on a disposable library

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from cquarry.db import CalibreDB
from cquarry.write import WritableCalibreDB, create_library

with TemporaryDirectory() as directory:
    path = create_library(Path(directory) / "Practice Library")
    with WritableCalibreDB(path) as writer:
        book_id = writer.add_book("Practice Book", ["Example Author"])
        with writer.dry_run() as (preview, plan):
            preview.set_tags(book_id, ["Audited"])
        print(plan.books[book_id]["tags"])
        with writer.batch():
            writer.set_tags(book_id, ["Audited"])
    with CalibreDB(path) as db:
        assert db.get_book(book_id)["tags"] == ["Audited"]
```

## Features

- **Direct SQLite access.** No `calibredb` binary required, no Calibre Python initialization overhead.
- **Coherence on demand.** Caches are lazy and cheap, and `CalibreDB.refresh()` clears them all in one call, so a connection held open across an external Calibre write never contradicts itself. One boundary: when the connection rides a locked-database snapshot copy, the snapshot is not retaken; reopen for truly current data.
- **Lock-safe snapshots.** Automatically detects if Calibre holds an exclusive write lock on `metadata.db` and routes queries through a temporary consistent snapshot (sqlite's backup API; `backup_to()` gives the same consistency to consumer backups). `external_changes_detected()` tells a long-lived holder when its caches have gone stale.
- **Full search grammar parity.** Calibre's native search language: boolean logic, field prefixes, date math, hierarchical tags, custom columns, identifiers, count operators (`tags:#>3`), language names and codes, saved searches, and nested virtual libraries. An invalid query raises `ParseException` instead of returning a wrong answer. The few deliberate differences are listed in [spec.md](https://github.com/VirInvictus/cquarry/blob/main/spec.md).
- **Native page counts.** The `pages:` location reads Calibre's own `books_pages_link` table first (maintained by upstream's CountPages integration) and falls back to an int custom column labelled `pages`; counts also ride along in every book row.
- **Entity secondary columns & display config.** Book rows carry `author_sorts`/`author_links` parallel to `authors`; `get_entities(kind)` exposes `{id, name, sort, link, count}` for authors/series/publishers/tags/languages; custom columns report `editable`, `normalized` and their decoded `display` JSON (`enum_values`, `enum_colors`, …); and a typed preferences accessor covers everything else (`get_preference`, `get_field_metadata`, `get_user_categories`, `get_tag_browser_state`).
- **Annotations and entity notes.** Search annotations with SQLite FTS5 and export highlights and bookmarks as Markdown in EPUB reading order. Read entity notes and resolve their attachments through Calibre's notes sidecar.
- **Metadata portability.** Read per-device progress, plugin data, and conversion profiles. Sanitize comments HTML before display.
- **Composite columns.** Search computed values through `#label:` and bare search terms for the supported template subset described in [API.md](https://github.com/VirInvictus/cquarry/blob/main/API.md#minimal-composite-templates-from-cquarrytemplate-since-1310).
- **Book-content search.** Calibre's `full-text-search.db` sidecar is a sanctioned read: `get_book_text()` returns a format's extracted plain text, `search_book_text()` runs a folded content search over it, and `get_text_extractions()` feeds integrity audits (`find_failed_text_extraction` reports the formats whose extraction failed: scans, DRM, corrupt files). No FTS5 machinery required.
- **Opt-in write paths.** `cquarry.write.WritableCalibreDB` offers trigger-safe `metadata.db` mutations in a separate module the read-only API can never touch; `cquarry.writenotes` (since 2.15.0) writes the `.calnotes/notes.db` sidecar through Calibre's own interpreter (plan / snapshot / dispatch / verify; `calibre-debug` required); `cquarry.writerelations` (since 3.10.0) owns the `.calrelations/relations.db` relationship catalogue behind its own `batch()` gate; and `cquarry.versionrepo` (since 3.12.0) keeps retained representations in a separately rooted, content-addressed store the library never touches:
  - **Field setters.** Title, authors (with `author_sort` recomputation), series (+index), publisher, rating (UNIQUE-deduped, with `clear_rating`), languages (canonicalized to ISO codes), tags (`add`/`remove`/`clear_tags` for all at once), identifiers, comments, and `has_cover`.
  - **Custom columns.** Generic writes with storage layout auto-detected, enumerations validated against `display.enum_values`, non-editable columns refused, plus `add_custom_column_values` append semantics for multi-valued columns; schema management (`create_custom_column`/`delete_custom_column`, flag-only delete like upstream).
  - **Books and formats.** Create books with a dry-run preview and atomic format and cover placement. Register or remove formats, keep originals for restoration, and prune orphaned metadata when removing books. `replace_format_file()` installs a verified replacement transactionally. `update_path()` repairs a book's directory and format filenames from current metadata.
  - **Whole-library verbs.** Entity-wide renames (`rename_entity` fixes a misspelling throughout the library, or only in selected books with `restrict_to_book_ids`), verbatim sort corrections, cover replacement (`set_cover`/`remove_cover`), and trash management (`list_trash`/`empty_trash`/`expire_trash`).
  - **Calibre stays truthful.** Every row-level mutation queues OPF resync in `metadata_dirtied`; renames re-lay the on-disk layout (the book directory and format stems move with the rows); format writes queue FTS re-extraction in the sidecar and a pages rescan in `books_pages_link` (the rescan is independent of the sidecar).
- **Context manager.** `CalibreDB` supports `with` statements for automatic cleanup of snapshot files.
- **Zero dependencies.** Pure Python 3.14+ stdlib (`sqlite3`, `re`, `json`, `unicodedata`).

The package includes inline types for static analysis. `compile_search()` returns a frozen `CompiledQuery` for upfront validation, field introspection, and candidate-scoped evaluation without hydrating book rows. Combine queries from the same engine with `&`, `|`, and `~`. `WritableCalibreDB` provides single-entry virtual-library CRUD (`virtual_library_add`/`rename`/`delete`). Version 3.0.0 removed the ANSI styling helpers, `transaction()`, `custom_column_links()`, and `calibre_rating_to_stars()`; use frontend styling, `batch()`, `get_all_link_maps_for_book()`, and `normalize_rating()`. Read the untagged share from `GenreDistribution.untagged`.

### Search quoting and regex

The grammar is Calibre's, quoting rules included: only double quotes
(`"..."`) and super-quotes (`"""..."""`) quote a value. Single quotes are
ordinary characters, and unquoted `(` / `)` are boolean grouping operators,
so single quotes inside the search expression cannot protect regex grouping
characters. Shell single quotes around the entire expression are fine: the
shell removes them before passing the expression to the parser. Keep the
shell quoting outermost and the grammar quoting innermost:

```sh
cquarry --search 'tags:"~(Fantasy|SciFi)" or authors:"~(Le Carré)"'
```

(The expression is frontend-agnostic: that command is CalibreQuarry's CLI
passing it to `db.search()`, and Calibre's own search box parses it the
same way.)

The `~` regex marker rides the location either way: `tags:~pat` and the
quoted `tags:~"multi word pat"` both parse as regex queries (the quoted
form split into an implicit AND and matched nothing before v1.29.6; the
same now holds for `^`, `=.`, `=..`, and the relational prefixes, whose
operator is kept rather than dropped like upstream's). Alternations are
unanchored (`~Thriller` also matches a `Crime Thriller` tag), and regex
values compare raw: accent-insensitive matching (é matching e) belongs to
the default contains form and to `=` only, so spell accented names the way
the library stores them.

## API at a glance

The full per-method reference lives in [API.md](https://github.com/VirInvictus/cquarry/blob/main/API.md). One line per module:

| Module | What it is |
|--------|------------|
| `cquarry.db` | The read-only database layer (`CalibreDB`): hydrated rows, single-entity fetches, format/cover resolution, custom columns, preferences, annotations and progress extractors, VL/saved-search resolution, the restricted tag browser (`get_categories`), and the composed `get_book_dossier()` deep fetch. |
| `cquarry.search` | The lexer/parser/evaluator porting Calibre's search grammar; usable standalone behind the `MetadataProvider` protocol. |
| `cquarry.helpers` | Domain utilities: rating conversion, comment sanitization, author display (including the unpiped-author and identifier-link helpers), series gaps, image dimension sniffing, the ISBN family (`isbn_normalize`, `isbn_check_digit_is_valid`, `to_isbn13`), and `tag_rollup`. |
| `cquarry.catalogue` | Capture logical catalogue evidence and compare it against an explicit change policy. |
| `cquarry.virtual_libraries` | Inspect definition dependencies, exchange definitions and layout, and analyze scoped membership. The writable handle previews and applies strict preference changes. |
| `cquarry.integrity` | The shared library-integrity predicates: untagged, unrated, authorless, formatless, coverless, missing cover files, deprecated formats, low-res covers, duplicates, failed text extractions, series gaps, plus the metadata-quality trio (invalid UUIDs, sentinel pubdates, bad language codes) and the extra-side disk walk (`check_library_disk`). `run_integrity_checks()` runs any of them over a selection and returns one report. |
| `cquarry.curation` | Read-only evidence for curating a batch: tag precedents by author, series neighbours and conflicts, and possible duplicate or alternate editions, each citing its books. |
| `cquarry.fulltext` | Content search that checks extracted text against the files on disk, and says "no matches" only when everything in scope was checked. |
| `cquarry.graph` | Exact links between books, authors, series, tags, and custom values, with bounded traversal and paging. |
| `cquarry.expected_series` | Compare held books with a series list you supply, including unreleased, optional, and omnibus entries. |
| `cquarry.reading_state` | What reading state exists for one book format (annotations, bookmarks, last-read positions, viewer storage), tied to the file's SHA-256, with digest snapshots, an anchor-map diff that says when a replacement must hold, and a replacement impact check. |
| `cquarry.locators` | Typed passage locators (EPUB CFI, text offset, PDF page, DjVu page) verified against the exact bytes on disk, with bounded quote witnesses and injected resolution. |
| `cquarry.observations` | Canonical annotation observations keyed by native id and full scope, with privacy-default text handling, witness-digested excerpts and notes, and identity-based comparison that never mistakes a partial snapshot for deletions. |
| `cquarry.safe_export` | The explicit safe profile for reading evidence: escaped Markdown projections with quote and note witnesses, and stored note HTML rebuilt from an allowlist with bounded, coverage-named attachments. |
| `cquarry.recovery` | Read-only inspection of interrupted write transactions: the durable journal directory, each record's classification, and the recovery plan, without a write handle. |
| `cquarry.preservation` | The preservation-event contract: an append-only receipt ledger with canonical serialization, chain verification, import/export, and pinned synthetic vectors. |
| `cquarry.relations` / `cquarry.writerelations` (since 3.10.0) | The opt-in bibliographic relationship catalogue: LRM-lite identities bound by book UUID, typed edges with evidence and provenance, reviewed-or-rejected candidates that never flip, and byte aliases. Reads are strictly `mode=ro` with missing sidecars as recorded coverage; writes sit behind `initialize()` plus a `batch()` gate with strict vocabulary refusals. |
| `cquarry.citations` (since 3.11.0) | Stable edition-bound citations: `cit-<uuid8>-<entity8>` keys, book-shaped CSL-JSON with absent facts as absent keys, a conservative BibTeX projection with role-aware names, and an explicit loss list. |
| `cquarry.versionrepo` (since 3.12.0) | The opt-in, separately rooted version repository: content-addressed immutable objects, immutable manifests with recorded role history, digest-verified restore into new copies, and a dry-run-only retention plan. The root is refused inside a Calibre library. |
| `cquarry.analytics` | Shared derivations: addition timeline, per-author stats, rating distribution, genre distribution (hierarchical tag shares), virtual library (wing) overlap. |
| `cquarry.write` | The opt-in mutation path (`WritableCalibreDB`): trigger-safe setters, `batch()` transactions, `remove_book` and the restore-from-trash family, the `add_book` creation path, typed preference writes (saved searches, virtual libraries, user categories), and the FTS queue/maintenance verbs. Every row mutation queues OPF resync. |
| `cquarry.annotations` | Pure-stdlib EPUB CFI reading-order sort keys (`cfi_sort_key`, `annotation_sort_key`, `sort_annotations`) and `ChapterGroup` Markdown/plain-text annotation export. |
| `cquarry.template` | Scoped minimal read-only composite/template evaluator (`{field}`, `{field:format}`, `ifempty`/`strcat`/`list_union`/`switch`), also wired into composite custom-column searches. |
| `cquarry.writenotes` | The opt-in notes-sidecar write tier (since 2.15.0): stdlib plan/snapshot/verify around a shipped runner dispatched through `calibre-debug -e`; colname normalization, note set/update/delete-and-retire, orphan re-points, and resource GC. |
| `cquarry.opf` (since 2.7.0) | OPF metadata render and parse for the backup/exchange/recovery lanes. |
| `cquarry.export` (since 2.7.0) | Collision-checked outside-library export planning over the scoped template evaluator. |
| `cquarry.config` | Saved database-path configuration (`~/.config/cquarry/config.json`). |

The opt-in write module also exposes `create_library()`, `clone_library()`,
and `restore_database()`. Preview recovery with `dry_run=True` before
rebuilding a catalogue from its OPFs.

Use `WritableCalibreDB.dry_run()` to preview a batch of metadata edits
and deferred file operations. The returned plan includes typed changes
and the books affected through shared entities.

## Development

CI runs the full Linux suites on Python 3.14 and 3.15. It also tests the
installed wheel on Linux, macOS, and Windows on Python 3.14. The publish
workflow reuses the installed-wheel check.

Run the suite from the checkout with Python 3.14 or later.

```sh
PYTHONPATH=src python -m unittest discover -s tests
```

CI also runs `PYTHONPATH=src python -m pytest tests/ -q` on Python 3.15.
The test suite checks the seven version files (plus the release tag). The publish workflow also
checks the release tag against the package version.

See [spec.md](https://github.com/VirInvictus/cquarry/blob/main/spec.md) for the full contract and [roadmap.md](https://github.com/VirInvictus/cquarry/blob/main/roadmap.md) for planned work.

## Acknowledgements

[Carrel-calibre-web](https://github.com/VirInvictus/Carrel-calibre-web) is a fork of
[calibre-web](https://github.com/janeczku/calibre-web) that uses cquarry as its search and
virtual-library engine. Features proven there flow back into cquarry (the data-layer extraction closed with the fork on 2026-09-04);
calibre-web's original authors deserve the credit for the web experience that fork builds on.

## Support

If cquarry is useful to you and you'd like to chip in:

- liberapay · [liberapay.com/bdkl](https://liberapay.com/bdkl/)
- bitcoin
  ```
  bc1qkge6zr45tzqfwfmvma2ylumt6mg7wlwmhr05yv
  ```

## License

MIT. See [LICENSE](https://github.com/VirInvictus/cquarry/blob/main/LICENSE).
