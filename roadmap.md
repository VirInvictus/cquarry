# cquarry Roadmap

**Status: REOPENED 2026-09-29 as the spine of the ecosystem Calibre-parity program.** The
2026-09-28 closure (and the FINAL BLITZ closure before it, recorded in `project.done`) is
superseded by Brandon's 2026-09-29 decision to scope every roadmap in the ecosystem toward
full 1:1 parity with the Calibre application, so that Calibre work can be completely
automated. The verified 2026-09-28 utility survey becomes committed phases (14-18 below);
every recorded decline stands unless a phase names its reversal; the reopen conditions in
`project.done` are either answered by this decision or stay gated below.

The original roadmap carried the full phase-by-phase build history (Phases 1-13 with
per-item ship notes, upstream-sync checkboxes, cascade notes, and dated audit blocks).
That history was minimized into the ledger below on 2026-09-28; the complete text is
preserved in git history (the tree of commit 2593086) and the release-by-release record is
`patchnotes.md`. The 2026-09-29 parity restructure kept the ledger intact and converted the
open-work inventory into the program and phases below.

Standing rules for any lane, unchanged by the reopen:

- **Cross-Repo Implementation Rule.** A cquarry feature is done only when every affected
  consumer repo is synced or explicitly waived: CalibreQuarry, bindery-cli, Hermitage,
  Carrel-calibre-web. Each consumer roadmap now carries its side of the program.
- **Parity claims name their lanes.** No roadmap in the ecosystem claims bare "1:1 parity";
  claims count native (N), owned native gaps (G), and orchestrated (O) coverage, and name
  the excluded process-bound (P) and declined (D) surface. Definitions below.
- **Version sync is guarded** (all eight carriers) by `tests/test_version_sync.py`;
  releases follow the release procedure, including the verbatim patchnotes tag.
- **Hermitage-touching releases bump the Flatpak manifest pin in the same release**;
  the pin is Hermitage's floor mechanism. Its cquarry pin currently rides the
  `compat-py3.13` branch (v1.18.0+py313.1), not main.

## Completed phases (ledger)

