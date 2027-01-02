<div align="center">
  <img src="https://raw.githubusercontent.com/VirInvictus/cquarry/main/logo.svg" width="96" height="96" alt="cquarry logo"/>
  <h1>cquarry</h1>
  <p>Dependency-free Python engine for managing and preserving Calibre ebook libraries.</p>
  <p><a href="https://pypi.org/project/cquarry/"><img alt="PyPI" src="https://img.shields.io/pypi/v/cquarry"></a>
     <a href="https://pypi.org/project/cquarry/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/cquarry"></a>
     <a href="https://github.com/VirInvictus/cquarry/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/VirInvictus/cquarry/actions/workflows/ci.yml/badge.svg"></a>
     <a href="https://github.com/VirInvictus/cquarry/blob/main/LICENSE"><img alt="MIT License" src="https://img.shields.io/pypi/l/cquarry"></a>
     <img alt="zero dependencies" src="https://img.shields.io/badge/dependencies-zero-39ace0"></p>
</div>

cquarry is a dependency-free Python library for building applications that manage and preserve Calibre ebook libraries. Search metadata with Calibre's query language, reuse virtual libraries and saved searches, analyze collections, and verify full-text search coverage. Work with annotations, reading positions, bibliographic relationships and edition-bound citations. Export checksum-verified archives, track catalogue changes and retain earlier book versions. Catalogue access is read-only by design; separate opt-in APIs support previewable edits, transactions and interrupted-write recovery.

