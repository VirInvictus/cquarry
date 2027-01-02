# cquarry programmer contracts

Implementation invariants for maintainers. Start with [AGENTS.md](../AGENTS.md)
for working rules and release gates. See [API.md](../API.md) for signatures,
[spec.md](../spec.md) for public behavior, and [patchnotes.md](../patchnotes.md)
for release history.

## Programmer-facing contract notes
- **Book path repair (1.34.0).** `update_path` shares Calibre layout calculation with metadata
  setters. It refuses occupied destinations and applies reversible filesystem moves under the
  existing batch commit boundary. Queued covers follow the repaired directory. Format
  replacements that depend on a pending path change use a separate batch.

- **List-typed fields.** `get_all_books()` / `get_book()` expose `authors`, `tags`,
  `languages`, `formats` as native `list[str]` (never comma-joined strings). Downstream code
  must NOT `.split(",")` them. Multi-valued custom columns are native lists end to end too
  (1.16): `field()` and `load_custom_column()` return `list[str]`, and `set_custom_column`
  treats a bare string as ONE value rather than comma-splitting it, so `Doe, John` survives as
  a single value.
- **Book IDs.** `get_book()` preserves numeric-string compatibility on cold and warm
  handles; booleans and floats raise `TypeError`. `list_books(ids=...)` and
  `items_with_notes_in_book()` require integer IDs (not booleans). Scoped evidence
  APIs using `_known_book_ids()` validate each plain integer before deduplication;
  `[1, True]` cannot silently become book 1.
- **Rows include `size`, `uuid`, `identifiers`.** `get_book()` and `get_all_books()` rows are
  shape-identical: both carry `size` = SUM(data.uncompressed_size) (may be None on odd
  schemas), per-book `uuid` ("" on schemas predating the column), and the `identifiers` EAV
  dict. Never add a field to one and not the other.
