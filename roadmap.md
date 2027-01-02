# cquarry Roadmap

**Status.** The ecosystem Calibre parity program reopened this roadmap on 2026-09-29. The utility survey became Phases 14–18. Current gates and recorded declines follow the completed ledger.

The original roadmap carried the full phase-by-phase build history (Phases 1-13 with
per-item ship notes, upstream-sync checkboxes, cascade notes, and dated audit blocks).
That history was minimized into the ledger below on 2026-09-28; the complete text is
preserved in git history (commit 2593086 for Phases 1–13) and in [patchnotes.md](patchnotes.md). The 2026-09-29 parity restructure kept the ledger intact and converted the
open-work inventory into the program and phases below.

Standing rules for any lane, unchanged by the reopen:

- **Cross-Repo Implementation Rule.** A cquarry feature is done only when every affected
  consumer repo is synced or explicitly waived: CalibreQuarry, bindery-cli, Hermitage,
  Carrel-calibre-web, cquarry-plugins. Each consumer roadmap now carries its side of the program.
- **Parity claims name their lanes.** No roadmap in the ecosystem claims bare "1:1 parity";
  claims count native (N), owned native gaps (G), and orchestrated (O) coverage, and name
  the excluded process-bound (P) and declined (D) surface. Definitions below.
- **Version sync.** The test suite checks that seven files agree. The publish workflow
  checks the release tag against the package version.
- **Hermitage Flatpak pin.** The manifest pins cquarry `v1.28.3+py313.1` on `compat-py313`. Update it when a new compatible tag ships. The Python 3.14+ installation path uses Hermitage's PyPI floor.

## Completed phases (ledger)