This library powers [CalibreQuarry](https://github.com/VirInvictus/CalibreQuarry) (CLI/TUI), [Hermitage](https://github.com/VirInvictus/Hermitage) (GTK4 gallery), [Carrel-calibre-web](https://github.com/VirInvictus/Carrel-calibre-web) (web reader), [cquarry-plugins](https://github.com/VirInvictus/cquarry-plugins), and [bindery-cli](https://github.com/VirInvictus/bindery-cli) (EPUB repair & audit). By centralizing the search grammar parser and metadata access, cquarry evaluates virtual library definitions and search queries consistently across frontends.

Not sure which of these a job needs? [Which Calibre tool do I need?](https://virinvictus.github.io/calibre-tools/) compares them.

## Architecture and safety

Reading and writing are separate. `CalibreDB` opens `metadata.db` read-only (`?mode=ro`)
and has no write methods. If Calibre has the database locked, it reads from a consistent
temporary snapshot instead. Changing anything in a library means importing one of the
opt-in modules, and each owns one store:

| Module | What it changes | How it protects your data |
|--------|-----------------|---------------------------|
| `cquarry.db` and the other read modules | Nothing in the library | Read-only connections and snapshots |
| `cquarry.write` | `metadata.db` and the book files | `batch()` transactions, `dry_run()` previews, and a journal for recovering interrupted writes |
| `cquarry.writenotes` | Entity notes in `.calnotes/notes.db` | Plan, snapshot, apply, and verify, using Calibre's own code through `calibre-debug` |
| `cquarry.writerelations` | The relationship catalogue in `.calrelations/relations.db` | Explicit `initialize()`, then `batch()` transactions |
| `cquarry.versionrepo` | A version store outside the library | Refuses a root inside a Calibre library, and never edits a stored object |

Export, preservation receipts, and saved settings write files too, but only outside the
catalogue: the export folder or ledger file you name, and `~/.config/cquarry/config.json`.

## Installation

Requires Python 3.14 or newer and nothing else. Only `cquarry.writenotes` needs Calibre
installed, for `calibre-debug`. The `cquarry` package is a Python library; install
`calibrequarry` for the `cquarry` command. In a virtual environment:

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

## Capabilities

### Reading and search

- **Calibre's search language.** Boolean logic, field prefixes, date math, hierarchical tags, custom columns, identifiers, counts (`tags:#>3`), saved searches, and nested virtual libraries. An invalid query raises `ParseException` instead of returning a wrong answer. [spec.md](https://github.com/VirInvictus/cquarry/blob/main/spec.md) lists the few deliberate differences.
- **Reusable queries.** `compile_search()` returns a frozen `CompiledQuery` that you can inspect, evaluate against a set of books, and combine with `&`, `|`, and `~`.
- **Complete book rows.** Authors, series, tags, ratings, identifiers, formats, covers, page counts, and custom columns, including computed columns for a [supported template subset](https://github.com/VirInvictus/cquarry/blob/main/API.md#minimal-composite-templates-from-cquarrytemplate-since-1310).
- **Sidecar data.** Annotations, reading positions, entity notes, and the text Calibre extracted for full-text search.
- **Long-lived connections.** `external_changes_detected()` reports when another program has changed the library, and `refresh()` clears the caches. If the connection is on a snapshot, reopen it to see current data.

### Audits, analytics, and curation

- **Library checks.** Missing metadata, covers, and files, duplicates, series gaps, bad language codes, and files on disk that the catalogue doesn't know about. `run_integrity_checks()` returns one report.
- **Statistics.** Additions over time, author and genre breakdowns, ratings, and virtual library overlap.
- **Curation evidence.** Tag precedents, series conflicts, possible duplicate editions, and gaps against a series list you supply. Each finding names the books behind it.
- **Similar names.** Author, tag, series, and publisher names that may be two spellings of one thing, listed for you to review.
- **Change tracking.** Catalogue snapshots compared under a policy you choose, plus dependency and membership analysis for virtual libraries.

### Reading evidence, citations, and preservation

- **Reading state.** Annotations and positions tied to the exact bytes of one file, with a check on what replacing that file would affect.
- **Passage locators.** EPUB, PDF, and DjVu positions with a bounded quote to verify against.
- **Safe exports.** Annotations in EPUB reading order as Markdown or plain text, with an escaped profile for untrusted content.
- **Citations.** Edition-bound records as CSL-JSON and BibTeX, with a list of what each format couldn't carry.
- **Portable archives.** Books exported as a standard BagIt folder with checksums, which can be checked years later without the library.
- **Preservation.** An append-only receipt ledger, a catalogue of works and editions, and content-addressed storage for past versions of a file.

### Opt-in writes and recovery

- **Metadata.** Titles, authors, series, tags, ratings, languages, identifiers, comments, covers, custom columns, saved searches, and virtual libraries.
- **Books and formats.** Add or remove books, replace a format, restore from trash, and repair paths after a rename.
- **Whole libraries.** `create_library()`, `clone_library()`, and `restore_database()`. Pass `dry_run=True` to preview a recovery before rebuilding a catalogue from its OPF files.
- **Previews.** `WritableCalibreDB.dry_run()` reports the typed changes, the deferred file operations, and other books affected through shared authors, series, or tags.
- **Calibre stays in sync.** Changes to a book queue the OPF, full-text, and page-count updates that Calibre expects, and renames move the files on disk.
- **Interrupted writes.** After a crash, `recovery_status()` reports what was left unfinished and `recover_interrupted()` restores or completes it. Anything it can't decide is held for you.

### Search quoting and regex

Quoting follows Calibre's rules. Only double quotes (`"..."`) and super-quotes
(`"""..."""`) quote a value. Single quotes are ordinary characters, and unquoted
parentheses group boolean expressions. Put double quotes around a regex that contains
parentheses:

```python
db.search('tags:"~(Fantasy|SciFi)" or authors:"~(Le Carré)"', safe_regex=True)
```

- The `~` marker works inside or outside the quotes: `tags:~pat` and `tags:~"multi word"`
  are both regex searches.
- A regex matches anywhere in the value, so `~Thriller` also finds `Crime Thriller`.
- A regex compares accents exactly. Default and `=` searches ignore them, so `e` finds `é`.
- `safe_regex=True` rejects patterns that could take too long. Use it for untrusted input.

The [full search grammar](https://github.com/VirInvictus/cquarry/blob/main/API.md#search-grammar) is in API.md.

## Modules

[API.md](https://github.com/VirInvictus/cquarry/blob/main/API.md) documents every method.

### Core

| Module | What it does |
|--------|--------------|
| `cquarry.db` | `CalibreDB`, the read-only database layer: book rows, files and covers, custom columns, preferences, annotations, and search |
| `cquarry.search` | The search lexer, parser, and evaluator, usable on its own through the `MetadataProvider` protocol |
| `cquarry.helpers` | Shared helpers for ratings, author names, ISBNs, comments, tags, series gaps, and image sizes |
| `cquarry.template` | Evaluator for a small subset of Calibre's templates |
| `cquarry.config` | The saved database path |

### Audits, analytics, and curation

| Module | What it does |
|--------|--------------|
| `cquarry.integrity` | Library checks and the combined report |
| `cquarry.analytics` | Statistics over the catalogue |
| `cquarry.curation` | Evidence for curating a batch of books, and similar names to review |
| `cquarry.expected_series` | Compares held books with a series list you supply |
| `cquarry.graph` | Follows links between books, authors, series, tags, and custom values |
| `cquarry.fulltext` | Searches book text and reports what it couldn't check |
| `cquarry.virtual_libraries` | Virtual library dependencies, exchange, and membership |
| `cquarry.catalogue` | Catalogue snapshots and policy-based comparison |

### Reading evidence and export

| Module | What it does |
|--------|--------------|
| `cquarry.annotations` | EPUB reading order, and Markdown or plain-text annotations |
| `cquarry.reading_state` | Reading state for one exact file, and the impact of replacing it |
| `cquarry.locators` | Passage positions verified against the file's bytes |
| `cquarry.observations` | Annotation records that can be compared across snapshots |
| `cquarry.safe_export` | Escaped annotation Markdown and sanitized note HTML |
| `cquarry.opf` | Reads and writes OPF metadata |
| `cquarry.export` | Copies books out of the library with collision checks |
| `cquarry.bagit` | Exports books as a BagIt archive, and verifies any such archive |

### Preservation, relations, and citations

| Module | What it does |
|--------|--------------|
| `cquarry.preservation` | Append-only event receipts with ledger and file verification |
| `cquarry.relations` | Reads the catalogue of works, editions, and their relationships |
| `cquarry.citations` | CSL-JSON and BibTeX records with stable keys |
| `cquarry.versionrepo` | Content-addressed storage for past versions of a file, which can move in and out as BagIt archives (opt-in writer) |

### Opt-in writers and recovery

| Module | What it does |
|--------|--------------|
| `cquarry.write` | `WritableCalibreDB` for `metadata.db` and the book files |
| `cquarry.writenotes` | Writes entity notes through `calibre-debug` |
| `cquarry.writerelations` | Writes the relationship catalogue |
| `cquarry.recovery` | Inspects interrupted writes without opening the library for writing |

## Development

CI runs the full Linux suites on Python 3.14 and 3.15. It also tests the
installed wheel on Linux, macOS, and Windows on Python 3.14. The publish
workflow reuses the installed-wheel check.

Run the suite from the checkout with Python 3.14 or later.

```sh
PYTHONPATH=src python -m unittest discover -s tests
```

CI also runs `PYTHONPATH=src python -m pytest tests/ -q` on Python 3.15, and both
of these checks must pass:

```sh
ruff check .
ruff format --check .
```

The test suite checks that the seven version files agree. The publish workflow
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
