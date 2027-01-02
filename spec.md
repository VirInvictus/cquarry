# cquarry specification

The contract. Read this before changing semantics.

**Project:** `cquarry`  
**Version:** 3.24.0
**Role:** Headless Engine (Standalone Library)
**Language:** Python 3.14+
**Dependencies:** None (pure stdlib)
**License:** MIT

## 1. Mission

Provide a single, canonical Calibre database and search evaluation engine for the Python ecosystem: every read path is strictly read-only, and the sanctioned write paths live in explicitly opt-in modules (§3.6: `cquarry.write` for `metadata.db`; §3.1's notes paragraph: `cquarry.writenotes` for the notes sidecar, delegated through Calibre's own interpreter; §3.21: `cquarry.writerelations` for the relationship catalogue; §3.23: `cquarry.versionrepo` for the separately rooted repository). By centralizing the parsing of Calibre's search grammar, cquarry ensures that all consumers (CLI, web, GTK4) agree exactly on which books match a given query or virtual library definition.

## 2. Hard constraints

These are invariants. Violating any of them is a spec breach.

- **No external dependencies.** The package runs on the Python 3.14+ standard library.
  The disk check defaults to exact name and extension ignores. The opt-in parity mode
  adds glob-based name matching (issue #124).
- **Read-only by design.** The read path (`CalibreDB`) never writes to `metadata.db`: it
  opens the database with `?mode=ro` and issues only `SELECT` statements. The
  lock-escape path snapshots the database to a temp file through sqlite's backup API
  rather than attempting a write lock. Write access exists only in separate, explicitly
  opt-in modules: `cquarry.write` (§3.6) for `metadata.db`, `cquarry.writenotes`
  (§3.1, since 2.15.0) for the notes sidecar, `cquarry.writerelations` (§3.21, since
  3.10.0) for the relationship catalogue, and `cquarry.versionrepo` (§3.23, since
  3.12.0) for the separately rooted repository; none is ever reachable through the
  read-only `CalibreDB` class, and each must be imported on purpose.
- **Search parity.** `SearchEngine` must behave like Calibre's native search bar. This
  includes implicit AND evaluation, hierarchical tag anchoring, identifier keypair
  routing, date math with precision levels, custom column type dispatch, saved-search
  interpolation, multi-valued count operators, language canonicalization, and virtual
  library cross-reference recursion detection. Documented deviations (see §5) are
  acceptable only when they are dependency-bound (ICU, the `regex` module),
  GUI-state-bound, or correctness-bound (the deviation fixes an upstream defect (a
  mis-lex that silently degrades a valid query, a precision loss, an error-contract
  leak), and the dependency- and GUI-state-bound classes must not change the result set
  for queries a user would plausibly write. A correctness-bound deviation changes
  results only by being more faithful to the query the user actually wrote (§5.10,
  §5.16, §5.19); it is recorded with the upstream defect it repairs.
- **No silent data loss.** The lock-escape snapshot takes one consistent copy through
  the backup API (WAL content folded in; since 1.23). A snapshot torn mid-checkpoint can
  silently read stale data, and (issue #25, since 1.29.9) a raw main-file copy can read
  UNCOMMITTED rows: a rollback-journal writer that spills dirty pages before its commit
  leaves the copied B-tree structurally valid but mixed, so the pre-1.29.9 leash
  fallback to the raw file trio is REMOVED: a writer holding the lock past
  `SNAPSHOT_LEASH` now raises an actionable `OperationalError` (release the lock or
  raise the leash) and the failed snapshot's temp artifacts are cleaned up on the spot;
  committed copies clean their temp files on `close()` and on context manager exit.

## 3. Architecture

### 3.1 The database layer (`db.py`)

`CalibreDB` is the primary public interface.

All book ID arguments on `CalibreDB` reject booleans, including IDs inside collections. `get_book()`, `book_to_opf()`, `get_book_dossier()`, and `composite_value()` accept numeric strings consistently on cold and warm handles.

**Connection management.** The constructor takes a path to `metadata.db`, opens it
read-only via a percent-encoded `file:` URI (§3.4), and issues a `SELECT 1 FROM books
LIMIT 1` probe. If the probe raises `OperationalError` with "locked" in the message, the
constructor snapshots the database to a temp file through sqlite's backup API (since
1.23; the pre-1.23 hand-rolled main+`-wal`+`-shm` copy could tear on a concurrent
checkpoint) and opens the copy instead, printing a notice to stderr. A writer holding
the lock past the snapshot leash (`CalibreDB.SNAPSHOT_LEASH`, 10 s) used to trip a
fallback to the old raw file copy; since 1.29.9 (issue #25) that fallback is gone; the
backup failing or tripping the leash cleans up its temp artifacts and raises an
actionable `OperationalError`, because a raw main-file copy can read uncommitted rows a
spilled rollback-journal writer left in the main file. A writer that releases before the
deadline still yields a consistent snapshot, and a lock that clears inside the probe's
own busy window never needs one (the reader opens directly). The temp path is stored and
cleaned up by `close()`. Since 3.13.1 (#386), the optional sidecar opens degrade the
same way for corrupt files, not just locked or hot-journal ones: a truncated or
non-SQLite `full-text-search.db` / `.calnotes/notes.db` answers as missing instead of
raising `sqlite3.DatabaseError`, while the primary catalogue keeps raising.
`backup_to()`'s `leash` must be a finite non-negative number or an explicit `None`; a
NaN deadline used to compare false forever and silently disable its own wait.

**Caching.** `get_all_books()` executes a 6-JOIN query over `books` (series, ratings,
publishers) and hydrates the list-type fields in Python from per-table reads; the result
is cached. `get_virtual_libraries()` reads the `preferences` table once and caches the
dict. `count_books()` uses the books cache or the all-IDs cache if either is populated,
falling back to a raw `COUNT(*)`. All caches are populated lazily on first access and
are otherwise never invalidated (the database is read-only and the connection is
short-lived); `refresh()` (cquarry >= 1.16) clears them all in one call, giving
long-lived holders a coherence boundary after an external write, and
`external_changes_detected()` (cquarry ≥ 1.23, `PRAGMA data_version`) is the cheap
staleness token that tells a holder when `refresh()` is actually needed. One boundary:
when the connection itself rides a locked-database snapshot copy (§3.4), the snapshot is
NOT retaken; the next read still answers from the copy taken at open time, and a holder
wanting truly current data reopens the `CalibreDB`. Massive text blocks like `comments`
and custom columns of type `comments` never ride the search view construction (the view
carries no text bodies). Since 1.29.3 (issue #21) they bulk-load their whole table in
ONE query on first access (the `_annotations_text` shape: a bare search term sweeps
these locations for every candidate book, and the old per-book probe was an N+1), while
`get_book(include_comments=True)`, `get_comments(book_id)`, and `get_book_dossier`'s
comments-typed custom columns keep the lazy single-book reads so a one-book fetch never
pulls a comments table. Also since 1.29.3: `get_custom_columns()` caches the
custom-columns schema mapping (one query per connection, `refresh()` clears it; the
uncached probe was an N+1 inside `export_rows`), `get_categories()` reads identifiers
off the hydrated rows, and the derived `#<series>_index` read caches its base-column
load (one JOIN per connection, not one per candidate book; the collision guard that
protects a real `<label>_index` column probes the derived bare label now, issue #20).
The search view carries author names in display form (1.29.3, issue #23: upstream's
AuthorsTable unserializes the stored pipe separator on load, so `authors:="Leckie, Ann"`
matches a comma-bearing author stored piped; the hydrated rows stay raw piped and search
QUERIES stay literal display form, so a piped query matches nothing exactly like
upstream's bar), and `get_categories` buckets authors the same way so every node's
expression reproduces its own id set, and facet counts plus the builtin link-map author
keys answer display form too (>= 1.29.3: every read surface display form, only the
hydrated rows raw). Since 3.13.1 (#386) `get_book()` applies one id gate over both
paths: `bool` ids are refused (`True` used to alias book 1), digit strings coerce
exactly like the cold path's INTEGER affinity always did (the warm id map used to
answer None for the same string), and `list_books(ids=...)` and
`items_with_notes_in_book()` refuse booleans the same way. Scoped evidence
readers validate each plain integer ID before deduplicating (3.13.4, PR #399),
so a boolean or float cannot hide behind an equal integer.

**Custom column dispatch.** `load_custom_column()` checks `sqlite_master` for the
existence of `books_custom_column_N_link` to decide between the normalized path (text,
enumeration, series, rating: value table joined through a link table) and the direct
path (int, float, bool, datetime, comments: value table with a `book` column). This is
safer than keying off `is_multiple`, because a single-valued enumeration is normalized
but not multi-valued. Multi-valued columns yield native `list[str]` values end to end
(cquarry >= 1.16): the old comma-join-on-load, re-split-on-use round-trip turned stored
values like `Doe, John` into phantom values.

**Paginated listing (cquarry ≥ 1.10).** `list_books(ids=, sort=, descending=, offset=,
limit=)` pages the cached rows for frontends that resolve an id set through the search
engine and then paginate. `sort` takes one key or a sequence (primary first); since
2.3.0 it covers every builtin sortable field (`sort`/`title_sort`, `title`,
`authors`/`author_sort`, `publisher`, `tags`, `timestamp`, `pubdate`, `last_modified`,
`rating`, `series`, `series_index`, `size`, `pages`, `formats`, `languages`, `uuid`,
`cover`, `comments`, `identifiers`, `id`) plus custom `#label` and `#<series>_index`
columns, and automatically appends `series_index` (or `#<series>_index`) in the same
direction immediately after a series sort unless already specified. None-valued sort
keys and undefined publication dates sort last regardless of direction; unknown sort
keys and negative offsets/limits raise. The special key ``ids`` (cquarry ≥ 1.21,
requires ``ids``, stands alone) replaces the sort with the caller's id sequence
(duplicates keep their first slot, absent ids are skipped, ``descending`` reverses,
slicing applies after) for frontends that carry their own ordering. Since 2.1.0, a key
can start with `-` for descending or `+` for ascending. Unprefixed keys use the global
`descending` flag. The special `ids` key still stands alone and uses the global flag.

**Custom column lookup parity (cquarry ≥ 1.9).** Columns are addressable by `#label`,
bare label, or display name through `find_custom_column()` / `load_custom_column()`: a
leading `#` matches the label only (labels are unique, never ambiguous), otherwise an
exact display-name match wins (the historical key, so existing callers keep working) and
a bare label is the graceful fallback; label matching is case-insensitive, mirroring the
write module's `_custom_column_meta`. `get_custom_columns()` stays keyed by display
name.

**MetadataProvider implementation.** `CalibreDB` implements the `MetadataProvider`
protocol (§3.2) so that `SearchEngine` can be constructed with it directly. The provider
methods (`all_ids`, `field`, `vl_expression`, `saved_search`, `custom_locations`) are
public but are primarily the search engine's interface; most consumers use `search()`
and `resolve_vl()` instead. Since 2.12.0 (issue #147) the protocol also carries the
optional `hierarchy_separators()` hook (the filtered `categories_using_hierarchy` x
`categories_hierarchy_separators` map, upstream's `cache.hierarchy_separators()` shape),
which `SearchEngine` reads at construction like the other preference hooks;
`get_hierarchy_separators()` is the typed read.

**Entity notes.** `get_entity_notes()` reads `.calnotes/notes.db` through a read-only
sidecar connection (`notes.doc` stores HTML). The `item` and `colname` filters work
independently. A locked notes database uses the same consistent SQLite backup as
`metadata.db`, and any temporary snapshot is discarded on refresh or close.
`get_entity_note_resources()` lists an entity note's attachments, and
`get_note_resource_path()` resolves validated resource identifiers under
`.calnotes/resources/` (symlinks raise `ValueError`). Since 2.3.0,
`field_supports_notes()`, `list_entity_notes()`, `items_with_notes_in_book()`,
`export_note_html()` (inlining `calres://` resources as `data:<mime>;base64,...` with
`data-filename`), `export_note_text()`, and `search_notes_text()` cover read, discovery,
search, and export parity. Writes to `.calnotes/notes.db` stay outside pure-stdlib
`cquarry.write` because `notes_fts` triggers invoke Calibre's compiled C `calibre` FTS5
tokenizer. Since 2.15.0 (issue #157), `cquarry.writenotes` is a separate opt-in tier: a
pure-stdlib plan/snapshot/verify engine that delegates the writes themselves to
Calibre's own interpreter through `calibre-debug -e` (the tokenizer ships only inside
Calibre, so no native writer can exist). `NotesWriter.plan_notes()` builds
`NotesWritePlan`s (colname normalization to the `field_supports_notes()` canon with
case-insensitive matching and `COLLATE BINARY` verification, NFC doc rewrites,
directive-driven `set_note`/`repoint_note` ops, table-driven resource GC), `dry_run()`
previews without writing, and `apply()` snapshots the whole `.calnotes/` tree,
dispatches the four v1 ops (`rename_colname`, `set_note`, `repoint_note`,
`gc_resources`) through a shipped runner, auto-restores the snapshot on dispatch
failure, verifies by fresh read-back, and retains the snapshot for manual `restore()` on
a verification mismatch. Planning refuses linked notes paths, propagates
SQLite lock and I/O errors, and treats pre-notes schemas as empty. Orphan
reporting recognizes padded field names. With colname normalization enabled,
NFC rewrites also target the normalized fields. The engine owns mechanics; frontends keep the policy rails
(closed-Calibre guard, backup-dir location, dry-run default, exit codes, gate wiring).

**Read-side completeness.** The reader exposes feeds, preferences, tag
browser state, plugin data, conversion overrides, book storage, and both
dirtied queues. It reads plain extracted text without loading Calibre's
tokenizer. The read handle never drains the queues.

**Duplicate screening and flat export rows.** Candidate duplicates can
be screened by ISBN or normalized title and primary author. Export rows
can include comments, custom values, and resolved format and cover paths.
See the [read API](API.md#composed-reads) for return shapes.

**Composed reads.** Dossiers combine the book row with formats, custom
columns, annotations, reading positions, plugin data, and optional
comments, user categories, and link maps. Bulk format and OPF indexes
resolve paths within the original library and skip unresolved rows.
Facets and tag-browser nodes support scoped book IDs. A node whose exact
membership has no supported expression carries an empty expression.

### 3.2 The search engine (`search.py`)

A three-stage pipeline.

**Stage 1: Lexer.** A `re.finditer` scanner over a single documented pattern tokenizes
the input into opcodes (`(`/`)`), words (including `@...:` template tokens), and quoted
words. Backslash escapes (`\\`, `\"`, `\(`, `\)`) are handled by a
replacement/unreplacement cycle using low control characters as sentinels. Unmatched
characters raise `ParseException`. (v1.1: replaced the undocumented `re.Scanner`.)

**Stage 2: Parser.** A recursive-descent parser (`_Parser`) builds an AST of `["and",
lhs, rhs]`, `["or", lhs, rhs]`, `["not", child]`, and `["token", location, query]`
nodes. Operator precedence: `not` binds tightest, then `and` (including implicit AND
between adjacent terms), then `or`. Parentheses override precedence. A bare term (no
`location:` prefix) is assigned location `"all"`. Raises `ParseException` on malformed
input.

**Stage 3: Evaluator.** `SearchEngine._evaluate()` traverses the AST with candidate-set semantics (matching Calibre's `and`/`or`/`not` behavior):
- `and`: evaluate the left side, then evaluate the right side against only the left's matches.
- `or`: evaluate the left side, then evaluate the right side against the candidates minus the left's matches, and union the results.
- `not`: subtract the child's matches from the candidates.

For `token` nodes, the evaluator dispatches to a type-specific matcher based on the field's datatype.

**Match kinds.** The query string prefix determines the match semantics:
- No prefix: substring match (case- and accent-folded via NFKD decomposition).
- `=`: exact match (folded). Leading-dot modifiers apply to every text field: `.foo` matches the subtree rooted at `foo`, `..foo` matches a single dot-delimited component exactly.
- `~`: regex match (stdlib `re`, case-insensitive).
- `^`: accent-folded substring (same as default; exists for Calibre grammar compatibility).
- `\`: escape (the next character is literal).

**Hierarchical tags.** The `tags` location uses anchored prefix matching: query `Foo`
matches tag `Foo` and any tag starting with `Foo.` (e.g. `Foo.Bar`, `Foo.Bar.Baz`), but
not `Foobar`. This is a cquarry invariant, not a Calibre port; Calibre uses raw
substring matching by default.

**Multi-valued count operator.** Any multi-valued location (`authors`, `formats`,
`languages`, `tags`, `identifiers`) accepts `#<relop><n>` comparing the value count:
`tags:#>3`, `identifiers:#=0`. Malformed counts raise `ParseException`.

**Language canonicalization.** The `languages` location canonicalizes English names to
ISO 639-2 codes before matching (`English` → `eng`); unknown tokens pass through as raw
text. Exact-match prefixes are preserved. Each language predicate takes a single name or
code. Use `and` or `or` to combine predicates for several languages.

**Numeric fields.** `rating`, `id`, `series_index`, `size`, `pages`, and numeric custom
columns support relational operators (`=`, `>`, `<`, `>=`, `<=`, `!=`) and exactly two
presence/absence keywords, `true`/`false` (cquarry ≥ 1.18, upstream parity: the tristate
vocabulary is bool-only, and any other non-numeric word raises). Size suffixes (`k`,
`m`, `g`) are supported on all float/int locations, so `size:>10m` works. Rating `false`
matches `None` (and a stored `0`, which Calibre never writes); rating `true` matches any
positive value. Rating-typed custom columns share the builtin rating's scale end to end:
the writer takes 0-5 stars, Calibre's stored 0-10 internal value is surfaced as stars,
so `#myrat:4` means 4 stars exactly like `rating:4`. An empty numeric query (`rating:`
with no value) matches nothing rather than erroring; upstream `NumericSearch` parity,
extended (cquarry >= 1.16) to every location: an empty query after ANY location matches
nothing, never everything.

**Date fields.** `pubdate`, `timestamp`, `last_modified`, and date custom columns
support the same relational operators, plus the keywords `today`, `yesterday`,
`thismonth`, `lastmonth`, `thisyear`, `lastyear`, `N daysago`, `N monthsago`, and `N
yearsago` (the 9.18 vocabulary: month words compare year + month, year words compare
year only, and the ago forms bound at the first day of the month N months back).
Presence is the exact word `true`/`false` (cquarry ≥ 1.18, upstream parity): any other
word must parse as a date or the query raises, and match-kind prefixes (`~`, `^`) are
not date vocabulary. Dates can be specified at year (`2024`), month (`2024-06`), or day
(`2024-06-15`) precision, with either `-` or `/` separators; the comparison respects the
precision level. Calibre's undefined-date sentinels (`0101-01-01`, `0100-01-01`) are
treated as `None`.

**Identifiers.** The `identifiers` location supports keypair search:
`identifiers:isbn:VALUE` matches the `isbn` key with a value match, `identifiers:true`
tests for any identifier, and `isbn:VALUE` is shorthand for `identifiers:=isbn:VALUE`.
Match kinds apply independently to both the key and value halves.

**Virtual library cross-references.** `vl:"Name"` resolves the named virtual library's
search expression and evaluates it recursively, intersecting the result with the current
candidate set. Circular references raise `ParseException`; unknown names also raise
`ParseException` (no silent empty sets). Name resolution is case-insensitive at both
engine and DB layers.

**Saved-search interpolation.** `search:"Name"` behaves identically to `vl:` but
resolves against the provider's saved searches (Calibre's `preferences.saved_searches`).
Nested references compose; cycles and unknown names raise `ParseException`.

**Grouped search terms.** Calibre's `preferences.grouped_search_terms` maps a group name
to member search locations; the engine resolves `GroupName:query` (and
`@GroupName:query`) as the union over members, each evaluated without further group
recursion; nesting is a `ParseException`. `GroupName:false` matches books where no
member matches (upstream's inversion). Real field names always win over same-named
groups.

**User categories.** Calibre's `preferences.user_categories` defines tag-browser
pseudo-categories; `@Name:query` (cquarry ≥ 1.6) mirrors upstream's
`get_user_category_matches`: a category matches the books holding any member value,
probed as an exact (`=`) match on the member's own location (e.g. `tags`, `authors`,
`publisher`, `#label`). A leading `.` (`@Name:.query`) includes subcategories
(`Name.`-prefixed); `false` inverts; any other query text is ignored exactly as upstream
(the GUI always writes `@Name:true`); queries shorter than two characters match nothing.
Groups and real fields win over same-named categories; unknown `@Names` match nothing
(never an `all:` text sweep).

**Search and category reads (cquarry ≥ 2.21.1).** Exact author searches
ignore spacing around a comma while preserving the author's display
punctuation. Identifier operators bind to quoted values. Search
validates all operands before filtering candidates, and the expression
of a compiled empty result evaluates back to an empty result. The
inverse user-category map uses the same comparison rules for built-in
and supported custom fields. Identifier category expressions are omitted
when their spelling shares a fold with another key anywhere in the
library.

**Annotation search.** The `annotations` location exposes each book's concatenated
annotation `searchable_text`; presence keywords (`true`/`false`) and all text match
kinds work against it. Bare terms (`all`) never sweep annotation text, mirroring
upstream. Within a stored `searchable_text`, an annotation's notes follow its
highlighted text joined by `\n\x1f\n` (LF, ASCII unit separator, LF; upstream
`annot_db_data`), so consumers splitting highlights from notes split on that byte
sequence.

**Compiled queries and candidate scoping (cquarry >= 2.2.0).**
`SearchEngine.compile(expr)` and `CalibreDB.compile_search(expr)` parse and statically
validate syntax, regexes, operands, and `vl:` / `search:` / group references without
calling `all_ids()` or hydrating `get_all_books()`, returning a frozen `CompiledQuery`
(`expression`, `locations`, `vl_refs`, `saved_search_refs`, `uses_all`,
`uses_lazy_fields`, and `evaluate(candidates=None)`). `SearchEngine.search(expr, *,
candidates=None)` and `CalibreDB.search(query, *, candidates=None)` evaluate against the
intersection of `candidates` and the library's book IDs. Combine queries from the same
engine using `&`, `|`, and `~` without parsing their expressions again.

**Virtual library counts and single-entry CRUD (cquarry >= 2.2.0).**
`CalibreDB.list_virtual_libraries_with_counts(*, include_hidden=True)` returns `{name:
(expression, count_or_None)}` in sidebar order, reporting `None` for broken or cyclic VL
expressions without aborting other entries. On `WritableCalibreDB`,
`virtual_library_add(name, expression, *, replace=False, validate=True)`,
`virtual_library_rename(old_name, new_name)`, `virtual_library_delete(name)`, and
`virtual_libraries_delete(names)` enforce the `*`-prefix guard, refuse unintended
overwrites, and synchronize `virtual_lib_on_startup`, `virt_libs_order`, and
`virt_libs_hidden` inside the same transaction. `set_preference()` and
`saved_search_add()` accept opt-in `validate=True` for upfront static query validation.

**The `all` pseudo-location.** Bare terms search `title`, `authors`, `author_sort`,
`series`, `publisher`, `tags`, `comments`, `formats`, and `languages` (canonicalized),
**plus** every searchable custom column (since 1.29.9, issue #34: text-like columns
(text, text_multi, hier) join the text sweep, int/float/rating columns join the numeric
exact-equality probes, and int/float/rating/bool/datetime columns join the presence
sweep; since 1.32.0, issue #35, composite columns with stored templates in the scoped
`cquarry.template` subset also join both `#label:query` and the bare-term text sweep,
cached lazily per book and cleared by `refresh()`, while `program:`/`python:`/malformed
templates degrade safely to empty). With contains semantics, the exact words
`true`/`false` are the presence test across the whole sweep (upstream parity, cquarry ≥
1.18): `true` matches books where any swept field holds a non-blank value, with the
identifiers store and the cover flag counting as present when non-empty or set, and
`false` (≥ 1.26, upstream's sequential loop) answers the books missing AT LEAST ONE
swept field (nearly every real book, since a book without a publisher or comments
qualifies; the 1.18-1.25 `false` answered missing-EVERY-field, an over-simplification of
upstream's loop). Identifier KEYS join the text sweep (≥ 1.26, upstream parity: its
matcher iterates the identifiers dict, i.e. the keys; the 1.18-1.25 behavior and spec
text claiming otherwise were wrong about upstream); identifier VALUES never sweep.
Numeric probes are exact equality on `series_index`, `rating`, `pages`, and `size` plus
every int/float/rating custom column (since 1.29.9; int columns compare exactly, the
§5.19 rule); `id` takes no part (upstream excludes it from the sweep) and date columns
match nothing numerically (they answer only the true/false presence sweep), so a bare
year still matches nothing by itself.

### 3.3 Helpers (`helpers.py`)

Domain-specific utilities shared across the ecosystem. These are public API; downstream consumers import them.

- **Database discovery** (`find_db`) follows four stages in order (explicit argument,
  saved config, default paths, interactive prompt). An explicit argument applies only to
  the current invocation. Discovery from a default path or the interactive prompt
  attempts to save the path for future invocations. If saving raises `OSError`,
  discovery reports the failure on stderr and returns the resolved path. The prompt
  confirms the save only when it succeeds.
- **Rating conversion** (`normalize_rating`, `format_stars`): Calibre stores ratings on a 0-10 scale; the portfolio displays them on 0.0-5.0 with Unicode star glyphs.
- **Author formatting** (`normalize_author_display`, `author_sort_key`): comma-separated to ampersand-joined display, with a `primary_only` mode.
- **Series analysis** (`detect_series_gaps`): given a series' known indices, return the missing integers.
- **Image dimensions** (`get_image_size`, `get_jpeg_size`, `get_png_size`): header-only
  dimension reads for cover quality auditing. The JPEG reader seeks through segment
  markers rather than reading a fixed buffer, so large EXIF/ICC blocks do not hide the
  SOF. It stops at the first scan or image boundary and reads dimensions only within the
  declared frame segment.
- **Comments sanitization** (`strip_html`): reduces comments HTML payloads to plain
  text; drops tags (including `script`/`style` bodies), unescapes entities, collapses
  whitespace, converts block boundaries to newlines. Consumers must run raw HTML through
  this before terminal or GTK label rendering.
- **Taxonomy parsing** (`tags_to_tree`): builds nested dictionaries from dot-delimited hierarchical tags for tree rendering.

### 3.4 URI encoding (`db_uri_ro`)

SQLite's `file:` URI mode parses `?` as query-string and `#` as fragment. A library path like `Books #2/metadata.db` must be percent-encoded or it opens a different file and fails with "no such table: books". `db_uri_ro()` uses `urllib.parse.quote()` (which leaves `/` alone) and appends `?mode=ro`. `immutable=True` also appends `&immutable=1`, for a file that nothing writes while it is open.

### 3.5 Config (`config.py`)

A JSON file at `~/.config/cquarry/config.json` persists the database path across sessions. `get_db_path()` and `set_db_path()` are the read/write interface. `load_config()` and `save_config()` are the underlying I/O. The TUI and `find_db()` write to the same user-facing config. Direct calls to `set_db_path()` propagate save errors to the caller.

### 3.6 Write access (`write.py`, and the notes tier `writenotes.py`); opt-in

`cquarry.write` owns every `metadata.db` mutation. The notes sidecar's write
tier (`cquarry.writenotes`, §3.1) is a separate opt-in module with the same
import-on-purpose fence and its own transaction boundary (the `.calnotes/`
snapshot). The relationship catalogue (§3.21) and the version repository
(§3.23) are opt-in modules of their own. None of the four imports another,
and none is reachable from the read path.

Since 2.19.1 (issue #241), notes snapshots and restores refuse symlinks and
junctions in notes trees and use unique work directories. Restore validates
the staged sidecar before moving the live directory. Runner startup errors,
timeouts, nonzero exits, and unreadable runner output trigger snapshot
restoration. Resource GC validates its hashes and contained paths before
the runner executes.

A caller with a verified replacement can use `replace_format_file` to retain
the catalogued filename, update its stored size and matching page metadata,
and optionally preserve the first `ORIGINAL_<FMT>`. The writer stages swaps
under the existing write transaction and restores already swapped files if
an install or the SQLite commit fails. An optional expected SHA-256 refuses
stale plans. The caller retains the input file through the end of the batch.

`update_path(book_id)` repairs the directory and format names from the
current title and first author, returning whether the catalogued layout
changed. It refuses occupied destinations and joins the same reversible
filesystem commit boundary as format replacement. A changed layout queues
the book for OPF regeneration.

`WritableCalibreDB` is the only sanctioned path for changing `metadata.db`. It is a distinct class precisely so no read-only code path can reach it.

**Safety contract:**
- Registers Calibre's trigger dependencies before any statement runs: `title_sort()`,
  `uuid4()`, and the `PYNOCASE` collation. Calibre's `books_insert_trg` /
  `books_update_trg` abort any write when these are missing.
- Opens with a 30 s `busy_timeout` so a running Calibre degrades writes to waiting rather than erroring.
- Mutations run in explicit `BEGIN IMMEDIATE` transactions, bump `books.last_modified`,
  AND insert the book id into `metadata_dirtied` (`INSERT OR IGNORE`). Calibre
  regenerates a book's sidecar `.opf`; and re-pushes metadata to wireless readers; only
  for ids present in that table (backend.py `dirty_books()` / `dirtied_books()`); it
  consumes and clears the queue at startup. Skipping the insert would leave external
  edits invisible to OPF/wireless sync forever. The insert is guarded by a cached
  `sqlite_master` existence check so schemas predating the table keep working.
- Tag removal deletes link-table rows before possibly pruning the orphaned tag; the order `fkc_delete_on_tags` requires.

**Batch boundary.** The outermost batch owns the commit. An ordinary
setter caught inside it rolls back to its own savepoint. Failure across
a nested batch poisons the enclosing pass. Reversible file operations
install under the SQLite lock. Post-commit work runs in call order.
After a flush failure, `pending_file_operations()` shows the committed
tail and `flush_pending_file_operations()` retries it outside a batch.

**Metadata and preferences.** Writers normalize values to Calibre's
storage shapes, prune entities after unlinking, and touch affected books.
Custom columns dispatch by physical storage and reject mismatched or
unsupported datatypes. Typed preferences validate each payload and can
compile-check saved searches and virtual libraries before storing them.
See the [write API](API.md#writes-from-cquarrywrite) for method contracts
and the [programmer guide](docs/programmer-contracts.md) for queue rules.

**Maintenance and transaction helpers.** `reindex_annotations()` rebuilds
the annotation search indexes; since 2.17.0 (issue #160) `book_ids` scopes
the rebuild itself (per-row delete+reinsert for indexed rows, direct
reinsert for rows the index is missing, out-of-scope books untouched)
through the `*_docsize` shadows, degrading to the library-wide rebuild
when a schema lacks them. `write_metadata_db_prefs_backup()` atomically
exports stored preferences. `conversion_options_payload()` reads one
conversion recipe. `mark_for_pages_recount()` queues page scans and
`pages_needs_scan()` lists queued books. `refresh_format_sizes()` reads the
file sizes back into the catalogue. Use `batch()` for
compound writes.

**Catalogue write validation (cquarry ≥ 2.21.2).** Entity kind names
are stripped and case-insensitive before dispatch. Writing a different
custom series starts at index 1.0 unless the caller specifies an index.
Case-only changes retain the existing index. Numeric arguments to series,
rating, format size, page, and trash expiry setters reject booleans.
Trash expiry also rejects non-finite ages.

**Entity-parity and input guards (cquarry ≥ 3.13.1, #384).** A
whole-library tag split re-cases the source row like any
case-only rename (a partial scope keeps the shared spelling); an
author rename to a piped spelling merges into a stored comma-form row
through its display form, and vice versa, so one display name never
owns two rows. Applying an OPF whose custom-column slots carry a null
`#value#` preserves the destination book's populated columns, the same
rule the standard fields follow. `set_tags()` rejects bytes and
non-string elements; `set_languages()` skips `None` elements and
rejects bytes. `create_library()` refuses a symlinked destination
(including a dangling one) before touching the filesystem, and
`add_data_file(..., replace=True)` refuses a directory target with the
contract `ValueError`.

**Book relayout and trash collisions (cquarry ≥ 2.20.2).** Title and author
changes and whole-book trash moves refuse occupied destinations before
commit. If a destination appears after commit, the move stays queued for
retry and both directories are preserved. Path-repair previews and
overwrite-merge previews share format-file validation with apply.

**Book creation and copying.** `add_book()` creates the row first so
Calibre's triggers supply its ID-dependent values, then places formats
and a sniffed cover in the computed book directory. It refuses occupied
directories and byte-identical re-imports. Changes roll back with the
batch, including directories it created. Prospective additions can be
previewed. Cross-library copy reuses the sanctioned reads and writers.

**Formats, covers, and trash.** A format row records a filename stem.
Format edits queue extraction and page rescans. Covers resolve as
`cover.jpg`, including validated PNG bytes stored verbatim. Trash moves
retain the native `.caltrash/b` and `.caltrash/f` layout. Whole-book
restore rejects links and reads a fresh OPF for reconstructing rows.
Original-format verbs preserve the original until its swap completes.
Since 3.21.1 (issue #521), removing a book's files is refused when another
book uses the same folder. Removing only the row is allowed, which is how
to repair such a library. Since 3.23.3 (issue #587), removing or moving a
folder is also refused when another book's folder is inside it, and
`merge_books()` refuses such a source.

**Shared metadata.** Authors resolve both comma and pipe spellings.
Re-casing preserves their row-level sort values, and author changes
recompute book sorts and layout. Series switch and merge operations
maintain their own index rules. Custom-column deletion flags definitions
for Calibre's purge. Extra files use contained paths and have no rows.
See the write API for searchable preferences, blob payloads, and page
counts.

**Atomic format installation and expanded creation (≥ 2.4.0).** The
opt-in writer can install files or replace existing ones with
`add_format_file()`. The journal removes a new file or restores an
existing one if the catalogue commit fails. Format removal defaults to
rows only. Explicit trash and permanent modes queue file work after
commit. Creation applies supplied metadata through the writer's setters.
Automatic series numbering reads the current indices in the transaction.
Automerge operates on formats using a caller-supplied match. A conflicting
format in new-record mode creates a distinct edition. Byte-identical seed
rejection still applies. Since 2.14.0 (issue #154) `add_format_file()`
accepts `adopt_untracked=True`: a destination occupied by an untracked
file stages the source over it inside the same transaction, the
pre-existing file restored if the batch fails (the row-loss recovery
shape bindery's registering branch needs). The default stays the
refusal, a non-regular untracked path is refused even with the flag,
the flag raises on an existing tracked format, and `expected_digest`
still requires an existing tracked format. The same release gives the
write handle its first public catalogue reader:
`catalogued_format_path(book_id, fmt, verify=True)`, the write-side twin
of `CalibreDB.get_format_path()` (same errors, same
`<library>/<path>/<stem>.<ext>` build) reading through the writer's
connection so callers inside a batch resolve uncommitted rows; the
dry-run preview reports an adopt's file stage as an `adopt_format`
operation. Since 2.16.0 (issue #156) the write handle also carries the
public book-directory reader `book_dir_path(book_id) -> str | None`
(the `<library>/<books.path>` build; None for an unknown book or an
empty path column, the caller's distinction to make), retiring the
last raw `SELECT path FROM books` read a write-lock consumer needed.

**Format candidate verification (cquarry ≥ 2.21.0).** A format install
captures the source SHA-256 at planning and verifies the staged copy
before publication. A caller that reviewed the candidate earlier can
pass that digest as `expected_source_digest`. The existing
`expected_digest` checks the destination near publication. The SQLite
write lock serializes catalogue writes. External file changes remain
possible between the destination check and the file swap. A committed
install records the verified digest, size, format, and destination on the
writer through `last_format_install_receipts()`.


**Scoped entity renames (cquarry ≥ 2.0.0).** A partial `restrict_to_book_ids`
moves links for the selected books and preserves the source entity and all
unselected links. Only selected books get new author sorts, book paths, merged
series indices, or OPF queue entries. A scope covering every linked book uses
the same rename or merge as a call without a restriction.


**Scoped item edits (≥ 2.5.0).** Builtin entities and editable normalized
custom text, series, and enumeration items can be removed from a selected
set of books. Remaining links preserve the shared item row. Renames return
an affected-book count. Preference-aware merge numbering is opt-in.

**New names with several parts (≥ 3.19.0, issue #511).** A rename splits the
new name of a multi-valued kind as Calibre does: tags and multi-text columns
on commas, authors and name columns on ampersands. Blank parts are dropped.
The first name renames the original row, so its ID, notes, and link survive,
and the other names are added to the same books. `split_multi=False` stores
one literal name. Series, publishers, and single-value columns are never
split. A blank new name changes nothing and returns 0.

**Author sort keys on rename (≥ 3.19.1, issue #517).** An author renamed in
place, a case-only rename included, gets a new sort key from the new name, as
in Calibre. This replaces a key set by hand. A merge keeps the surviving
author's key. Renaming an author to its current spelling changes nothing here;
Calibre still rebuilds the key.

**Annotation content (≥ 2.6.0).** The reader supports book-scoped collection
and Markdown export, plus filtered annotation search and FTS5 snippets.
Only the opt-in writer imports or tombstones highlights and bookmarks.
It matches by UUID or bookmark title within one book, format, and user.
The newest timestamp wins, native SQLite triggers update both indexes,
and changes queue `annotations_dirtied`. Reading positions retain their
existing read-only interface.

**Annotations of merged books (≥ 3.20.0, issue #513).** Removing a book
deletes its annotations. `merge_book_annotations()` first copies them to the
book being kept, by Calibre 9.22's rules. Each reader's annotations in a
format are merged with that reader's own, and only when both books hold the
byte-identical file. Highlights merge by UUID, newest first, deletions
included. Bookmarks merge by title, and a clash at another position is
renamed, so none replaces or deletes another. The report names everything
left behind and why. Two deviations are recorded in §5.25.

**Merging books (≥ 3.21.0, issue #513).** `merge_books()` merges other books
into one the caller names, by Calibre 9.22's rules, and moves the others to the
trash. It never looks for duplicates or picks the book to keep. The whole merge
is planned before the first write, so a dry run and a real run return the same
report, and a refusal writes nothing. It refuses to remove a book holding
content it cannot carry unless the caller accepts the loss. It always refuses
a source whose folder is shared by another catalogue row, before planning copies.
It also refuses a shared destination when the plan installs files or re-lays
the title or author path. A row-only change to the destination can still proceed.
Unreadable source extra files and subdirectories block the plan in every source mode.
Since 3.23.4 (issue #584) so does an unreadable source cover, and an unreadable kept cover
that the merge would save as an alternate.
A title or author that would move the kept book into an occupied folder also
blocks the plan. Identifier types match in any case, so `ISBN` on a source never
replaces the kept book's `isbn`. Everything lands in one batch, with the
failure stages of [`batch()`](docs/programmer-contracts.md): a failure before
the commit changes nothing, and a file operation that fails after it leaves the
merge committed and the file work queued. `flush_pending_file_operations()`
retries that work on the same handle, and `recover_interrupted()` finishes it
after reopening. Running the merge again can fail because its sources are gone.
Since 3.23.0 (issue #557), the report also lists, under `conflicts`, every single value
a source loses to another book's. This changes no outcome: the kept book still wins.
Deviations are in §5.25.

**OPF exchange (`opf.py`, ≥ 2.7.0).** Render OPF 2.0 from the read-only catalogue
or parse a supplied document. Parsing lists unconsumed metadata as
`unrecognized`. The opt-in writer applies metadata, writes
sidecars for selected or dirty books, and captures a fresh sidecar before
trashing a book. The file journal restores the previous sidecar if the
catalogue commit fails. Export preflights all output paths, refuses
existing targets, and copies only outside the source library.

**Native library lifecycle (≥ 2.8.0).** Creation, cloning, and recovery
live in the opt-in write module. A v28 library is staged before publishing
its catalogue. Restoration scans OPFs without writing in preview mode. It
searches below a book folder whose OPF is missing or unreadable, except for
that folder's `data` directory (≥ 3.18.1, issue #512).
Recovery reports conflicting entity links as `conflicts` and unconsumed
OPF metadata by book as `unrecognized_meta`. Applying it stages and
validates a separate catalogue, preserves the
previous file, and replaces the catalogue atomically. Book folders remain
where the scan found them. The reader observes indexing progress and
extracts snippets from plain text rows without loading Calibre's tokenizer.

**Batch write previews (≥ 2.9.0).** Preview supported writers against an
in-memory copy of the checkpointed catalogue. Ordinary setters and
SQLite triggers produce the proposed changes, and the preview transaction
always rolls back. The plan describes changed fields, shared-entity
effects, configuration changes, and deferred file operations. The preview
requires a stable, checkpointed source and an idle writer.

### 3.7 Integrity predicates (`integrity.py`, cquarry ≥ 1.8)

The mechanical definitions of "incomplete" promoted from CalibreQuarry's frontend so
every consumer shares one answer. Pure functions over the cached rows; no SQL of their
own; since 1.30.0 (issue #31) the disk predicates resolve in bulk.
`format_path_index()`'s one query for the catalogued formats, cover paths joined from
the cached rows' `books.path`, because a flag cannot see the disk, with
`get_image_size()` still doing the sniff. Every id list is sorted: `find_untagged`,
`find_unrated` (`None`/`0`), `find_authorless` (empty or `["Unknown"]`),
`find_formatless`, `find_coverless` (catalogued flag), `find_missing_cover_files` (flag
set, file absent; empty `books.path` skipped), `find_deprecated_formats(db, formats)`
(caller supplies the deprecated set; cquarry owns only the subset-of mechanism),
`find_low_res_covers(db, min_dimension=500) → {id: (w, h)}` (missing files excluded;
unreadable images skipped), `find_missing_format_files(db)` (catalogued data rows whose
file is absent on disk; cquarry ≥ 1.23; since 1.30.0 riding `format_path_index()`'s bulk
resolution. Spec 5.21 records the corrupt-row answer drift; empty `books.path` skipped
by the same rule as the cover check), `find_duplicate_books` → `{(title-lower,
primary-author-lower): [ids]}` (multi-member only), `find_identifierless` (books with an
empty identifiers store; cquarry ≥ 1.17), `find_series_gaps` composing
`get_all_series()` + `detect_series_gaps()`. The metadata-quality trio (cquarry ≥ 1.21,
the routed bindery OPF-085 item): `find_invalid_uuids` (empty or unparseable uuid),
`find_sentinel_pubdates` (the `0101-01-01`/`0100-01-01` undefined-date sentinels), and
`find_bad_language_codes` (a linked code that is not three lowercase ASCII letters;
shape check only, so a valid rare code never false-positives). `check_library_disk(db,
*, name_ignores=(), extension_ignores=(), parity=False, listing=None)` (cquarry ≥ 1.24) is the
family's extra-side disk walk, upstream `check_library`'s categories (extra
titles/authors, malformed paths and formats, extra formats/files/covers, failed folders)
in one tree pass; by default the missing side is deliberately not re-answered
(`find_missing_format_files`/`find_missing_cover_files` own it), while `parity=True`
answers it, returning all twelve Calibre categories (adding `invalid_authors`,
`invalid_titles`, `missing_formats`, `missing_covers`) and applying case-sensitive glob
matching to ignored names (exact matching is the default). The format-vs-unknown-file
classifier is structural (a token extension minus the image/OPF/junk set) rather than
upstream's curated book-extension list. An optional `listing=LibraryListing(db)`
(cquarry ≥ 3.18) lets a caller's own checks and this one read each folder once between
them. It changes no finding: link, containment, and missing-file checks still ask the disk,
and a remembered read error lands in `failed_folders` as a fresh one would.

Use `find_failed_text_extraction()` for extraction failures and
`find_duplicate_groups()` for deterministic duplicate groups.

`run_integrity_checks()` (cquarry ≥ 2.24) runs any named subset of these checks and
returns one frozen finding shape. The registry `INTEGRITY_CHECKS` names every predicate.
Checks that read files run only when named. A scope limits single-book checks to the
selected books, while duplicates, series gaps, and the disk walk are judged against the
whole library and kept when they involve a selected book. The runner reports and never
repairs. Since 3.23.0 (issue #558), a finding about a stored value carries that value in
`detail`, and each check names the write methods that could settle it, as plain strings.

### 3.8 Analytics derivations (`analytics.py`, cquarry ≥ 1.8)

Derivations promoted from CalibreQuarry's `--analytics` frontend; the frontend keeps
formatting, cquarry owns the math. Pure over the cached rows: `addition_timeline(db,
granularity="month")` (`"YYYY-MM"` buckets, chronological; `"year"` supported;
timestampless books skipped), `author_stats` (per primary author `{author, book_count,
avg_rating, rated_count, formats}`; star-scale averages over rated books only,
count-desc then name, authorless books skipped; `rated_count` is the renderer-facing
additive key the average alone cannot give back), `rating_distribution` (half-step star
floats ascending, `"unrated"` last), `genre_distribution(db, sep=None)` (every dot-path
node of the tag hierarchy as a fraction of the whole library: subtree rollup with a book
counted once per node even when its tags share an ancestor, so multi-genre books push
the sum over 1.0; depth-first, parents before children, siblings share-descending then
name; `sep` (since 2.17.2, issue #183) reads the library's tags
separator when omitted; the rollup-plus-denominator delta over `get_tag_counts`; the share
of books with no tags is the `.untagged` attribute, and since 3.0.0, issue #228, the
mapping carries only real tag paths), and `vl_overlap(db, names=None,
*, max_arity=None)` (books in two or more virtual libraries as `{(wing, ...): [ids]}`,
unknown names raising through `resolve_vl`; `max_arity` since 1.30.0, issue #31, caps
the combination size, `None` staying unbounded, and since 3.13.1 refuses booleans
and values below 2, which can never overlap, instead of silently answering an
empty dict (#386)).

### 3.9 Virtual-library management (`virtual_libraries.py`, cquarry ≥ 2.22)

The virtual-library graph follows parsed `vl:` and `search:` references, and
routes locations exactly like the search engine: a real field shadows a
same-named grouped-search term, so the graph reports no dependency edge the
engine would not walk (#386). A
consistent catalogue view contains source definitions, direct edges, reachable
references, dependents, and diagnostics. Membership analysis uses the same
search engine and distinguishes valid empty results from unresolved ones.
The exact partition requires every selected definition to resolve.

The opt-in writer plans and applies strict lifecycle and import operations
through Calibre's preference rows. A rename migrates only actual references.
A delete refuses remaining dependents. An import validates its candidate
graph before mutation. Apply compares the source catalogue, preference rows,
and recomputed graph and membership evidence under the write lock. Library
definitions and layout affect preference rows, with no book or file writes.
See [API.md](API.md) for the portable schema and analysis bounds.

### 3.10 Catalogue and OPF evidence (`catalogue.py`, `opf.py`, cquarry ≥ 2.23)

`catalogue.py` captures logical fields from a read transaction and binds a
versioned baseline to library identity and requested book IDs. The diff
checks expected additions and removals, allowed field changes, and queue
policy. Unknown coverage remains visible when a required schema is
missing. Optional sidecar reads capture separate consistent views. Default
artifacts carry digests. Explicitly scoped details are available to the
caller. See [API.md](API.md) for policy and coverage.

The Calibre OPF parser in `opf.py` can expose ordered creator and contributor evidence
without changing its default result. Role attributes, source positions, and
invalid records remain visible. Rendering evidence or applying selected rows
as authors requires an explicit call. Catalogue writes use the sanctioned
author mutation. EPUB 3 refinement parsing is outside the Calibre sidecar
contract.

### 3.11 Curation evidence (`curation.py`, cquarry ≥ 2.24)

`curation_dossiers()` gathers read-only evidence for a batch chosen by IDs or by one
search: tag precedents for each author with counts and example books, the books around a
series position with any index conflicts, and held books that may be the same edition or
the same work. Every record cites book IDs. The number of queries does not grow with the
batch, a selection above the limit is refused, and shortened lists carry their full
totals. The match levels state what was compared. They are not decisions, and the module
never proposes a value.

`find_similar_entities()` (≥ 3.17, issue #465) lists pairs of stored author, publisher,
series, or tag names that may be two spellings of one thing. It reads the entity rows and
writes nothing. Pairs cite entity IDs and book counts, carry a reason and a score, and are
review candidates in the sense of §3.21: similarity is never merging authority. Scoring
uses `SequenceMatcher.ratio()` over word-sorted and unspaced forms; `quick_ratio()` only
rules pairs out, because it ignores letter order. Names whose numbers or symbols differ
match only as `"contained"`. A tag is never paired with its own parent, and tags with the
same parent compare by their last part. Each name is compared with a limited number of others found through shared
rare fragments, so the cost grows with the number of names and a rare match can be missed.
The order is deterministic, and a shortened list carries its full total.

### 3.12 Full-text evidence (`fulltext.py`, cquarry ≥ 2.25)

`text_coverage()` and `search_text_evidence()` tie Calibre's extracted text to the files
on disk. Calibre's index records the SHA-1 and size of the file it extracted and the
SHA-1 of the text. A format is verified only when all three still agree and it is not
queued. "No matches" requires every scoped format to be verified. The existing
`search_book_text()` keeps its behavior. Full-text evidence reports a
linked index as `unreadable`, including a dangling link. An absent index is
reported as `missing`.

### 3.13 Metadata graph (`graph.py`, cquarry ≥ 2.25)

The graph projects existing link rows by ID. It never merges names, splits dotted tags,
or infers a relationship. Each step runs one query per field, applies the book scope and
the per-node limit in SQL, and records everything a limit left out.

### 3.14 Expected series (`expected_series.py`, cquarry ≥ 2.25)

The expected list, its source, and its date come from the caller. A shared edition
identifier or a full title with an author matches a book to an entry. A series number
never does. A completeness answer needs an exhaustive, dated list with known release
statuses and no ambiguous match. Otherwise the answer is unknown, with reasons.
Since 3.13.1 (#386) the inputs validate at the edges: `exhaustive` must be a real
boolean ("false" used to be truthy), a `Confirmation` refuses non-integer book ids
(`True` used to alias book 1), a `datetime` `as_of` normalizes to its date instead of
crashing on the freshness subtraction, and a non-date `as_of` is a `TypeError`.

### 3.15 Reading-state snapshots (`reading_state.py`, cquarry ≥ 3.1)

A snapshot covers one book format and is tied to the book UUID and the file's SHA-256.
The default answer is presence, counts, and coverage, with the counts identical in
summary and payload modes; anchors, rows, and users require `include_payload=True`. A
missing or unreadable source table is a coverage state of its own, never an empty
answer (#285), and an unreadable table makes the replacement impact `unknown`.
`diff_reading_state()` grades a caller-supplied old-to-new CFI map: any unmappable or
unassessed live anchor, last-read positions included, is `hold_required`. The verdict
never gates a write; existing format APIs are unchanged (#301).

### 3.16 Passage locators (`locators.py`, cquarry ≥ 3.1)

A locator binds one passage to one representation (book UUID, format, SHA-256) with a
typed anchor (EPUB CFI, EPUB text offset, PDF page, DjVu page) and at most one bounded
quote carrying its SHA-256 witness. Construction is total: malformed input raises.
Resolution is injected (`AnchorResolver`); cquarry checks identity, representation
bytes, extraction-index freshness, uniqueness, and the quote witness, and reports
`verified`/`stale`/`ambiguous`/`unresolved`/`unsupported`/`unknown` instead of guessing.
Printed page labels are recorded, never inferred; offset conventions are stated and
convertible, refusing offsets that land inside a surrogate pair (#306). A format
queued in `dirtied_formats` before its first extraction reports `dirty`, not
`absent`, and payload text that cannot be encoded as UTF-8 is a contract `ValueError`,
not a raw codec traceback (#385). Since 3.14.0 (#392) a quote can carry bounded
`before` and `after` context, left out of the serialized form when absent so that
existing digests stay the same. `to_readium_locator()` is an advisory projection.
PDF locators include a physical page fragment and position, with recorded coordinates
in the cquarry extension. Locator construction requires UTF-8 text. Snapshot
conversion validates the quote limit before traversing anchors. Verification reports
linked or otherwise unsafe format paths as unreadable.

### 3.17 Annotation observations (`observations.py`, cquarry ≥ 3.2)

The additive observation schema sits beside the Calibre-parity annotation reads, which
are unchanged. Identity is the native annotation id plus its scope (book UUID, format,
reader); the representation digest is recorded per observation but is not identity, so
an edition change is a reported digest change, not a different annotation. Text (excerpt
and authored note alike) appears only with `include_text=True`; the default
answer is metadata and locators. Comparison keys on identity, never on text: absence
from an incomplete snapshot is never deletion, and a locator change is a reanchor
candidate until a verified map proves otherwise (#310). Each set records its own
capture shape (`include_text`, `user_type`, `user`), so a user-filtered after set is
a partial view (out-of-filter absences are `removed_partial`, never deletions) and a
cleared last note between two text-capturing snapshots reports the honest
`note`/`excerpt` change, not a phantom capture-mode change (#385).

### 3.18 Safe evidence projection (`safe_export.py`, cquarry ≥ 3.2)

The separate, explicitly safe profile; the parity exports stay verbatim by design.
Markdown structure in quotes and notes is escaped (headings, fences, links,
wiki/transclusion shapes, control characters made visible), and every quote and note
keeps a SHA-256 witness so the literal bytes stay checkable. An annotation note
that cannot encode as UTF-8 raises a contract `ValueError`, both at text capture
and when rendering a caller-supplied observation (#582, 3.23.2). Stored note HTML is
rebuilt from a tag allowlist: event handlers, script/style content, remote resources,
and link targets never survive; `calres://` attachments inline only as bounded
`data:` URIs, and everything dropped is named in the export's coverage (#311). An enclosing
dropped tag closes its malformed nested contexts, and an unmatched closing
tag leaves the drop scope intact. Attachment coverage distinguishes a single
oversized inline image from exhaustion of the combined budget.

### 3.19 Crash-durable write recovery (`_write_recovery.py` + `recovery.py`, cquarry ≥ 3.3, every deferred write ≥ 3.5)

Every deferred file mutation records a fsynced intent in `<library>/.cquarry-journal/`
before any destructive step: transaction id, library UUID, exact old/new paths, and
SHA-256 digests or row-state manifests. Phase 1 (3.3.0) covered the two pre-commit
file changes: format swaps and `update_path()` repairs. Phase 2 (3.5.0) covers the
rest of the deferred surface under the same schema: OPF sidecar writes (old sidecar
backed up into the journal), untracked-format creation (created parent dirs recorded),
`add_book` staging (every staged file and digest recorded before bytes land), and the
whole post-commit queue: relayouts, cover writes and removals, format trash moves
and removals, trash restores, original-format saves/sweeps/restores, and whole-book
removals, whose producers append typed serializable records instead of closures, so
the journal can serialize them and recovery can replay them. Queue intents go durable
before the commit on every commit path, and the flush notes each install so recovery
replays only what a crash left undone. A rollback discards only the new
queue entries and their intent bindings, preserving earlier committed retry
work. A committed OPF intent converges after when its book row and target
are gone. Recovery removes recorded empty format-creation directories
from deepest to shallowest. Trash restoration refuses an entry when any
part of the tree cannot be inspected.

Recovery is explicit (`WritableCalibreDB.recovery_status()` / `recover_interrupted()`):
classification compares the record with the real files and the committed rows; the
rows each batch itself writes witness the commit window (`books.path` for repairs and
relayouts, `data` rows for format work, the `books` row for staging and removals, a
pre-update `books.last_modified` stamp for cover ops), so the window between the
commit and the durable marker cannot misclassify. Extra files copied by a book merge
have no row, so their record keeps the kept book's `last_modified` from before the merge
and as read at commit time; any other value holds (3.21.0). Converged-before transactions are
restored to their recorded prior state (a staged directory is removed only after every
recorded digest verifies; unrecorded or changed bytes hold instead of being deleted).
Converged-after queue journals replay their uninstalled ops forward through the same
typed records, idempotent the way a retried flush always was; a mid-relayout crash is
resumed (the recorded stem renames finish against the moved directory). Held records
are never touched. They cover external edits, unreadable or malformed journals,
foreign libraries, and the states no witness can decide: an OPF sidecar showing new
bytes without a committed marker, and any marker-absent cover journal, because a
multi-verb batch moves the stamps a lone-verb cover witness would read and replaying
from a misread deletes or places covers against rolled-back rows. The affected write
verbs refuse to run while an unresolved journal names their book
(`RecoveryPendingError`; a writer's own mid-batch records never block its own verbs).
Forged records and symlinked journal paths hold instead of steering recovery I/O
(#355). A multi-op journal always takes the strictest per-op verdict, and an
uncommitted same-size swap holds (3.6.0, #356).

Since 3.23.3 a path repair that only respells its folder (a backslash, or letter case on a
case-insensitive disk) converges by its path row (#586). Recovery holds a record whose
remaining work would move, delete, or overwrite files in a folder another book now uses
(#589). It keeps a trashed format until an identical file is back in the book folder. A
rolled-back batch also removes the cover bytes and OPF backup staged beside its record,
except an OPF backup whose sidecar could not be restored.
`acknowledge_held(tx_id)` is the one
sanctioned human escape, retiring the record's bytes on disk unchanged. Nothing runs
automatically on open, reads never require recovery, the recovery verbs refuse
inside `batch()` (3.6.0, #354), and the read-only
`cquarry.recovery.interrupted_transactions()` reports the same plan without a write
handle. Process-crash convergence is proven with real process death at every
checkpoint; power-loss convergence additionally depends on the filesystem honoring
fsyncs, which is documented, not claimed. There is no global-atomicity promise across
filesystems or attached databases (#303).

### 3.20 Preservation-event receipts (`preservation.py`, cquarry ≥ 3.4)

The evidence interchange contract: an explicitly located append-only JSONL ledger of
canonical receipts, never a database and never a Calibre table. Identity is UUIDs;
object identity is separate from the (relative, in-library) storage reference; facts
are separate from claims; corrections supersede, never rewrite. Construction is
total: unknown versions, bad digests, escaping paths, credential-shaped fields, and
unserializable payloads raise, and the store duplicates none of it silently:
duplicate ids, missing predecessors, and foreign events are refused on append and
import, imports execute nothing, torn appends are reported coverage, and chain
digests give tamper evidence only (never authorship). Recording receipts from the
write path is consumer work; the shipped synthetic vectors pin the schema (#304).

Verification: `PreservationStore.verify(*, library_uuid, db=None, fixity_mode="full")` makes the ledger auditable in one structured pass: code-keyed findings (`LEDGER-TORN`, `LEDGER-SCHEMA`, `LEDGER-DUPLICATE-EVENT`, `LEDGER-IDEMPOTENCY-REUSE`, `LEDGER-MISSING-PREDECESSOR`, `LEDGER-FORWARD-REF`, `LEDGER-PREDECESSOR-CYCLE`, `LEDGER-SUPERSEDE-SELF`, `LEDGER-SUPERSEDE-DANGLING`, `LEDGER-SUPERSEDE-DUPLICATE`, `FIXITY-UNSAFE-REF`, `FIXITY-MISSING`, `FIXITY-MISMATCH`, `FIXITY-SIZE-MISMATCH` (stat mode), `FIXITY-UNREADABLE`, with `LEDGER-FOREIGN` informational), never first-error, reusing the construction-time validation as the import-time gate. With a live handle given, byte fixity is checked read-only against each verified object's receipt digest through link-refusing containment (a symlinked ref reports `FIXITY-UNSAFE-REF` instead of being followed) and an unreadable object reports `FIXITY-UNREADABLE` instead of crashing. Live fixity consults the latest non-superseded verified receipt per object that records both a digest and a storage reference, so a replaced format or superseded correction no longer fails against history the disk can no longer carry, and the skipped count rides `fixity_objects_skipped`; `fixity_mode="stat"` (#393) verifies containment, presence, and recorded byte size via lstat alone and is recorded on the result. Receipt text must encode as UTF-8. Verification reports unencodable text as `LEDGER-SCHEMA` and excludes it from the rolling digest. Nothing in the ledger or database is modified, and `valid` means no defect-class findings. The graph pass mirrors what `append()` and `import_events()` refuse: forward references (`LEDGER-FORWARD-REF`) and double supersedes (`LEDGER-SUPERSEDE-DUPLICATE`) are defects, and the cycle walk follows every predecessor edge, not just the first (#379).

### 3.21 The bibliographic relationship catalogue (`relations.py` + `writerelations.py`, cquarry ≥ 3.10)

The opt-in identity layer (#388): a separately rooted SQLite sidecar
(`.calrelations/relations.db`), never a Calibre table and never a
metadata.db write. IFLA LRM-lite identities (work/expression/
manifestation/item, locally minted UUIDs) bind to Calibre books by
UUID; typed relationship edges (translation-of, edition-of, contains-
part, scan-of, restoration-of, and more) carry evidence, provenance,
uncertainty, and effective dates; candidates are UNREVIEWED pair
proposals whose confirmation or rejection is a human decision, and a
decided candidate never flips (corrections are new candidates). Exact-
byte aliases (two SHA-256-equal representations) are recorded apart
from semantic equivalence. The read side opens the sidecar strictly
read-only and treats a missing, linked, or foreign-schema sidecar as recorded
coverage (`RelationStore.available is False`), never an empty answer;
`dossier(book_uuid)` answers with bindings, one-hop edges, and touching
candidates plus coverage counts; `graph()` is a bounded deterministic
projection; `evidence_digest()` digests the claim content without wall-
clock fields. The write side (`writerelations.WritableRelationStore`) is
its own opt-in module: `initialize()` refuses foreign files, `batch()`
owns every transaction, and every verb validates vocabulary, UUID
identity, evidence serializability, and provenance strictly. The writer
refuses linked sidecar directories and database files, and claim text
must be UTF-8 encodable before writing. Similarity
is never merging authority; the catalogue never normalizes taxonomy and
never writes metadata.db. Surface wiring is consumer work.

### 3.22 Stable edition-bound citations (`citations.py`, cquarry ≥ 3.11)

The research-citation foundation (#392): `build_citation_record()`
normalizes one hydrated book row into a record whose key is
`cit-<uuid8>-<entity8>`: book UUID plus, when supplied, the #388
manifestation entity (numeric ids never appear; translations, scans and
omnibus constituents carry different keys by construction).
`to_csl_json()` emits the book-shaped CSL-JSON with absent facts as
ABSENT KEYS, `to_bibtex()` a conservative escaped `@book` projection,
and `citation_losses()` the explicit missing/uncertain list. Sentinels
(the literal "Unknown" author/publisher) export as missing, dates are
never fabricated, comments/abstracts are never copied, and no page
number is inferred from an EPUB position. The CLI's catalog-parity
bibtex output is a separate, untouched surface.

Since 3.13.6 (#411), publication dates from hydrated ISO date/timestamp
strings and datetime objects normalize to calendar dates; Calibre's
undefined dates (year <= 101) are missing. Bare text authors are one
name, binary author inputs refuse, boolean/non-finite series indices are
omitted with a loss, and malformed citation key components refuse.
BibTeX escapes each field in one pass without escaping its generated
TeX braces; CSL-JSON retains literal field values.

Since 3.14.0 (#420) the caller can pass an edition and OPF contributor
evidence. The MARC relators `trl`, `edt`, `ill`, and `nrt` map to
translators, editors, illustrators, and narrators. Any other role is
dropped with a loss, never guessed into author. CSL-JSON carries all four
roles, `edition`, and `citation-key`. BibTeX carries `editor`,
`translator`, `edition`, and unenclosed month macros. Since 3.14.2 (#463)
an absent title is omitted, and a BibTeX name component containing "and"
is braced so it cannot split into two names.

### 3.23 The version repository (`versionrepo.py`, cquarry ≥ 3.12)

The opt-in, separately rooted store for retained representations
(#389): immutable masters (as accepted or acquired, never a claim of
publisher authenticity), accepted reading copies, derived
alternatives, and held/rejected candidates. The root is explicitly
configured and never inside a Calibre library; objects are
content-addressed by their own SHA-256 and deduplicated by identical
bytes ONLY within one repository root, and only after the stored
bytes are re-read and verified; a manifest's word is never proof.
The live library file is never hardlinked; every acquisition copies
bytes, and objects land read-only. Versions are immutable manifests
(role moves append to an in-manifest `role_history`; `master` and
`rejected` are terminal), name their predecessor (never across
books), their library and book UUIDs as recorded provenance, and
optionally the #304 receipt digests that witnessed them. The read
side reports a missing or foreign root as recorded coverage
(`available is False`), never an empty answer; storage failure and
mid-copy source changes record NOTHING (no manifest, no partial
object), and an interrupted publish leaves an unreferenced object
that `verify()` reports as a prune candidate, not a defect.
`retention_plan()` is a DRY RUN ONLY: this release never deletes;
prune execution is separately authorized consumer work. Since 3.13.9
(#407) containment is enforced, not asserted: `fmt` and every
`storage_ref` are validated against the objects/ tree with links
refused (`OBJECT-UNSAFE-REF` is a verify() defect), the library
ancestor check resolves symlinks and walks every level, and a failed
multi-object restore leaves nothing behind. Since 3.14.0 `acquire()` reads the
source once, hashing it while it copies (#415), and each manifest has a
`<version_id>.json.sha256` digest sidecar written last (#419). Verification
checks digest sidecars for manifests in scope. A mismatch, unreadable
sidecar, or linked sidecar is a defect (`MANIFEST-DIGEST-MISMATCH`). An absent
sidecar is informational (`MANIFEST-DIGEST-MISSING`), because older
repositories have none. Acquisition refuses linked object directories
and restore refuses linked targets. `restore()` writes
digest-verified NEW files into an empty caller-named target and never
touches the library; a live representation switch is a separate gated
decision. The layout is deliberately minimal; an OCFL
1.1 adapter is an explicit future evaluation, not a silent format.

Since 3.24.0 (#595) one version can leave and enter a repository as a BagIt
bag (§3.25). `export_version_bag()` writes a version's verified objects and its
manifest to a new or empty directory, outside any Calibre library and the
repository. `VersionRepo.acquire_from_bag()` takes one payload file from a bag
that passes the full `verify_bag()` check. It compares the bytes it copied with
the bag's manifests, so a file that changes after the check is refused before
anything is recorded. The caller names the book and the role: nothing in the bag
decides them, because a bag proves its bytes, not where they came from.

### 3.24 EPUB CFI tools and KOReader matching (cquarry ≥ 3.15)

`cquarry.annotations` validates complete decoded [EPUB CFI 1.1 fragments](https://idpf.org/epub/linking/cfi/epub-cfi.html)
with `parse_cfi()` and retains each path and assertion verbatim. Its checks
cover step syntax, indirections, escaped assertions, side bias, offsets, and
range order. Parsing works on fragment text alone. Resolving referenced
positions and checking assertions against the EPUB require a reading system.
`build_cfi_range()` creates a range from two ordered point fragments by
factoring complete common steps with their assertions. A range may have an
empty start subpath and must omit side bias. `collapse_cfi()` returns either
full endpoint.

`cquarry.helpers.koreader_partial_md5()` produces the lookup key used by
KOReader's [`util.partialMD5`](https://github.com/koreader/koreader/blob/efe768eaee61c6028456fdb847ee21bf310528a9/frontend/util.lua#L1094-L1112).
It reads up to 1,024 bytes at offset zero and each of the offsets
`1024 × 4ⁱ`, for `i = 0…10`, stopping at EOF, and returns lowercase
hexadecimal. `CalibreDB.format_partial_md5()` uses the same routine after
the normal format lookup checks catalogued paths and file presence. The
fingerprint provides candidate matching evidence for KOReader records.
Continue using full-file SHA-256 for exact representation identity and fixity.

### 3.25 BagIt archives (`bagit.py`, cquarry ≥ 3.16)

`export_bag()` writes selected books as an [RFC 8493](https://www.rfc-editor.org/rfc/rfc8493)
BagIt 1.0 bag. It uses `plan_export()` from `export.py` for the payload, so the collision,
containment, and outside-the-library rules are the same, and it takes only a
new or empty destination. Digests are read back from the copies. `bagit.txt`
is written last, and a failed export removes what it wrote. Receipts are
included only on request, and only those for the exported books plus the
events they name.

`verify_bag()` needs no Calibre library, writes nothing, and never opens a
path written in a manifest: it scans the bag and looks names up in the scan.
Links and special files are findings and are never followed or read. A full
check hashes every listed file. A fast check compares names, sizes, and
counts only, so its result can be `ok` but never `valid`. It needs the optional
`Payload-Oxum`. An inventory check (≥ 3.23.0, issue #531) is the same without that
requirement, for bags made by other tools, and still reports a `Payload-Oxum` that
is wrong. The result names the check that ran. Names that differ
only in Unicode normalization match, unless more than one file fits.

`fetch.txt` is ignored, so nothing is ever downloaded, and tag files must be
UTF-8. Tag files are read strictly: only a 0.97 bag may pad its colons, but both
versions require a nonempty label and a colon on each non-continuation field.
The fast and inventory options must be booleans. An
`md5sum`-style `*` before a path counts as part of the name. The RFC requires
a percent sign in a path to be written as `%25`. `bagit-python` 1.9.0 does
not decode that, so it rejects a bag with `%` in a file name.

## 4. Field location table

Canonical locations, their datatypes, and recognized aliases. Custom columns are registered dynamically from the `custom_columns` table and use `#label` as their location token; series custom columns additionally register `#<label>_index` (cquarry ≥ 1.18), a float fed by the link table's `extra` column (a real column literally labeled `<x>_index` keeps the token).

| Canonical | Datatype | Aliases |
|-----------|----------|---------|
| `title` | text | |
| `title_sort` | text | |
| `author_sort` | text | |
| `series` | text | |
| `series_sort` | text | |
| `publisher` | text | |
| `comments` | text | `comment` |
| `uuid` | text | |
| `authors` | text_multi | `author` |
| `formats` | text_multi | `format` |
| `languages` | text_multi | `language`, `lang` |
| `tags` | hier | `tag` |
| `rating` | rating | |
| `series_index` | float | |
| `size` | float (bytes) | |
| `pages` | int | native `books_pages_link` first, `#pages` custom column fallback |
| `annotations` | text | concatenated `searchable_text`; `all` never sweeps it |
| `id` | int | |
| `pubdate` | date | |
| `timestamp` | date | `date` |
| `last_modified` | date | |
| `identifiers` | identifiers | `identifier`, `ids`, `isbn` |
| `cover` | bool | |

The special locations `vl:"Name"` and `search:"Name"` cross-reference virtual libraries and saved searches. `@Name` searches a user-defined tag-browser category (see §3.2). The `all` pseudo-location (used for bare terms) searches: `title`, `authors`, `author_sort`, `series`, `publisher`, `tags`, `comments`, `formats`, `languages` (canonicalized), plus every searchable custom column (text and supported composites match text, numeric columns join exact probes, and numeric, boolean and datetime columns join presence tests since 1.29.9, issue #34).

## 5. Documented deviations from Calibre

These are recorded differences, not bugs. Most are dependency- or GUI-bound, and some are correctness-bound (§2).

1. **Regex engine.** `~` uses stdlib `re`, not the third-party `regex` module. `VERSION1` mode and `\X` (extended grapheme cluster) are unavailable. For the query patterns users actually write, this is transparent.
2. **Accent/contains folding.** Uses `unicodedata.normalize("NFKD")` with combining-character stripping, not ICU collation. Punctuation-insensitivity (e.g. treating `'` and `'` as equivalent) is not reproduced.
3. **GPM templates.** `@...:` template expressions tokenize for parse parity but are not evaluated, and `template:` searches raise a clear `ParseException` (dated 2026-09-12; upstream evaluates them inside its GUI and raises `TemplatesNotAllowed` where disallowed). Both require Calibre's template engine, which §7 puts out of scope.
4. **GUI-state locations.** `marked`, `ondevice`, and `in_tag_browser` reflect state that only exists inside Calibre's own UI session; they are not implemented.
5. **Tag matching default.** `tags:Foo` uses anchored prefix matching (matches `Foo` and its subcategories, where the child boundary is the category's hierarchy separator: the default dot, or the category's `categories_hierarchy_separators` entry since 2.12.0, issue #147), not Calibre's raw substring matching (which would also match `BarFoo`). This is a deliberate project invariant, not a porting gap; it matches how every consumer in the ecosystem has always treated tags. Since 2.19.2 (issue #245) contains applies the clean-hierarchy rule the exact and rollup surfaces already used (issue #196): a value that is not a clean hierarchy under the separator is one opaque node, a child of nothing, so `tags:A` no longer answers for `A..B`, the last surface that did.
6. **`series_sort` format.** Computed as `"Series [index]"`; Calibre builds an equivalent sort string internally but does not expose its exact formatting contract.
7. **Date parsing and comparison leniency** (dated 2026-09-09). cquarry parses dates with `datetime.fromisoformat` and compares calendar dates at the query's stated precision; upstream parses with `dateutil` (more input shapes accepted) and compares datetime instants against local-time `now`, so `today`/`Ndaysago` boundaries can differ by hours around midnight when timestamps carry times. cquarry also accepts a few query shapes upstream rejects (e.g. `field:="Quoted Value"`). Dependency-bound (no `dateutil` in the stdlib) and result-compatible for the day-precision queries users actually write.

8. **Composite custom columns beyond the scoped template subset match nothing in search** (dated 2026-09-09; amended 2026-12-01, v1.32.0, issue #35). Since v1.32.0, composite custom columns register `#label` in `custom_locations()` (`DT_TEXT`, or `DT_TEXT_MULTI` when `is_multiple`) and evaluate their stored `display.composite_template` lazily per book through the scoped `cquarry.template` evaluator (`{field}`, `{field:format}`, `ifempty`/`strcat`/`list_union`/`switch`, with `#ref` resolution and a cycle guard), answering both `#label:query` and bare-term `all:` sweeps. Templates outside the §7 scoped commitment (`program:`, `python:`, nested/unbalanced braces) still degrade safely to empty rather than raising.
   Since v3.22.0 (#524), `{identifiers:select(key)}` returns only the value
   for that exact identifier key, or empty text if the key is absent.
   Unsupported calls in `{function(...)}` and `{field:function(...)}` forms
   render the whole template empty. Presence searches like `#lcc:true`
   therefore require a nonempty value for the selected identifier.
   A date field keeps one `name(...)` holding a `%` code, such as
   `year(%Y)`, as literal text. Since 3.23.4 (#581) a prefixed, nested, or
   chained call there is unsupported too, `%` or not.
9. **Boolean (tristate) fidelity.** (dated 2026-09-12) cquarry bool CUSTOM columns accept upstream's full yes/no/checked/unchecked/blank/empty vocabulary plus `_` variants, but treat the field as twostate; `cover` is NOT one of them (>= 1.26; upstream types cover as a numeric field with exactly true/false special-cased, so `cover:1` works and `cover:yes` raises. 1.18-1.25 wrongly ran cover through the full vocabulary): `None`/absent and `False` both match the whole false-side vocabulary. Upstream's `bools_are_tristate` pref splits them (`empty`/`blank`/`false` for None; `no`/`unchecked`, and, a genuine upstream quirk, `true` for False) and adds a translated yes/no vocabulary cquarry does not carry (English only). Same results for `true`/`false` queries; the tristate distinctions collapse.
10. **Lexer strictness.** (dated 2026-09-12; extended 2026-12-01, issue #30) upstream's scanner silently truncates unparsable tails (a stray `re.Scanner` artifact) and absorbs a quoted word only after a bare `location:` suffix; cquarry raises `ParseException` on unparsable tails and absorbs quoted queries after operator-suffixed locations too (`author:="Asimov"` works here, and mis-lexes upstream). Since the 2026-12-01 extension the attach covers every match-kind, relational, and count prefix (`~`, `^`, `\`, `=.`, `=..`, `>`, `<`, `>=`, `<=`, `!=`, `#=`-family) as well as `=` and `:`: `title:~"foo bar"`, `tags:=."Sci Fi"`, and `pubdate:>"2020-01-01"` are single tokens here, where upstream drops the operator entirely and runs a plain contains over the quoted words. The operator survives the attach (§5.16 records the result-set consequence for `=`; the other prefixes had NO result at all before the fix; the quoted words rode an implicit AND against `all:` and matched nothing). A quoted word after a NON-operator suffix (`title:a:b"c d"`) still splits into an implicit AND, exactly like upstream, and a space between the operator and the quote still splits (`tags:=foo "bar"`). cquarry is stricter and louder by design; queries that relied on upstream's silent truncation error here.
11. **Benign extensions.** (dated 2026-09-12, consolidated) small superset behaviors kept deliberately: the `lang` and `ids` location aliases, the bare `timestamp` token, case-insensitive virtual-library and saved-search name resolution, `search:=Name` prefix tolerance, and tolerance of corrupt/unknown `user_categories`/`grouped_search_terms` preference payloads (degraded to empty rather than raising). None change results for upstream-valid queries.
12. **Entity case-change residuals.** (dated 2026-09-12; reversed and narrowed 2026-10-11, issue #6) The 2026-09-12 text claimed upstream's write default also reuses a case-different entity row as-is (`allow_case_change=False`). That misread the layer: upstream's `get_db_id` takes the flag from `many_one`/`many_many`, whose callers (`Writer.set_books` db/write.py:558, `set_field` cache.py:1970, the path the GUI's metadata edits ride) default it to **True**, and `change_case` then rewrites the row's name and dirties every linked book. Only the retired legacy `db.py` API wrapped writes with False. Since 1.28 cquarry matches the True default: `set_authors`, `set_series`, `set_publisher`, `add_tag`, and the text-family Pattern-A custom-column writers re-case a NOCASE hit that differs only by case to the requested spelling, touch + queue every book linked to the row, and report the change (authors: compared and stored in the display form, the row's `sort` deliberately NOT rewritten (upstream's `change_case` writes only the name column; its asort_map recompute is session memory that reverts on reopen, so a hand-tuned sort survives the re-case and `set_author_sort_name` remains the re-keying verb), each linked book's `author_sort` updated only when it matched the string recomputed from the stored sorts modulo case (upstream's strcmp rule), paths re-laid; custom enumerations are excluded because upstream's enum writer hardcodes False; languages are excluded because upstream keys them exactly). What remains: cquarry does not reproduce upstream's `fix_case_duplicates` healing (a table already holding two rows that differ only by case is collapsed by upstream's next many-one/many-many write; cquarry's setters can no longer create such rows, but never collapse pre-existing ones; reach for `rename_entity`'s merge), and the rename/removal verbs (`rename_entity`, `remove_entity_everywhere`) keep the exact-spelling-first resolution of the 1.19 contract rather than the setters' NOCASE-first shape.
   A partial scoped rename in 2.0.0 raises `ValueError` when a case-only
   change would recase the shared source row. A whole-library rename can
   change that spelling. When a rename splits into several names (3.19.0),
   a later name that already exists keeps its stored spelling; Calibre
   re-cases it.

13. **`annotations:` matching** (dated 2026-09-09, updated 2026-12-12). A grammar query such as `annotations:notes` matches the concatenated annotation text. Use `search_annotations()` for FTS5 stemming and ranked annotation rows or `annotation_search_count()` for the count. The corresponding indexes are `annotations_fts` and `annotations_fts_stemmed`. From 3.13.4 (PR #396), genuinely absent required columns also degrade to empty results or zero; an invalid FTS query or a lock/I/O error propagates. A prepare-only EXPLAIN probe distinguishes absent SQL columns from identically worded FTS column failures. The opt-in writer can rebuild both with `reindex_annotations()`; since 2.17.0 (issue #160) its `book_ids` scopes the rebuild itself through the `*_docsize` shadows (library-wide when they are absent).
14. **Count-operator scope on custom columns** (dated 2026-10-02, from the search audit). Upstream gates the multi-valued count operator (`#>N`/`#<N`/`#=N`) on the field metadata's `is_multiple`, so it works on every multi-valued field, including multi-valued enumeration columns. cquarry gates it on its own multi-valued datatypes (text-multi, hierarchical tags, identifiers); an enum custom column registers as plain text even when `is_multiple`, so `#enumcol:#>2` matches as literal text here. Multi-valued enum columns are rare; recorded rather than silently widened.
15. **Relative-date vocabulary** (dated 2026-10-02, from the search audit; extended 2026-11-05, the 9.18 audit). Three vocabulary edges, mirrored: upstream accepts a negative count (`-3daysago` feeds `timedelta(-3)` and moves the boundary into the future; cquarry's `\d+` regex raises `ParseException`, the same rule the 9.18 `Nmonthsago`/`Nyearsago` words follow), cquarry accepts the singular `1dayago` spelling that upstream's `daysago`-only pattern rejects (upstream's 9.18 `monthsago`/`yearsago` are plural-only and cquarry mirrors them exactly, so no new singular edge), and upstream's translated date words (the `_()`-localized `today`/`daysago` vocabularies, extended in 9.18) have no equivalent here. English only, like the ICU declines in §5.2. Dependency- and translation-bound; none change day-precision English queries. Upstream's 9.18 date-precision fix (dotted and month-name spellings such as `15.01.2020` or `January 2020` used to compare by year only) stays outside this contract: cquarry's explicit-format parser rejects those spellings instead of parsing them (§5.7), so the mis-compare cannot occur here.
16. **`loc:="X"` exact-vs-contains** (dated 2026-10-02, from the search audit; the result-set side of §5.10). For a text location with no exact-match machinery, upstream drops a leading `=` from the query and runs a CONTAINS match; cquarry honors `=` as an exact match, so the same query can return different result sets on the two engines. §5.10 records the parse shape (upstream mis-lexes the quoted form); this records what the mis-lex does to results. The 2026-12-01 lexer extension (issue #30) widens the gap in the other direction: `~`/`^`/`=./`relational prefixes now produce operator-faithful results here where upstream drops them and contains-matches, so multi-word regex, accent, hierarchical-exact, and quoted relational queries diverge from upstream by being *more* correct, not less.
17. **Search-behavior preferences** (dated 2026-10-02, from the search audit; sibling of §5.4). Upstream's `case_sensitive`, `use_primary_find_in_search`, and `limit_search_columns[-to]` preferences rewire its search bar's matching; they are process-side GUI state (§5.4's class) that cquarry does not read, so its results always reflect upstream's defaults.
18. **Cover conversion** (dated 2026-11-01, issue #10). The cover FILE name matches upstream exactly (`COVER_FILE_NAME = 'cover.jpg'`; both `set_cover` and `add_book`'s seed always write it, and the reader resolves only it. 1.18-1.28.2 wrote PNG source as `cover.png` and fell back to it on read, files upstream Calibre never displays), but the BYTES differ on PNG source: upstream's default `set_cover` path re-encodes the image to JPEG through PIL/Qt (`save_cover_data_to`, quality 90, alpha blended onto white), while cquarry has no stdlib JPEG encoder and stores the sniff-validated PNG bytes verbatim inside `cover.jpg`, upstream's own `no_processing=True` shape (`backend.set_cover` writes raw bytes at the same path). Every upstream reader (PIL, Qt, the content server) decodes by content signature rather than extension, so the stored bytes display unchanged; only the byte-level content of the file differs from a GUI-set cover. JPEG source is byte-identical to upstream in both modes.

19. **Exact integer comparison** (dated 2026-12-01, issue #32). Upstream's `NumericSearch` multiplies the parsed query operand by the default `1.0` multiplier even on int columns (`cast(query) * mult`), so its integer queries compare through binary doubles and two adjacent SQLite ids above 2^53 round to the same match; it also casts the stored value with the query's cast (ints stay ints). cquarry keeps the unscaled integer path exact: on int locations (id, pages, int custom columns) with no `k`/`m`/`g` suffix, both the operand and the stored value compare as Python ints, so `id:=9007199254740993` selects exactly its book, and operands beyond any storable size compare as a defined no-match instead of erroring. A size suffix still scales through float exactly like upstream (and a suffix on a huge operand raises `ParseException`, upstream's bare-`except` shape). Ratings and float columns keep upstream's float comparison unchanged (ratings arrive at the engine as stars, the provider's halved form). Strictly more precise than upstream on values float can distinguish; no upstream-valid query changes result below 2^53.

20. **Rating probes compare stars exactly** (dated 2026-12-01, from the #34 review pass; the SINGLE-FIELD shape is pre-existing, the sweep joined it in 1.29.9). Upstream's rating matching floors and rounds the STORED 0-10 form: a whole-star query matches `stored // 2 == query` (so `rating:4` matches stored 8 AND 9, i.e. 4 and 4.5 stars) and an `allow_half_stars` column matches `round(stars * 2) == round(query * 2)` (so `rating:4.3` matches stored 4.5). cquarry compares the provider's STAR form as exact floats in both the single-field numeric path and the bare-term sweep (`rating:4` matches exactly 4.0 stars; `rating:4.3` matches nothing). Same results for whole-star columns holding whole-or-half stars written through the 0.5-step writers; the divergence is odd stored values (9 == 4.5 stars here, a 4-5 star match upstream) and decimal queries against half-star columns. Upstream's floor is an artifact of integer division over its stored-doubling; cquarry's star form makes the queries read literally. Record-only: consistency within cquarry (single-field and sweep agree) beats mimicking the floor.

21. **Corrupt-row answer drift in the 1.30.0 bulk disk predicates** (dated 2026-12-01, from the #31 review pass). Three corrupt-data corners answer differently after the #31 bulk rewrite, all in the direction of sanity; healthy libraries (upstream's UNIQUE(book, format) and NOT NULL-ish rows) never hit them. (a) A data row with an EMPTY format no longer flags its book as missing-format: the old per-format loop resolved `get_format_path(book, "")` to `"<stem>."` and reported it gone, while the bulk index skips falsy formats. (b) Duplicate same-format rows (hand-built tables only; upstream's UNIQUE(book, format) forbids them) are now ALL verified, so a missing second row's file reports the book, where the old `fetchone` verified only the first row. (c) A blank `data.name` no longer catalogues a literal `.epub` basename in `check_library_disk`'s extra-format scan, restoring `check_library_disk`'s own old falsy-name skip (its comprehension ignored blank names; the bulk index's dot-prefix basename filter mirrors that).

22. **Scoped series merges** (dated 2026-12-10, issue #48). Calibre's
    partial rename keeps native series indices unless an explicit index
    accompanies the new series name. cquarry appends the selected books
    after the existing maximum in the destination series.

23. **Catalogue-path guard semantics** (dated 2026-12-18, issue #143,
    mirroring upstream 9.21's 934dbc1af3). Catalogue values that would
    resolve outside the library folder (`books.path`, `data.format`,
    `data.name` from a damaged or hostile metadata.db) are guarded on
    every surface, with cquarry's own strictness split. Where values
    enter the shared cache, cquarry matches upstream's ignore semantics:
    `get_all_books()` and `get_book()` blank an unsafe `books.path` (the
    book reads as pathless, upstream's `PathTable` shape) and skip a
    `data.format` row that is not a single safe path component, so
    integrity, export, and copy consumers inherit clean values. The
    write-side registrars match upstream's raise: `add_format()` and
    `set_format()` refuse a format value or filename stem that is not a
    single safe path component (`ValueError`, upstream's `add_format`
    guard, plus cquarry's own `:` refusal that `_format_file_path`
    enforces on read). What stays deliberately stricter than upstream is
    the per-book read surface: `get_format_path()`, `get_formats()`, and
    the cover reads raise `ValueError` naming the invalid catalogue row
    for their own book, where upstream silently ignores such rows
    (blanking an unsafe `books.path`, skipping an unsafe `data.format`,
    substituting `book_<id>` for an unsafe `data.name`). A read of one
    book must not omit its data silently, and the bulk twins (`get_formats_bulk()`,
    `format_path_index()`, `backup_path_index()`) already carry the skip
    semantics for whole-library sweeps. The mirrored predicates live in
    `cquarry.helpers` as `is_safe_book_path()` / `is_safe_file_name()`
    (upstream's shapes verbatim); `safe_data_relpath()` stays the
    write-side data/-directory guard and is untouched.

24. **`title_sort()` quote corners** (dated 2026-12-20, issue #204;
    record-only, the behavior is deliberate and stays). A differential
    run against Calibre 9.21's own `title_sort()` (87 titles, default
    order plus seven languages) is identical on every well-formed title
    and differs only where a quote opens a title: upstream's output is
    malformed in every corner (it drops one quote of a pair, or appends
    a stray one), while cquarry keeps a wrapping quote pair in place,
    leaves an unbalanced opening quote alone, and under
    `per_language_title_sort_articles` still moves a quote-formed
    article (`'n` under `lang="nld"`) to the end
    (`"'n Boeke"` sorts as `"'n Boeke"`, not `"Boeke, 'n"`).
    Upstream's corners read as its own quote-handling bug, so recording
    this beats mimicking it; `tests/test_helpers.py` pins the corners.
25. **Merging books and their annotations** (dated 2027-01-01, issue
    #513). `merge_book_annotations()` reports annotations it cannot carry;
    Calibre drops them without a message. It does not copy last-read
    positions, which Calibre merges with the rest, because cquarry only
    reads positions. `merge_books()` refuses to remove a book when content
    would be lost, unless told to drop it. It copies extra files and
    annotations in every mode; Calibre skips both when the other books are
    kept, and skips extra files in a formats-only merge. Only the English
    "Unknown" counts as a missing title or author. Since 3.21.1 (issue
    #521), `merge_books()` and file-removing `remove_book()` calls refuse
    a folder that another book uses; Calibre has no such check. Since
    3.22.5 (issue #549) the verbs that replace or delete a format or
    cover refuse such a folder too, and so does saving or restoring an
    original. Since 3.23.3 (issues #587, #589) so do the data-file verbs,
    and work on a whole folder refuses one that contains another book's.
    Row-only repairs and adding a new format still work.

## 6. Downstream consumers

cquarry is the shared foundation. Changes to its behavior affect all of these.
The modules listed are the ones each consumer's own code imported on 2026-12-30.
Search the consumer before changing an API.

| Consumer | Modules used | Main uses |
|----------|--------------|-----------|
| **CalibreQuarry** (CLI/TUI) | `analytics`, `annotations`, `catalogue`, `config`, `db`, `export`, `fulltext`, `helpers`, `integrity`, `opf`, `preservation`, `recovery`, `relations`, `search`, `versionrepo`, `virtual_libraries`, `write`, `writenotes` | The full read surface and the guarded write verbs |
| **Hermitage** (GTK4 gallery) | `db`, `helpers`, `integrity`, `search` | Book rows, search, and the Insights views |
| **Carrel-calibre-web** (web reader) | `analytics`, `db`, `helpers`, `search` | Search, virtual libraries, shelves, and statistics |
| **bindery-cli** (EPUB repair) | `db`, `helpers`, `opf`, `preservation`, `recovery`, `write` | Book lookup, format registration, flag tags, repair receipts, and recovery checks |
| **cquarry-plugins** | `db`, `helpers`, `preservation`, `search`, `writenotes` | Read helpers, with other writes routed through CalibreQuarry's host |

## 7. Out of scope (non-goals)

- Writing to `metadata.db` from the read-only `CalibreDB` class. Ever.
- Running `calibredb` or shelling out to Calibre. **Amended 2026-12-18 (issue #157,
  Brandon's recorded design decision):** the blanket decline moves to a SCOPED
  commitment. `cquarry.writenotes` dispatches a shipped runner script through
  `calibre-debug -e` because the `notes_fts` tokenizer ships only inside Calibre's
  interpreter, so no stdlib writer can exist; everything else (running `calibredb`,
  shelling out to `ebook-meta` or the GUI binaries) stays out of scope, and the engine
  tier itself remains pure stdlib that never opens the sidecar for writing.
- Evaluating GPM templates or Calibre's template language. **Amended 2026-12-01 (issue
  #35, Brandon's recorded decision):** the blanket decline moves to a SCOPED commitment.
  `cquarry.template` evaluates the minimal read-only subset (`{field}`,
  `{field:format}`, `ifempty`, `strcat`, `list_union`, `switch`).
  Since v3.22.0 (#524), the subset includes `{identifiers:select(key)}`.
  Python expressions, other field functions, and nested-function forms
  remain outside the read-only evaluator's scope.
- Thread safety. `CalibreDB` is designed for single-threaded, short-lived use. Concurrent access from multiple threads is not supported and not tested.
- Async I/O. All database access is synchronous `sqlite3`.