| Phase | Scope | Closed | Releases |
|---|---|---|---|
| 1 | Read-only enhancements: `get_book`/`search_books`/`get_format_path`, saved-search interpolation, VL UI state, hierarchical tags, safe custom-column reads, rating normalization | 2026-08-23..25 | v1.0.0-v1.2.0 |
| 2 | Metadata portability: annotations, reading progress, plugin data, comment stripping, conversion profiles | 2026-08-23..25 | v1.0.0-v1.2.0 |
| 3 | Write capabilities: `register_udfs`, `update_title`, tag and identifier writes | 2026-08-23..25 | v1.0.0-v1.2.0 |
| 4 | Search parity wave 1: author comma splitting, missing locations, count operator, language canonicalization, strict VL errors, boolean vocabulary, `.`/`..` component matching | 2026-08-23..25 | v1.0.0-v1.2.0 |
| 5 | Sweep hardening: JPEG-sniffer hang, AST corruption on quoted colons, N+1 comment queries, `re.Scanner` removal, version sync | 2026-08-23 | v1.0.1 |
| 6 | Full database coverage: `metadata_dirtied`, native `pages`, library UUID, entity sort/link columns, `get_formats`, cover helpers, display config + `get_field_metadata`, preferences + grouped search, annotation search, dirtied visibility; write-side expansion (entity setters, `set_comments`, custom-column writers, book lifecycle, format management) | 2026-08-25..26 | v1.2.0-v1.6.0 |
| 6a | Bug sweep and hardening: empty numeric queries match nothing, one shared `_BOOK_SELECT`, explicit transaction control | 2026-08-28 | v1.6.1 |
| 7 | Carrel-calibre-web data-layer extraction: the fork's reads onto cquarry, `list_books` (+ multi-key sorts), cover routing, attribution and rebrand decisions | 2026-09-03..04 | v1.10.0-v1.11.1 (Carrel 0.6.30-0.6.39) |
| 8 | Write-path completeness: `set_pubdate`, `batch()` transactions, comments read surface, `transaction()` alias, import-skill syncs | 2026-08-28..30 | v1.7.0-v1.7.1 |
| 8a | Custom-column lookup by `#label`, label, or display name; first PyPI release | 2026-09-02 | v1.9.0 |
| 9 | Frontend mine: `get_book_dossier`, `cquarry.integrity`, `cquarry.analytics`, the ISBN family, `tag_rollup`, `format_path_index`/`find_book_by_path`, `genre_distribution`, the README-to-`API.md` split | 2026-08-30 (+2026-09-06) | v1.8.0, v1.12.0 |
| 10 | `add_book` creation path: dry-run plan, sniff-or-raise covers, byte-identical re-import refusal, batch-scoped directory compensation | 2026-09-06 | v1.14.0 |
| 11 | Set-write conveniences: `clear_tags`, `add_custom_column_values`, `clear_rating` | 2026-09-06 | v1.13.0 |
| 12 | Audit hardening: BaseException rollback, batch filesystem compensation, datatype dispatch + star-rating columns, nested-batch poisoning, native-list custom columns, `refresh()`, search parity wave 2 + the spec §5 honesty pass, `set_format`, `find_candidate_duplicates`, `export_rows`, `find_identifierless`, test-suite deflation | 2026-09-09..10 | v1.15.0-v1.17.0, v1.16.1 |
| 13 | Upstream comparison wave: FTS sidecar reads, page provenance, `#label_index`, super-quotes, §5 dispositions, path re-laying on title/author writes, `rename_entity`/`remove_entity_everywhere`, `set_cover`/`remove_cover`, the trash lifecycle, custom-column DDL, original-format save/restore, passthrough sort setters, identifier cleaning, the four-program consumer wave | 2026-09-12..13 | v1.18.0-v1.21.0 |
| Final audit + blitz | GitHub storefront and publish-workflow hardening (SHA pins, ruleset, Releases backfill), docs-truth batches, the LOW bug tail, `find_missing_format_files`, `external_changes_detected`, the backup-API snapshot (`SNAPSHOT_LEASH`/`backup_to`), annotations bulk read + `get_annotations_decoded`, `set_series_index`, the Hermitage py3.13 compat branch | 2026-09-15 | v1.22.0-v1.23.0 |
| Field fixes | `set_series` NOT NULL crash (clears reset to 1.0); version-sync guard converted to `unittest` after CI's discovery skipped it; the 2026-09-26 `set_comments` report investigated and CLOSED as a caller defect (2,914-scenario in-batch fuzz, five regression pins, no library change) | 2026-09-16 / 2026-09-26 | v1.23.1-v1.23.2 / no release |
| Upstream watch | Calibre 9.15 audit: zero schema/search/annotations diff; one hardening candidate logged (see Logged hardening candidates) | 2026-09-18 | no release |
| Parity program read and write surfaces | Library lifecycle, maintenance, categories, data files, links, and duplicate screening | 2026-10-02 | v1.24.0–v1.25.0 |
| Parity audit fixes | Search and adapter parity, portable metadata writes, and piped author collisions (#5) | 2026-10-02–11 | v1.26.0–v1.26.3 |
| Entity names | Author display-form resolution and case-only entity edits (#6) | 2026-10-11 | v1.27.0–v1.28.0 |
| Calibre watch and file fixes | Unicode whitespace, format extension validation, cover filenames, relative-date vocabulary, and author sort assembly (#9, #10, #11) | 2026-10-23–11-09 | v1.28.1–v1.29.1 |
| Read, write, and transaction fixes | Audit issues #12–#30 and #32–#34, including batch ordering, search fidelity, and snapshot consistency | 2026-11-16–12-01 | v1.29.2–v1.29.9 |
| Library scale | Bulk disk queries, cheaper search probes, and cache refactoring (#31, #36) | 2026-12-01 | v1.30.0 |
| Metadata features and module split | Portable annotation FTS and notes, preferences, page queues, scoped renames, composite templates, and library defaults (#35, #36) | 2026-12-01 | v1.31.0–v1.32.0 |
| Format replacement and discovery | Verified transactional replacement and discovery with unwritable settings (#37) | 2026-12-03 | v1.33.0–v1.33.1 |
| Path repair | Transactional book directory and format repair (CalibreQuarry #113) | 2026-12-04 | v1.34.0 |
| Durability fixes | Setter savepoints, commit-before-removal, atomic backups and snapshot cleanup (#42, #44, #61) | 2026-12-10 | v1.34.1 |
| Library file fixes | Trash restoration and extra-file path handling (#56, #57) | 2026-12-10 | v1.34.2 |
| Book and format paths | Repair cleanup, ordered cover changes, safe original-format copies (#46) | 2026-12-10 | v1.34.3 |
| Scoped entity renames | Restrict entity relinking, sorts, paths, series indices, and OPF updates to selected books (#48) | 2026-12-10 | v2.0.0 |
| Metadata write fixes | Format-size refresh, conversion recipes, links, language order, author-sort previews, and isolated helper tests (#50, #52, #54, #55, #63, #66) | 2026-12-12 | v2.0.1 |
| Annotation and library reads | FTS5 index rebuilds, note snapshots, database paths, and reading-progress and disk checks (#43, #45, #62, #67) | 2026-12-12 | v2.0.2 |
| Search and metadata fixes | Template rendering, case-insensitive custom fields, exact searches, series and date handling, duplicate matching, preference decoding, and API coverage (#47, #49, #51, #53, #58, #59, #60) | 2026-12-12 | v2.0.3 |
| Documentation refresh | Current library contracts and a condensed release ledger (#68, #69) | 2026-12-12 | v2.0.4 |
| Catalogue and search performance | Single-pass format hydration, reused search data, stable key sorting, and fewer query folds (#64) | 2026-12-12 | v2.0.5 |
| Snapshot and entity internals | Shared read-only SQLite lifecycle and shared write-side entity and custom-value resolution (#72) | 2026-12-12 | v2.0.6 |
| Reader features and typing | Per-field sort directions, note attachments, inline typing, and compatibility deprecations (#65, #70, #71, #73) | 2026-12-12 | v2.1.0 |
| JPEG cover dimensions | Kept frame dimensions within the first image and declared frame (#89) | 2026-12-13 | v2.1.1 |
| Book paths and format batches | Validated catalogue paths and refused conflicting file changes (#93, #94, #97) | 2026-12-15 | v2.1.2 |
| Metadata and atomic writes | Preserved sort keys, validated metadata, and staged file replacements (#92, #95, #96, #104, #105, #108) | 2026-12-15 | v2.1.3 |
| Catalogue reads | Corrected search, annotations, templates, catalogue reads, and test discovery (#91, #98–#103, #106) | 2026-12-15 | v2.1.4 |
| Search performance and documentation | Reduced repeated library work and consolidated path, file and reference logic (#107, #109–#111) | 2026-12-15 | v2.1.5 |
| Compiled queries and VL parity | Exposed `CompiledQuery`, single-entry virtual-library CRUD with UI-preference sync, and deprecated `custom_column_links()` and `calibre_rating_to_stars()` (#112, #113, #119) | 2026-12-15 | v2.2.0 |
| Read, notes, trash, and duplicate parity | Expanded `list_books()`, `export_rows()`, `get_categories()`, read-only rich `list_trash()`, streaming `copy_data_file_to()`, notes discovery/search/HTML export, and multi-key `find_duplicate_groups()` (#115, #116, #121, #122) | 2026-12-15 | v2.3.0 |
| Atomic format installation and book metadata | Format import and trash, explicit automerge, tag and identifier replacement, series indices, and shared path building (#117) | 2026-12-16 | v2.4.0 |
| Scoped item edits | Custom-column rename and removal, scoped unlinking, split renames, and series merge policies (#118) | 2026-12-16 | v2.5.0 |
| Annotation collections | Scoped FTS and snippets, collection import/export, tombstones, and device scheduling (#120) | 2026-12-16 | v2.6.0 |
| OPF and export | Native OPF exchange, metadata backups, fresh trash sidecars, and collision-checked export (#123) | 2026-12-16 | v2.7.0 |
| Native library lifecycle | v28 creation and cloning, OPF recovery, twelve disk checks, and FTS progress and excerpts (#124) | 2026-12-16 | v2.8.0 |
| Batch write previews | In-memory rollback-backed plans for metadata, cascading entity changes, preferences, and deferred file operations (#114) | 2026-12-16 | v2.9.0 |
| Scoped catalogue reads | Annotation exports, filtered reads, and missing-file checks honoring scoped catalogues (#137) | 2026-12-16 | v2.9.1 |
| Bulk format sizes | Stored per-format rows in one keyed map for audit size checks (#139) | 2026-12-17 | v2.10.0 |
| Catalogue path guards | Poisoned metadata.db paths/formats blanked or skipped in the cache, refused at the registrars (#143) | 2026-12-18 | v2.10.1 |
| Reserved label refusal | `_index` custom column labels refused at creation, upstream 9.21 parity (#146) | 2026-12-18 | v2.11.0 |
| Hierarchy separators | Per-category level separator threaded through search, categories, and the tree helpers (#147) | 2026-12-18 | v2.12.0 |
| Rollup twin separator | `tag_rollup_ids` gained `sep=`, completing #147's rollup half (#147) | 2026-12-18 | v2.12.1 |
| Sidecar path index | One-query OPF sidecar path map for bulk drift reads, the bulk half of `read_backup` (#152) | 2026-12-18 | v2.13.0 |
| Write-handle format reader | `catalogued_format_path` and the `adopt_untracked` add mode for in-lock installs (#154) | 2026-12-18 | v2.14.0 |
| Notes-sidecar writer | Opt-in `cquarry.writenotes` tier: plan/snapshot/verify in stdlib, writes delegated through `calibre-debug` (#157) | 2026-12-18 | v2.15.0 |
| Write-handle directory reader | `book_dir_path()` public book-directory reader on the write handle (#156) | 2026-12-19 | v2.16.0 |
| Annotation reindex scoping | Real book scoping in `reindex_annotations` via the `*_docsize` presence oracle (#160) | 2026-12-19 | v2.17.0 |
| Trash, batch, and recovery hotfixes | Trash symlink containment, auto-rollback poisoning, depth-full recovery scan, non-editable column value recovery, notes restore validation (#170, #171, #179, #205, #207, #208) | 2026-12-19 | v2.17.1 |
| Audit fix sweep | Trash rescue atomicity and format-code validation, batch queue watermarks, folded sort keys, hierarchy clean-rule agreement, genre bucket split, gap runs API, read guards, snapshot leash, safe regex screen, notes orphan retirement, docs completion (#163-#178, #180-#184, #188-#196, #201, #206, #209, #213, #214) | 2026-12-20 | v2.17.2 |
| Audit enhancements and test-suite split | Snapshot GC finalizer, precise open errors, copied-sidecar identity check, NFD-folded entity lookups, set-normalized restrictions, single-book composite path, shared custom-column translation, scoped annotation count, module __all__, 3.15 classifier, and the giant test files split per module (#164, #165, #166, #168, #194, #197, #198, #199, #200, #202, #210, #211, #212) | 2026-12-20 | v2.18.0 |
| Write-path safety, recovery reporting, and export budgets | Occupied-destination refusal with dry-run parity, validated-ID recovery claim, link-conflict report, no-clobber publication fallback with partial-copy cleanup, export byte budgets, fold-empty category expressions, sidecar snapshot GC cell, shared annotation filter builder, untagged-key 3.0.0 deprecation, collection dedupe and handle hygiene (#219-#228, #230, #231) | 2026-12-20 | v2.19.0 |
| Notes snapshot and restore safety | Typed runner failures with rollback, unique backups, staged restore, and resource path checks (#241) | 2026-12-22 | v2.19.1 |
| Read-path grammar and template fixes | Hierarchy-component genre parenting and contains agreement, identifier-node expression honesty, safe_regex alternation/class/comment coverage plus stored-body screening, export template splitting with ordered component guards and casefold labels, quoted-paren/sentinel/list_union template edges, packaging metadata (#235, #237, #245-#247, #249, #252) | 2026-12-22 | v2.19.2 |
| OPF round-trip and recovery integrity | XML 1.0 sanitization, language-less round-trip, custom-column key normalization and restore extras guards, batch-queue trash-OPF and duplicate-probe path resolution, restore unsafe-stem skip with create_library backup honesty, trash symlink refusal, v28-strict fixtures with the latent BINARY-probe re-case fix and negative-test fill (#238, #243, #244, #248, #255) | 2026-12-22 | v2.19.3 |
| Write-edge value and preview parity fixes | Custom-series re-case index preservation with numeric bool/non-finite refusals and merge renumbering, identifier stringification with saved-search case-collision rules, notes verification plan-awareness (combined plans, image-only notes, bool and contradictory directives), and dry-run disk-preflight parity (#242, #250, #251, #253) | 2026-12-22 | v2.19.4 |
| Composable queries, OPF diagnostics, and the consolidation pass | CompiledQuery &/\|/~ AST composition, parse_opf unrecognized-tag reporting with restore aggregation, the public post-commit tail surface with streaming format copies, one-hydration backup and composite/single-cache ordering with single-parse safe_regex, the _publish_no_clobber/_trash_opf_summary/preferences-decode/path-builder consolidations with CALIBRE_RATING_SCALE exported and the two #240 removals, and the docs reconciliation pass (#239, #240, #254, #256, #257, #258, #259, #260) | 2026-12-22 | v2.20.0 |
| Safe list_union template evaluation | Typed empty-separator errors, sentinel suppression and scalar boolean rendering; composite field/search/category regression coverage (#274, #290) | 2026-12-23 | v2.20.1 |
| Preserve book files across relayout and trash operations | Refuse occupied book and trash directories, guard conflicting queued formats, and share preview preflight with apply (#279, #280, #302) | 2026-12-25 | v2.20.2 |
| Verify format candidates and report write plans | Candidate digest verification and in-memory commit receipts, native page-count previews, and richer trash retry records (#287, #292, #300) | 2026-12-25 | v2.21.0 |
| Correct search matching and catalogue read edge cases | Search parsing and validation, category and author matching, catalogue read errors, portable exports, and bulk path reads (#266, #267, #270, #273, #276, #277, #278, #281, #284, #285, #286) | 2026-12-25 | v2.21.1 |
| Preserve OPF metadata and validate catalogue writes | OPF metadata and publisher links, normalized entity operations, custom series index behavior, notes verification, and numeric write validation (#268, #269, #271, #272, #275, #283) | 2026-12-25 | v2.21.2 |
| Installed wheel checks and integration guide | Cross-platform wheel smoke, deterministic snapshot fixtures, runnable examples, and API and maintainer reference corrections (#282, #288, #289, #293, #294) | 2026-12-26 | v2.21.3 |
| Virtual-library management and analytics | Dependency inspection, strict lifecycle and portable definition sets, and scoped membership analysis (#295, #296, #297) | 2026-12-26 | v2.22.0 |
| Catalogue snapshot diffs and OPF contributors | Versioned read-only catalogue evidence and opt-in Calibre sidecar role evidence (#298, #308) | 2026-12-26 | v2.23.0 |
| Occupied restores and write input | Trash restores refuse occupied paths, recovery survives a linked OPF, custom-item splits keep their scope, and author, annotation, and category input is validated (#326, #327, #328, #329) | 2026-12-26 | v2.23.1 |
| Read errors, category expressions, and regex screening | Lock and I/O errors surface from every read, node expressions reproduce their books or stay empty, composite sweeps hydrate once, and variable-width regex repeats are screened (#322, #330, #331, #332, #333, #334, #335) | 2026-12-26 | v2.23.2 |
| Virtual-library plans, contributor export, and catalogue evidence | Imports that reuse a retired name count as new, hand-built contributors render whole, composite columns no longer block verification, and new modules declare their exports (#319, #320, #321, #323, #336) | 2026-12-26 | v2.23.3 |
| Preference and entity helpers, and reference docs | One cached preferences read, one merge-numbering helper, one pruning helper, v28-shaped fixtures, and complete reference tables for the 2.21 to 2.23 types (#324, #325, #337, #338) | 2026-12-26 | v2.23.4 |
| Integrity reports and curation dossiers | A registry-driven integrity runner with one finding shape and book scoping, and bounded read-only batch evidence for tags, series position, and editions (#299, #339) | 2026-12-26 | v2.24.0 |
| Full-text coverage, metadata graph, and expected series | Source-checked text search outcomes, exact link traversal with reported limits, and comparison with supplied series lists (#305, #307, #309) | 2026-12-26 | v2.25.0 |
| Deprecated surfaces retired | Removed the synthetic untagged key, terminal styling, transaction(), custom_column_links(), and calibre_rating_to_stars() (#228, #340) | 2026-12-26 | v3.0.0 |
| Reading-state snapshots and passage locators | Format-scoped reading-state snapshots with digest exports and an anchor-map diff for replacements (#301), and verified passage locators with bounded quote witnesses and injected resolution (#306) | 2026-12-27 | v3.1.0 |
| Annotation observations and safe evidence export | Canonical observation records with scope-keyed identity and privacy-default text (#310), and the explicit safe projection with escaped Markdown and allowlisted note HTML (#311) | 2026-12-27 | v3.2.0 |
| Crash-durable write recovery | Fsynced journal intents for format swaps and path repairs, explicit classification and convergence verbs, blocked affected writes, and a read-only inspection module (#303, phase 1: format swap and relayout) | 2026-12-27 | v3.3.0 |
| Preservation-event receipts | The append-only evidence-interchange contract: canonical receipts, chain verification, import/export, and synthetic vectors, with write-path recording left to consumers (#304) | 2026-12-27 | v3.4.0 |
| Recovery for every deferred write | Phase 2 of the crash-durable journal: OPF writes, untracked creation, add-book staging, and the whole typed post-commit queue with replay and resume (#303) | 2026-12-27 | v3.5.0 |
| Recovery containment and export hardening | The audit wave: forged-journal containment (#355), strictest-verdict classification with same-size and preserve_original witnesses (#356), the missed write-verb and recovery-verb guards with public recovery types (#354), safe-export structure and amplification defense (#353), atomic preservation imports and crash-proof reads (#357), and the disk-walk journal ignore (#352) | 2026-12-27 | v3.6.0 |
| Correctness audit closure | The second wave: add_book/search/OPF parity and edges (#358), reading-state snapshot and diff hardening (#360), whole-string locators with honest witness states (#361), identity-plus-kind observation comparison (#362), the input-validation family across graph/curation/expected_series/fulltext/integrity (#363), and the docs truth pass (#369, #370) | 2026-12-27 | v3.7.0 |
| Hygiene and performance wave | Warm-cache book reads with defensive copies (#365), one-pass preservation imports (#365), the shared `_internal` helpers (#366), and the dead private re-export cuts (#367) | 2026-12-27 | v3.8.0 |
| Preservation verification | The structured one-pass ledger verifier: code-keyed findings, predecessor cycles across every edge, and read-only link-refusing fixity (#364) | 2026-12-28 | v3.9.0 |
| The relationship catalogue | The opt-in `.calrelations` store: typed edges with evidence, candidates that never flip, byte aliases, and the strict batch gate (#388) | 2026-12-28 | v3.10.0 |
| Edition-bound citations | Stable `cit-` keys over the identity layer, CSL-JSON with absent facts as absent keys, and the conservative BibTeX projection (#392 foundation) | 2026-12-28 | v3.11.0 |
| The version repository | The opt-in, separately rooted store: content-addressed objects, immutable manifests with role history, digest-verified restore, and the dry-run-only retention plan (#389 engine) | 2026-12-28 | v3.12.0 |
| The 2026-12-28 audit waves | Preservation-verify containment and safe-export fixes (#379-#381), the read/write audit fixes (#384-#386), the recovery containment fixes (#382-#383, #383 reverted same day), and the read-side contributor reconciliations (#396, #399, #411, #414, #424, #426) | 2026-12-28 | v3.13.0-v3.13.8 |
| The 2026-12-29 issue sweep | The containment/recovery/read-side audit fixes (#387, #407-#410, #412-#413), the internal hygiene cuts and shared-helper reuse (#395, #421, #422), and the integrity, interop, and docs pass: preservation fixity scoping (#389), the stat tier (#393), manifest digest sidecars (#419), citation contributor roles (#420), locator context and the Readium projection (#392), the single-pass acquire and batched SQL (#415), and the v3.5-v3.13 docs reconciliation (#390-#391, #416-#417) | 2026-12-29 | v3.13.9-v3.14.0 |
| Series merge numbering | Merged books append after the target series' own highest index and ignore their old indices (#461) | 2026-12-29 | v3.14.1 |
| Contributor fixes | Nested relation transactions (#440), citation export (#463), fractional rating searches (#455), OPF category restore (#456), and disk checks that ignore the relations sidecar (#457) | 2026-12-29 | v3.14.2 |
| Checked dates and templates | Expected-series dates, unencodable snapshot text, and template booleans and braces (#467) | 2026-12-29 | v3.14.3 |
| Committed book files and read results | Files of a committed book survive a failed cover retry (#442), and excerpt, composite, rollup, and retention results are corrected (#444) | 2026-12-30 | v3.14.4 |
| Documentation and package page refresh | README restructure, PyPI description and keywords, and reference docs reconciled with v3.14.4 (#438, #439, #449, #450) | 2026-12-30 | v3.14.5 |
| EPUB quality disk checks | Exclude exact library-root quality cache and work directories in both disk-check modes (#490, #491) | 2026-12-30 | v3.14.6 |
| Sidecar and version-store hardening | Path refusals, scoped manifest verification, clear notes errors, and GitHub release titles (#434, #452, #454, #458, #464, #466) | 2026-12-30 | v3.14.7 |
| Transaction recovery and write previews | Rollback queue bookkeeping, conservative trash restoration, and add-book preview parity (#441, #443, #451) | 2026-12-30 | v3.14.8 |
| Preservation and evidence export fixes | Active receipt verification, bulk export parity, citation normalization, and safe note and locator projections (#433, #435, #436, #453, #460, #469) | 2026-12-30 | v3.14.9 |
| Read IDs and regression coverage | Consistent book ID handling, installed wheel imports and stronger verification fixtures (#437, #459, #468) | 2026-12-30 | v3.14.10 |
| Deferred writes and catalogue performance | Typed filesystem queue, linear category counts, and simpler restore, preference, and note handling (#366, #445, #446, #448) | 2026-12-30 | v3.14.11 |
| EPUB CFI and KOReader interoperability | Standalone CFI validation and range helpers, plus read-only KOReader file matching (#368, #447) | 2026-12-30 | v3.15.0 |
| BagIt archives | Checksummed export of selected books and read-only verification without the library (#462) | 2026-12-31 | v3.16.0 |
| Similar entity names | Read-only pairs of similar author, publisher, series, and tag names for curation review (#465) | 2026-12-31 | v3.17.0 |
| Receipt interchange | Preserve Unicode line separators within JSONL strings (#502, #503) | 2026-12-31 | v3.17.1 |
| Shared disk listing | One folder listing shared between a caller's checks and `check_library_disk()`, and matching cold and cached book sizes (#504, #505, #507) | 2026-12-31 | v3.18.0 |
| Regex errors and restore scan | Every regex compile failure raises `ParseException`, and restore skips a broken book's `data` folder (#510, #512, #514) | 2027-01-01 | v3.18.1 |
| Rename parity | Split multi-part new names by default, keep the original row, and ignore blank names, as Calibre 9.22 does (#511) | 2027-01-01 | v3.19.0 |
| Author sort on rename | An author renamed in place gets a new sort key from the new name, as in Calibre (#517) | 2027-01-01 | v3.19.1 |
| Annotations of merged books | `merge_book_annotations()` copies highlights and bookmarks to the book being kept, and reports what cannot move (#513) | 2027-01-01 | v3.20.0 |
| Merging books | `merge_books()` merges duplicates into one record by Calibre's rules, in one recoverable batch, and refuses to lose content silently (#513) | 2027-01-01 | v3.21.0 |
| Shared book folders | `remove_book()` and `merge_books()` refuse to move or delete a folder that another book uses (#521, #522) | 2027-01-01 | v3.21.1 |
| Identifier composites | Select one identifier key and render unsupported calls empty in composite templates (#524) | 2027-01-01 | v3.22.0 |
| Merge safety and evidence | Refuse blocked alternate-cover and shared destination plans; validate folded BagIt fields; scope cold full-text reads (#526, #528–530) | 2027-01-01 | v3.22.1 |
| Curation and file fidelity | Preserve single-pass exclusions, handle unreadable OPF encodings, sort strict CFI ranges, and refuse unreadable extras in merges (#540, #543, #550–551) | 2027-01-01 | v3.22.2 |
| Exact values and preservation | Literal custom-column item names, generator receipts, template handling, version metadata validation and replacement previews (#564–566, #568–569) | 2027-01-01 | v3.22.3 |
| Export, removal and merge integrity | Preserve receipt scope, surface permanent-removal failures, and refuse invalid highlight text and linked covers (#570–573) | 2027-01-01 | v3.22.4 |
| Shared folders and merge previews | File verbs refuse a folder another book uses, merged identifier types match in any case, and previews report occupied folders (#527, #533, #535, #541–542, #549) | 2027-01-02 | v3.22.5 |
| Repeated work removed | One pass over the kept book's annotations, one receipt query per bag, cached tag names, and shared internal checks (#534, #555–556) | 2027-01-02 | v3.22.6 |
| Explained findings, merge conflicts, and bag inventories | Integrity detail and remediation names, a `conflicts` list in merge reports, and a bag check that needs no Payload-Oxum (#531, #557–558) | 2027-01-02 | v3.23.0 |
| Strict BagIt metadata and options | Validate 0.97 tag fields and require boolean verification flags (#583, #598) | 2027-01-02 | v3.23.1 |
| Annotation note encoding | Contract errors for unencodable note text at capture and safe Markdown rendering (#582, #600) | 2027-01-02 | v3.23.2 |
| Nested and shared folder safety | Folder-wide work refuses a nested book folder, data-file calls refuse a shared one, recovery holds work in a folder another book uses, and backslash path repairs converge (#586, #587, #589) | 2027-01-02 | v3.23.3 |
| Merge, CFI, and validation fixes | Unreadable covers block a merge, CFI 1.1 ranges build locators, chained date calls blank a composite, and language, limit, and export-name edge cases are corrected (#580, #581, #584, #585, #588, #590, #593) | 2027-01-02 | v3.23.4 |
| Scoped reads and shared helpers | Scoped integrity, observation, and catalogue calls read only the selected books, writer recovery state and digest helpers are consolidated, and v28 fixture parity covers triggers and collations (#591, #592, #594, #596, #597) | 2027-01-02 | v3.23.5 |
| Version repository bags | Export one stored version as a BagIt bag, and acquire a version from a verified one (#595) | 2027-01-02 | v3.24.0 |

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
  composite-column computation beyond the scoped `cquarry.template` subset
  (the amended §7 boundary below: the scoped subset ships natively, the full
  GPM engine does not).
- **D (declined).** Excluded by a recorded decline (the Declined section below and the
  per-repo ledgers); each carries its reason, reversal needs a new decision.

The honest parity claim is therefore "N + G + O complete", never "equals Calibre". The
full-surface classification against the v9.15.0+103 reference clone (2026-09-29): the
database-layer survey shipped as Phases 14–18. The CLI surface is
CalibreQuarry's lane (calibredb 23-command parity is met or exceeded, and its Phase 20
wired the remaining headless upstream verbs); conversion is O-lane
(`run convert` around ebook-convert, ~45 input / ~20 output formats); polish is O-lane
plus bindery-cli's native repair domain, which exceeds ebook-polish on acceptance (the
epubcheck gate, byte determinism, atomic library replacement); the browse GUI is
Hermitage's lane; the web reading room is Carrel-calibre-web's lane.

**The one large native gap with no owner is the GPM template engine**
(`src/calibre/utils/formatter.py` + 127 builtin functions). The 2026-12-01 scoped
amendment (see the Declined section) narrowed what is actually missing: composite
columns evaluate through the scoped `cquarry.template` subset since 1.31.0/1.32.0,
and save-to-disk filename templates plan through `cquarry.export` since 2.7.0;
what stays invisible to every ecosystem tool is everything beyond that subset:
`template:` searches, `program:`/`python:` and nested-function templates, and the
full GPM function library. Spec §7 (as amended) keeps that remainder out of scope;
the parity ledger records it as the boundary's standing cost, revisitable only by a
new decision.

**Automation surface claimed since (recorded unowned on 2026-09-29).** CalibreQuarry's
Phase 20 shipped both open rows by 2026-11-21: `run news` for Calibre's news recipes and
`run device` for USB mass-storage devices. MTP and wireless devices stay in the P lane.

Phases 14–18 shipped in the parity program release range in the ledger
above. The [API reference](API.md) documents the resulting surfaces, and
the [programmer contracts](docs/programmer-contracts.md) preserve write,
snapshot, and process-bound behavior.

## Still gated (reopen conditions unchanged by the program)

- [ ] **pypi environment tag-deployment policy**: UI-only on GitHub today (Settings ->
  Environments -> pypi -> Deployment branches and tags); the REST API creates
  branch-type policies only, and any branch policy rejects tag deployments outright
  (the v1.22.0 erratum). Apply if and when GitHub ships REST/UI parity.

## Open parity gaps from the audits

- Library movement, whole-name plugin data deletion,
  `set_uuid`, `newly_added_book_ids`, and a `last_modified` filesystem-time read.
- A public `author_sort_from_authors` read and custom-column value-ID resolution.
- An opt-in annotation rebuild on the vacuum command. The dedicated
  `reindex_annotations()` writer already covers the index rebuild.

The 2026-10-02 parity audit and Calibre 9.16–9.18 watch reports are preserved
in Git history. The ledger and [patchnotes](patchnotes.md) carry the shipped
changes, and [spec.md §5](spec.md#5-documented-deviations-from-calibre) tracks
the known deviations.

## Logged hardening candidates (unchanged; trigger-gated, not program phases)

- [ ] **`find_orphan_custom_column_links`** (design-time waiver, Phase 9 expansion).
  Schema-probing integrity predicate for link rows pointing at purged columns; needs
  its own fixture work. Trigger: an integrity consumer asks (the bindery-cli OPF audits
  are the plausible asker). Size S.
- [ ] **`ratings.link`** read (waived at the v1.4.0 entity-columns ship). No consumer
  need yet. Trigger: on demand. Size XS.

## Deprecated APIs

None. Version 3.0.0 removed every surface deprecated in the 2.x line (#73, #112, #228, #340).

## Deferred on consumer demand (unchanged)

- [ ] **Write-side banned-labels policy** (Phase 12 residue; the datatype-dispatch half
  shipped in 1.15.0). A cquarry-original API with no upstream anchor. Trigger: a
  consumer brings a concrete label policy (CalibreQuarry's lane). Size S.
- [ ] **`template:` searches over a minimal template subset** (Phase 13 B residue).
  `search("template:...")` raises `ParseException`. The scoped evaluator already
  supports composite reads and export planning. Extending it to a search location
  requires a recorded decision under spec §7. Triggered by consumer demand. Size M.
- [ ] **Typeahead prefix queries** (Phase 7 residue from the NEW-AUDIT map). Trigger: a
  consumer grows a typeahead surface. Size S.

## Consumer-side debts (re-homed 2026-09-29)

Each consumer roadmap carries its own queue. Most debts recorded here on 2026-09-29 are
closed: CalibreQuarry shipped its Phase 20 verbs, Hermitage adopted the shared readers in
1.8.6, and Carrel-calibre-web 0.6.44 retired `preserve_order` and its two raw
custom-column reads. Carrel's ORM residuals stay in its own lanes. Two notes remain:

- **Hermitage paragraph rendering**: `strip_html(keep_paragraphs=True)` was declined for
  now. Its local `_clean_html` keeps the v1.7.0 render-parity waiver.
- **Stats-metrics tripwire** (Carrel spec §12.3): unchanged; a FOURTH library-metrics
  consumer triggers the headless metrics-layer promotion. Three lanes exist today
  (CalibreQuarry `--analytics`, Hermitage Insights, Carrel `stats.py`).

## Declined (kept per recorded decisions; reversal needs a new recorded decision)

Shipped reversals, collapsed 2026-12-20 (issue #225) to one line each; the ledger
above and patchnotes.md carry the dated records: the notes writer is the opt-in
`cquarry.writenotes` tier (v2.15.0, issue #157); highlight and bookmark import
and removal shipped in v2.6.0; native library creation, clone, and OPF recovery
shipped in v2.8.0; the native OPF sidecar writer shipped in v2.7.0.

- **`embed_metadata` into format files**: stdlib-violating (needs per-format metadata
  writers); a frontend concern that shells to `ebook-meta`/`calibredb` where needed
  (O-lane).
- **Reading-position writes**: declined (the 2026-09-15 posture; the 2026-12-16
  reopening covered highlights and bookmarks only).
- **Whole-library dump-and-restore orchestration** stays in the O-lane.
  `plan_export()` and `export_books()` shipped with v2.7.0. Native creation, clone,
  and OPF recovery followed in v2.8.0.
- **Calibre's background backup daemon**: Calibre's own surface; cquarry ships the
  headless OPF writer, not a resident daemon.
- **Composite/GPM template evaluation**: spec §7 permanent non-goal (search, reads,
  and categories all reference the same boundary); **AMENDED 2026-12-01 (Brandon)**:
  §7 moves to the SCOPED cquarry.template commitment, the minimal read-only subset
  ships, everything beyond it stays out.
- **LibraryCache-style memoization in cquarry**: declined at the Phase 9 design
  (contradicts the documented short-lived single-threaded connection design).
- **CalibreQuarry `enum_colors` TUI rendering**: declined 2026-09-06 (no pill/badge
  render surface); reopen only if the TUI grows colored categories.
- **Carrel reading-status toggle**: WAIVED PERMANENTLY 2026-09-03; the fork is
  read-only by construction and `reading_status` is reserved to Brandon alone.
- **Hermitage reading-status write dropdown**: waived with its recorded read-mostly
  posture.
- **bindery-cli format write-back**: conditional-future waiver, reworded 2026-09-29.
  The original trigger ("if its repair flow ever writes metadata.db rows") fired long
  ago in the sanctioned sense: bindery-cli has updated `data` rows through
  `WritableCalibreDB.set_format` since v0.24.0. What the waiver actually guards is a
  bindery-cli-side book-metadata write-back convenience (pushing repaired-file metadata
  into title/authors/comments rows); that stays declined unless bindery-cli's repair flow
  grows one.
- **App-experience surfaces, no automation pull (declined 2026-09-29, the parity
  split)**: TTS read-aloud (`gui2/tts/`), store plugins (43 shipped), the LLM suite
  (9 providers, `src/calibre/ai/`), spell dictionaries (`src/calibre/spell/`),
  web2disk website mirroring (`web/fetch/simple.py`), LRF legacy tools
  (`ebooks/lrf/`), email/SMTP delivery (`utils/smtp.py`, `gui2/email.py`). These are
  reader-experience features of the GUI, not library automation; no ecosystem lane
  claims them. Reversal is a normal new decision.

## Records kept from the minimized blocks

- **Pre-PyPI release boundary** (recorded 2026-12-20, issue #167): tags and GitHub
  Releases begin at `v1.9.0`, the first PyPI release. `v1.0.0` through `v1.8.0` were
  pre-publication versions and stay untagged by decision; their patchnotes entries are
  the record. Backfilling them would push `v*.*.*` tags that trigger
  `.github/workflows/publish.yml` (a PyPI publish run for 2026-08 code), so any
  backfill must disable that workflow first and verify the disable took effect before
  pushing.
- The v1.16.x/v1.17.0 release tags carry blank-line-stripped messages (historical
  `git tag -F` behavior); the subjects are correct and the tags were deliberately left
  alone rather than force-pushed.
- Upstream parity watch: Calibre release audits land here as dated upstream-watch
  entries (workspace automation plus the `calibre-parity-diff` script, seeded at
  v9.15.0). The 9.15 audit found no parity changes and led to the snapshot
  retry hardening shipped in v1.31.0. Parity with 9.21 landed in v2.10.1 to v2.12.0.
  The 9.22 audit's fixes landed in v3.18.1 to v3.19.1, and book merging with
  annotations (#513) in v3.20.0 and v3.21.0.
- The 2026-09-29 restructure draws its upstream evidence from a full-surface taxonomy
  pass over the reference clone (tool set `src/calibre/linux.py:23-54`, conversion
  `ebooks/conversion/`, devices `devices/`, 1,094 recipes `recipes/`, GPM
  `utils/formatter.py`, content server `srv/`, GUI `gui2/`); the per-repo queues in the
  consumer roadmaps carry the same dating.
