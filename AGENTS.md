# AGENTS.md (cquarry)

Per-project guidance. Overrides the global file where they conflict.

## What this is
The canonical SQLite database layer and search grammar engine for Calibre; every read path is strictly read-only, and writes exist only behind the explicit opt-in modules (`cquarry.write` for metadata.db, `cquarry.writenotes` for the notes sidecar). Extracted from CalibreQuarry to serve as a shared backend for Hermitage, Wings (Carrel), bindery-cli, the CalibreQuarry CLI, and cquarry-plugins.

## Hard constraints
- **No external dependencies.** Must run on pure Python 3.14+ standard library (`sqlite3`, `re`, `json`).
- **Read-only by design.** `CalibreDB` NEVER writes to `metadata.db`. The sanctioned mutation paths are the separate opt-in modules `cquarry.write.WritableCalibreDB` (metadata.db) and `cquarry.writenotes` (notes sidecar, delegated through Calibre's own interpreter); never add write methods to `CalibreDB`, and never import either write module from read-only code.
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
Run with the source tree on the path so you exercise this repo, not a stale installed copy:
```sh
PYTHONPATH=src python -m pytest tests/ -q
```
(The bare `python -m pytest` picks up whatever cquarry is pip-installed in the environment; check its version if results look stale.)

## Release flow

Implementation or review alone is not release authorization. Before starting a release batch, confirm the target branch, version, and which pushes, tags, publications, and issue closures are in scope. Verify CI on the exact release commit before tagging, and verify publication before closing issues as shipped.

Commit and push verified work (the standing push grant in the global file; force-pushes still need approval), wait for CI to go green, then tag: annotated `vX.Y.Z` at the release commit, message = that release's `## vX.Y.Z` patchnotes entry verbatim (`--cleanup=verbatim`; the full tag procedure lives in `~/.zcode/AGENTS.md`). The PyPI publish rides the tag; the downstream repos in the Cross-Repo Implementation Rule pick up the new floor in their own waves.

## Cross-Repo Implementation Rule
If any major update or new feature is added to `cquarry`, you MUST immediately assess and implement it throughout `~/.gitrepos/CalibreQuarry`, `~/.gitrepos/bindery-cli`, `~/.gitrepos/Hermitage`, `~/.gitrepos/Carrel-calibre-web`, and `~/.gitrepos/cquarry-plugins` if the update logically fits their respective domains. Keep the entire Calibre ecosystem synchronized with `cquarry`'s latest capabilities.

## Programmer-facing contracts

Read [the programmer contracts](docs/programmer-contracts.md) for the affected code before changing read/write behavior, data shape, schema assumptions, or search semantics. See [spec.md](spec.md) for the documented contract and [API.md](API.md) for per-method behavior.

## Layout
- `src/cquarry/db.py` (assembled from private read-only mixins `_db_snapshot.py`, `_db_hydration.py`, `_db_annotations.py`, `_db_categories.py`, `_db_search_provider.py` since 1.32.0, issue #36; never imports any write module): `CalibreDB` connection management, snapshot handling for locked databases (a consistent sqlite backup-API copy behind `SNAPSHOT_LEASH`, with `_backup_into` retrying transient `SQLITE_IOERR`; `backup_to(dest, *, leash=...)` and `external_changes_detected()`), book hydration, single-entity/composed reads (`list_books()` with per-field sort directions; the entity-note reader resolves resource hashes and `calres://` attachments; read-only SQLite open and snapshot cleanup share a connection helper), FTS sidecar and `.calnotes/notes.db` reads, annotations (incl. `get_annotations(sort_by_cfi=True)` and `export_annotations_markdown()`), `get_categories(book_ids=None, sort="name", *, include_composites=False)` (sorts `"name"`/`"popularity"`/`"rating"`, language-aware `title_sort` on custom series, `author_to_author_sort` on `display.is_names` columns, `categories_using_hierarchy` `.` -> `\t` ordering), and the `MetadataProvider` search implementation (composite columns wire into `#label:query` and bare-term search via `cquarry.template`, cached lazily per book and cleared by `refresh()`; `display.is_names` columns split on `&`).
- `src/cquarry/annotations.py` (since 1.32.0, issue #35): Pure-stdlib EPUB CFI reading-order sort keys (`cfi_sort_key`, `bookmark_sort_key`, `highlight_sort_key`, `annotation_sort_key`, `sort_annotations`) and `ChapterGroup` Markdown/plain-text renderer (`format_annotation_timestamp`, `render_highlight_as_text`, `render_bookmark_as_text`, `annotations_to_markdown`).
- `src/cquarry/catalogue.py`: Read-only catalogue evidence and policy-based diff. Capture uses a read transaction. Optional sidecars have independent snapshots, and plaintext details require explicit book IDs.
- `src/cquarry/virtual_libraries.py`: One catalogue view for dependency inspection, portable definitions, and membership analytics. The writable handle applies strict plans through native preference rows after revalidation under the write lock.
- `src/cquarry/template.py` (since 1.31.0; quoted-comma fix 1.32.0, issue #35): Scoped minimal read-only composite/template evaluator (`evaluate_template`, `TemplateError`) for `{field}`, `{field:format}`, and `ifempty`/`strcat`/`list_union`/`switch`.
- `src/cquarry/search.py`: Lexer, AST Parser, and Evaluator for Calibre's search grammar (incl. saved-search interpolation, count operator, lang canonicalization, grouped search terms, `@Name` user categories, and composite/is_names custom columns). `CompiledQuery` supports `&`, `|`, and `~` composition. Regex checks use `safe_regex`.
- `src/cquarry/helpers.py`: Common domain-specific logic (star ratings, JPEG/PNG header sniffing, author normalization incl. `author_to_author_sort`, `strip_html`, `tags_to_tree`, `tag_rollup`, language-aware `title_sort` + `PER_LANGUAGE_TITLE_SORT_ARTICLES` + `get_title_sort_pat`, `safe_data_relpath` shared by `db` and `write`, the ISBN family, `unpipe_author`, `IDENTIFIER_LINKS` + `identifier_link()`).
- `src/cquarry/integrity.py`: Pure library-integrity predicates over the cached rows (`find_untagged` … `find_series_gaps`, plus the metadata-quality trio, `find_duplicate_groups`, `find_missing_format_files`, and `check_library_disk`). No SQL of their own; since 1.30.0 (issue #31) the disk predicates ride the bulk helpers (`format_path_index`'s one query; cover paths joined from the rows, `get_image_size` for the sniff). `run_integrity_checks()` (2.24.0, issue #339) runs the `INTEGRITY_CHECKS` registry; add new predicates to the registry too, which a test enforces.
- `src/cquarry/curation.py` (since 2.24.0, issue #299): Batch curation evidence (`curation_dossiers()`, `author_precedents()`) over one indexed pass of the cached rows. It cites books and never proposes values.
- `src/cquarry/fulltext.py` (since 2.25.0, issue #305): Extracted-text coverage and search bound to current file bytes. Opens its own short-lived sidecar handle.
- `src/cquarry/graph.py` (since 2.25.0, issue #307): Link-table projection and bounded traversal by row ID.
- `src/cquarry/expected_series.py` (since 2.25.0, issue #309): Comparison with a caller-supplied series list, using the matching in `curation.py`.
- `src/cquarry/reading_state.py` (since 3.1.0, issue #301): Format-scoped reading-state snapshots tied to the book UUID and file SHA-256 (`snapshot_reading_state`, `snapshot_digest`), the caller-mapping diff (`diff_reading_state`) whose `hold_required` is a verdict, never a gate, and `format_replacement_impact`. Missing or unreadable source tables are recorded coverage, never empty answers (#285).
- `src/cquarry/locators.py` (since 3.1.0, issue #306): Typed passage locators bound to one representation digest (`make_locator`, `PassageLocator`), disk-verified `verify_locator` with injected `AnchorResolver` resolution, offset-convention math (`utf16_units`/`codepoint_index`), and `locators_from_snapshot`. Never parses book markup; printed labels are recorded, never inferred.
- `src/cquarry/observations.py` (since 3.2.0, issue #310): Canonical annotation observations keyed by native id plus scope (`observe_annotations`, `ObservationSet`); the representation digest is recorded, not identity. Text (excerpt and note) only with `include_text=True`; comparison keys on identity, never text (`compare_observations`), and absence from partial snapshots is never deletion.
- `src/cquarry/safe_export.py` (since 3.2.0, issue #311): The explicit safe projection beside the unchanged parity exports: `escape_markdown_literal`/`render_safe_markdown` (witnessed quotes and notes, no structural Markdown survives) and `render_safe_note_html` (allowlisted note HTML, event handlers/remote resources/link targets dropped, bounded `calres://` inlining with named coverage).
- `src/cquarry/_write_recovery.py` (since 3.3.0, issue #303): The crash-durable write journal: fsynced intents in `<library>/.cquarry-journal/` before destructive steps of format swaps and `update_path()` repairs, a durable committed marker after SQLite confirms, explicit `recovery_status()`/`recover_interrupted()` verbs, `RecoveryPendingError` blocking on affected books, and held records that are never touched. Rename-setter closures are future expansion. Read-side companion `src/cquarry/recovery.py`.
- `src/cquarry/analytics.py`: Pure derivations over the cached rows (`addition_timeline`, `author_stats`, `rating_distribution`, `genre_distribution`, `vl_overlap` with `max_arity`). Formatting stays in the frontends.
- `src/cquarry/write.py` (assembled from private write-side mixins since 1.32.0, issue #36: `_write_tx.py`, `_write_entities.py`, `_write_custom_columns.py`, `_write_paths.py`, `_write_trash.py`, `_write_extras.py`, `_write_books.py`, `_write_prefs.py`; `_write_annotations.py` is older, since 2.6.0, and `_write_opf.py` since 2.7.0; `__all__` re-exports the preview shapes `ChangePlan`/`FieldDiff`/`FileOperation`/`SetDiff` from `_write_preview.py`, `FormatInstallReceipt` from `_write_books.py`, `register_udfs`/`uuid4`/`title_sort`, and the lifecycle trio `clone_library`/`create_library`/`restore_database` from `_write_library.py`): Opt-in `WritableCalibreDB` + `register_udfs()` for trigger-safe writes, `batch()`/`_write_tx()` savepoint transactions, entity CRUD/renames (`rename_entity()` accepts a book scope), custom-column DML/DDL (`display.is_names` `&` splitting on bare-string write), NFKD ASCII path transliteration and language-aware `title_sort` on `add_book`/`update_title`, `add_book(..., apply_defaults=True)` honoring `new_book_tags` and custom-column `display.default_value` (`copy_book_from_library` passes `apply_defaults=False`), `replace_format_file()`/`update_path()` journaling file changes through the write batch, `reindex_annotations()`, `maintain()`, FTS queue verbs, trash lifecycle/restore, extra-files verbs, blob writers, pending-file inspection and retry (`pending_file_operations()` and `flush_pending_file_operations()`), and typed preference writers including `virtual_library_*`. Separate module by design (spec §3.6).
- `src/cquarry/opf.py` (since 2.7.0): OPF metadata render (`metadata_to_opf`) and parse (`parse_opf`), plus contributor evidence since 2.23.0 (`OPFContributor`, `contributor_authors`), for the backup/exchange/recovery lanes.
- `src/cquarry/export.py` (since 2.7.0): Collision-checked outside-library export planning (`plan_export`) over the scoped template evaluator.
- `src/cquarry/writenotes.py` + `src/cquarry/_writenotes_runner.py` (since 2.15.0, issue #157): The opt-in notes-sidecar tier: plan/snapshot/verify in stdlib, writes delegated through `calibre-debug` (the runner exists only for Calibre's interpreter and is never imported by cquarry).
- `src/cquarry/_write_schema.py`: The v28 `initialize_schema` behind library creation and recovery.
- `src/cquarry/_atomic_files.py`: The shared atomic-write helper (`_atomic_output`) behind config saves, preference writes, path repair, and extra-file placement.
- `src/cquarry/py.typed`: The PEP 561 marker (since 2.1.0).
- `src/cquarry/config.py`: Default paths and `CALIBRE_RATING_SCALE`.
- `tests/`: Fixture-based database, search, and write tests. CI runs stdlib unittest on Python 3.14 and pytest on Python 3.15.
- `API.md`: The full per-method reference (moved out of the README in 1.8.0); keep it in sync when the API changes.