| Phase | Scope | Closed | Releases |
|---|---|---|---|
| 1 | Read-only enhancements: `get_book`/`search_books`/`get_format_path`, saved-search interpolation, VL UI state, hierarchical tags, safe custom-column reads, rating normalization | 2026-08-23..25 | v1.0.0-v1.2.0 |
| 2 | Metadata portability: annotations, reading progress, plugin data, comment stripping, conversion profiles | 2026-08-23..25 | v1.0.0-v1.2.0 |
| 3 | Write capabilities: `register_udfs`, `update_title`, tag and identifier writes | 2026-08-23..25 | v1.0.0-v1.2.0 |
| 4 | Search parity wave 1: author comma splitting, missing locations, count operator, language canonicalization, strict VL errors, boolean vocabulary, `.`/`..` component matching | 2026-08-23..25 | v1.0.0-v1.2.0 |
| 5 | Sweep hardening: JPEG-sniffer hang, AST corruption on quoted colons, N+1 comment queries, `re.Scanner` removal, version sync | 2026-08-23 | v1.0.1 |
| 6 | Full database coverage: `metadata_dirtied`, native `pages`, library UUID, entity sort/link columns, `get_formats`, cover helpers, display config + `get_field_metadata`, preferences + grouped search, annotation search, dirtied visibility; write-side expansion (entity setters, `set_comments`, custom-column writers, book lifecycle, format management) | 2026-08-25..26 | v1.2.0-v1.6.0 |
| 7 | Carrel-calibre-web data-layer extraction: the fork's reads onto cquarry, `list_books` (+ multi-key sorts), cover routing, attribution and rebrand decisions | 2026-09-03..04 | v1.10.0-v1.11.1 (Carrel 0.6.30-0.6.39) |
| 8 | Write-path completeness: `set_pubdate`, `batch()` transactions, comments read surface, `transaction()` alias, import-skill syncs | 2026-08-28..30 | v1.7.0-v1.7.1 |
| 9 | Frontend mine: `get_book_dossier`, `cquarry.integrity`, `cquarry.analytics`, the ISBN family, `tag_rollup`, `format_path_index`/`find_book_by_path`, `genre_distribution`, the README-to-`API.md` split | 2026-08-30 (+2026-09-06) | v1.8.0, v1.12.0 |
| 10 | `add_book` creation path: dry-run plan, sniff-or-raise covers, byte-identical re-import refusal, batch-scoped directory compensation | 2026-09-06 | v1.14.0 |
| 11 | Set-write conveniences: `clear_tags`, `add_custom_column_values`, `clear_rating` | 2026-09-06 | v1.13.0 |
| 12 | Audit hardening: BaseException rollback, batch filesystem compensation, datatype dispatch + star-rating columns, nested-batch poisoning, native-list custom columns, `refresh()`, search parity wave 2 + the spec §5 honesty pass, `set_format`, `find_candidate_duplicates`, `export_rows`, `find_identifierless`, test-suite deflation | 2026-09-09..10 | v1.15.0-v1.17.0, v1.16.1 |
| 13 | Upstream comparison wave: FTS sidecar reads, page provenance, `#label_index`, super-quotes, §5 dispositions, path re-laying on title/author writes, `rename_entity`/`remove_entity_everywhere`, `set_cover`/`remove_cover`, the trash lifecycle, custom-column DDL, original-format save/restore, passthrough sort setters, identifier cleaning, the four-program consumer wave | 2026-09-12..13 | v1.18.0-v1.21.0 |
| Final audit + blitz | GitHub storefront and publish-workflow hardening (SHA pins, ruleset, Releases backfill), docs-truth batches, the LOW bug tail, `find_missing_format_files`, `external_changes_detected`, the backup-API snapshot (`SNAPSHOT_LEASH`/`backup_to`), annotations bulk read + `get_annotations_decoded`, `set_series_index`, the Hermitage py3.13 compat branch | 2026-09-15 | v1.22.0-v1.23.0 |
| Field fixes | `set_series` NOT NULL crash (clears reset to 1.0); version-sync guard converted to `unittest` after CI's discovery skipped it; the 2026-09-26 `set_comments` report investigated and CLOSED as a caller defect (2,914-scenario in-batch fuzz, five regression pins, no library change) | 2026-09-16 / 2026-09-26 | v1.23.1-v1.23.2 / no release |
| Upstream watch | Calibre 9.15 audit: zero schema/search/annotations diff; one hardening candidate logged (see Logged hardening candidates) | 2026-09-18 | no release |
| Durability fixes | Setter savepoints, commit-before-removal, atomic backups and snapshot cleanup (#42, #44, #61) | 2026-12-10 | v1.34.1 |
| Library file fixes | Trash restoration and extra-file path handling (#56, #57) | 2026-12-10 | v1.34.2 |
| Book and format paths | Repair cleanup, ordered cover changes, safe original-format copies (#46) | 2026-12-10 | v1.34.3 |
| Scoped entity renames | Restrict entity relinking, sorts, paths, series indices, and OPF updates to selected books (#48) | 2026-12-10 | v2.0.0 |
| Metadata write fixes | Format-size refresh, conversion recipes, links, language order, author-sort previews, and isolated helper tests (#50, #52, #54, #55, #63, #66) | 2026-12-12 | v2.0.1 |
| Annotation and library reads | FTS5 index rebuilds, note snapshots, database paths, and reading-progress and disk checks (#43, #45, #62, #67) | 2026-12-12 | v2.0.2 |
| Search and metadata fixes | Template rendering, case-insensitive custom fields, exact searches, series and date handling, duplicate matching, preference decoding, and API coverage (#47, #49, #51, #53, #58, #59, #60) | 2026-12-12 | v2.0.3 |

## The parity program (defined 2026-09-29)

The ecosystem's working answer to "fully 1:1 parity with the Calibre application": every
capability Calibre has is covered natively, or by scripted orchestration of Calibre's own
headless tools, so any Calibre work can be automated without opening the GUI. Lanes:

- **N (native, shipped).** Covered natively by cquarry or a consumer repo.
- **G (native, gap).** Coverable inside the ecosystem's constraints (stdlib-only,
  read-only-by-default); a named phase or repo owns it.
- **O (orchestrated).** Automated by driving Calibre's own headless binaries (calibredb,
  ebook-convert, ebook-polish, ebook-meta, calibre-debug, ebook-device) through a consumer
  verb; the established pattern (`run convert`, `run flush` in CalibreQuarry).
- **P (process-bound).** Needs the running Calibre process; excluded from the denominator:
  FTS5 MATCH through the custom tokenizer, the `meta` and `tag_browser_filtered_*` views,
  GUI-state fields, the OPF backup daemon thread, in-process plugin execution, the
  MTP/wireless device stack, the GUI-only editors/viewers (ebook-edit, ebook-viewer),
  annotation-content writes, composite-column computation (rides the GPM boundary below).
- **D (declined).** Excluded by a recorded decline (the Declined section below and the
  per-repo ledgers); each carries its reason, reversal needs a new decision.

The honest parity claim is therefore "N + G + O complete", never "equals Calibre". The
full-surface classification against the v9.15.0+103 reference clone (2026-09-29): the
database layer's gap menu is the survey, now Phases 14-18; the CLI surface is
CalibreQuarry's lane (calibredb 23-command parity is already met or exceeded, plus ~10
headless upstream verbs with no ecosystem wiring yet: its Phase 20); conversion is O-lane
(`run convert` around ebook-convert, ~45 input / ~20 output formats); polish is O-lane
plus bindery-cli's native repair domain, which exceeds ebook-polish on acceptance (the
epubcheck gate, byte determinism, atomic library replacement); the browse GUI is
Hermitage's lane; the web reading room is Carrel-calibre-web's lane.

**The one large native gap with no owner is the GPM template engine**
(`src/calibre/utils/formatter.py` + 127 builtin functions): composite columns, `template:`
searches, and save-to-disk filename templates are computed in-process and invisible to
every ecosystem tool. spec §7 keeps it a permanent boundary for cquarry search; the parity
ledger records it as the boundary's standing cost, revisitable only by a new decision.

**Open unowned automation surface (recorded 2026-09-29, deliberately not declined):**

- **News fetching**: 1,094 upstream recipes (`recipes/`; engine
  `src/calibre/web/feeds/news.py`, anti-bot infra `src/calibre/web/automate/`). Headless
  today via `ebook-convert <recipe> out.epub`; the natural owner is a CalibreQuarry
  `run news` verb. Unowned until a lane claims it.
- **Device sync**: the USBMS subset is headless today (`ebook-device`,
  `src/calibre/devices/cli.py:247-390`); MTP/wireless (~65 drivers) is P. Natural owner:
  a CalibreQuarry `run device` verb for the USBMS subset. Unowned until claimed.

These rows stay visible here so nothing is silently out of scope; claiming one is a
normal lane decision, not a reversal.

## Parity phases (committed 2026-09-29)

Sequenced, undated; ship order within a phase is free. Upstream evidence cites the
reference clone's `src/calibre/...` lines. The Cross-Repo Implementation Rule applies to
every item: a cquarry ship is not done until the named consumers adopt or waive.

### Phase 14: Completion wave (finishes contracts cquarry owns)

- [x] **Restore-from-trash verbs** (committed 2026-09-29 under the automation-set
  decision; was survey-logged). `copy_format_from_trash`/`move_format_from_trash`,
  `copy_book_from_trash`/`move_book_from_trash`, `delete_trash_entry`
  (`cache.py:3503-3568`): cquarry's own `remove_book(delete_files="trash")` is write-only
  today. Size S for the format half; the book half needs sidecar-OPF parsing (adjacent to,
  but distinct from, the declined OPF-generation family: this reads Calibre's own stored
  OPF, it does not generate one). **Shipped 1.24**: the book half parses the entry's
  sidecar `metadata.opf` (stdlib ElementTree) to rebuild the core row; custom-column
  values, annotations, and plugin data are not restored (the OPF carries none of them).
- [x] **`get_dirtied_formats()` read** beside `get_dirtied_books()` and
  `get_annotations_dirtied_books()`. Retires CalibreQuarry's raw sidecar read
  (`modes/fts.py:91`) and unblocks its `fts-index` verb. Size XS.
  **Shipped 1.24**: `list[tuple[int, str]]`, sorted, formats uppercased as stored.
- [x] **`set_custom_column_metadata`** (`backend.py:1407`, `cache.py:3233`): modify an
  existing column's name/editable/display JSON, notably `enum_values`, without Calibre
  open; today nothing can populate that list. Size S. **Shipped 1.24**: honest no-op on
  equal values; a change sets `update_all_last_mod_dates_on_start` like upstream's
  wrapper; datatype and label changes are refused by omission (schema compatibility).
- [x] **The Carrel residue trio, ungated**: `get_book_by_uuid` (the Calibre-Companion
  endpoint dependency), the entity-to-ids resolver, and a bulk formats map. The standing
  gate ("waits for Carrel's lane") is answered: the fork's roadmap (created 2026-09-29)
  pulls them. Size S each. **Shipped 1.24** as `get_book_by_uuid` (NOCASE, None on miss),
  `get_entity_book_ids(kind, name)` (authors/series/publishers/tags/languages; tags are
  the engine's anchored-subtree rule; ratings out, a rating slice is a search), and
  `get_all_formats()` (cached `{book_id: [FMT]}`). Carrel's adoption stays waived this
  round per the decision record.
- [x] **`facet_counts`**: browse facets over a search result; ungated with Carrel's lane,
  ships together with Phase 18's restricted tag browser. Size M. **Shipped 1.24** as
  `facet_counts(query)` + the Phase 18 seam `facet_counts_for_ids(ids)`: per-value counts
  over the restricted set, builtin facet fields plus custom columns by `#label`, ratings
  in stars, count-desc then value-asc.

### Phase 15: Maintenance ring (the lifecycle layer around the write module)

- [x] **`vacuum` / `analyze` / `integrity_check` verb** (upstream `backend.py:1638`
  vacuums the main DB and the attached FTS sidecar; the notes DB stays out of scope).
  Size XS-S. **Shipped 1.24** as `WritableCalibreDB.maintain(*, vacuum, analyze,
  integrity_check, include_fts)`: refuses to run inside `batch()` or mid-transaction,
  reports the check rows, and names the sidecar's attach state.
- [x] **check_library extra-side disk checks** for the integrity family: extra format
  files, extra covers, malformed paths, extra files in book dirs, failed folders
  (upstream `src/calibre/library/check_library.py:50`); cquarry ships the missing-side
  checks only. Size M. Consumer: CalibreQuarry's `--health` lane. **Shipped 1.24** as
  `integrity.check_library_disk(db, *, name_ignores, extension_ignores)`: one walk,
  categorized findings (extra_titles/extra_authors/malformed_paths/malformed_formats/
  extra_formats/extra_files/extra_covers/failed_folders); the missing side is not
  re-answered (find_missing_format_files/find_missing_cover_files own it); the format
  classifier is structural (token extension minus the image/OPF/junk set), not
  upstream's curated BOOK_EXTENSIONS, and POSIX case sensitivity is assumed.
- [x] **FTS queue management verbs** (`fts_unindex`, per-book reindex, full reset): pure
  sidecar SQL against `books_text`/`dirtied_formats` (`cache.py:603-698`,
  `fts/connect.py:75-92`); extraction itself stays Calibre's. Size S. **Shipped 1.24**
  with one boundary named: `fts_reindex_book`/`fts_reindex_all`/`fts_queue_clear` are the
  queue half (upstream `dirty_book`/`dirty_existing`/`remove_dirty`/`clear_all_dirty`);
  upstream `fts_unindex`'s index-row deletion is process-bound -- the `books_text`
  delete triggers tokenize through Calibre's custom FTS5 tokenizer (the schema fact the
  CLAUDE.md NEVER-delete rule is built on), so removing indexed text stays Calibre's
  (an O-lane `calibredb fts_unindex` wrap if a consumer asks).
- [x] **Typed `set_preference` writer** (the 2026-09-29 automation-set reversal; the
  survey's "needs a recorded decision" note is satisfied by that decision): saved-search
  add/delete/rename (`cache.py:3379-3399`), virtual libraries, user categories, grouped
  search terms, and the FTS enable flag (`cache.py:588` + `fts/connect.py:60`) are all
  plain preference rows; cquarry reads all of them and writes none. One schema-faithful
  JSON upsert unlocks the set; this is the calibredb `saved_searches` parity item.
  Size S. **Shipped 1.24** as `set_preference(key, value)` over a five-key whitelist
  (payload validated per key before anything lands) plus `saved_search_add`/
  `saved_search_delete`/`saved_search_rename` (rename resolves NOCASE and REFUSES to
  overwrite an existing name, where upstream silently overwrites -- documented).

### Phase 16: Read-surface wave and shared-helper promotions

- [x] Cover bytes and freshness: `Cache.cover()` / `cover_last_modified()`
  (`cache.py:1426`, `:1481`); web frontends need bytes and conditional-GET mtimes. Size XS.
  **Shipped 1.25** as `get_cover_bytes` / `get_cover_last_modified` (aware-UTC stamp),
  riding `get_cover_path`'s resolution and unknown-book ValueError.
- [x] Inverse virtual-library map: `virtual_libraries_for_books` (`cache.py:3600`).
  Size S. **Shipped 1.25**: `{book: sorted wing-name tuple}`, every requested id
  answered (upstream's shape); a wing that fails to evaluate is skipped with a
  warning where upstream splices an error string into the name tuple.
- [x] Inverse user-category map: `user_categories_for_books` (`cache.py:3645`). Size S.
  **Shipped 1.25**: members probed exactly like the `@Name` location (so
  `@Name:Category` and the map answer identically); composite and unknown-location members
  match nothing rather than erroring.
- [x] `format_hash` / `format_metadata` (`cache.py:1255`, `:1268`): the file-changed
  detector the FTS sidecar's own hash columns compare against. Size XS.
  **Shipped 1.25**: SHA-256 over `get_format_path`'s verified resolution; metadata is
  `{path, size, mtime}` with an aware-UTC stamp.
- [x] `books_by_year` / `books_by_month` over any date field (`cache.py:1057`, `:1080`);
  `analytics.addition_timeline` buckets only the fixed `timestamp` field into counts.
  Size S. **Shipped 1.25**: builtin date locations plus date-typed custom columns,
  restriction-shaped like facet_counts_for_ids; sentinels/blank land nowhere.
- [x] `get_next_series_num_for` (+ custom-column variant, `cache.py:2567`,
  `legacy.py:873`): the preference-aware next series number. Size XS-S. **Shipped
  1.25** with one boundary named: upstream reads `series_index_auto_increment` from
  its tweaks files, which metadata.db never carries, so cquarry reads the library's
  `preferences` table (fallback: upstream's shipped default `"next"`); a local
  tweaks.py override is invisible to any database-side reader. Custom columns by
  `#label`; `current_indices=True` returns the `{book: index}` map.
- [x] Annotation conveniences: filter/limit/user/type variants over `get_annotations`,
  removed-skeleton handling, style discovery (`cache.py:3896-3924`). Size S.
  **Shipped 1.25** as `get_annotations_filtered` (the decoded view plus
  user_type/user/removed, upstream's exact-dict style match, tombstones hidden by
  default -- upstream's ignore_removed inverted to the renderer-facing default) and
  the discoveries `get_annotation_users`/`get_annotation_types`/`get_annotation_styles`
  (styles are what the library holds; upstream's builtin viewer catalog is GUI
  constants, not data).
- [x] `read_backup` (`cache.py:2212`): read the stored sidecar `metadata.opf` to diff
  Calibre's last write against the rows; reads what Calibre wrote, does not generate.
  Size XS. **Shipped 1.25** as `CalibreDB.read_backup` (bytes; None on no
  directory/backup yet, the empty-path rule included; the OPF-generation decline
  untouched).
- [x] Smaller: `size_stats` (`cache.py:1753`), a per-book all-fields link map
  (`cache.py:3130`), `is_fts_enabled` (`cache.py:551`), last-read-position filters
  (`cache.py:3751`). Size XS each. **Shipped 1.25** in one commit: `get_size_stats`
  (notes always 0 -- the recorded decline -- kept for the three-column shape),
  `get_all_link_maps_for_book` (the four builtin fields plus link-carrying custom
  columns via the custom_column_links seam), `is_fts_enabled` (the preference; the
  in-process pool state is not database-visible), and `get_last_read_positions`
  fmt/user/order_by/limit filters. Rode one fix: the custom-column link map was
  stashed series-only inside load_custom_column, so custom_column_links answered
  empty for text/enumeration/rating despite its documented promise.
- [x] **Ordered-VL-names helper**: promotes the near-identical copies at Carrel
  `cps/wings.py:33-47` and Hermitage `app.py:1605-1616` (Calibre sidebar order:
  stored tab position first, unknown names alphabetical). Size XS. **Shipped 1.25**
  as `CalibreDB.ordered_virtual_library_names()`; per the waiver both consumers
  still carry their private copies, to retire in a future consumer wave.
  **Retired 2026-10-02**: the consumer wave shipped (Carrel 0.6.43,
  Hermitage 1.8.6) and both private copies are gone.
- [x] **Unpiped-author display helper**: retires the nine `replace("|", ",")` copies
  across Carrel-calibre-web and Hermitage. Size XS. **Shipped 1.25** as
  `helpers.unpipe_author` (render-identical: a bare comma, so switching call sites
  is not a visual change); per the waiver the copies stay until a consumer wave.
  **Retired 2026-10-02** in the consumer wave (Carrel 0.6.43: seven code sites,
  thirteen template lines through a Jinja filter; Hermitage 1.8.6).
- [x] **Tag-membership id-set rollup**: Carrel `cps/categories.py:29-52` builds
  `tag_path -> frozenset(book_ids)` privately because `tag_rollup` returns counts only.
  Size S. **Shipped 1.25** as `CalibreDB.tag_rollup_ids(ids=None)`; the counts-only
  helper stays for count consumers, and Carrel's private copy retires in a consumer
  wave per the waiver. **Retired 2026-10-02** (Carrel 0.6.43 adopts it).
- [x] **Identifier-link helper, Open Library canonical** (Brandon's 2026-09-29 call):
  ISBN links resolve to `openlibrary.org/isbn/`; Carrel's WorldCat mapping
  (`quarry_grid.py:581`) switches; Hermitage's mapping is already the canonical shape
  (`codex.py:124-138`). Size XS. **Shipped 1.25** as `helpers.IDENTIFIER_LINKS` +
  `identifier_link()` (Hermitage's table verbatim, unknown types None); Carrel's
  WorldCat switch is its consumer wave's business. **Switched 2026-10-02** in the
  consumer wave (Carrel 0.6.43 adopts the canonical table and drops WorldCat;
  Hermitage 1.8.6 retires its now-redundant private copy).

### Phase 17: Write-side extras

- [x] Author `sort`/`link` writers (`cache.py:3050`, `:3073`, and the generic
  `set_link_map`, `cache.py:3176`): cquarry reads `author_links` and recomputes author
  sort inside its own setters but cannot edit a link column. Size S. **Shipped 1.25**
  as `set_author_sort_name` (row-level `authors.sort`, book-level `author_sort`
  recomputed " & "-joined) and the generic `set_link_map` over the four entity kinds
  plus custom columns by `#label`; one named deviation from upstream: unknown values
  raise instead of vanishing silently (a link targeted at a misspelled name should
  fail loudly).
- [x] Pages value writer (`set_pages`, `cache.py:2100`): a frontend that computes page
  counts itself cannot record the value or clear the `needs_scan` flag today. Size XS.
  **Shipped 1.25**: one row per book (the book column is the table's PRIMARY KEY),
  `needs_scan` lands 0, honest no-op on an identical clean row, pending scans always
  rewrite.
- [x] Extra-files (`data/` dir) verbs (`cache.py:4099-4181`): cquarry ignores the data
  directory entirely, reads included. Size S-M. **Shipped 1.25** as `list_data_files`/
  `get_data_file` (reads) and `add_data_file`/`rename_data_file`/`remove_data_files`
  (writes, pure filesystem like the trash verbs: no rows exist for extra files, so no
  queues and no touching). Shared traversal guard on both sides (absolute, `..`, empty
  components raise); upstream's `merge conflict[N]` auto-rename layout reproduced;
  the recycle-bin remove mode stays GUI-only. `merge_extra_files` stays out -- item
  17's copy primitive deliberately excludes data/ extras.
- [x] A blessed cross-library copy primitive (modeled on `copy_to_library.py:77`):
  composable from existing reads + writes except the declined annotations postprocess
  and data/ extras; duplicate/automerge policy stays frontend. Size M. **Shipped
  1.25** as `WritableCalibreDB.copy_book_from_library(src_db, book_id,
  *, preserve_timestamp=True)`: one `batch()` on the destination, format files
  through `add_book`'s seed path, per-author sorts then the book-level
  `author_sort` verbatim. Plugin data and conversion options gain carriage with
  this release's blob writers; custom columns and the uuid stay uncopied (the
  source-OPF rule; always-fresh like upstream's default).
- [x] book_storage / plugin-data / conversion-options writers (`cache.py:4053-4082`,
  `:2913`, `backend.py:2955`): reads exist for all three tables, writes none;
  opaque-blob passthrough. Size XS-S. **Shipped 1.25** as `set_plugin_data`
  (str verbatim, other payloads json.dumps'd like upstream; None deletes),
  `set_conversion_options` (bytes verbatim, str UTF-8; upstream's in-process
  pickling named as the caller's boundary), and `set_book_storage` (upstream's
  JSON shape with the timestamp stamped here). None of the three queue OPF
  resync, matching upstream. The copy primitive gained conversion-option
  carriage in the same commit (upstream's copy_one_book postprocess copies
  them; plugin data it does not).

### Phase 18: Restricted tag browser (the large candidate)

- [x] **`get_categories` with restriction and per-node book sets** (`cache.py:1897` ->
  `categories.py:312`; upstream's `Tag` carries `id_set` and `search_expression`, plus
  synthesized `search` and `news` categories). The tag-browser-over-a-search-result story
  `get_tag_browser_counts` (whole-library SQL views, counts only) cannot answer. The
  portable subset is builtin + storage-backed custom columns + restriction + id sets;
  composite-column categories stay gated by the §7 template-engine boundary. Ships
  together with Phase 14's `facet_counts` for Carrel. Size M-L. **Shipped 1.25** as
  `CalibreDB.get_categories(book_ids=None)`: nodes carry `{id, name, sort, count,
  avg_rating, id_set, search_expression}` (the expression reproduces the id set,
  swept per-node in tests); counts and entity-view average ratings
  agree with `get_tag_browser_counts` where they overlap. Named in the ship notes: the
  views' ratings `avg_rating` column is an upstream cross-join artifact (every row
  identical, verified live), so only counts are held to agreement there; rating nodes
  surface stars per the cquarry convention; zero-count unlinked entities appear only
  when held (upstream's get_categories rule); user categories/`search`/`news` stay
  outside the portable subset. Verified against the live library: 12 categories, ~8k
  books, per-node roundtrips OK.

## Still gated (reopen conditions unchanged by the program)

- [ ] **`merge_books(book, duplicate, policy)`**: waits for the acquisition-importer lane
  to pull it (standing gate). Size M.
- [x] **`schema_version()`**: shipped in v1.31.0 (issue #35, reopened on consumer ask).
- [ ] **pypi environment tag-deployment policy**: UI-only on GitHub today (Settings ->
  Environments -> pypi -> Deployment branches and tags); the REST API creates
  branch-type policies only, and any branch policy rejects tag deployments outright
  (the v1.22.0 erratum). Apply if and when GitHub ships REST/UI parity.
- [x] **Hermitage's Flatpak side** (that repo's gate, recorded here for the trigger map):
  the pip-floor policy decision and the forward-only tag the manifest's `hermitage`
  module pins. **Decided and landed 2026-10-02** (Brandon): the install floor drops
  to 3.13+ and the manifest repins cquarry to `v1.25.0+py313.1` -- the compat-py313
  branch synced forward through the 1.25 line (90-commit merge; bare except-groups
  re-parenthesized; one genuine fix: a TYPE_CHECKING annotation 3.13 evaluates
  eagerly, quoted; the 3.13.15 suite green, 653 tests; the publish trigger stays
  defused). Hermitage 1.8.6 shipped with the decision.
- [x] **Dependabot's two open major-bump PRs** (actions/checkout 4 -> 7,
  actions/setup-python 5 -> 7): resolved 2026-09-30, both merged and CI green
  (#3 setup-python 5.6.0 -> 7.0.0, #4 checkout 4.4.0 -> 7.0.1).

## The v1.25.0 parity audit (2026-10-02, four-agent review + claim verification)

Four review agents (read surface, write path, search/categories, schema/drift)
against the reference clone at v9.15.0+128 master commits, then two bug-hunt
agents and an independent claim-verification pass (8/8 top claims confirmed,
zero refuted). Findings below are the durable record; dispositions are boxes
because each needs either a fix lane or a recorded decision.

### Confirmed bugs (shipped code) -- ALL FIXED in 1.26.0

Every box below shipped in the 1.26.0 fix wave (2026-10-02, same day as the
audit): the book_storage shape + its missing read half
(`get_book_storage`), the remove_book stranding cleanup, the
get_categories rule + identifiers category + expression escaping, the
compat-branch erratum commit, the bare-term identifier-key sweep, the
custom-series index writer (`set_custom_series_index` + the 1.0 seed),
the all:false loop, cover's numeric vocabulary, the creation-time author
flip + comma->pipe, remove_format's needs_scan, always-JSON plugin data,
the conversion-options frame (with the copy path unwrapping framed
sources), and the honest sort-writer no-op + update_books=False. Recorded
as spec §5 entries 14-17 rather than changed (2026-10-02): the enum
count-operator gap, negative `Ndaysago`, `dayago` singular, `loc:="X"`'s
contains-vs-exact degradation, the translated date vocabulary, and the
search-behavior prefs (each is dependency-bound or GUI-state-bound; §5
carries them). The audit's seventh search item, the unregistered-`@name:`
all: sweep, was RETRACTED against the upstream reference clone
(db/search.py:601-602, :719-721, get_user_category_matches:907-929):
upstream returns the empty set for an unregistered `@name:`, same as
cquarry -- no divergence to record, and CLAUDE.md's match-nothing claim
was right all along. Also recorded, not adopted: upstream's
localized language node names, ICU sort keys, avg_rating's 0-vs-None
default, and the popularity/first-letter sort parameters (presentational
or ICU-bound).

- [x] **`set_book_storage` writes the wrong column shape** (round-trip corrupt;
  claim-verified): cquarry stores `json.dumps({"timestamp", "data"})` in the
  `data` column where upstream stores ONLY `json.dumps(entry['data'])` (the
  timestamp is its own REAL column), and upstream's reader validates every data
  key/value as a str -- every cquarry-written row raises InvalidBookStorage and
  is dropped with a stderr print. The shipped test asserts the wrong shape; the
  spec §3.6 and API.md text describing "upstream's JSON entry shape" is wrong
  about upstream. Also missing vs upstream: the newer-timestamp-wins guard, the
  1 MiB UTF-16 cap, str-only validation. The `book_storage` READ half never
  shipped at all (roadmap Phase 17's "reads exist for all three tables" was
  false for it).
- [x] **`remove_book` strands `books_pages_link` (and `book_storage`) rows**
  (claim-verified): cquarry's write connection never sets `PRAGMA
  foreign_keys=ON`; upstream relies on those two tables' `ON DELETE CASCADE`
  (its `books_delete_trg` does not cover them), so cquarry's manual cleanup
  misses both. `books_pages_link.book` is the table's PRIMARY KEY with a
  create-trigger inserting a row per books INSERT, so a later
  `move_book_from_trash` (re-inserting the original id) aborts with
  IntegrityError: the remove-to-trash-to-restore round trip is broken on any
  library with page rows.
- [x] **`get_categories` emits engine-unparseable expressions** for bool custom
  columns (`#x:="1"` -> the boolean matcher raises; it lowercases the `=`
  prefix), datetime custom columns (the ISO time component breaks the date
  parser's int() call), and any value containing a double quote (never
  escaped). Violates the node/search-expression agreement guarantee; the
  sweep test's fixture only has enum+int columns.
- [x] **The compat branch's tagged record needs an erratum** (v1.25.0+py313.1):
  its entry says "413 collected ... green" where the actual final 3.13.15 run
  was 653 collected, green (413 was the pre-fix intermediate that FAILED on
  test_write import); the branch's own `## v1.18.0+py313.1` entry was dropped
  from patchnotes.md in the merge (the pushed tag keeps it, but the house
  convention is entries never leave the file); spec.md §2's body line still
  says "Python 3.14+ standard library" against the branch's 3.13 floor, and
  so does the README line and the classifiers.

### Parity divergences (confirmed; fix or record in spec §5)

- [x] **Bare-term sweep never text-matches identifier KEYS; upstream does**
  (claim-verified): upstream's identifiers field is a searchable text field
  whose searchable values are dicts, and the matcher iterates the dict (its
  keys) -- bare `isbn` matches key-holding books upstream. spec §3.2's "the
  code now matches upstream instead of the claim" is factually wrong about
  upstream (the 1.18 change replaced a true claim with a false one). Fix the
  sweep, then rewrite the sentence.
- [x] **Custom series columns have no index writer**: upstream writes `extra`
  (default 1.0) on series-column assignment and ships a `custom_series_index`
  setter; cquarry's `_write_pattern_a` inserts (book, value) only, so its own
  writes leave `#label_index` NULL and permanently unset. **NEW DECISION NEEDED** (the
  survey never surfaced it).
- [x] **`all:false` computes missing-ALL-fields; upstream computes
  missing-AT-LEAST-ONE** (claim-verified; single-field `false` agrees). Also
  upstream's sweep probes datetime/bool customs in the presence branch and
  sweeps numeric customs in the numeric probe; cquarry probes four builtin
  numerics only.
- [x] **`cover:` is numeric upstream** (int 0/1; `cover:yes` RAISES) vs bool
  in cquarry (`cover:1` raises); spec §5.9's "full yes/no vocabulary" claim
  overstates for cover specifically.
- [x] **New-author sort at row creation** (claim-verified): upstream applies
  `author_to_author_sort` at creation on writer paths; spec §3.6's "runs on
  GUI metadata edits, not row creation" is factually wrong, and cquarry's
  unflipped default is a real divergence. Related, same code path: upstream
  stores author names containing commas with the comma as `|`; cquarry stores
  verbatim (the render-side unpipe convention implies the storage one).
- [x] **`remove_format` never sets `needs_scan`** where upstream's
  remove_formats queues a pages rescan.
- [x] **`set_plugin_data` stores plain strings unquoted** where upstream
  json.dumps everything (upstream's reader json.loads -- unquoted strings
  fail to the default, row invisible to Calibre); datetime/bytearray envelope
  serialization also differs.
- [x] **`set_conversion_options` omits upstream's 10-byte pickle envelope**
  (protocol-2 frame; fresh cquarry-written rows are undecodable by Calibre's
  reader; only copied-from-upstream blobs round-trip). Documented as
  passthrough, but the envelope is 10 bytes of stdlib struct and the failure
  mode was understated.
- [x] **get_categories vs upstream categories.py**, beyond the recorded
  subset: upstream has an IDENTIFIERS category (one node per identifier key);
  upstream's is_category rule is `normalized` (int/float/bool/datetime
  customs are NOT categories -- cquarry over-includes them); languages nodes
  carry localized names vs cquarry's raw codes; sort keys differ (ICU
  sort_key with hierarchy handling vs plain .lower(); the
  categories_using_hierarchy pref is unread); avg_rating defaults 0 vs None.
- [x] **copy_book_from_library**: maps series index 0.0 to 1.0 (falsy-or),
  and its author-sort postprocess recomputes every destination book of the
  author where upstream passes update_books=False (existing books rewritten
  + OPF-queued).
- [x] **`set_author_sort_name`'s documented honest no-op does not exist** (an
  equal sort still touches and queues every book of the author; the test
  enshrines the opposite of the docstring).

### Gaps and improvements (unowned; each needs a lane or a decline)

- Snapshot-retry hardening (the logged candidate, now claim-verified with a
  correction: the snapshot path does not surface errors -- it SILENTLY
  degrades to the tear-risk raw copy; `backup_to` propagates. The two paths
  need different fixes).
- `refresh_format_sizes`, `move_library_to` (pure shutil; the Declined list
  covers clone/restore/export but not move), bulk `needs_scan` verbs,
  `delete_custom_book_data` whole-name erase, `rename_items`/
  `remove_items` restrict_to_book_ids, `update_path`, `set_uuid`,
  `newly_added_book_ids`, `last_modified` mtime read, `tags_older_than`
  (companion of the unowned news lane), per-field sort direction in
  list_books, `author_sort_from_authors` as a public read, `has_format`,
  custom-column VALUE-id resolution (G8/G9 family).
- `reindex_annotations` + `vacuum(rebuild_annotations_fts=True)` are
  PORTABLE: the annotations FTS tables use standard unicode61/porter
  tokenizers, not the custom one -- the recorded P-boundary argument does
  not apply to them (corrects an assumption, does not reverse a decline).
- add_book upstream side effects not reproduced or documented:
  `new_book_tags` pref application and custom-column `default_value` fills.
- spec §5 additions from the search audit: RECORDED 2026-10-02 as spec
  §5 entries 14-17 -- enum-multi count operator unavailable, negative
  `Ndaysago` accepted upstream (and `dayago` singular only in cquarry),
  `loc:="X"` degrades to CONTAINS upstream (drops the =) vs exact in
  cquarry (§5.10's "mis-lexes" understated a result-set difference),
  translated date vocabulary, the search-behavior prefs
  (case_sensitive, use_primary_find_in_search, limit_search_columns)
  outside §5.4's GUI-state list. The seventh (unregistered `@name:`
  sweeping the literal as an all: text search) was retracted the same
  day: upstream's reference clone matches nothing, same as cquarry.

### Confirmed parity (the audits' positive findings)

~20 read behaviors verified exactly matching (the series-number preference
algorithm branch-for-branch, last-read-position filters, the inverse
user-category map shape, format_metadata, trash family, identifier
cleaning line-for-line); series-reset-to-1.0, the FTS queue half, and
metadata_dirtied hygiene verified across every metadata setter; the
exact-match component semantics, candidate-set boolean evaluation, and
super-quote machinery verified implementation-vs-implementation; the
schema facts (link-table asymmetry, the \n\x1f\n annotation join,
identifiers UNIQUE(book,type)) re-verified against the DDL; the trigger/UDF
fidelity question closed with proof (no unregistered SQL function is
reachable from any cquarry write; filtered views and meta never selected).
Upstream drift since v9.15.0: exactly one schema change (book_storage,
schema v27->v28 -- already ported, with the shape bug above) and zero
grammar/date/GPM/FTS/annotations/backup changes; everything else is
in-memory perf the read-only port does not need.

## The Calibre 9.16 watch audit (2026-10-09, parity-watch automation)

The Friday parity-watch automation tripped its schema-search tier on
v9.16.0 (tagged 2026-10-09; seven parity-surface files moved, the most
since 9.12). Full read-only audit against cquarry v1.26.1 the same day;
suite green before (672 tests) and after (677 plus the five new
regression tests; corrected 2026-10-11 -- the tree at v1.26.2 carries
677, the original "674 plus two" undercounted the wave).

- **Schema v27 (`book_storage`) ratified.** Upstream shipped the table
  cquarry mirrored from master in 1.25: same DDL, same write semantics
  (bare str->str map, `ensure_ascii=False`, newest-timestamp-wins,
  INSERT OR REPLACE, format strip+upper), cascade cleanup covered by
  `remove_book`. The support gate is `user_version > 27`; fresh
  libraries are born at 28 and the upgrade driver bumps N->N+1 per
  method, so upgraded libraries land there too (no upstream off-by-one).
  cquarry's `_require_table` checks the table itself and raises on
  pre-v27 schemas. The stale gap row for the read half (shipped in
  af41e52, 1.26.0) is removed from the gaps list above.
- **ONE divergence family, fixed same day (1.26.2):** upstream's
  `single_text` adapter now whitespace-collapses single-valued text,
  series, AND enumeration custom column writes (`' '.join(x.split())`
  over the stripped string; whitespace-only clears; enums are adapted
  before validation, so a double-spaced spelling of a listed value
  normalizes where cquarry raised), and its `multiple_text` adapter has
  always collapsed each item of multi-valued columns; cquarry stripped
  ends only and stored the interior verbatim. Mirrored in
  `_write_pattern_a` (all four branches) and `add_custom_column_values`,
  with regression tests. Comments deliberately moved to the verbatim
  `long_text` adapter upstream (its behavior is unchanged: end-strip,
  empty-to-None).
- **Search: no action.** The `_match` ASCII fast path (upstream commit
  412efe1f56) is locale-escaped and falls back to the exact ICU calls
  the old code made; observable match semantics are unchanged, so
  SearchEngine parity is unaffected.
- **Tag browser: no action.** The 327-line categories.py work is a new
  CategoriesCache (copy-on-read, incremental refresh, quiet rebuilds
  under a CategoriesInvalidatingLock); per-field content computation is
  untouched, so get_categories' output contract holds.
- **Read paths: no action.** The books-table single scan, the
  data-table max-size rework, and the series sort-key short-circuit are
  internal mechanics; SizeTable still aggregates MAX (cquarry's SUM
  deviation is untouched and still documented).
- **Snapshot-retry candidate reference updated** (the hardening entry
  below now points at 9.16's 60-second busy-time budget +
  `can_use_sqlite_in` probe + /tmp fallback, not the 9.15 ten-attempt
  loop).
- Consumers: no caller in CalibreQuarry, bindery-cli, Hermitage, or
  Carrel-calibre-web writes single-valued text/series custom columns
  through cquarry, so nothing downstream is owed by the 1.26.2 change.

## The set_authors piped-collision fix (2026-10-11, issue #5)

Live failure during the big-wave library phase 3: `set_authors` with a
comma-bearing display name (`John William Strutt, Baron Rayleigh`)
missed the lookup against the raw spelling, and the create path's piped
INSERT (`name.replace(",", "|")`) then collided with the existing
pipe-import artifact row `John William Strutt| Baron Rayleigh` --
UNIQUE(authors.name). The batch machinery rolled the 143-book pass back
cleanly, so no data was hurt; the crash fires exactly when the comma
form is the fix for an existing piped form, the author-byline-repair
case the setter exists for.

Upstream never hits this because its lookup keys author rows through
the DISPLAY form: `AuthorsTable` unserializes stored pipes back to
commas when it loads the id map (tables.py), so a comma-name lookup
already reuses piped rows and the piped INSERT only fires on a true
miss. cquarry resolves with direct SQL against stored spellings, so the
fix tries both: raw spelling first (`rename_entity`'s verbatim comma
rows win), then the piped form, and only a double miss reaches the
INSERT (`_author_row_for_name`, shared with `_author_sort_keys` so the
add_book dry-run plan's `new`/`sort` predictions agree with the real
write). Reuse keeps the row's hand-tuned sort, exactly like raw-name
reuse always has. Suite green before (677 tests) and after (683 plus
six new regression tests: set_authors reuse with verbatim spelling and
hand-tuned sort kept, NOCASE reuse, comma-row precedence with the
orphaned piped variant pruned, add_book over a piped row, and the
dry-run plan reporting the piped row as existing).

Follow-up wave (the three adjacent surfaces the fix's code-review
verified were left as deliberate non-goals for 1.26.3; Brandon chose
"all three as one wave" by AskUserQuestion the same day, shipped as
the v1.27.0 lanes):

- [x] **Display-form resolution across the author write surface
  (v1.27.0, lane 1).** `set_author_sort_name`, `rename_entity` (old
  name and merge detection), `set_link_map(kind="authors")`, and
  `remove_entity_everywhere` resolve through `_resolve_author_id`:
  exact raw spelling, NOCASE raw (lowest id), then the piped display
  form NOCASE -- the 1.19 exact-first contract preserved with the
  display-form stage appended, matching upstream's display-form-keyed
  lookups. A comma new-name in a rename now MERGES into an existing
  piped row, the survivor keeping its stored name (upstream's replace
  path; verified in the reference clone, tables.py rename_item).
- [x] **Display-form layout (v1.27.0, lane 2).** `_first_author_name`
  flips the legacy pipe to the comma before any path builder, so
  directories and format stems read `Leckie, Ann/...` for piped-stored
  authors exactly like upstream (whose path inputs are unserialized
  id-map entries). Pre-1.27 underscore directories converge on each
  book's next write; no bulk migration (Calibre itself lays out display
  forms, so this is convergence toward the canonical shape).
- [x] **Reverse resolution direction (v1.27.0, lane 3).**
  `set_authors`/`add_book` display-normalize incoming author names
  first (pipes become commas, upstream's authors-only write adapter,
  db/write.py get_adapter), so a pipe-bearing input resolves and stores
  exactly like its comma form instead of duplicating rows. The other
  name-taking verbs deliberately do NOT normalize: their raw-first
  resolution is what lets a caller target a piped row by its stored
  spelling when both spellings exist.

## The entity case-change wave (2026-10-11, issue #6)

Third live occurrence of the same trap in Brandon's library (ABRAMS/Abrams
2026-10-04, Daw Books/DAW Books and ROC/Roc 2026-10-11): a case-variant
target spelling resolved NOCASE to the existing row and the setter
reported already-so, silently no-oping the consolidation until a
`rename_entity` sweep caught it. Filed as issue #6 with two suggested
shapes; the fix is the parity one, and it turned out the spec had been
defending a misreading.

- [x] **The spec premise corrected.** §5.12 (2026-09-12) claimed upstream's
  write default was `allow_case_change=False`, citing `get_db_id`. The
  flag actually flows from `many_one`/`many_many`, whose callers default
  it True (`Writer.set_books` db/write.py:558, `set_field` cache.py:1970
  -- the path the GUI's metadata edits ride); only the retired legacy
  `db.py` API wrapped False. `change_case` rewrites the row name and
  dirties every linked book. Same error class as the two sentences the
  v1.25.0 audit rewrote.
- [x] **Case-change parity across the name-taking setters (v1.28.0).**
  `set_publisher`, `set_series`, `set_authors` (hence `add_book` and the
  trash restore, which funnel through the setters), and `add_tag`
  re-case a NOCASE hit that differs only by case to the requested
  spelling, touch + queue every book linked to the row, and report True.
  Authors: display-form comparison and storage, the row's sort
  deliberately NOT rewritten (upstream's `change_case` writes only the
  name column; its asort_map recompute is session memory that reverts
  on reopen, so hand-tuned passthrough sorts survive and
  `set_author_sort_name` stays the re-keying verb), each linked book's
  `author_sort` updated only when it matched modulo case (upstream's
  strcmp rule), paths re-laid through the deferred machinery. Series:
  in-place rename, indexes untouched.
- [x] **The tag duplicate-row divergence fixed in the same pass.**
  `add_tag` resolved EXACTLY and INSERTed a second row for a
  case-variant spelling -- the only cquarry path that could create
  case-duplicate rows (which upstream's `fix_case_duplicates` collapses
  on its next write; cquarry now never creates them and deliberately
  does not heal pre-existing ones -- `rename_entity`'s merge is the
  tool). `remove_tag` gained the NOCASE fallback so a case-spelled
  removal cannot miss. `add_custom_column_values` dedupes by row id now,
  so a case-variant append re-cases instead of colliding with
  UNIQUE(book, value).
- [x] **Custom-column text family included; exclusions named.** Pattern-A
  text/series/multi-text value rows re-case like the builtin entities
  (same upstream writer); enums are excluded because upstream's enum
  writer hardcodes `allow_case_change=False`, languages because upstream
  keys them exactly (odd-case rows reuse as-is), ratings because they
  are numeric. Multi-valued items dedupe case-insensitively keeping the
  first spelling (upstream's `uniq(vals, kmap)`), so `["ya", "YA"]`
  stores one row instead of fighting over the re-case.
- [x] **rename_entity / remove_entity_everywhere untouched.** Their
  exact-spelling-first resolution is the ratified 1.19 contract and they
  are the rename/removal verbs, not state setters; the issue's own
  workaround keeps working verbatim.

## The Calibre 9.17 watch audit (2026-10-23, parity-watch automation)

The watch's second schema-search trip (v9.17.0, tagged 2026-10-23; the
verdict file was `notes/connect.py`, which is out of cquarry's scope by
contract). The skim's commit list was what mattered: upstream spent the
release fixing a regression in the exact adapter 1.26.2 mirrored. Full
read-only audit against this tree (then v1.28.0); suite 703 -> 707 with
four new regression tests; fixes shipped same day as v1.28.1.

- **The NBSP regression, mirrored and fixed (1.28.1).** 9.16's
  `' '.join(x.split())` collapse -- enshrined by 1.26.2 -- silently turned
  the three non-breaking spaces (U+00A0, U+2007, U+202F) into regular
  spaces (`str.split()` treats them as whitespace); users hit it in text
  and comments columns and upstream reverted it in 9.17
  (`75dffc72e7`, `948bd17197`) with `normalize_whitespace`, applied to
  `single_text` AND per-item `multiple_text`. cquarry mirrors it as
  `_normalize_ws` (strip ends, collapse breaking runs, preserve the three
  code points) across all four `_write_pattern_a` branches and
  `add_custom_column_values`. The builtin comments field also now routes
  through the whitespace-preserving adapter upstream -- cquarry's
  `set_comments` was always a verbatim upsert, so that half needs nothing.
- **Extra-file write atomicity, mirrored and fixed (1.28.1).** Upstream's
  `add_extra_file` used to open the destination directly, truncating an
  existing file when the source read or write failed part way
  (`6be01ad3fa`); it now writes through a temp file + atomic replace.
  cquarry's `add_data_file` had the same shape; it now writes through a
  `.cquarry-tmp` + fsync + `os.replace` with temp cleanup on failure, and
  a regression test pins the intact-destination behavior.
- **Audited, no action:** `247f690889` (upstream's restore_original_format
  used to leave an empty placeholder where the current format lived before
  renaming over it -- cquarry reads the ORIGINAL bytes into memory first
  and places them atomically after the rows commit, so the destroy
  window never existed here); `d0e97cd8d5` (upstream trash moves are
  copy_tree with partial-copy data loss on failure -- cquarry's trash move
  is a same-filesystem `shutil.move`, atomic by construction, and the
  rows-first ordering means a failed move leaves the files in place);
  `81bf49a733` (upstream atomic format replacement -- `set_format`'s file
  swap stays the caller's atomic-replace job by documented contract, and
  cquarry's own byte placement is already atomic); `7c73d6d2a1` and
  `508cc1eb49` (in-memory field-cache coherence fixes with no cquarry
  counterpart); the notes-sidecar work (`b88b83a6c7`, `401f81c01b`,
  `5c58ba46ce`, `notes/connect.py` itself) and the annotations fix are out
  of scope by the recorded declines.
- **Snapshot-retry candidate unchanged** -- 9.17 did not touch the backup
  path; the 9.16 reference shape stands.

## The set_format extension-name guard (2026-10-29, issue #9)

A live incident on book 11305 (the 2026-10-28 supersede swap): a repair
session passed the FILENAME ("`<stem>.epub`") to `set_format`'s `name`
argument, which stores verbatim, so `data.name` carried the extension and
every consumer that resolves the file as `<name>.<fmt.lower()>` (cquarry's
`get_format_path`, CalibreQuarry's `reconcile_file_metadata.py`, Carrel's
download-link path) then built `<stem>.epub.epub` and reported the book
unreadable while the real file sat fine on disk. Upstream never accepts a
caller-supplied stem at all (`cache.add_format` reuses the stored name and
`backend.add_format` derives the filename from title/author), so the
low-level cquarry surface is the only place the two halves can
desynchronize, and the fix is validation, not behavior change:

- **Both format-row setters refuse the format's own extension
  (1.28.2).** `add_format` and `set_format` raise `ValueError` when
  `name` ends (case-insensitively) with `.<fmt.lower()>`, with the message
  naming the stem to pass instead. Refusal over auto-strip: the repo's
  style is loud errors over silent correction (the `set_link_map`
  precedent), and auto-strip would churn the `True`/`False` return
  contract. Legitimate dotted stems (`Anon.2023`) pass; only the format's
  own extension is refused, so `ORIGINAL_<FMT>` rows refuse
  `.original_<ext>` spellings. Pre-existing corrupted rows surface the
  same way through the row-derived internal callers
  (`move_format_from_trash`, save/restore_original_format): the guard
  fires exactly where the corruption would propagate, which is the
  incident's own remedy (fix the stem first).
- **Suite 707 -> 708** (one regression test over both setters, the
  case-insensitive refusal, the dotted-stem pass, and the
  `ORIGINAL_<FMT>` suffix shape).
- **Downstream sweep (six call sites across the four consumer repos):**
  only CalibreQuarry's free-text `--add-format`/TUI entry can legitimately
  feed an extension-suffixed name (user error, which the guard is for);
  the `integrate.py` sites and bindery-cli's `install_format` all pass
  data-row or `Path.stem` values that the guard passes on healthy
  libraries, and bindery already catches `ValueError` and fails soft.
  Hermitage and Carrel-calibre-web never import `WritableCalibreDB`.
  CalibreQuarry owes the floor bump (its issue #35 precedent).

## The cover.jpg-only fix (2026-11-01, issue #10)

The 2026-11-01 CofD batch (9 PDFs) made it visible: covers rendered by
`pdftoppm -png` and passed to `set_cover` landed as `cover.png` files with
`has_cover=1`, so every programmatic check passed, yet Calibre's GUI showed
nothing. Upstream reads ONLY `COVER_FILE_NAME` = `'cover.jpg'`
(`db/constants.py`; zero `cover.png` references in the backend), so a
`cover.png` is invisible in the GUI, device pushes, and every cover query.
Both cquarry halves diverged: the write side (PNG source to `cover.png`)
and the read side's `cover.png` fallback, which is what masked it. The
ground truth came straight from the calibre clone before anything was
written:

- **Write side always `cover.jpg` (1.28.3).** `set_cover` and
  `add_book`'s cover seed (plus the dry-run plan's `cover` field) name the
  file `cover.jpg` unconditionally; sniff-or-raise stays as validation and
  the bytes land verbatim, PNG included -- upstream's own
  `no_processing=True` shape. Upstream's default path re-encodes PNG to
  JPEG via PIL (`save_cover_data_to`, quality 90); no stdlib JPEG encoder
  exists, so the verbatim bytes are the recorded deviation (spec §5.18),
  and every upstream reader content-sniffs, so display is unaffected. A
  stale `cover.png` is swept on every write (legacy rows heal on their
  next `set_cover`).
- **Read side `cover.jpg` only (1.28.3).** `get_cover_path` /
  `get_cover_bytes` / `get_cover_last_modified` drop the `cover.png`
  fallback: legacy png-only books read as coverless (the GUI's answer) and
  surface in `find_missing_cover_files`; one `set_cover` call heals a
  book. `remove_cover` still sweeps both names; `check_library_disk`
  keeps `cover.png` as a tolerated normal (legacy dirs; nothing writes
  one anymore); `move_book_from_trash` still catalogs a cover over either
  file's presence (the audit predicates then tell the truth about
  visibility).
- **Suite 708 -> 710** (the png-naming pins rewritten to the new
  contract, a legacy-stale-png sweep case and a copy-verb
  png-only-source case added, the read-side fallback pins flipped to
  None).
- **Downstream sweep (the four consumer repos):** Carrel-calibre-web has
  one test pinning the png fallback
  (`test_cover_route_serves_png_primary_covers`) that needs the same
  update; CalibreQuarry (the heaviest PNG writer: the cover-source
  ladder's pdftoppm renders are PNG by construction -- the incident's own
  path) and Hermitage (placeholder degradation, two stale doc comments)
  need awareness only; bindery-cli never touches cover APIs. Issues filed
  in the three trackers.

## The Calibre 9.18 watch audit (2026-11-05, parity-watch automation)

The watch's third schema-search trip, and the heaviest release since 9.12:
8,316 lines across 79 db files, thirteen high-tier files tripping the
verdict. The volume turned out to be a repo-wide type-annotation sweep
(`aa8463740f` enforced typing for the db package; `74cf42e581`,
`659759d899`, `ad42fa09db` annotated library/ebooks/db and fixed latent
bugs found on the way; the lint auto-fixes rode along). Full read-only
audit against this tree (then v1.28.3); suite 710 -> 716 with six new
regression tests; the one parity gap shipped same day as v1.29.0.

- **The date-search vocabulary, mirrored (1.29.0).** `d318054731` added
  `lastmonth` (previous calendar month, month precision), `thisyear`
  (year precision), `lastyear` (year precision), and the counted
  `Nmonthsago`/`Nyearsago` (month and year precision), all driven by a
  `months_ago` helper (first day of the month N months back, a clean
  divmod). cquarry mirrors the helper as `_months_ago` and the five words
  in `_parse_target`; the existing `_eq`/`_gt`/`_lt` precision machinery
  (fc 1/2/3) needed no changes. The new words keep the recorded §5.15
  edges: `\d+` counts only (negative counts raise where upstream's suffix
  search accepts) and English-only spellings (upstream's `_()`-localized
  forms stay unmirrored); upstream's new words are plural-only, mirrored
  exactly, so no new singular edge. Gigantic counts raise ParseException
  like `Ndaysago`.
- **Date-precision fix: no action.** `e4903034eb` fixed upstream's
  dateutil-based parser comparing dotted and month-name spellings
  (`15.01.2020`, `January 2020`) by year only -- the precision was chosen
  by counting `-`/`/` separators. cquarry's explicit-format parser
  (`-`/`/` separated year/month/day only) REJECTS those spellings instead
  of parsing them, so the mis-compare cannot occur here; the
  format-acceptance difference is the recorded §5.7 dependency-bound
  deviation, now slightly wider (upstream also handles `month.year`/
  `year.month` dotted forms explicitly).
- **Fieldless-numeric fix: no action.** `55dd295877` fixed upstream's bare
  `int(float(query))` truncation (`3.7` matched 3 stars, `0.4` matched
  unrated books, `2.5` matched 2 stars but not 2.5). cquarry's bare-term
  numeric probe (`_ALL_NUMERIC_FIELDS`, exact float equality) never
  truncated -- probe-verified against a throwaway library: whole and half
  stars match, `3.7` does not match 3 stars, `1.5` does not match int 1,
  `0.4` matches nothing, and quarter-star ratings cannot exist on either
  side (both round to whole internal units). Recorded observation, not a
  9.18 delta: the bare-term probe covers builtin numerics only
  (`series_index`, `rating`, `pages`, `size`); upstream's bare sweep also
  reaches custom numeric columns -- a §5 candidate if ever wanted.
- **Schema: unchanged.** `user_version` stays 28; the `schema_upgrades.py`
  diff was type annotations only (same for the notes/ and fts/ sidecar
  schema files).
- **Annotations rework: no action.** `annotations.py` (+135/19) is type
  annotations plus upstream's `CFISortKey` sort-key rework for the
  highlight merge/sort fixes (`3261111b5f`, `eac0a848a3`) -- viewer-side
  ordering cquarry's decoded reads do not mirror.
- **Latent-bug fixes: no action.** `263f8c8fb8`'s real fixes are a
  hardcoded `can_cache` flag (query-planner internal), a bytes-decode path
  in the multiple-sep split (cquarry's typed API takes strings), and
  empty-source guards for format paths cquarry's existing validation
  already covers (the 1.28.2 extension-name guard family). `366e49fb3b`
  (content-server per-library restrictions) and `f1e441bd32` (calibredb
  remote-template guard) are server/CLI surface cquarry does not mirror.

## The author_sort flip assembly (2026-11-09, issue #11)

A phase-2 verb import (CalibreQuarry 3.84.1 over cquarry 1.29.0) stored
"Kemp, Paul, S."-shaped sorts on every three-token author: the v1.26 port
of upstream's `author_to_author_sort` flip (`e47a2a4`, the D5 audit fix)
transcribed the token discovery faithfully but joined the flipped tokens
with `", "` instead of upstream's comma-on-the-surname-only space join.
Two-token names were unaffected -- with exactly two tokens the two
joiners coincide -- which is why the whole suite and the live library
never caught it; a batch of three-token names did. Ground truth came
from the reference clone before anything was written: a golden-reference
harness exec'd upstream's own function with stubbed default tweaks and
diffed it against cquarry over a 30-input corpus (the eight issue shapes
plus suffix/prefix/copyword/lone-token/bracketed/whitespace edges),
which pinned THREE divergences, not one: the comma join; the
`num_toks < 2` verbatim return, where upstream returns the bare token
with prefixes dropped ("Dr Plato" -> "Plato"); and the suffix-comma
edge ("Dr Plato Jr" -> upstream "Plato Jr", old copy "Plato, Jr" --
the comma gate counts tokens BEFORE the suffix joins). The fix replaces
the assembly tail with upstream's exact shape; the re-run harness
reports zero disagreements. Row reuse keeps stored sorts by design (the
hand-tuned-sort guarantee), so bad rows written by 1.26-1.29.0 need one
`set_author_sort_name(display_name, proper_sort)` call each -- the heal
the issue itself used; nothing converges them automatically. Suite
716 -> 726 (the eight shapes as direct helper tests, plus the edge
family, plus a `set_authors` and an `add_book` end-to-end pin
asserting the row sort and the recomputed book-level `author_sort`
together).

## The audit-fix wave (2026-11-16, issues #12-#15)

Four open issues from two audit passes over 1.29.1 (the 2026-11-13
weekend audit filed #12; the 2026-11-16 deep codebase audit filed
#13-#15), all shipped in one patch release.

- **`get_entity_book_ids("publishers", ...)` was permanently empty
  (#13, read side).** `_BOOK_SELECT` projects the publisher column as
  `p.name as publisher` (singular), but the lookup indexed the hydrated
  rows by the plural kind, so `b.get("publishers")` was None for every
  book and the verb returned an empty set for every real publisher. The
  masking test had only ever asserted the negative case ("Nobody").
  Fixed with a kind-to-row-key map; the test now pins a real hit
  (case-insensitive) alongside the negative one.
- **Format writes skipped the pages rescan without an FTS sidecar
  (#14, write side).** `_mark_fts_dirty` gated the whole body behind
  `_ensure_fts_attached`, so in a library with no
  `full-text-search.db` the `books_pages_link.needs_scan` flip never
  happened -- but page scanning is independent of the content index,
  and `remove_format` already queued its rescan unconditionally. The
  rescan now flips BEFORE the sidecar gate; only the extraction queue
  degrades to a no-op. The masking test (`test_no_sidecar_degrades_to_noop`)
  asserted only that the write succeeded; it now pins the flag.
- **`set_series`/`set_publisher` INSERTed ghost rows on empty names
  (#15, write side).** `name.strip()` reached `_resolve_or_create`
  verbatim when the name was not None, so `set_publisher(id, "")`
  created and linked an empty-named entity row. Upstream routes both
  fields through `single_text` (clone-verified: `dt == 'series'` and
  single-valued `dt == 'text'` both take it; its `long_text` half is
  `strip(); return x or None`), so upstream CLEARS the link on an
  empty value and never stores an empty-named row. cquarry now mirrors
  the full adapter through `_normalize_ws`: empty/whitespace-only
  clears, and breaking-whitespace runs collapse with the three
  non-breaking spaces preserved -- the same shape the custom-column
  writers have had since 1.26.2/1.28.1. `rename_entity` already raised
  on empty names, so the hole was specific to these two setters.
- **Spec truth: the fnmatch claim (#12, docs).** The stdlib-purity
  sentence still enumerated `fnmatch` for the disk-check ignore
  patterns; the disk check matches exact names and extensions (the
  narrowing is recorded in `check_library_disk`'s own docstring). The
  clause is dropped. The purity claim itself re-verified clean.

Suite 726 -> 729 (three new tests; two masking tests strengthened, all
verified red against the unfixed tree and green with the fixes).
No consumer owes a code change: the one downstream `get_entity_book_ids`
call site (Carrel-calibre-web `cps/helper.py:1013`) asks for the
`series` kind, which was never broken, and CalibreQuarry's
`op_set_series`/`op_set_publisher` wrappers pass through to the fixed
setters with no client-side adjustment (the floor issue records the
bump).

## The read-side wave (2026-11-30, issues #20-#23)

Eight-issue audit wave over 1.29.2 shipped in three patch releases by
domain; this is the first (read-side) batch, all four issues confirmed
reproduced against HEAD before planning. The write-side surgical fixes
(#17, #19) and the batch-semantics pair (#16, #18) follow in their own
releases.

- **Piped-stored comma authors went invisible on the read side (#23).**
  The v1.27 display-form parity covered the WRITE verbs only; the read
  paths compared display spellings against raw piped rows. The search
  view now carries display form (upstream's AuthorsTable unserializes
  on load), `get_categories` buckets authors unpiped so node expressions
  reproduce their id sets, duplicate screening and
  `get_entity_book_ids("authors", ...)` unpipe both sides, and
  `precedent_tags` probes both spellings. Hydrated rows stay raw (the
  compat contract consumers display against); piped search queries still
  match nothing, like upstream.
- **Derived `#<series>_index` cache defects (#20).** The collision guard
  protecting a real `<label>_index` column probed a `#`-prefixed token
  against bare-label keys (always missed, so loading `#myseries`
  clobbered the real column's cache), and the derived-index read
  discarded `load_custom_column`'s return (cache check always true, one
  full-table JOIN per candidate book, O(N^2) at scale). Guard probes
  the bare label; the load result is cached.
- **Three N+1 loops (#21).** `get_categories` per-book identifier probes
  (rows already carry them), `export_rows` per-book schema re-reads
  (`get_custom_columns` is cached now, in `_init_caches` so `refresh()`
  covers it), and the per-book comments probes in `field()` /
  comments-typed `_custom_value` (both bulk-load their table now, the
  `_annotations_text` shape). `get_book(include_comments=True)` keeps
  the lazy single-book read.
- **Multi-valued link collapse (#22).** `get_all_link_maps_for_book`
  stamped one `{book_id: url}` onto every value a book holds; it reads
  each value's own link row now, and `custom_column_links`'s collapsed
  shape stays contract-frozen.

Suite 729 -> 754 (25 new tests, every behavioral one verified red
against the unfixed tree; query counts pinned with
`set_trace_callback`; the four review-fix tests ride the same batch). Downstream: read-only fixes, no API shape
changes; consumers benefit through the floor bump (issues filed in the
Phase 3 pass; the #22 per-value map is the one observable return-shape
change, and it is the fix).

## The write-side surgical wave (2026-11-30, issues #17, #19)

The second batch of the eight-issue 2026-11-30 audit wave: two
contained write-side fixes in one patch release.

- **Namespaced creator roles (#17).** `_read_trash_opf` read only the
  bare `role` attribute; real Calibre sidecars carry `opf:role`
  (ElementTree's Clark key), so every creator defaulted to `aut` and
  `move_book_from_trash` rebuilt author lists with editors and
  translators in them. The role resolves both spellings now, the same
  pair the identifier scheme already resolved.
- **Exact-spelling-first resolution (#19).** `_resolve_or_create` and
  `_author_row_for_name` probed NOCASE-only, so on tables holding
  pre-existing case-variant rows the lower-id variant was picked and
  the 1.28 re-case UPDATE collided with the exact spelling's own row
  (IntegrityError on `set_publisher`/`set_series`/`set_authors`). The
  exact match wins first now, the `add_tag` shape. The author re-case
  UPDATE also stores the piped create shape again (it wrote the raw
  comma, breaking the serialization invariant the INSERT path keeps);
  the 1.28-era test pinning comma storage was reconciled to the
  contract.

Suite 754 -> 761 (7 new tests, every behavioral one verified red
against the unfixed tree; the review pass's doubly-fragmented-table
pin rides the same batch). Downstream: no API changes; consumers get
the fixes through the floor bump.

## The batch-semantics wave (2026-11-30, issues #16, #18)

The third batch of the eight-issue 2026-11-30 audit wave: the
architectural pair, same subsystem (the batch transaction and its
post-commit flush), shipped alone.

- **One FIFO post-commit queue (#16).** The three type-grouped queues
  flushed removals -> relayouts -> fs_ops regardless of the order the
  operations ran; a cover queued before a rename landed in the ghost
  old directory and a rename followed by `remove_book` stranded the
  renamed directory outside `.caltrash`. One causal-ordered queue now
  holds removals, re-lays, and closures; `move_book_from_trash` reads
  the committed `books.path` for its directory move instead of the
  pre-setter raw-creator guess.
- **Savepoints under batch() (#18).** `_begin`/`_commit`/`_rollback`
  issue SAVEPOINT/RELEASE inside a batch, so a caught setter failure
  discards exactly that call's partial writes while the pass commits
  its clean remainder -- the documented "nothing is written unless a
  method returns normally" invariant finally holds for callers that
  catch per-book errors inside one pass. A mid-batch raw commit
  reopens the transaction on the next `_begin` so a savepoint release
  cannot auto-commit.

Suite 761 -> 776 (15 new tests including the review pass's four; three
queue-internals tests migrated to the unified queue; every behavioral
test verified red against the unfixed tree). Downstream: no API
changes; callers that caught setter errors inside a batch stop
committing torn writes through the floor bump.

## The search-fidelity wave (2026-12-01, issues #30, #32, #33)

The first batch of the 13-issue 2026-12-01 audit wave: three
`search.py` fixes, one patch release. [x] shipped in v1.29.6.

- **Quoted operands attach to operator prefixes (#30).** The quoted
  word after `~`, `^`, `\`, `=.`, `=..`, or a relational/count prefix
  now binds to the location token and keeps its operator, so
  `title:~"foo bar"`, `tags:=."Sci Fi"`, and `pubdate:>"2020-01-01"`
  parse as single queries instead of an implicit AND against `all:`.
  Empty stored expressions follow upstream's own shapes: a
  whitespace-only VL expression matches everything (upstream drops the
  blank restriction) where cquarry used to raise; an EMPTY VL
  expression raises as unknown (upstream's falsy probe) and an empty
  saved search fails the parse like upstream's empty `_parse`.
  `GroupName:false` subtracts from the candidates (result-neutral,
  verified against upstream's evaluator). The bare-term numeric sweep
  compares integer fields exactly too (the same issue-#32 class).
  Spec 2 now admits the correctness-bound deviation class; 5.10
  extended, 5.16 annotated, 5.19 added.
- **Exact integer comparison (#32, spec 5.19).** Int locations compare
  operand and value as exact Python ints (adjacent SQLite ids above
  2^53 used to collapse into one match); suffix scaling keeps float
  semantics with its overflow converted to ParseException, and the
  unscaled huge operand compares as a defined no-match. Ratings and
  floats unchanged.
- **Absolute date overflow raises ParseException (#33).**
  `pubdate:9999999999` stopped leaking a raw OverflowError past the
  parser's documented error contract.

Suite 776 -> 806 (30 new tests; the 15 behavioral ones verified red
against the unfixed tree, the rest pin unchanged behavior). Downstream:
no API changes; consumer searches that mixed quoted operators get
first-time-correct results through the floor bump.

## The commit-integrity wave (2026-12-01, issues #24, #28)

The second batch of the 13-issue 2026-12-01 audit wave: the two High
transaction bugs, shipped alone. [x] shipped in v1.29.7.

- **A rejected commit ends the pass like a failed one (#24).** The
  commit-failure arm now does rollback + queue drop + `_batch_dirs`
  compensation + re-raise, gated on `conn.in_transaction`: a rejection
  leaves the transaction open and compensates (an unwound writer leaves
  neither row nor copied file, and a caller catching the error inside a
  writer context can no longer publish the dead pass through the
  exit's bare `_commit()`), while an async exception after a LANDED
  commit propagates untouched -- compensating there would have deleted
  committed books' directories (the review pass's catch).
- **A savepoint rollback discards its setter's queued fs ops (#28).**
  The savepoint stack carries the queue watermark; the caught-failure
  rollback trims the FIFO back to it, so a failed relayout/cover op
  can never flush against rows its SQL brought back, and the
  outermost exit clears the stack on every path.

Suite 806 -> 812 (6 new tests in a two-connection rollback-journal
class; the four behavioral ones verified red against the unfixed tree,
the two in_transaction-gate pins from the review pass hold both
shapes). Downstream: no API changes; callers that catch commit or
setter failures inside batches stop stranding files and ghost
directories through the floor bump.

## The write-side file-safety wave (2026-12-01, issues #27, #29, #26)

The third batch of the 13-issue 2026-12-01 audit wave: two file
integrity bugs and one bulk-path scan. [x] shipped in v1.29.8.

- **Renames preserve a same-stem occupant (#27).** The relayout's
  `os.replace` used to delete a distinct file sitting at the new
  format stem; the occupant is now preserved as
  `<stem>.collision-<n>.<ext>` (case-only renames samefile-skip), so
  nothing is overwritten and both files are identified on disk.
- **A same-size format swap queues its dirtiness (#29).** The
  identical-row path of `set_format` now runs the FTS/pages/dirty
  writes a changed row does (a same-byte-length repair changed the
  bytes); the False return keeps its row-unchanged meaning.
- **Bulk imports stop paying one `data` scan per input (#26).** The
  duplicate check rides a snapshot map built once per writer and
  folded forward by add_book's own inserts, with a
  total_changes/data_version drift net that rebuilds on any unhooked
  mutation or external commit -- a missed hook costs a scan, never a
  missed duplicate.

Suite 812 -> 822 (10 new tests; six verified red against the trees
that lacked their fixes, the rest are pins that hold on both trees;
the review pass's re-case regression and stable-read rebuild close
the snapshot's own holes). Downstream: no API changes; bindery
install_format and CQ run_polish stop silently skipping Calibre's
FTS/pages/OPF follow-up on same-size repairs through the floor bump.

## The read-parity wave (2026-12-01, issues #34, #25)

The fourth batch of the 13-issue 2026-12-01 audit wave: four upstream
parity bugs and the snapshot-fallback removal. [x] shipped in v1.29.9.

- **Highlights read `highlighted_text` (#34.1); custom highlight
  styles fold in with their fields and removed tombstones stay out
  (#34.3); book_storage caps at upstream's key+value code-unit
  arithmetic (#34.2); the bare-term sweep reaches
  int/float/rating/bool/datetime custom columns (#34.4, ratings as
  stars per the new spec 5.20).** All verified against upstream's
  own source.
- **The snapshot's raw fallback is gone (#25).** A lock past
  `SNAPSHOT_LEASH` raises an actionable error instead of serving a
  raw main-file copy that can read uncommitted rows from a spilled
  rollback-journal writer; the FTS sidecar rides the same rule.

Suite 822 -> 836 (14 new tests; thirteen verified red against the
unfixed tree). Downstream: one BEHAVIOR change to flag in the floor
bump -- a held lock past SNAPSHOT_LEASH now raises instead of serving
a possibly-torn raw copy (the #25 fix), and annotation consumers get
real highlight text where they read None.

## The scale wave (2026-12-01, issues #31, #36)

The fifth batch of the 13-issue 2026-12-01 audit wave: the
performance work, shipped as the minor v1.30.0. [x] shipped.

- **integrity.py O(1) queries; search.py folds once; NO_COLOR;
  series-gaps bounds; vl_overlap max_arity (#31).** Facet counting,
  user-category maps, and uuid lookups de-nested (#36's small items).
  Answers unchanged on healthy libraries (three corrupt-row corners
  drift saneward, recorded at spec 5.21); the query-count tests keep
  the N+1 shapes out.

Suite 836 -> 850 (14 new tests; six verified red against the unfixed
tree). Downstream: pure performance plus one new keyword (vl_overlap
max_arity); no behavior changes on healthy libraries (spec 5.21
records the corrupt-row corners, and a duplicate-uuid table can pick
a different survivor).

## The deepening wave (2026-12-01, issues #35, #36)

- [x] **v1.31.0 (2026-12-01)**: Batch F refactor (`_write_tx`, `SENTINEL_DATE_PREFIXES`, `_table_exists` cache, `_recompute_books_author_sort`, `get_all_books` shallow-copy, unified retrying `_backup_into`) and Batch G first tranche (`schema_version`, pages dirty-queue verbs, `has_format`/`refresh_format_sizes`, portable `annotations_fts` search/count/reindex, read-only `.calnotes/notes.db` reader, restricted-unpickler `conversion_options_payload`, `__class__` preference revival + `metadata_db_prefs_backup.json` read/write, VL-scoped `rename_entity`, housekeeping trio, minimal read-only `cquarry.template` evaluator). Recorded decisions (Brandon, 2026-12-01): `notes.db` reversed, GPM §7 moved to scoped commitment, `merge_books` stays gated.
- [x] **v1.33.0 (2026-12-03)**: Replace verified files at existing format paths with transactional size synchronization, optional originals, and rollback on failure.
- [x] **v1.32.0 (2026-12-01)**: Closes the remaining six items of issue #35 (composite column search wiring in `#label:query` and bare-term sweep, `add_book` defaults via `new_book_tags` and custom-column `display.default_value`, pure-stdlib `cquarry.annotations` CFI sort + `ChapterGroup` Markdown export, language-aware `title_sort` + NFKD ASCII path transliteration, `display.is_names` author-like custom columns, and `get_categories` sort modes / custom-series `title_sort` / `categories_using_hierarchy`) and the final item of issue #36 (decomposition of `db.py` into `_db_*.py` mixins and `write.py` into `_write_*.py` mixins, preserving public API and strict read-only isolation). Suite 880 -> 911 tests. `merge_books` stays gated.

## Database discovery with unwritable settings

- [x] **v1.34.0 (2026-12-04)**. Add transactional book-path repair for Quality Check (CalibreQuarry #113).
- [x] **v1.33.1 (2026-12-03)**. Continue with the resolved database path when saving it fails (#37).

## Logged hardening candidates (unchanged; trigger-gated, not program phases)

- [x] **Snapshot-retry hardening** (logged 2026-09-18; shipped in v1.31.0, issue #36.6): `_snapshot_copy` and `backup_to` now share the unified `_backup_into` core with transient `SQLITE_IOERR` retries.
- [ ] **`find_orphan_custom_column_links`** (design-time waiver, Phase 9 expansion).
  Schema-probing integrity predicate for link rows pointing at purged columns; needs
  its own fixture work. Trigger: an integrity consumer asks (the bindery OPF audits
  are the plausible asker). Size S.
- [ ] **`ratings.link`** read (waived at the v1.4.0 entity-columns ship). No consumer
  need yet. Trigger: on demand. Size XS.

## Deferred on consumer demand (unchanged)

- [ ] **`annotations_dirtied` maintenance on annotation writes** (Phase 6 residue). The
  mechanism rides the ecosystem's first annotation writer; none exists, and annotation
  writers are declined (see below), so this moves only if that decline is reversed.
  Size XS.
- [ ] **Write-side banned-labels policy** (Phase 12 residue; the datatype-dispatch half
  shipped in 1.15.0). A cquarry-original API with no upstream anchor. Trigger: a
  consumer brings a concrete label policy (CalibreQuarry's lane). Size S.
- [ ] **`template:` searches over a minimal template subset** (Phase 13 B residue).
  `search("template:...")` raises a clear ParseException naming the engine; the full
  GPM engine is spec §7 permanent out-of-scope, so even a subset needs a recorded
  decision. Trigger: consumer demand. Size M.
- [ ] **Typeahead prefix queries** (Phase 7 residue from the NEW-AUDIT map). Trigger: a
  consumer grows a typeahead surface. Size S.

## Consumer-side debts (re-homed 2026-09-29)

Each consumer roadmap now carries its own queue; this section is the pointer map, not
the queue. cquarry's half of every item is phased above.

- **CalibreQuarry**: its Phase 20 (opened 2026-09-29) carries the orchestration verbs
  (`backup-metadata`, `restore-database`, `clone`, `fts-index`, catalog plugin builds,
  `customize`, the calibre-debug subset, the ebook-device USBMS wrapper) and adopts
  `get_dirtied_formats()` when Phase 14 ships it.
- **Hermitage**: ADOPTED 2026-10-02 in 1.8.6 (get_annotations_decoded,
  ordered-VL-names, unpipe_author, the canonical identifier table); the optional
  `strip_html(keep_paragraphs=True)` growth was DECLINED for now (the local
  `_clean_html` keeps its v1.7.0 render-parity waiver); the pip-floor decision
  landed with 1.8.6.
- **Carrel-calibre-web**: the Phase 16 helper adoptions (including the Open Library
  ISBN switch) are DONE in 0.6.43 (2026-10-02; CI pin moved to v1.25.0). Its roadmap
  still carries the `preserve_order` retirement via `list_books(sort="ids")`
  (shipped 1.21.0), the two raw custom-column reads to `load_custom_column()`, and
  the ORM residuals for its own lanes.
- **Stats-metrics tripwire** (Carrel spec §12.3): unchanged; a FOURTH library-metrics
  consumer triggers the headless metrics-layer promotion. Three lanes exist today
  (CalibreQuarry `--analytics`, Hermitage Insights, Carrel `stats.py`).

## Declined (kept per recorded decisions; reversal needs a new recorded decision)

- **Notes system** (`.calnotes/notes.db`): declined 2026-09-05; **REVERSED 2026-12-01
  (Brandon)**: the read-only reader (get_entity_notes) is built against synthetic
  fixtures -- the write side and notes_fts stay out.
- **`embed_metadata` into format files**: stdlib-violating (needs per-format metadata
  writers); a frontend concern that shells to `ebook-meta`/`calibredb` where needed
  (O-lane).
- **Annotation and reading-position writers**: "consumer, not curation" (the REPORT-12
  extraction, recorded 2026-09-15). The deferred `annotations_dirtied` maintenance is
  linked to this decline.
- **Library clone / `restore_database` / dump-and-restore / `export_library`**: native
  forms out of write scope (create-a-database DDL would be a real scope expansion);
  the O-lane covers them through calibredb `clone`/`restore_database` (CalibreQuarry
  Phase 20).
- **OPF sidecar generation ("OPF-dump-now")**: duplicates Calibre's own backup thread;
  `metadata_dirtied` already hands the job to Calibre, and the O-lane
  (`run backup-metadata`) covers the headless form.
- **Composite/GPM template evaluation**: spec §7 permanent non-goal (search, reads,
  and categories all reference the same boundary); **AMENDED 2026-12-01 (Brandon)**:
  §7 moves to the SCOPED cquarry.template commitment -- the minimal read-only subset
  ships, everything beyond it stays out.
- **LibraryCache-style memoization in cquarry**: declined at the Phase 9 design
  (contradicts the documented short-lived single-threaded connection design).
- **CalibreQuarry `enum_colors` TUI rendering**: declined 2026-09-06 (no pill/badge
  render surface); reopen only if the TUI grows colored categories.
- **Carrel reading-status toggle**: WAIVED PERMANENTLY 2026-09-03; the fork is
  read-only by construction and `reading_status` is reserved to Brandon alone.
- **Hermitage reading-status write dropdown**: waived with its recorded read-mostly
  posture.
- **Bindery format write-back**: conditional-future waiver, reworded 2026-09-29.
  The original trigger ("if its repair flow ever writes metadata.db rows") fired long
  ago in the sanctioned sense: bindery has updated `data` rows through
  `WritableCalibreDB.set_format` since v0.24.0. What the waiver actually guards is a
  bindery-side book-metadata write-back convenience (pushing repaired-file metadata
  into title/authors/comments rows); that stays declined unless bindery's repair flow
  grows one.
- **App-experience surfaces, no automation pull (declined 2026-09-29, the parity
  split)**: TTS read-aloud (`gui2/tts/`), store plugins (43 shipped), the LLM suite
  (9 providers, `src/calibre/ai/`), spell dictionaries (`src/calibre/spell/`),
  web2disk website mirroring (`web/fetch/simple.py`), LRF legacy tools
  (`ebooks/lrf/`), email/SMTP delivery (`utils/smtp.py`, `gui2/email.py`). These are
  reader-experience features of the GUI, not library automation; no ecosystem lane
  claims them. Reversal is a normal new decision, and the open-unowned rows above
  (news, devices) show the shape a claim would take.

## Records kept from the minimized blocks

- The v1.16.x/v1.17.0 release tags carry blank-line-stripped messages (historical
  `git tag -F` behavior); the subjects are correct and the tags were deliberately left
  alone rather than force-pushed.
- Upstream parity watch: Calibre release audits land here as dated upstream-watch
  entries (workspace automation plus the `calibre-parity-diff` script, seeded at
  v9.15.0). The 9.15 audit found zero parity diff and one hardening candidate, logged
  above.
- The 2026-09-29 restructure draws its upstream evidence from a full-surface taxonomy
  pass over the reference clone (tool set `src/calibre/linux.py:23-54`, conversion
  `ebooks/conversion/`, devices `devices/`, 1,094 recipes `recipes/`, GPM
  `utils/formatter.py`, content server `srv/`, GUI `gui2/`); the per-repo queues in the
  consumer roadmaps carry the same dating.