- **Catalogue values are guarded against library-folder escape (2.10.1, issue #143).**
  `books.path`, `data.format`, and `data.name` from a damaged or hostile metadata.db never
  resolve outside the library folder. Cache surfaces mirror upstream 9.21's ignore semantics:
  `get_all_books()`/`get_book()` blank an unsafe `books.path` to `""` (the book reads as
  pathless, upstream's `PathTable` shape) and skip a `data.format` row that is not a single
  safe path component, so integrity, export, and copy consumers inherit clean values. The
  format-row registrars (`add_format`/`set_format`) refuse a format value or filename stem
  that is not a single safe path component (`ValueError`; upstream's `add_format` guard plus
  cquarry's `:` rule). The per-book getters (`get_format_path`, `get_formats`, cover reads)
  keep raising `ValueError` on their own book's unresolvable rows while the bulk twins skip
  (spec §5.23). The predicates are `helpers.is_safe_book_path()`/`is_safe_file_name()`
  (upstream's shapes verbatim); `safe_data_relpath()` stays the data/-directory guard and is
  untouched.
- **Languages follow `item_order`.** A book's `languages` are ordered by
  `books_languages_link.item_order` (link-id tiebreaker); pre-`item_order` schemas degrade to
  link-id order; Calibre's ordering contract.
- **Strict VL/saved-search errors.** `search("vl:X")` raises `ParseException` when X is
  unknown; only `resolve_vl()`/`resolve_saved_search()` raise `ValueError` with an
  available-names message. Unknown field locations and unknown `@Names` match NOTHING (empty
  set); never an `all:` text sweep; that is upstream behavior too. Corrupt or non-dict
  `virtual_libraries`/`saved_searches` preference payloads degrade to empty dicts (1.16);
  reads never crash on them, and ancient schemas missing the `identifiers`/`comments` tables
  degrade on `get_book()`/`search()` exactly like `get_all_books()` does.
- **`refresh()` is the coherence boundary.** All caches are lazy and normally never
  invalidate; a long-lived holder (Hermitage/Carrel keep a connection open) must call
  `refresh()` after an external write or its caches contradict each other (and the database).
  New caches must be added to `_init_caches()` so `refresh()` covers them
  (`get_custom_columns`'s schema mapping joined them in 1.29.3, issue #21).
- **Custom-series lookup.** Check for an actual matching column before resolving a derived
  `_index` suffix. Cache the derived result under the base series label and read the index
  from the link table's `extra` value. Schemas without `extra` return `None`. The link-map
  reader fetches per-value URLs from storage.
- **Read-side O(1) paths (1.29.3, issue #21).** `get_categories` reads identifiers off the
  hydrated rows (no per-book `get_identifiers` probes); `export_rows` resolves its column list
  once; `field(book_id, "comments")` and comments-typed `_custom_value` bulk-load their whole
  table on first access (the `_annotations_text` shape), while
  `get_book(include_comments=True)` keeps the lazy `get_comments(book_id)` read, so a one-book
  fetch never pulls the table.
- **User categories search via `@Name`.** `@Name:query` mirrors upstream
  `get_user_category_matches` (exact match on each member's own location; leading `.` includes
  subcategories; `false` inverts; other query text ignored; <2-char queries match nothing).
  Groups and real fields win over same-named categories. Providers opt in via the optional
  `user_categories()` hook.
- **Raw comments are HTML.** Anything rendered must pass through `helpers.strip_html()` first.
- **Writes must queue OPF resync.** Every `WritableCalibreDB` mutation inserts the book id
  into `metadata_dirtied` (Calibre regenerates sidecar `.opf`s only for queued ids). New write
  APIs MUST route through `_touch_book()`/`_mark_dirty()`; never bump `last_modified` alone.
- **`batch()` owns the commit inside its block.** The three observable failure shapes, up front:
  (1) a CAUGHT setter failure rolls back only that setter's savepoint: the pass stays usable and later work still commits;
  (2) an exception crossing a batch boundary (an inner batch's failure, or any exception reaching the outermost exit) rolls back the whole pass and poisons it, so even a caller who catches it can never get the pass committed;
  (3) a filesystem flush error raises AFTER the catalogue committed: the SQL rows stay committed and the retry tail stays queued for the next flush, so a retry replays the file work, not the writes.
  A caught SQLite auto-rollback poisons like shape (2) and never flushes the dead transaction's deferred work (2.17.1, issue #171).
  Mechanics:
  - Inside `with wdb.batch():`, setters defer their per-call commit and skip their own
    rollback; an inner batch's exception caught by the caller still rolls back at the
    outermost exit, never commits. `_begin()`/`_commit()`/`_rollback()` guard on
    `_batch_depth`; new setters get this for free by using the helpers. Never call
    `self.conn.commit()` directly in a setter. Rollback paths catch `BaseException` (a
    Ctrl-C mid-set unwinds instead of committing a torn edit); outside a batch the
    context-manager exit rolls back whenever an exception is in flight, and its commit
    failures propagate like `batch()`'s do.
  - Savepoints (1.29.5, issue #18): every state setter runs in its own SAVEPOINT inside a
    batch (`_begin` opens it, `_commit` releases it, a caught failure rolls back to it), so a
    setter's partial SQL writes never ride the batch's commit while the pass stays usable. The
    nested-batch poisoning semantics are unchanged (a batch-level exception still poisons),
    and the batch-wrapped composite verbs (rename_entity, set_cover, the format/trash verbs,
    add_book, copy_book_from_library, merge_books, merge_book_annotations, create_custom_column, set_link_map,
    set_author_sort_name, remove_entity_everywhere) keep whole-verb atomicity with poisoning:
    a caught failure THERE still loses the pass, by design. A raw commit mid-pass (the
    caller's contract violation) makes the next `_begin` reopen the transaction, so a
    savepoint release cannot auto-commit the pass.
  - Deferred filesystem work (1.29.5, issue #16) lives on ONE causal-ordered FIFO queue
    `_pending_post_commit`, which holds typed operation records flushed in list order
    after the outermost commit. Causal order is the contract
    (a cover queued before a same-batch rename must ride the rename's move, a rename followed
    by `remove_book` must trash the renamed directory). Since 1.29.7 (issues #24, #28) the
    savepoint stack entries carry the queue watermark at open: a caught failure's `_rollback`
    trims the queue back to it, so the rolled-back setter's fs ops die with its SQL while
    earlier clean setters' entries stay; the outermost exit clears the stack defensively on
    EVERY path.
  - A FAILED outermost commit (`conn.commit()` raising SQLITE_BUSY against a held reader) is
    handled in its own arm (1.29.7): rollback, queue drop, `_batch_dirs` compensation,
    re-raise, gated on `conn.in_transaction` so an async exception landing after the commit
    returned (rows already committed) propagates untouched with the retry tail intact. A flush
    failure AFTER a successful commit keeps the committed books, and the batch state resets
    first (1.20.1: `_batch_dirs`/`_batch_poisoned` clear in a nested finally, so a later
    failed exit can never rmtree directories of already-committed books; `_remove_book_dir` is
    idempotent, a retried flush skips directories already gone).
  - A SQLite auto-rollback under the batch (2.17.1, issue #171; the SQLITE_FULL/IOERR class
    destroys every savepoint and clears `conn.in_transaction`) is detected in both half-verbs:
    `_rollback` and `_commit` skip the impossible savepoint SQL so the ORIGINAL error
    propagates instead of `no such savepoint`; both arms trim the deferred-op queues to their
    batch-entry watermarks, clear the savepoint stack, and poison the pass, so a caught
    auto-rollback can neither commit a silent no-op nor flush the dead transaction's
    filesystem work against resurrected rows.
- **Post-commit retries.** `pending_file_operations()` reports the remaining
  queue in causal order. `flush_pending_file_operations()` retries the queue
  outside an active batch. Successfully processed entries are removed as they
  complete. Keep committed SQL out of the retry path.
- **Batch previews (2.9.0).** `dry_run()` exposes a restricted writer backed by an in-memory
  snapshot. Register the same trigger functions as the original, keep file work queued, and
  roll back even after successful plan collection. Eager filesystem verbs stay outside the
  preview, and uncheckpointed WAL frames prevent a snapshot that would omit committed edits.
  Since 2.19.3 (issue #253, extended 2.19.4) the previewed verbs carry the same read-only disk
  preflights the live verbs apply: an occupied repair destination, a missing source
  directory, a symlinked `.caltrash/b`, an empty merge source, and an untracked file occupying
  a format path refuse at plan time, so a plan never describes work the apply would refuse;
  new previewed verbs get this for free only if their refusals run in the verb body, not
  deferred to install time.
- **Filesystem compensation is batch-scoped.** `add_book` tracks the directories it creates
  inside the current outermost `batch()`; a failed outermost exit removes them all (rollback
  alone would strand earlier books' directories as orphans). Adds made outside any batch never
  register, so a later failed batch cannot touch committed books' directories. New
  file-creating write APIs must follow the same rule: register on `_batch_dirs`, compensate
  only at the outermost exit.
- **`remove_book`'s file story (1.17).** `delete_files=None` (default) is rows-only; `"trash"`
  moves the book directory into the library-local `.caltrash/b/<id>/` (upstream's own layout),
  `"permanent"` rmtree's it. The fs step lands only after the rows COMMIT; inside a `batch()`
  it defers to the outermost commit via the `_pending_post_commit` FIFO queue, so a rollback
  never leaves resurrected rows fileless. Before queuing file removal, refuse a folder that
  another catalogue row shares (3.21.1, issue #521; rows-only removal is still allowed). A merge reports
  a shared source folder as a non-droppable problem before planning copies.
  A merge that installs or moves files also refuses a shared destination folder;
  row-only changes to that destination remain allowed. Permanent-removal errors must surface
  and retain the post-commit retry state; an already absent directory is success. Unreadable source extra files and
  directories are non-droppable merge-plan problems. New
  file-removing APIs must follow the same commit-then-fs rule.
- **Deferred-path probes resolve live locations (2.19.3, issue #244).** Inside a batch, the
  SQL rows name destinations the filesystem has not reached yet: a pending `_PathRepair`
  (pre-commit list) installs before anything appended after it, while a pending post-commit
  `relayout` has not moved files at all. Anything that probes the disk inside a batch must
  resolve the LIVE location: `_queue_trash_opf` writes a pending repair's `new_rel` (the
  directory exists by its install time) and a pending relayout's `old_rel` (the files still
  sit there), and the duplicate probe's candidates resolve through
  `_live_book_dir`/`_live_format_name` (old directory, old stem, staged `_FormatSwap` sources
  included). New verbs that stat catalogued paths under a batch follow the same rule; a probe
  on the uncommitted destination is a false negative by construction.
- **Exact-vs-case probes are explicit about collation (2.19.3, issue #255).** The v28
  value/name columns are `COLLATE NOCASE`, so a bare `WHERE value = ?` is a CASE-INSENSITIVE
  probe. The custom-column exact-spelling probe pins `COLLATE BINARY` precisely so the
  change_case re-case arm stays reachable on real catalogues (the pre-2.19.3 strict fixture
  masked the drift); anything that must distinguish spellings on a NOCASE column states its
  collation, and the resolution-precedence tests (#19) run against documented case-sensitive
  repair tables because v28's UNIQUE makes case-variant duplicates unreachable through real
  writes.
- **`set_format` (1.17).** Sanctioned remove+add of one `data` row in a single transaction
  (the identical row (same format, name, and size) writes NO row and returns False, but
  since 1.29.8 (issue #29) that path still queues FTS re-extraction + pages rescan and touches
  the book, because two distinct files can share a byte length and the caller may have swapped
  same-size bytes on disk; only the row write is skipped behind the False return); the file
  swap stays the caller's atomic-replace job. Since 1.28.2 both format-row setters
  (`add_format` too) refuse a `name` carrying the format's own extension (issue #9):
  `data.name` is the stem every consumer resolves as `<name>.<fmt.lower()>`, and a filename
  passed whole (live case 11305) stored a double-extended row that downstream reconcile
  readers reported as a missing file. Legitimate dotted stems pass; only the format's own
  extension is refused.
- **`update_title`/`set_authors` re-lay the on-disk layout (1.18).** Both setters recompute
  the `Author/Title (id)` directory and `Title - Author.ext` format stems with the add_book
  helpers, and since 1.29.8 (issue #27) a DISTINCT file occupying the new format stem is
  preserved beside the book as `<stem>.collision-<n>.<ext>` instead of being silently
  overwritten by the rename (case-only renames rename in place), update
  `books.path`/`data.name` in-transaction, and apply the fs half (dir rename, file renames,
  emptied-parent removal) only after the commit; inside a batch deferred via the
  `_pending_post_commit` FIFO to the outermost commit, for a bare setter flushed right after
  its own commit (1.20.1: a failed commit leaves rows and files in agreement, and never leaves
  its fs op queued), dropped on rollback. Occupied target dirs are refused, never removed (see
  the collision rule below); case-only spellings use the per-segment fix; path-less rows get the db-only
  correction. Batch rollback also clears `_pending_post_commit` (never flush a failed pass's
  queue later).
- **OPF metadata and link maps (2.21.2).** Report Calibre meta tags
  outside the supported set and label unconsumed properties by name.
  Publisher links accept both field spellings during apply. Recovery
  groups their conflicts under the singular Calibre field name.
- **Format receipts and page previews (2.21.0).** A format swap verifies
  the staged source digest before installing it. Only a committed batch
  publishes its receipts on the writer. A preview exposes the planned
  digests and the full native row for a page-count change. Neither report
  updates the live catalogue.
- **Book directory collisions (2.20.2, issues #279 and #302; restores
  since 2.23.1, issue #326).** Title and author changes, whole-book trash
  moves, and whole-book restores check for an occupied directory
  before SQL commits and again during the deferred move. If the destination
  appears after commit, fix the collision and retry the pending operation.
  Directory moves require a filesystem rename. A move across filesystem
  boundaries raises and preserves the source. Original-format copies
  reserve both the base and original formats until the queue flushes.
- **Entity-wide mutations.** Move or deduplicate referencing links before deleting the
  source row. Entity merges preserve the destination's link URL and fill it from the source
  only when the destination URL is empty. Path relayout for a first-author change follows
  the same rollback boundary as the individual author setter.
- **Scoped entity renames (2.0.0).** A partial scope relinks selected books
  and preserves the original row. A partial series merge appends to the target
  series using its existing maximum index. Omit `restrict_to_book_ids` for
  a whole-library rename.

- **Incoming author names resolve against both spellings (1.26.3; full display-form parity
  1.27).** Author creation stores comma-as-pipe (the 1.26 upstream shape), but author ROWS can
  exist in either spelling (the create path's piped form, `rename_entity`'s verbatim comma
  form). `set_authors`/`add_book` resolve through `_author_row_for_name`: raw spelling first,
  then the piped form the create path would store, INSERT only on a double miss (issue #5;
  upstream never collides because AuthorsTable unserializes stored pipes back to commas,
  keying its lookups by display form). Since 1.27 the whole author write surface is
  display-form parity: the other name-taking verbs (`set_author_sort_name`, `rename_entity`,
  `set_link_map`, `remove_entity_everywhere`) resolve through `_resolve_entity_row` (exact raw,
  NOCASE raw, then piped NOCASE), rename's merge detection detects a piped target for a comma
  new-name (survivor keeps its stored name, upstream's replace path), `set_authors`/`add_book`
  display-normalize incoming pipes to commas before resolution (upstream's authors-only write
  adapter; the other verbs deliberately do NOT normalize so a stored piped spelling still
  targets the piped row), and the layout builders (`_first_author_name`) show the display
  form, so directories and format stems read `Leckie, Ann/...` for piped-stored authors too;
  pre-1.27 underscore directories converge on each book's next write, no bulk migration. Reuse
  keeps the row's sort; a raw comma match wins over a piped variant and the orphaned piped row
  then falls to the standard prune. The creation flip's assembly is upstream's exact shape
  since 1.29.1 (issue #11): the comma rides the surname token alone, the given names
  space-join behind it, suffixes stay trailing, and a lone usable token sorts bare with
  prefixes dropped ("Dr Plato" -> "Plato"); the 1.26-1.29.0 assembly comma-joined every token
  ("Kemp, Paul, S."), and rows written then keep the broken shape until `set_author_sort_name`
  repairs them (reuse never converges stored sorts). The READ side joined the parity program
  in 1.29.3 (issue #23): the search view and `get_categories` carry/bucket authors unpiped
  (upstream's AuthorsTable unserializes on load; search QUERIES stay literal display form, so
  a piped query still matches nothing), `find_candidate_duplicates` and
  `get_entity_book_ids("authors", ...)` unpipe both sides, `precedent_tags` probes both
  spellings, and facet counts plus the builtin link-map author keys answer display form (every
  read surface display form since 1.29.3); the hydrated rows still carry the raw piped storage
  (consumers unpipe at display).
- **Case-different writes re-case the shared row (1.28; issue #6).** The name-taking state
  setters (`set_authors`, `set_series`, `set_publisher`, `add_tag`, and the text-family
  Pattern-A custom-column writers) match a NOCASE hit that differs only by case and REWRITE
  the row's name to the requested spelling, upstream's `change_case` under `set_field`'s
  `allow_case_change=True` default (the spec's old §5.12 claimed upstream defaulted False; it
  had read the legacy API's wrapper). Every book linked to the renamed row is touched +
  queued; authors also leave the row's `sort` untouched (upstream's `change_case` writes only
  the name column; its asort_map recompute is session memory that reverts on reopen, so
  hand-tuned sorts survive; `set_author_sort_name` stays the re-keying verb), update each
  linked book's `author_sort` only when it matched modulo case (upstream's strcmp rule), and
  re-lay paths. `add_tag` used to INSERT a duplicate case-variant row instead (the only
  cquarry path that could create case-duplicate rows); `remove_tag` gained the NOCASE fallback
  so removals can't miss on case. Deliberately excluded: enums (upstream's enum writer
  hardcodes case changes off), languages (upstream keys them exactly), the rename/removal
  verbs (exact-spelling-first is the 1.19 contract), and upstream's `fix_case_duplicates`
  healing of PRE-EXISTING case-duplicate rows (rename_entity's merge is the tool for those).
  Since 1.29.2 (issue #15) `set_series`/`set_publisher` also run the full `single_text` mirror
  (`_normalize_ws`, empty-to-None) like the custom-column writers: an empty/whitespace-only
  name CLEARS the link, it never reaches `_resolve_or_create` and INSERTs a ghost entity row
  with an empty name; the collapse preserves the three non-breaking spaces. Since 1.29.4
  (issue #19) the resolver under every name-taking setter is exact-spelling-first with the
  NOCASE fallback second (the old NOCASE-only probe picked a lower-id case variant and the
  re-case UPDATE then collided with the exact spelling's own row on binary-UNIQUE tables), and
  the author re-case UPDATE stores the PIPED create shape; it wrote the raw comma, breaking
  the serialization invariant the INSERT path and upstream's AuthorsTable write keep.
- **Link and sort writes.** The per-author setter recomputes book sort via each book's
  ordered authors when requested. Link URL writes target the entity value table and dirty
  every linked book when the value changes.
- **Blob writers (1.25; 1.26 shapes).** `set_plugin_data` / `set_conversion_options` /
  `set_book_storage` store payloads over the three sidecar-shaped tables (plugin metrics,
  conversion recipes, viewer localStorage): upstream's json.dumps serialization (EVERY payload
  since 1.26; the 1.25 str-verbatim shortcut stored strings upstream's json.loads reader
  cannot decode) / upstream's deterministic protocol-2 BINSTRING frame around the caller's
  payload (`b'\x80\x02T'` + LE length + payload + `b'.'`, written as plain bytes, no pickle
  module, and required for Calibre's unpickling reader to see the row at all) / the bare
  str->str JSON map in the data column (the timestamp lives in its own column; validated like
  upstream's rule, newest-timestamp-wins) respectively, `None` deletes, none of them queue OPF
  resync or touch the book (matching upstream's writers). The `book_storage` table shipped in
  Calibre 9.16 as schema v27 (fresh libraries are born at user_version 28, the version the SQL
  file sets; upstream's support gate is `user_version > 27`, while cquarry's `_require_table`
  checks the table itself and raises on pre-v27 schemas). The copy primitive's
  conversion-option carriage rides `set_conversion_options` (unwrapped from the source's
  stored frame, re-framed by the writer); plugin data is not copied, matching upstream's
  copy_one_book.
- **Cross-library copy.** Read the source through its public read handle and use the
  destination writer for all mutations. Source values take precedence over defaults, and
  custom columns match by label and storage type.
- **Data-directory (extra-files) verbs (1.25; hardened 2.3.0).**
  `list_data_files`/`get_data_file`/`copy_data_file_to` read the book's `data/` dir;
  `add_data_file`/`rename_data_file`/`remove_data_files` write it (pure filesystem, no
  database rows). Both sides share the path guard; writes also apply strict cross-platform
  filename validation (`safe_data_relpath(..., strict=True)`) and prune empty parent
  subdirectories strictly below `data/` after rename and remove. `add_data_file` writes
  atomically through a temp file. All three writers refuse a shared book folder (3.23.3).
- **`set_pages` (1.25).** The page-count row writer (upstream `set_pages`): one
  `books_pages_link` row per book (the book column is the table's PRIMARY KEY, so an existing
  row replaces), `needs_scan` lands 0: a recorded value is what the pending rescan waited
  for. The read-side `#pages` custom-column fallback is untouched; pages writes are
  native-table only.
- **Passthrough sort setters (1.19).** `set_author_sort`/`set_title_sort` store verbatim
  corrections (empty raises); `set_timestamp` normalizes like `set_pubdate`. A later
  `set_authors`/`update_title`/author rename RECOMPUTES over the override by design; the
  passthrough is for hand-tuned corrections, not a lock.
- **Cover management (1.19; cover.jpg-only 1.28.3, issue #10).** `set_cover(book_id, data)`
  keeps the add_book sniff-or-raise rule (unparseable image raises, it is not transcoded) and
  writes the file ALWAYS as `cover.jpg`; upstream reads only `COVER_FILE_NAME`, and a
  written `cover.png` was invisible in the GUI/devices/every cover query; PNG source data
  lands verbatim inside `cover.jpg` (upstream's own `no_processing` shape; its default path
  re-encodes via PIL, the recorded spec §5 deviation), and any stale `cover.png` is swept so
  legacy pre-1.28.3 rows heal on their next write; `remove_cover` sweeps both extensions and
  clears `has_cover`. The reader
  (`get_cover_path`/`get_cover_bytes`/`get_cover_last_modified`) resolves `cover.jpg` ONLY: a
  legacy png-only book reads as coverless (the GUI's answer), surfacing in
  `find_missing_cover_files`, healable with one `set_cover` call. `add_book`'s cover seed and
  its dry-run plan follow the same always-cover.jpg rule. Both cover writers defer their file
  work to the outermost commit via the `_pending_post_commit` FIFO queue (flushed in causal
  order after COMMIT, dropped on rollback; 1.29.5's issue #16 fix is exactly why the causal
  order matters: a cover queued before a same-batch rename must ride that rename's directory
  move).
- **Original-format save/restore (1.19).** `save_original_format(book_id, fmt)` copies the
  format as an ORIGINAL_<FMT> data row + `<stem>.original_<ext>` file (upstream's own layout,
  so Calibre sees it natively; saving an original of an original raises).
  `restore_original_format(book_id, "ORIGINAL_<FMT>")` swaps the bytes back, keeps the
  target's filename stem, and removes the original row, file, and FTS queue entry. Restore
  queues the restored format for FTS re-extraction unconditionally (INSERT OR IGNORE dedupes):
  the bytes changed even when set_format honest-no-opped. File work defers via the
  `_pending_post_commit` FIFO queue.
- **Trash lifecycle (1.20).** `list_trash()` / `empty_trash()` / `expire_trash(older_than=)`
  manage `.caltrash`'s b/ and f/ categories (upstream layout; 14-day default age, timedelta
  accepted, <= 0 expires all). Pure filesystem verbs: trashed rows are already gone, so
  nothing here touches the database.
- **Restore from trash.** Read and stage the source before installing files.
  `move_book_from_trash()` refuses symlinks and junctions throughout the book trash tree.
  Keep the trash entry available until the catalogue commit and file installation succeed.
- **Custom-column schema management (1.20).** `create_custom_column(label, name, datatype, *,
  is_multiple, editable, display)` mirrors upstream's DDL (storage patterns per the writer's
  Pattern A/B split, fkc triggers, the series extra column, the tag_browser views including
  the filtered_ one; label rules are upstream's lowercase word chars; since 2.11.0 (issue
  #146) a label ending in `_index` is refused outright with upstream's exact message, Calibre
  9.21's reserved-suffix guard (4bad6a3151; the suffix is a series column's `#<label>_index`
  index location and a column under one can leave the library unable to reopen); the former
  `strict` opt-in flag is removed, and pre-existing such columns still read; note the rebuild
  verbs: `clone_library()`/`restore_database()` recreate column schema through this creator,
  so they refuse the same way for a library holding a live legacy `_index` column (upstream
  9.21's restore path is identical); heal the source first). Column numbers allocate past
  the highest row id AND storage-table number so a new column never collides with a
  purge-pending flag-deleted column's tables. `delete_custom_column(label)` only sets
  mark_for_delete=1; the physical purge is Calibre's next-startup job, and the flagged
  column stays listed and functional until then (the reader's documented faithfulness).
  Created columns work end to end immediately; long-lived readers need refresh().
  `set_custom_column_metadata(label, *, name, editable, display)` (1.24) edits an existing
  column's name/editable/display JSON (notably `enum_values`, the only way to populate it
  outside Calibre); the display dict replaces the stored payload wholesale (upstream parity),
  a change sets `update_all_last_mod_dates_on_start` like upstream's wrapper, honest no-op on
  equal values, and there is deliberately NO datatype or label parameter (type changes would
  strand the storage; the label is the `#label` search token).
- **Format writes keep Calibre's FTS index and page counts honest (1.18).**
  `add_format`/`set_format` insert the (book, format) pair into the sidecar's
  `dirtied_formats` and set `books_pages_link.needs_scan` (schema-guarded); `remove_format`
  clears the queue entry so Calibre never re-extracts a vanished file; `add_book` seeds the
  same queue per seeded format (upstream's add path queues every data INSERT, 1.20.1) and
  `remove_book` clears the doomed book's entries alongside
  `metadata_dirtied`/`annotations_dirtied` (1.20.1). The sidecar is attached as `fts_db`
  BEFORE the transaction opens (`_ensure_fts_attached`; every batch-opening verb that queues
  (set_format, add_format, remove_format, save/restore_original_format, add_book,
  remove_book) attaches first, 1.20.1 closed the save_original_format gap) and the queue
  writes roll back with the batch; a missing/unattachable sidecar degrades only the EXTRACTION
  queue to a no-op. Since 1.29.2 (issue #14) `_mark_fts_dirty` flips
  `books_pages_link.needs_scan` BEFORE the sidecar gate, because page scanning is independent
  of the content index (remove_format always queued its rescan; the rescan used to silently
  vanish in sidecar-less libraries). (Pre-3.21.0 SQLite builds forbid ATTACH inside a
  transaction; modern builds allow it, but the attach-first rule is uniform.) NEVER delete
  from `fts_db.books_text` outside Calibre: its delete triggers tokenize through FTS5 with
  Calibre's custom tokenizer. The FTS queue verbs (1.24) are the sanctioned queue surface:
  `fts_reindex_book`/`fts_reindex_all`/`fts_queue_clear` manage `dirtied_formats` only
  (upstream `dirty_book`/`dirty_existing`/`remove_dirty`/`clear_all_dirty`); upstream
  `fts_unindex`'s index-row deletion is process-bound by the same tokenizer fact, and stays
  Calibre's job.
- **Add preflight.** An occupied destination directory is a refusal in both live writes and
  previews. Compare candidate duplicate seeds by format, size, and file bytes before
  changing the catalogue. Track directories the writer actually creates for compensation.
- **Pubdate is TEXT.** `set_pubdate` stores `datetime.isoformat(' ')` in UTC (naive = UTC);
  `None` means the `0101-01-01 00:00:00+00:00` undefined-date sentinel. Never write unix
  integers to date columns.
- **Rows omit comments; two sanctioned reads.** `get_book()`/`get_all_books()` rows never
  carry comment text (it can be huge). Read it via `get_book(include_comments=True)` or bulk
  `get_comments()`; raw HTML must pass through `helpers.strip_html()` before rendering.
- **Shared book folders (3.22.5, issue #549).** In a damaged library two rows can name one
  folder, with either separator or in another letter case. A new verb that replaces, moves, or
  deletes a book's files calls `_refuse_shared_book_folder()` first. Pass `whole=True` when it
  moves or removes the folder itself, so a folder nested inside it is refused too (3.23.3,
  issue #587). A new recovery kind that touches a book folder joins `_shared_folder()`
  (issue #589). Keep a row-only way to repair the catalogue.
- **Transactional book-file changes.** `replace_format_file()` and `update_path()` queue
  reversible swaps and moves in `_pending_file_changes` ahead of the SQLite commit. An
  unsuccessful commit restores the affected paths and files. `_pending_post_commit` carries
  work that follows a successful commit. Preserve the distinction when adding file operations.
- **Annotation content writers (2.6.0).** Merge by book, format, user, type, and annotation
  identity, retaining the newest timestamp. Tombstones retain identity, clear searchable text,
  and prevent stale imports from reviving the record. Native FTS5 triggers update both indexes
  in the transaction. The writer queues `annotations_dirtied` for affected books and does not
  change reading positions.
- **Dirtied queues are read-only on the read side.** `CalibreDB.get_dirtied_books()` and
  `get_annotations_dirtied_books()` only observe `metadata_dirtied` / `annotations_dirtied`;
  the reader never clears them. The OPF backup writer clears a metadata entry only in the same
  transaction that writes its sidecar.
- **Custom-column writers follow physical layout, not flags.** Detect Pattern A (value table +
  link) vs B (direct `book` column) by link-table existence; the same rule as the reader. The
  writers dispatch on datatype (`text`/`enumeration`/`series`/`rating` are Pattern A;
  `int`/`float`/`bool`/`datetime`/`comments` are Pattern B); unknown datatypes and layout
  mismatches raise instead of stringifying. Enumerations validate against
  `display.enum_values` (empty means nothing is writable); rating-typed columns take 0-5
  stars, store x2 on the shared 0-10 scale like `set_rating` (0 stars clears, Calibre purges 0
  rows), and `field()` surfaces them as stars so both rating kinds compare alike;
  datetime-typed columns normalize like `set_pubdate` (ISO text in UTC). Non-editable columns
  raise; composite columns have no storage and raise. `None` entries in value lists are
  skipped, never stringified into `'None'`. Text-family values are whitespace-collapsed
  exactly like upstream's adapters (1.26.2; cquarry used to strip ends only and store the
  interior verbatim): single-valued text, series, AND enumeration through the `single_text`
  mirror (Calibre 9.16 routes all three through it and adapts enums before validation, so a
  double-spaced spelling of a listed enum value normalizes and passes), and each item of a
  multi-valued text write through the `multiple_text` mirror in BOTH write verbs
  (`set_custom_column` and `add_custom_column_values`); whitespace-only values clear via the
  adapters' empty-to-None rule. The collapse preserves the three non-breaking spaces since
  1.28.1 (`_normalize_ws`, upstream 9.17's `normalize_whitespace`: NO-BREAK SPACE, FIGURE
  SPACE, NARROW NO-BREAK SPACE survive interior runs; 9.16's plain `str.split()` collapse had
  silently turned them into regular spaces and upstream reverted it as a regression).
- **Custom-column lookup takes `#label`, bare label, or display name (1.9).**
  `find_custom_column()`/`load_custom_column()`: a leading `#` matches the label only;
  otherwise exact display name wins (the historical key) with bare label as the fallback;
  label side is case-insensitive like the write module's `_custom_column_meta`.
  `get_custom_columns()` stays keyed by display name; do not rekey it, consumers iterate it.
- **Entity writes prune orphans AFTER links go.** The fkc_delete_on_* triggers abort while
  references remain; clean links first, then delete unreferenced entity rows.
- **`mark_for_delete` columns are not filtered on read.** Upstream also selects pending-delete
  custom columns and purges them at startup; keep `get_custom_columns()` faithful.
- **Some schema objects are Calibre-process-bound, by design.** The `meta` view
  (`sortconcat`/`concat` aggregates) and `tag_browser_filtered_*` views
  (`books_list_filter()`) raise `OperationalError` outside Calibre; never read them;
  `get_tag_browser_counts()` reads the pure-SQL `tag_browser_*` views and supplies
  `title_sort()` from `helpers` for the duration of that read only.
- **Optional read schemas (2.21.1, issue #285).** Missing optional tables
  and columns still produce empty reads. After the connection opens,
  SQLite lock and I/O errors propagate from those reads, and caches are
  populated only when the query succeeds or the schema is missing. Gate
  every degrade arm on `_is_schema_error()`, fallback queries included.
- **Composite reads.** `_composite_row()` serves two books singly, then
  hydrates the library once. A dossier lends its fetched row through
  `_composite_seed()`, so building one does not hydrate the library.
- **Entity notes.** The `.calnotes/notes.db` reader uses plain tables. `cquarry.writenotes`
  delegates indexing and writes to `calibre-debug` for Calibre's FTS tokenizer. Snapshot and
  restore trees must be free of symlinks and junctions. Stage the restored tree before
  moving the live sidecar, retain the snapshot after a verification mismatch, and validate
  resource paths before delegating GC.
- **Full-text sidecar.** Read the plain `books_text` table in `full-text-search.db`. FTS5
  index tables require Calibre's tokenizer. `refresh()` drops this connection and snapshot
  with the catalogue caches.
- **`get_book_dossier()` composes, it does not re-query.** Its pieces are the existing
  single-purpose APIs (`get_book`, `get_formats`, `get_cover_path` with defaults, `field()`
  for custom columns); change those and the dossier follows. The one 1.29.3 carve-out:
  comments-typed custom columns read through the lazy single-book helper, not `field()`'s
  sweep-shape bulk load (values identical either way). Custom-column values are keyed `#label`
  from `get_custom_columns()`'s display-name entries; the label comes from the VALUE's `label`
  field, not the dict key.
- **`integrity`/`analytics` are pure over the cache.** They take a `CalibreDB`, never a path;
  no SQL of their own; since 1.30.0 (issue #31) the disk predicates ride the cached rows'
  `books.path` + the sanctioned bulk helpers (`format_path_index`'s one query; cover paths
  joined in Python from the rows, `get_image_size` for the sniff). Frontends render; these
  modules only derive. Don't add a fourth copy of a predicate in a consumer; promote it here.
- **Duplicate screening and flat export rows (1.17).**
  `CalibreDB.find_candidate_duplicates(title, authors, isbn=None)` is the library half of
  duplicate screening (ISBN rule, then normalized title + folded first author); the file half
  stays in the frontend (embedded metadata readers are bindery-cli/CQ territory, not this
  library). `CalibreDB.export_rows()` yields one flat dict per book with custom columns as
  `#label` keys; consumers must not re-add inline export SQL for what it already covers.
  `integrity.find_identifierless()` joins the predicate family.
- **Calibre schema facts.** `books_authors_link` is N:M with `UNIQUE(book, author)`. The
  publisher and series links are 1:N with `UNIQUE(book)`. Annotation FTS5 queries use
  `annotations_fts` and `annotations_fts_stemmed` through `search_annotations()` and
  `annotation_search_count()`. Split the highlighted text from its notes on `\n\x1f\n` in
  `searchable_text`. The `identifiers` table uses `UNIQUE(book, type)`, so plugins use
  alternate types such as `isbn13` for a second value.
- **`tag_rollup` is subtree totals** (own count + everything below), matching Hermitage's
  `_total_count` and Carrel's category union so adoption is render-identical. The Phase 9
  roadmap's example showed a keyed node keeping its bare count; that example was corrected
  when this shipped (1.8.0).
- **Hierarchy separators (2.12.0, issue #147).** A hierarchical category may configure its
  level separator through the `categories_hierarchy_separators` preference (vocabulary:
  `helpers.HIERARCHY_SEPARATORS`; read side filtered exactly like upstream's
  `hierarchy_separators_from_pref`, valid entries only, keyed by
  `categories_using_hierarchy`). The engine threads it through
  `SearchEngine(hierarchy_separators=...)` / the provider hook: the `=.x`/`=..x` exact forms
  and `_match_hier`'s anchored child rule split on it, `get_categories()` sorts with it, and
  `tags_to_tree()`/`tag_rollup()`/`tag_rollup_ids()` take `sep=` (default `.` so existing
  callers are unchanged; the id-set twin's sep landed in 2.12.1 after the downstream cascade
  caught the miss). `set_preference()` validates both keys; `hierarchy_components()` is the
  shared level splitter.
- **The `@category:` lexer span is verified upstream parity (2.19.2, issue #249; do not
  re-file).** `_TOKEN_RE`'s `@.+?:[^")\s]+` token copies upstream `search_query_parser.py:194`
  verbatim, and upstream mangles `@foo title:bar` (one token spanning to the next colon) and
  rejects `@foo (title:bar)` exactly like cquarry; the observed 2026-12-22 audit claims were
  verified against upstream source before this note existed. Tightening it would deviate from
  the native search bar (spec §5 documented-deviation territory) and was declined. What #249
  DID change is the `safe_regex` screen only: quantified groups with top-level alternation
  (`(a|ab)+`; safe rephrase is a class like `[ab]+`), `]` in first position inside classes,
  and `(?#...)` comments. Variable-width contents (`?`, `{m,n}`) of an unbounded group are
  refused too (issue #331); fixed counts pass. And since issue #235 the screen covers expanded stored bodies too:
  `_evaluate_reference` screens the body's REGEXP operands exactly like the compile walk's
  `_validate`, so a catastrophic regex planted in a saved search or virtual library is refused
  from a screened entry point while a quoted literal that merely looks like a pattern
  (`title:"(a|b)+"`) still evaluates; the operand-scoped shape keeps compile and evaluate in
  agreement (a raw body-text scan would refuse regex-free bodies; the 2.19.2 review caught
  exactly that).
- **Virtual-library plans (2.22.0).** `_read_view()` reads through the caller's open
  transaction when there is one, so inspection inside `dry_run()` or a batch sees uncommitted
  rows. Renames edit the parsed source spans of real `vl:` operands and leave the rest of the expression as written;
  a reference reached through a grouped search is refused instead of guessed.
  `apply_virtual_library_plan()` rebuilds the plan under the write lock and refuses any
  difference from the preview. An import that reuses a renamed or deleted name is a new
  library, and layout entries follow the names that survive (2.23.3, issue #319).
- **Catalogue evidence (2.23.0).** `_consistent_read()` holds one read transaction for all of
  `metadata.db`. The notes and FTS sidecars are separate databases with their own snapshots,
  so a capture never claims they are simultaneous. Digests cover logical values, never row
  IDs or storage order, and version 1 digests must stay stable for unchanged data. Report
  storage that should exist and does not as `unavailable.<field>`. A composite column needs no
  storage (2.23.3, issue #321).
- **OPF contributors (2.23.0).** Parsed `OPFContributor` rows render back with their exact
  attribute spellings and namespaces. Rows built in code with empty `attributes` get the
  standard ones, and disagreement between the two raises (2.23.3, issue #320). Mapping
  contributors to authors is always an explicit selection.
- **Preference reads (2.23.4, issue #338).** Every `CalibreDB` preference reader goes through
  `_preferences()`, so one query fills one cache and `refresh()` clears it. Validate the shape
  at the reader: a corrupt payload degrades to that reader's empty value.
- **Integrity runner (2.24.0, issue #339).** The runner calls the public predicates and adds
  no second definition. `_ScopedRows` narrows the rows, format index, and extraction rows
  for single-book checks, so a scoped disk check opens no other book's files. A new
  predicate that reads the database another way must be added to that view.
  `IntegrityCheck.remediation` holds method names as strings, so the module still imports no
  write module; a test checks that each name exists (3.23.0, issue #558).
- **Shared folder listing (3.18.0, issue #504).** `LibraryListing` remembers folder entries and
  read errors, never safety verdicts: `check_library_disk()` still calls `_book_directory()` on
  every path before it reads the listing. Without a listing it uses `os.listdir()` and keeps
  nothing, so a default run on a large library holds no entries in memory.
- **Curation evidence (2.24.0, issue #299).** `_Library` indexes the cached rows once per
  call. Add new evidence to that index instead of querying per book. Keep the match levels
  conservative: a shared identifier alone, or a title alone, stays `"ambiguous"`.
- **Similar names (3.17.0, issue #465).** `quick_ratio()` ignores letter order, so "silent" and
  "listen" score 1.0. Use it only to rule a pair out. The three limits above `NamedEntity` trade
  missed pairs for speed: if you change one, compare the result with scoring every pair on a
  large library first.
- **Full-text evidence (2.25.0, issue #305).** Calibre hashes format files for its index with
  SHA-1, while `format_hash()` is SHA-256. The scan reads the index rows, hashes files
  without holding a transaction on the sidecar, then reads each text and rejects it if the
  row changed meanwhile. Any doubt lowers the status. It never raises one to `"verified"`.
- **Metadata graph (2.25.0, issue #307).** Window functions apply `max_links` per node inside
  SQL, so a language linked to every book stays cheap. A missing table is `"absent"`
  coverage and makes the graph incomplete.
- **Expected series (2.25.0, issue #309).** Matching goes through `_Library.compare()`, the
  same rules as curation dossiers. A book that matches two entries settles neither.
- **Reading-state snapshots (3.1.0, issue #301).** A snapshot is format-scoped and bound to
  the book UUID plus the file SHA-256. Coverage states answer "what could be read"; a count
  the row reader cannot see is `unreadable`, never an available count with no rows behind
  it. A diff holds on unreadable sources, coverage regressions, and empty-UUID snapshots;
  `hold_required` is a verdict, never a gate.
- **Passage locators (3.1.0, issue #306).** A locator pins one whole-string-parseable CFI,
  by Calibre's parser or the EPUB CFI 1.1 one (3.23.4, issue #580),
  against one representation digest; wrong types raise `TypeError`, malformed values raise
  `ValueError`. `verify_locator()` grades every dead end as a status with a reason: a
  resolver returning a non-answer or an unknown outcome is `unknown`, never verified, and
  the text-index state honors dirty and failed queues and size drift, not just the hash.
  Snapshot locators pair payload rows with anchors by position, so a shared native id
  across users or kinds cannot swap quotes. Optional quote context (3.14.0, issue #392) must
  stay out of the serialized form when absent, or every existing locator digest changes.
- **Annotation observations (3.2.0, issue #310).** Records key on identity PLUS annotation
  kind; text rides only with `include_text=True` and is bounded at 20,000 characters with
  the truncation counted in the set's coverage. `compare_observations()` never deletes
  across scopes or incomplete captures, and a set that captured no text against one that
  did reports `capture_scope`, not note edits. The representation digest is recorded
  evidence, never identity.
- **Safe export (3.2.0, issue #311).** Two explicit projections beside the unchanged parity
  exports: escaped Markdown (GFM structure and invisible characters lose their powers) and
  allowlisted note HTML. Only bitmap images inline, charged per emission against the total
  budget; dropped-content tracking is a tag stack; recorded paths resolve through
  symlink-refusing containment.
- **Write recovery (3.3.0/3.5.0, issue #303; containment 3.6.0, issue #355).** Journals
  fail closed on forged records and symlinked paths; classification takes the strictest
  per-op verdict; ambiguous crash windows (same-size swaps, marker-absent cover journals)
  hold for a person. A book merge's extra files (3.21.0, issue #513) are witnessed by the
  kept book's `last_modified`, read at commit time so later edits in the batch cannot
  mislead it; a stamp matching neither side holds. Nothing runs automatically, and `acknowledge_held()` is the one
  sanctioned escape.
- **Preservation receipts (3.4.0, issue #304; atomicity 3.6.0, issue #357).** Append-only
  JSONL ledgers of canonical, digest-stable receipts. Import checks predecessor and
  supersede order before the first append, so a refusal anywhere leaves the ledger
  untouched; reads survive torn UTF-8, NaN constants, and unhashable ids as reported torn
  lines.
- **Notes sidecar writes (2.15.0, issue #157).** `cquarry.writenotes` plans and verifies in
  stdlib and delegates every write through Calibre's own interpreter; the runner module is
  never imported by cquarry itself.

## Shared internals and the preservation contract (v3.8.0 onward)

- `cquarry._internal.canonical_json()` is the package's only canonical
  serializer: sorted keys, tight separators, no NaN/Infinity. The
  catalogue's v1 snapshot digest predates it and speaks the ASCII-escaped
  form, which rides the explicit `ensure_ascii=True` parameter; every
  digest added since speaks the UTF-8 form.
- `PreservationStore.import_events()` validates the whole staged batch
  (schema, identity, duplicates against one initial read, predecessor and
  supersede order) before the first append, and writes it in one buffered
  append with one fsync: a refusal anywhere leaves the ledger untouched,
  and a completed import is one durable line group.
- `PreservationStore.verify()` classifies in one pass, never first-error,
  and its live fixity consults only the ACTIVE representation of each
  object (#389): the ledger is append-only, so a replaced format or a
  superseded correction leaves historical receipts whose digests the disk
  can no longer carry. The stat tier (#393) never reads payload bytes and
  records its level on the result.

## The relationship catalogue (v3.10.0)

- The relations tier is two modules by the read/write split: relations.py
  reads (strictly `mode=ro`), writerelations.py writes. Read-only code
  never imports the writer, and the writer never touches metadata.db.
  The catalogue's only file is `.calrelations/relations.db`.
- A missing or foreign-schema sidecar is recorded coverage
  (`RelationStore.available is False`), and every read that needs the
  store raises a ValueError that SAYS so. Absence of a catalogue is
  never a fabricated empty answer.
- Vocabulary is enforced at write time with strict ValueErrors: levels,
  relationship kinds, candidate statuses, UUID identity (minted ids
  only), provenance non-emptiness, and JSON-serializable evidence.
  A decided candidate never flips; a confirmed candidate's relationship
  inherits the candidate's merged evidence.
- `evidence_digest()` strips `created`/`decided` before hashing: it
  digests CLAIM content, not wall clock. Independently built stores
  mint different UUIDs and digest differently BY DESIGN; the digest's
  promise is stability for one store across opens and sensitivity to
  claim changes, not cross-store equality. Since v3.13.9 (#410) the
  stripped rows are re-ordered by claim identity before hashing, so
  identical claim sets reviewed at different moments digest identically.
- `batch()` returns a transaction gate (never the store): mutations
  outside a `with store.batch() as writer:` block raise, the gate
  refuses missing or foreign-schema catalogues before the body runs,
  and nested batches commit only at the outermost exit. Since
  v3.13.9 (#409) a nested batch isolates through a savepoint: a failed
  inner body rolls back its own writes, and the outer batch commits
  what it wrote after catching the failure.
- A corrupt or foreign `.calrelations/relations.db` is recorded
  coverage (`available is False`), never a crash, on both the read
  store and the write gate (#409); a symlinked catalogue path is
  refused outright on `initialize()`.
- The outermost `batch()` opens `BEGIN IMMEDIATE` before any savepoint (3.14.2, #440).
  Without it, releasing an inner savepoint would commit the inner batch.

## Edition-bound citations (v3.11.0)

- Keys bind to identity, never numeric ids: `cit-<uuid8>-<entity8>` over the
  book UUID and the #388 manifestation entity. An unbound record is `unbound`,
  not a different key shape.
- CSL-JSON carries absent facts as ABSENT keys; a null a consumer can mistake
  for an empty value never appears. Sentinel names (the "Unknown" family) drop
  with a loss entry, and `citation_losses()` is the explicit remainder.
- The BibTeX projection is conservative: only fields with standard @book
  meaning render (editor/translator since 3.14.0's #420; illustrators and
  narrators ride the CSL-JSON projection only), and months render as the
  standard unenclosed macros. Since 3.14.0 the caller's OPF contributor
  evidence maps by MARC relator; unmapped roles stay unrepresented rather
  than guessed into author.

## The version repository (v3.12.0)

- The root is caller-configured and refused inside a Calibre library at any
  depth; symlinks resolve before the ancestor walk (#407). Nothing here
  touches metadata.db, a book file, or a library directory.
- A manifest's word is never proof: objects are verified after the stored
  bytes are re-read, every storage_ref resolves through link-refusing
  containment, and since 3.14.0 (#419) each manifest carries an OCFL-style
  digest sidecar written as the final atomic step; a mismatch is a defect and
  an absent sidecar is informational on v1 repositories. Sidecar checks
  run only for in-scope manifests. Linked or unreadable manifests and
  digest sidecars are defects.
- Retention is a DRY RUN ONLY; restore writes digest-verified NEW files into
  an empty target and rolls back cleanly on a mid-copy failure (#407/#408).
- Since 3.14.0 (#415) `acquire()` streams the source once into a private
  staging file while hashing: the recorded digest is taken over the bytes
  actually staged, so the manifest's claim and the stored object cannot
  disagree.

## BagIt archives (v3.16.0)

- `export_bag()` plans and copies through `cquarry.export`. Put new path or
  collision rules there, so both exports keep them.
- `verify_bag()` never opens a path taken from a manifest. Manifest names only
  look up files the scan already found, which is what keeps links and `..`
  out. Keep it that way when adding a check.
- Only a pass that compared checksums may be `valid` (RFC 8493, section
  2.2.2). A new shortcut must leave `valid` False and have its own
  `BagVerification.check` name.
- Split tag files on LF, CR, and CRLF only. `str.splitlines()` also breaks on
  characters such as U+0085 that are legal in file names.
