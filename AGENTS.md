# AGENTS.md (cquarry)

Per-project guidance. Overrides the global file where they conflict.

## What this is
The canonical SQLite database layer and search grammar engine for Calibre; every read path is strictly read-only, and writes exist only behind the explicit opt-in modules (`cquarry.write` for metadata.db, `cquarry.writenotes` for the notes sidecar, `cquarry.writerelations` for the relationship catalogue, `cquarry.versionrepo` for the separately rooted repository). Extracted from CalibreQuarry to serve as a shared backend for Hermitage, Wings (Carrel), bindery-cli, the CalibreQuarry CLI, and cquarry-plugins.

## Hard constraints
- **No external dependencies.** Must run on pure Python 3.14+ standard library (`sqlite3`, `re`, `json`).
- **Read-only by design.** `CalibreDB` NEVER writes to `metadata.db`. The sanctioned mutation paths are the separate opt-in modules `cquarry.write.WritableCalibreDB` (metadata.db), `cquarry.writenotes` (notes sidecar, delegated through Calibre's own interpreter), `cquarry.writerelations` (the `.calrelations/relations.db` catalogue), and `cquarry.versionrepo` (the separately rooted repository); never add write methods to `CalibreDB`, and never import a write module from read-only code.
- **Perfect Parity.** `cquarry.search.SearchEngine` must behave exactly like Calibre's native search bar. This includes edge cases like implicit AND evaluation, dot-delimited hierarchical tag search, identifier routing, exact match prefixing (`=`) with `.`/`..` component modifiers on every text field, multi-valued count operators (`tags:#>3`), language canonicalization, and strict errors for unknown virtual libraries / saved searches. Documented deviations live in spec.md §5; do not silently add more.
- **Performance.** `get_all_books()` executes an optimized 6-JOIN query over `books` and hydrates the list-typed fields in Python, then caches it. `SearchEngine` queries the cache, rarely the disk.
- **Error surfaces follow the workspace CLI machine-surface contract** (`~/.gitrepos/AGENTS.md`, Throughlines): strict typed errors (`ParseException` for search-grammar failures, `ValueError` with available-names messages for unknown VL/saved-searches) instead of silent wrong answers, and never a traceback for a contract violation. The CLI front ends over this library (CalibreQuarry) carry the exit-contract half of the contract.

## Write safety
- Keep SQLite mutations in the opt-in `WritableCalibreDB`; use disposable test libraries for write coverage.
- `batch()` owns commit. Inner write verbs must not commit it early. Keep database and filesystem changes under the same batch boundary; journal reversible filesystem moves and compensate on failure.
- Preserve collision checks, path containment, and Calibre's OPF resync/dirtied-queue behavior. Read the relevant contract in [docs/programmer-contracts.md](docs/programmer-contracts.md) before changing files, paths, formats, trash, or custom columns.
- `replace_format_file()` and `update_path()` queue reversible file changes before SQLite commits. A failed commit restores the prior files. Follow-up work uses the post-commit queue.
- `get_entity_notes()` opens `.calnotes/notes.db` read-only. `search_annotations()` and `annotation_search_count()` query the annotation indexes. Rebuilding those indexes belongs to `WritableCalibreDB.reindex_annotations()`.
- Entity-note resources use validated hashes or `calres://` URIs and paths contained inside the library. Use `batch()` for new transaction code and keep terminal styling in the frontend.

## Library interchange and previews

- `cquarry.opf` renders and parses OPF metadata, and `cquarry.export` plans outside-library copies with collision checks. The writer installs backups and fresh trash OPFs through its file journal.
- `cquarry.write` owns annotation import and tombstones, native v28 creation and cloning, and OPF-backed recovery. Test lifecycle changes on disposable libraries.
- `WritableCalibreDB.dry_run()` uses an in-memory catalogue and reports deferred file operations. Keep eager filesystem verbs outside the preview and never commit the preview transaction.

## Testing
Run against the source tree, not a stale installed copy:
```sh
PYTHONPATH=src python -m pytest tests/ -q
```
`pyproject.toml` puts `src` on pytest's import path, so a bare `python -m pytest` from the checkout tests the source too. Everything else needs the explicit `PYTHONPATH=src`, including `python -m unittest discover -s tests`, or it imports whatever cquarry is installed. `tests/wheel_smoke.py` is the opposite check: it installs the built wheel and must not see the source tree.

CI also gates on lint, so run both before pushing:
```sh
ruff check .
ruff format --check .
```
CI runs stdlib unittest on Python 3.14, pytest on Python 3.15, and the installed wheel on Linux, macOS, and Windows. `tests/wheel_smoke.py` runs the README's "Read a catalogue" and "Try a write on a disposable library" examples, so keep those headings and code blocks runnable.

## Release flow

Implementation or review alone is not release authorization. Before starting a release batch, confirm the target branch, version, and which pushes, tags, publications, and issue closures are in scope. Verify CI on the exact release commit before tagging, and verify publication before closing issues as shipped.

Commit and push verified work (the standing push grant in the global file; force-pushes still need approval), wait for CI to go green, then tag: annotated `vX.Y.Z` at the release commit, message = that release's `## vX.Y.Z` patchnotes entry verbatim (`--cleanup=verbatim`; the full tag procedure lives in `~/.zcode/AGENTS.md`). The PyPI publish rides the tag; the downstream repos in the Cross-Repo Implementation Rule pick up the new floor in their own waves.

Seven files carry the version, and `tests/test_version_sync.py` checks that they agree: `VERSION`, `pyproject.toml`, `src/cquarry/__init__.py`, `src/cquarry/config.py`, `spec.md`, `API.md`, and the top entry of `patchnotes.md`. Add the release's row to the `roadmap.md` ledger too, which no test checks.

## Cross-Repo Implementation Rule
If any major update or new feature is added to `cquarry`, you MUST immediately assess and implement it throughout `~/.gitrepos/CalibreQuarry`, `~/.gitrepos/bindery-cli`, `~/.gitrepos/Hermitage`, `~/.gitrepos/Carrel-calibre-web`, and `~/.gitrepos/cquarry-plugins` if the update logically fits their respective domains. Keep the entire Calibre ecosystem synchronized with `cquarry`'s latest capabilities.

## Programmer-facing contracts

Read [the programmer contracts](docs/programmer-contracts.md) for the affected code before changing read/write behavior, data shape, schema assumptions, or search semantics. See [spec.md](spec.md) for the documented contract and [API.md](API.md) for per-method behavior.

## Layout

One line per module. [API.md](API.md) has the signatures and [spec.md](spec.md) §3 has the contracts; put new detail there, not here.

Read side (never imports a write module; `recovery.py` is the one exception):
- `db.py`: `CalibreDB`, assembled from `_db_snapshot.py`, `_db_hydration.py`, `_db_annotations.py`, `_db_categories.py`, and `_db_search_provider.py`.
- `search.py`: Lexer, parser, and evaluator for Calibre's search grammar, plus `CompiledQuery`.
- `helpers.py`: Shared domain helpers for ratings, authors, title sort, ISBNs, tags, images, and safe paths.
- `template.py`: The scoped composite-template evaluator.
- `annotations.py`: EPUB CFI sort keys and Markdown or text rendering of annotations.
- `integrity.py`: Library-integrity predicates. Add a new predicate to `INTEGRITY_CHECKS` too, which a test enforces.
- `analytics.py`: Derivations over the cached rows. Formatting stays in the frontends.
- `catalogue.py`: Catalogue evidence snapshots and the policy-based diff.
- `virtual_libraries.py`: Definition graph, portable definitions, and membership analysis.
- `curation.py`: Batch curation evidence, and pairs of similar entity names. It cites books or entities and never proposes values.
- `fulltext.py`: Extracted-text coverage and search, checked against the current file bytes.
- `graph.py`: Bounded traversal of the link tables by row ID.
- `expected_series.py`: Comparison with a series list the caller supplies.
- `reading_state.py`: Format-scoped reading-state snapshots and the replacement diff. Its verdict never gates a write.
- `locators.py`: Passage locators bound to one representation digest. It never parses book markup.
- `observations.py`: Canonical annotation observations and their comparison by identity.
- `safe_export.py`: The escaped and allowlisted projections beside the unchanged parity exports.
- `citations.py`: Edition-bound citation records, CSL-JSON, and BibTeX.
- `relations.py`: Reader for the relationship catalogue.
- `recovery.py`: Read-only inspection of interrupted write transactions.
- `preservation.py`: The append-only receipt ledger, which writes only the file its caller names.
- `opf.py`: OPF render and parse, plus contributor evidence.
- `export.py`: Collision-checked export outside the library.
- `bagit.py`: BagIt export through the same plan, and read-only verification that needs no library.
- `config.py`: Default paths, the saved database path, and `CALIBRE_RATING_SCALE`.

Opt-in writers (none imports another):
- `write.py`: `WritableCalibreDB` for `metadata.db`, assembled from `_write_tx.py`, `_write_entities.py`, `_write_custom_columns.py`, `_write_paths.py`, `_write_trash.py`, `_write_extras.py`, `_write_books.py`, `_write_prefs.py`, `_write_annotations.py`, `_write_merge.py`, and `_write_opf.py`.
- `_write_library.py` and `_write_schema.py`: Library creation, cloning, and recovery over the v28 schema.
- `_write_preview.py`: The `dry_run()` change-plan shapes.
- `_write_recovery.py`: The crash-durable write journal.
- `writenotes.py`: The notes-sidecar tier, delegated through `calibre-debug`. `_writenotes_runner.py` runs only in Calibre's interpreter and is never imported here.
- `writerelations.py`: Writer for the relationship catalogue.
- `versionrepo.py`: The separately rooted version repository, and its BagIt export and verified import. Its root is refused inside a Calibre library.

Shared and packaging:
- `_atomic_files.py`: The atomic-write helper. `_internal.py`: Canonical JSON, SHA-256 digests, and small shared checks.
- `py.typed`: The PEP 561 marker.
- `tests/`: Fixture-based tests. Shared write fixtures live in `_write_fixtures.py`.
