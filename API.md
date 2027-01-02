# cquarry API reference

The full per-method reference, including the complete
[search grammar](#search-grammar). The [README](README.md) has the quick-starts
and a short note on quoting and regex.

**Version:** 3.24.0

All book ID arguments on `CalibreDB` reject booleans, including IDs inside collections. `get_book()`, `book_to_opf()`, `get_book_dossier()`, and `composite_value()` accept numeric strings consistently on cold and warm handles.

## Public API

### `CalibreDB` (from `cquarry.db`)

The primary interface accepts a string or path-like path to `metadata.db`. It expands a leading tilde and resolves relative paths at open time.

```python
db = CalibreDB("/path/to/metadata.db")
```

Raises `FileNotFoundError` if the path does not exist. If the database is locked by Calibre, transparently snapshots it through sqlite3's backup API into a temp file and reads from the snapshot instead (since 1.23.0; immune to a mid-copy checkpoint, unlike a file copy of the database plus its `-wal`/`-shm`).

Supports the context manager protocol:

```python
with CalibreDB("/path/to/metadata.db") as db:
    ...  # db.close() called automatically on exit
```

#### Properties

- `CalibreDB.SNAPSHOT_LEASH` (`float`): Default maximum lock-escape wait in seconds (10.0).

- `db.db_path` (`str`): The normalized absolute path to `metadata.db`.
- `db.conn` (`sqlite3.Connection`): The active SQLite connection object.

#### Core queries

| Method | Returns | Description |
|--------|---------|-------------|
| `get_all_books()` | `list[dict[str, Any]]` | Every book in the library, pre-hydrated with `id`, `title`, `authors`, `author_sorts`, `author_links` (parallel arrays), `tags`, `series`, `rating`, `publisher`, `languages`, `formats`, `title_sort`, `author_sort`, `timestamp`, `pubdate`, `last_modified`, `has_cover`, `series_index`, `size`, `pages`, `uuid`, `identifiers`, and `path`. `authors`, `tags`, `languages`, and `formats` are exposed natively as `list[str]` arrays. Results are cached after the first call. Since 2.10.1 (issue #143) the cached values are guarded against library-folder escape: a `books.path` that would resolve outside the library is blanked (`""`, upstream's 9.21 table-load shape) and a `data.format` row that is not a single safe path component is skipped, so poisoned metadata.db rows never reach integrity, export, or copy consumers. |
| `schema_version()` | `int \| None` | Read SQLite's library schema version. Returns None if the library has no assigned version. |
| `get_book(book_id, include_comments=False)` | `dict[str, Any] \| None` | Fetch one hydrated record (same shape as a `get_all_books()` row, including `size`, `uuid`, and `identifiers`) without scanning the library. Since 2.10.1 (issue #143) an unsafe `path` reads as `""`, the same guard as `get_all_books()`. `include_comments=True` adds the raw stored HTML under `comments` via the lazy single-book read (since 1.29.3 it never triggers the bulk comments load the search sweep uses). Since 3.13.1 (issue #386) one id gate covers both paths: `bool` ids raise `TypeError` (`True` aliased book 1), digit strings coerce like the cold path's INTEGER affinity always did (a warm cache used to answer None for the same string), and a non-numeric string finds no row on either path. Since 3.8.0 (issue #365) a warm cache answers with zero SQLite queries and a two-level defensive copy (mutating a returned row's lists or dict payloads cannot reach the cache); the cold single-book path is unchanged. |
| `get_book_by_uuid(uuid)` | `dict[str, Any] \| None` | One hydrated book by its per-book uuid (since 1.24.0, the Calibre-Companion endpoint shape; upstream `lookup_by_uuid`): case-insensitive match, `None` on miss. Since 1.30.0 (issue #36) the lookup rides a lazy `{uuid.lower(): id}` map off the cached rows (Calibre's schema has no uuid index; the old per-call SQL scanned `books`). |
| `get_all_formats()` | `dict[int, list[str]]` | Copy of the cached per-book format map. Format codes are uppercase, and changing the returned map or lists leaves the cache intact. |
| `get_entity_book_ids(kind, name)` | `set[int]` | The id-set half of `get_entities` (since 1.24.0): books carrying one entity value, case-insensitive. Tags follow the engine's anchored rule (`Foo` includes `Foo.*`); kinds are authors/series/publishers/tags/languages (ratings have no name; a rating slice is `search("rating:...")`). Unknown names are an empty set. Author names resolve in either storage spelling since 1.29.3 (issue #23): the display comma form and Calibre's piped create shape both answer, while the hydrated rows stay raw. |
| `get_comments(book_id=None)` | `dict[int, str]` | Raw comments HTML keyed by book id. Pass `book_id` to scope the read, otherwise returns all catalogued comments. |
| `get_format_stats()` | `dict[str, dict[str, int]]` | Per-format aggregates: `{fmt: {"count": int, "bytes": int}}`. `count` is the number of books with the format, `bytes` is the total uncompressed size. |
| `field(book_id, location)` | `Any` | Return a book's value for a canonical location. Series custom columns expose their index as a float at `#<label>_index` (the link table's `extra`; the derived load is cached since 1.29.3, issue #20). The `comments` location bulk-loads its table once per connection since 1.29.3 (issue #21); one-book fetches use `get_book(include_comments=True)`/`get_comments()` instead. |
| `all_ids()` | `set[int]` | Return the full set of all book IDs in the library. |
| `vl_expression(name)` | `str \| None` | Case-insensitive lookup of a virtual library search expression. |
| `saved_search(name)` | `str \| None` | Case-insensitive lookup of a saved search expression. |
| `custom_locations()` | `dict[str, str]` | Return `{location_token: datatype}` for all user custom columns. |
| `grouped_search_terms()` | `dict[str, list[str]]` | Return grouped search terms *(optional hook)*. |
| `user_categories()` | `dict[str, list]` | Return user categories for `@Name` searches *(optional hook)*. |
| `search_books(query)` | `list[dict[str, Any]]` | Evaluate a search expression and return the hydrated matching books. |
| `facet_counts(query, *, locations=None)` | `dict[str, list[tuple[Any, int]]]` | Browse facets over a restricted search result (since 1.24.0): per-value counts of what the RESULT SET carries, not the library. Default facets: authors, tags, series, publisher, languages, formats, rating (stars); custom columns by `#label`. Count-descending then value-ascending; empty values produce no entry. |
| `facet_counts_for_ids(ids, locations=None)` | `dict[str, list[tuple[Any, int]]]` | The restriction plumbing `facet_counts()` composes with `search()` (since 1.24.0): the same counting over any caller-supplied id set (a virtual library, a shelf, Phase 18's restricted tag browser). `None` means the whole library; unknown locations raise `ValueError`. |
| `books_by_year(field="pubdate", ids=None)` | `dict[int, set[int]]` | Books bucketed by year over any date field (since 1.25.0, upstream `Cache.books_by_year`): builtin date locations (`pubdate`, `timestamp`, `last_modified`) plus date-typed custom columns by `#label`/bare label/display name; `ids` restricts the books counted. Books with no value, the `0101`/`0100` sentinels included, appear nowhere (hunting sentinels is `integrity.find_sentinel_pubdates`' job). |
| `books_by_month(field="pubdate", ids=None)` | `dict[tuple[int, int], set[int]]` | The same bucketing one level finer (since 1.25.0, upstream `Cache.books_by_month`): `(year, month)` tuple keys. |
| `get_next_series_num_for(series, field="series", current_indices=False)` | `float \| dict[int, float]` | The preference-aware next series number (since 1.25.0, upstream `Cache.get_next_series_num_for`): what Calibre's own "next in series" would assign. `field` is the builtin `series` or a series-typed custom column by `#label`/bare label/display name; the `series_index_auto_increment` behavior follows the library's `preferences` table with upstream's shipped default `"next"` (a number verbatim; `next`/`first_free`/`next_free`/`last_free` gap-filling; unknown values degrade to 1.0). Boundary: upstream reads the setting from its tweaks files, which metadata.db never carries, so a local tweaks.py override is invisible here. `current_indices=True` returns the members' `{book_id: index}` map instead. Unknown/non-series fields raise `ValueError`. |
| `get_format_path(book_id, fmt, verify=True)` | `str` | Absolute filesystem path for a book's format file, built from the original DB location. Raises `ValueError` for unknown book/format, `FileNotFoundError` when `verify` is set and the file is missing. Invalid catalogue paths raise `ValueError` even with verification disabled. |
| `has_format(book_id, fmt)` | `bool` | Check whether the book has the named catalogued format, case-insensitively. |
| `get_formats(book_id)` | `dict[str, dict[str, Any]]` | Per-format detail: `{fmt: {path, size_bytes, name}}` (path unverified; size from the catalogued uncompressed size). `{}` for unknown books. Invalid catalogue paths raise `ValueError`. Blank and trailing-dot format codes are skipped, as `get_book()` skips them. |
| `get_formats_bulk(book_ids=None)` | `dict[int, dict[str, dict[str, Any]]]` | Stored per-format rows for many books in one map (since 2.10.0, issue #139): the bulk shape of `get_formats()`, each per-book value what the per-book reader returns. `book_ids=None` means the whole library; a sequence scopes it; an empty sequence is `{}`. Books with no resolvable rows (formatless books, unknown IDs, empty format values, unresolvable catalogued paths) are absent. `size_bytes` is the STORED `uncompressed_size`, never the file's on-disk size (pair with `format_metadata()` for disk facts). One SQL read feeds every call shape, cached like `format_path_index()` (`refresh()` clears it); unresolvable catalogue rows are skipped as `format_path_index()` skips them (the one divergence from the per-book reader, which raises for its own book's invalid row), and the outer map is copied on return with inner per-book maps shared, as `get_all_books()` shares its rows. |
| `format_hash(book_id, fmt)` | `str` | The format file's SHA-256 hex digest (since 1.25.0, upstream `Cache.format_hash`): compare two digests to detect a file change. The FTS sidecar's `format_hash` is a SHA-1, so use `cquarry.fulltext.text_coverage()` to check extracted text. Rides `get_format_path`'s verified resolution, so its errors apply (`ValueError` unknown book/format, `FileNotFoundError` when the catalogued file is absent). |
| `format_partial_md5(book_id, fmt)` | `str` | A KOReader lookup fingerprint (since 3.15.0). Resolves the format through `get_format_path()` and follows its error contract for unknown, unsafe, linked, or missing formats. |
| `format_metadata(book_id, fmt)` | `dict[str, Any]` | `{"path", "size", "mtime"}` from the file on disk (since 1.25.0, upstream `Cache.format_metadata`): the verified path, the real byte count (which can drift from the catalogued `uncompressed_size` until Calibre rescans), and a timezone-aware UTC mtime. Unresolvable pairs raise, never an empty dict. |
| `get_cover_path(book_id, verify=True)` | `str \| None` | Resolved cover image path, always `cover.jpg` (since 1.28.3: `cover.jpg` ONLY, matching upstream's `COVER_FILE_NAME`; the pre-1.28.3 `cover.png` fallback is gone; upstream never displays a `cover.png`, issue #10, so a legacy png-only book resolves None, healable with one `set_cover` call) from the original DB location. With `verify` (default) returns None when no file exists on disk; with verification disabled, returns the `.jpg` path for a book with a valid directory even when the file is missing. Raises `ValueError` for unknown books. A pathless book returns `None` even with verification disabled. Invalid catalogue paths raise `ValueError`. |
| `get_cover_bytes(book_id)` | `bytes \| None` | The cover image's raw bytes (since 1.25.0, upstream `Cache.cover()`'s bytestring mode; what web frontends serve and thumbnailers consume): same `cover.jpg`-only resolution and unknown-book `ValueError` as `get_cover_path()`. `None` when no cover file exists on disk, catalogued flag or not. |
| `get_cover_last_modified(book_id)` | `datetime \| None` | The cover file's mtime as a timezone-aware UTC `datetime` (since 1.25.0, upstream `cover_last_modified`; the conditional-GET stamp a web frontend compares before re-serving bytes). `None` without a cover file; `ValueError` for unknown books. |
| `book_to_opf(book_id, *, cover_href="cover.jpg", include_annotations=False)` | `str` | Render current catalogued metadata as Calibre OPF 2.0, including per-author sorts, custom-column definitions and values, links, and user categories. Add annotation envelopes with `include_annotations=True`. |
| `read_backup(book_id)` | `bytes \| None` | Calibre's stored sidecar `metadata.opf` for the book (since 1.25.0, upstream `Cache.read_backup`): the backup Calibre's own thread writes after every metadata change, readable so a caller can diff Calibre's last write against the rows. Reads what Calibre wrote, never generates. `None` when the book has no directory or no backup file yet; `ValueError` for unknown books. |
| `backup_path_index(book_ids=None)` | `dict[int, str]` | Map book id to its stored sidecar `metadata.opf` path in one `books` query (since 2.13.0, issue #152): the bulk half of `read_backup()`, each path built exactly as the per-book reader builds it (library root at the original DB location, the same `_book_file` containment). Books whose catalogued path is empty or unresolvable or has no sidecar file yet are absent, never an error; unknown IDs are absent too, the bulk answer to the per-book reader's `None` (an unresolvable row is the `get_formats_bulk()` divergence, where the per-book reader raises for its own book's invalid row). Existence is stat-gated (`os.path.isfile`), so the mapped paths are exactly the ones `read_backup()` reads bytes from. `book_ids=None` means the whole library; a sequence scopes it; an empty sequence is `{}`. One SQL read feeds every call shape, cached like `format_path_index()` (`refresh()` clears it); callers stream the file reads themselves. |
| `list_data_files(book_id)` | `list[dict[str, Any]]` | Every regular file contained under the book's `data/` directory (since 1.25.0): `[{relpath, path, size, mtime}]`, skipping non-regular files and out-of-root/linked entries. Sorted by `relpath`; empty list without a `data/` directory; `ValueError` for unknown books. |
| `get_data_file(book_id, relpath)` | `bytes \| None` | One extra file's bytes (since 1.25.0), None when absent. Unsafe or linked paths raise `ValueError`. |
| `copy_data_file_to(book_id, relpath, dest, *, replace=False)` | `str \| int` | Stream one extra file from `data/` to a destination path (atomic replace; returns absolute path) or writable binary stream (returns bytes copied) without buffering the whole file in memory (since 2.3.0). Raises `FileNotFoundError` when absent, `FileExistsError` when target exists with `replace=False`, and `ValueError` for unsafe/linked paths. |
| `list_trash()` | `list[dict[str, Any]]` | Read-only inventory of `.caltrash` sorted newest-first (since 2.3.0; also available on `WritableCalibreDB`): `{category, book_id, mtime, files, title, author, formats, restorable}` per entry across `.caltrash/b` and `.caltrash/f`. |
| `get_library_uuid()` | `str \| None` | The library's identity UUID (`library_id` table); stable across moves/restores, unlike per-book uuids; the right cache key for per-library state. None on very old schemas. |
| `backup_to(dest, *, leash=CalibreDB.SNAPSHOT_LEASH)` | `str` | Copy `metadata.db` to `dest` as one consistent snapshot via sqlite3's backup API (immune to a mid-copy checkpoint, unlike a file copy of main+`-wal`+`-shm`). Creates or atomically replaces `dest` after a successful copy and returns its absolute path; an existing backup survives a failed copy. Refuses the source database and destinations with SQLite journal or WAL files. On a locked-DB snapshot connection, the snapshot is what gets copied. Accepts a string or an `os.PathLike[str]` destination. The keyword-only `leash` (issue #186) bounds the wait under a held write lock: the default is `CalibreDB.SNAPSHOT_LEASH`, a trip raises the same actionable `OperationalError` as the lock-escape snapshot, and `leash=None` passed explicitly restores the unbounded wait; since 3.13.1 (issue #386) a non-finite, negative, or boolean `leash` raises `ValueError` instead of silently disabling the deadline (a NaN deadline compared false forever). The method belongs to the read-only `CalibreDB`; the writer handle has none. Refuses directory destinations before starting the backup. |
| `external_changes_detected()` | `bool` | True when another connection has committed writes to this database file since this connection last looked (since 1.23.0, via `PRAGMA data_version`): the cheap staleness token for long-lived holders: poll it and call `refresh()` only on True. The baseline primes at open and at `refresh()` (2.18.0, issue #191), so the first external write in either window is reported. Stays True until `refresh()` re-primes the baseline; on a snapshot connection it can never answer True (the copy is isolated), which is that boundary's reminder to reopen. |
| `get_entities(kind)` | `list[dict[str, Any]]` | Entity rows for `authors` / `series` / `publishers` / `tags` / `languages` / `ratings`: `{id, name, sort, link, count}`, name-sorted (ratings carry the half-star integer as `name`). Raises `ValueError` for unknown kinds. |
| `get_hierarchy_separators()` / `hierarchy_separators()` | `dict[str, str]` | Hierarchical categories mapped to their level separator (since 2.12.0, issue #147; upstream 9.21's `cache.hierarchy_separators()` shape): only the categories in `categories_using_hierarchy` appear, separators filtered to the `HIERARCHY_SEPARATORS` vocabulary and defaulting to `.`. `hierarchy_separators()` is the MetadataProvider hook `SearchEngine` reads at construction (an explicit `SearchEngine(hierarchy_separators=...)` map overrides); the map drives the `=.x`/`=..x` exact forms, the anchored child rule, and `get_categories()`' hierarchy ordering. |
| `get_preference(key, default=None)` | `Any` | Typed read of any Calibre preference from the `preferences` table (JSON decoded where it parses). |
| `get_field_metadata()` | `dict[str, Any]` | The rich `field_metadata` preference: per-custom-column GUI metadata keyed by label. |
| `get_grouped_search_terms()` | `dict[str, list[str]]` | Grouped search terms driving `GroupName:query` expansion in the search engine. |
| `get_user_categories()` | `dict[str, list[dict[str, Any]]]` | User-defined tag-browser categories (name -> member descriptors). |
| `get_tag_browser_state()` | `dict[str, Any]` | `{"order": [...], "hidden": [...]}` from the `tag_browser_*` preferences; mirror Calibre's browse-sidebar layout. |
| `get_identifiers(book_id)` | `dict[str, str]` | All identifiers for a book (e.g. `isbn`, `amazon`, `lcc`), keyed by type. Empty on schemas predating the table. |
| `get_all_tags()` | `list[str]` | Every distinct tag name, sorted alphabetically. |
| `get_tag_counts()` | `list[tuple[str, int]]` | `(tag_name, book_count)` pairs, sorted by tag name. |
| `tag_rollup_ids(ids=None, sep=".")` | `dict[str, frozenset[int]]` | The id-set sibling of `helpers.tag_rollup` (since 1.25.0): `{tag_path: frozenset(book_ids)}` for every implied path node under the tags category's hierarchy separator, the engine's anchored-subtree rule, so a browser built on these sets answers `tags:` queries consistently; `len()` per set is where the counts-only rollup lands. `ids` restricts the books counted. `sep` (since 2.12.1, completing #147's rollup half) takes the category's configured separator; the default keeps the dot shape. Promoted from Carrel's private `_rollup`; that copy retired in the 2026-10-02 consumer wave (Carrel 0.6.43). |
| `get_size_stats()` | `dict[str, int]` | Byte sizes for `metadata.db` (`main`), `full-text-search.db` (`fts`), and `.calnotes/notes.db` (`notes`). An absent or unreadable file reports 0. |
| `is_fts_enabled()` | `bool` | Whether Calibre's FTS indexing is switched on for the library (since 1.25.0): the `fts_enabled` preference (upstream's default False). The in-process extraction-pool state is GUI/process state metadata.db cannot carry; the sidecar's presence is a separate question (the sidecar reads degrade to empty when the file is missing regardless of this flag). |
| `get_all_link_maps_for_book(book_id)` | `dict[str, dict[str, str]]` | All of one book's entity links in one map (since 1.25.0, upstream's name and shape): `{field: {value: link_url}}` over authors/publisher/series/tags plus every normalized custom column carrying a link for the book (keyed `#label`). Links are per-value since 1.29.3 (issue #22): each value maps to its own stored URL and unlinked values are omitted; the old path stamped one collapsed URL onto every value a multi-valued column holds. The `{book_id: url}` collapsed view that `custom_column_links()` used to provide was removed with the deprecated surfaces in 3.0.0 (#228); `get_all_link_maps_for_book()` is the one links read. Empty fields are omitted, so an unlinked book answers `{}`; unknown books answer `{}` too. |
| `precedent_tags(authors, limit=12)` | `list[str]` | Tag-by-precedent (1.22.0): distinct tag names across the named authors' books (NOCASE author match in either storage spelling since 1.29.3, issue #23: the display comma form or the piped create shape), capped at `limit`, sorted alphabetically for stability; `[]` for no authors or no matches. The curation prompt's suggestion source; promoted from CalibreQuarry's phase-3 prompt. |
| `get_all_series()` | `list[dict[str, Any]]` | Per-series rollups: `name`, `book_count`, `indices` (comma-separated), `max_index`, `titles` (comma-separated, sorted by index). |
| `get_custom_columns()` | `dict[str, dict[str, Any]]` | Metadata for all user-defined custom columns, keyed by display name (the historical key; since 1.9.0 column *lookup* that accepts `#label` or a bare label goes through `find_custom_column()` / `load_custom_column()`). Each value contains `id`, `label`, `name`, `datatype`, `is_multiple`, `editable`, `normalized`, `mark_for_delete` (since 2.3.0), and `display` (a decoded JSON config dict). The schema read is cached since 1.29.3 (one query per connection lifetime; `refresh()` clears it, issue #21). |
| `find_custom_column(key)` | `dict[str, Any] \| None` | One custom-columns record by `#label`, bare label, or display name. A leading `#` matches the label only (never ambiguous); otherwise an exact display-name match wins (the historical key) and a bare label is the graceful fallback; label matching is case-insensitive, mirroring the write module. Returns `None` when nothing matches. |
| `list_books(*, ids=None, sort="sort", descending=False, offset=0, limit=None)` | `list[dict[str, Any]]` | List cached rows with optional pagination and an ID filter. Sort keys cover all builtin fields (`sort`/`title_sort`, `title`, `authors`/`author_sort`, `publisher`, `tags`, `timestamp`, `pubdate`, `last_modified`, `rating`, `series`, `series_index`, `size`, `pages`, `formats`, `languages`, `uuid`, `cover`, `comments`, `identifiers`, `id`) plus custom `#label` and `#<series>_index` columns (since 2.3.0). Sorting by `series` or a custom series column automatically inserts `series_index` or `#<series>_index` in the same direction unless already specified. Prefix a key with `-` for descending or `+` for ascending; unprefixed keys inherit `descending`. Missing values and undefined publication dates sort last. `sort="ids"` requires `ids` and stands alone without a direction prefix. Pagination applies after sorting. Unknown keys and negative offsets or limits raise `ValueError`. Since 3.13.1 (issue #386) boolean ids raise `TypeError` (`True` aliased book 1); any iterable of ids works (materialized once). |
| `load_custom_column(col_name)` | `dict[int, Any]` | Values for one custom column, addressed by `#label`, bare label, or display name (since 1.9.0; resolution via `find_custom_column()`), returned as `{book_id: value}`. Normalized columns (text, enumeration, series, rating) are read via their link table; direct columns (int, float, bool, datetime, comments) are read from the value table. Multi-valued columns return a native `list[str]` (since 1.16.0; the old comma-joined string made stored values like `Doe, John` round-trip as phantom values; do not `.split(",")` these, same rule as book rows); rating-typed columns surface the same 0-5 star scale as the builtin rating (Calibre's stored 0-10 converted), so `field(book, "#myrat")` and `field(book, "rating")` compare alike. Raises `ValueError` if the column does not exist. |
| `get_virtual_libraries()` | `dict[str, str]` | Virtual library names mapped to their Calibre search expressions, read from the `preferences` table. Cached after the first call. A corrupt or non-dict stored payload degrades to `{}` (since 1.16.0; it used to crash every read touching virtual libraries). |
| `get_saved_searches()` | `dict[str, str]` | Saved-search names mapped to their expressions (the source for `search:"Name"` interpolation). |
| `get_vl_ui_state()` | `dict[str, Any]` | Calibre's sidebar layout state: `{"hidden": [names], "order": {...}}` decoded from `virt_libs_hidden` / `virt_libs_order`. |
| `ordered_virtual_library_names(*, include_hidden=False)` | `list[str]` | Virtual library names in Calibre's own sidebar order (since 1.25.0): stored tab position first, unknown names alphabetical, unparseable positions ranking with the unknowns rather than crashing the sort. GUI-hidden libraries dropped unless `include_hidden`. The promoted helper; Carrel and Hermitage carried near-identical private copies. |
| `list_virtual_libraries_with_counts(*, include_hidden=True)` | `dict[str, tuple[str, int \| None]]` | Return `{name: (expression, count_or_None)}` in sidebar order (since 2.2.0). Broken or cyclic expressions yield `count=None` without aborting other virtual libraries. |
| `virtual_libraries_for_books(book_ids=None)` | `dict[int, tuple[str, ...]]` | The inverse virtual-library map (since 1.25.0, upstream `Cache.virtual_libraries_for_books`): every requested book id -> the sorted names of the wings containing it; `None` means every book, and ids absent from the library come back as empty tuples like members of no wing. Wings resolve through the same engine path `resolve_vl()` uses, so the answers always match `resolve_vl()`; a wing whose expression fails to evaluate is skipped with a stderr warning rather than failing the map (upstream splices an error string into the name tuple there, which would pollute set algebra on the values). |
| `user_categories_for_books(book_ids=None)` | `dict[int, dict[str, list[list[str]]]]` | Map each book ID to its matching user-category members as stored `[value, location]` pairs. Built-in and custom locations, including supported composite columns, use the search engine's exact match rules, including case and accent folding and location aliases. Unknown and invalid member lookups contribute no matches. `None` means every book. |
| `count_books()` | `int` | Total book count. Uses the cache if available; otherwise issues a `SELECT COUNT(*)`. |

#### Annotations, progress & plugin data

| Method | Returns | Description |
|--------|---------|-------------|
| `get_annotations(book_id=None, *, sort_by_cfi=False, book_ids=None)` | `list[dict[str, Any]]` | E-reader highlights, bookmarks, and notes from the `annotations` table; `annot_data` is decoded JSON when possible. Since 3.13.9 (issue #413) `bool` `book_id`/`book_ids` entries raise `TypeError` (`True` aliased book 1). Pass `sort_by_cfi=True` (since 1.32.0, issue #35) to order each book's annotations in EPUB CFI reading order instead of timestamp order. In `searchable_text`, an annotation's notes follow its highlighted text joined by `\n\x1f\n` (LF, ASCII unit separator, LF). |
| `export_annotations_markdown(book_id=None, *, book_ids=None, as_markdown=True, link_prefix=None, include_removed=False, user_type=None, user=None)` | `str` | Render a book's highlights and bookmarks as chapter-grouped Markdown or plain text in EPUB CFI reading order (since 1.32.0, issue #35; upstream `ChapterGroup`). Excludes removed tombstones by default. Since 3.13.9 (issue #413) `bool` `book_id`/`book_ids` entries raise `TypeError`. |
| `export_annotations_collection(*, book_ids=None, user_type=None, user=None, annotation_type=None)` | `dict` | Export active highlights and bookmarks as Calibre v1 collection JSON data. Export one source book and user at a time for reimport. |
| `get_annotations_decoded(book_id=None)` | `list[dict[str, Any]]` | The renderer-facing annotation view (since 1.23.0): one dict per annotation with `book`, `format`, `kind` (the raw `annot_type`), `annot_id`, `timestamp`, and the decoded payload's `text` (the highlighted passage, read from Calibre's real `highlighted_text` JSON key since 1.29.9 (issue #34); the old bare `text` probe read None on every real highlight), `notes`, and `title` (bookmarks), each None when the payload lacks it. The same content `get_annotations()` returns without every consumer re-learning `annot_data`'s shape. |
| `get_annotations_filtered(*, book_id=None, book_ids=None, user_type=None, user=None, kind=None, annotation_type=None, style=None, include_removed=False, ignore_removed=None, limit=None)` | `list[dict[str, Any]]` | The annotation conveniences in one read (since 1.25.0, upstream `Cache.all_annotations`): `get_annotations_decoded()`'s rows plus `user_type`/`user`/`removed`, filtered by device account (`user_type`/`user`), annotation `kind`, and highlight `style` (upstream's exact-dict match: every key/value given must equal the stored style). Removed annotations are Calibre's tombstones (the payload rewritten to a `removed: True` skeleton); hidden unless `include_removed`, upstream's `ignore_removed` inverted to the renderer-facing default. `limit` applies after filtering, over `get_annotations()`' ordering. |
| `get_annotation_users()` | `list[tuple[str, str]]` | Every `(user_type, user)` account holding annotations (since 1.25.0, upstream `all_annotation_users`): the "whose highlights" picker's options. |
| `get_annotation_types()` | `list[str]` | Every annotation type present (since 1.25.0, upstream `all_annotation_types`): `highlight`, `bookmark`, ... sorted. |
| `get_annotation_styles()` | `list[dict[str, Any]]` | The distinct highlight styles the library actually holds (since 1.25.0, the DB half of upstream `all_annotation_styles`): `{"kind", "which"}` dicts from the stored payloads, sorted, deduped, with each style's arbitrary scalar fields (`light`/`dark`/`background-color`) preserved on builtin entries too. Since 1.29.9 (issue #34) custom highlight styles fold in keyed `kind: "custom"` (upstream's `friendly_name`-or-`which` keying), and removed tombstones are excluded like upstream's `$.removed IS NULL` filter. Upstream also lists its viewer's builtin catalog, which is GUI constants, not data; styles nobody used appear in Calibre's picker and not here. |
| `search_annotations(query, *, book_id=None, stemmed=True, limit=None, book_ids=None, user_type=None, user=None, annotation_type=None, ignore_removed=True, include_snippets=False, highlight_start="", highlight_end="", snippet_size=32)` | `list[dict[str, Any]]` | Run an FTS5 MATCH query and return annotation rows by rank. The `annot_data` field carries raw JSON text. Set `stemmed=False` for the plain index. Empty results when required index tables or annotation columns are absent or the query is blank; malformed FTS syntax, locks, and I/O errors propagate. Since 3.23.4 (issue #593) a negative `limit` raises `ValueError` and a boolean or non-integer one raises `TypeError`, even for a blank query. |
| `annotation_search_count(query, *, book_id=None, stemmed=True, book_ids=None, user_type=None, user=None, annotation_type=None, ignore_removed=True)` | `int` | Count the results from the same FTS5 query without reading the rows. Since 2.18.0 (issue #212) the scope keywords mirror the row search's and share its filter construction, so a scoped count and a scoped row search answer the same request. Since 3.13.4, genuinely absent schema returns zero; malformed FTS syntax, locks, and I/O errors propagate. |
| `get_entity_notes(item=None, colname=None)` | `list[dict[str, Any]]` | Read entity notes from `.calnotes/notes.db` (`doc` stores HTML). Both filters are optional and independent. Rows contain `item`, `colname`, `doc`, `ctime`, and `mtime`, ordered by item then column. Since 3.13.9 (issue #413) a boolean `item` raises `TypeError` (`True` aliased item 1). Returns an empty list if the notes table is absent. |
| `get_entity_note_resources(item, colname)` | `list[dict[str, str \| None]]` | List attachments linked to one entity note. Each row contains `hash`, `name`, and `path` (None if the file is missing). Since 3.13.9 (issue #413) a boolean `item` raises `TypeError`. An absent notes or resource table returns an empty list. |
| `get_note_resource_path(resource_hash)` | `str \| None` | Resolve an `algorithm:digest` hash or `calres://algorithm/digest` URI to an attached file, including Calibre's optional placement UUID. Raises `ValueError` for malformed identifiers or linked paths. Returns None if the file is absent. |
| `field_supports_notes(field=None)` | `bool \| frozenset[str]` | Check whether a field supports entity notes, or return the full supported set (`authors`, `series`, `publisher`, `tags`, and normalized `text`/`series`/`enumeration` custom columns; since 2.3.0). |
| `list_entity_notes(colname=None)` | `list[dict[str, Any]]` | List entity notes with resolved display names (`[{"colname", "item", "name", "ctime", "mtime"}]`), sorted by `(colname, name)` (since 2.3.0). |
| `items_with_notes_in_book(book_id)` | `dict[str, list[tuple[int, str]]]` | Return `{colname: [(item_id, name), ...]}` for every entity linked to `book_id` that carries a note (since 2.3.0). Since 3.13.1 (issue #386) a boolean `book_id` raises `TypeError`. |
| `export_note_html(colname, item_id)` / `export_note_text(colname, item_id)` | `str \| None` | Export one entity note's HTML with `calres://` resources embedded as `data:<mime>;base64,...` and `data-filename`, or as stripped plain text (since 2.3.0). Rejects malformed or out-of-root resource hashes with `ValueError`; since 3.13.9 (issue #413) a boolean `item_id` raises `TypeError`. |
| `search_notes_text(query, *, colname=None, snippets=False, match_start="", match_end="", snippet_size=32)` | `list[dict[str, Any]]` | Case- and accent-folded full-text search over `.calnotes/notes.db`, returning `[{"colname", "item", "name", "snippet"}]` (since 2.3.0). Empty queries raise `ValueError`. |
| `get_last_read_positions(book_id=None, *, fmt=None, user=None, order_by=None, limit=None)` | `list[dict[str, Any]]` | Per-device reading progress (`device`, `cfi`, `pos_frac` 0.0–1.0, `epoch`). The 1.25.0 filters mirror upstream's: `fmt` (case-insensitive) and `user` narrow the rows, `order_by` accepts `"pos_frac"` or `"epoch"` (descending: most-progressed / most-recent first), `limit` caps the count: the "where was I in THIS book" read. Defaults unchanged (`ORDER BY book, device`). Since 3.13.9 (issue #413) a boolean `book_id` raises `TypeError`. Since 3.23.4 (issue #593) any other `order_by` and a negative `limit` raise `ValueError`, and a boolean or non-integer `limit` raises `TypeError`. |
| `get_plugin_data_for_book(book_id)` | `dict[str, Any]` | Read the book's plugin data as a map of plugin names to decoded JSON payloads. Skips unreadable entries. |
| `get_plugin_data(book_id=None, name=None)` | `list[dict[str, Any]]` | Third-party payloads from `books_plugin_data` (Goodreads IDs, word counts, ...). |
| `get_book_storage(book_id, fmt, *, user_type="local", user="viewer")` | `dict \| None` | The read half of the viewers' per-book localStorage (since 1.26.0, upstream `Cache.book_storage_for_book`; the write half is `WritableCalibreDB.set_book_storage`): `{'timestamp', 'data'}` reassembled from the row's columns like upstream, or None when absent, the schema predates the table, or the stored payload fails upstream's str->str validation. |
| `get_conversion_profiles(book_id=None)` | `list[dict[str, Any]]` | Books with manual conversion overrides; the pickled recipe blob stays raw bytes (`data_size` gives its length). |
| `get_dirtied_books()` | `list[int]` | Book ids queued for OPF resync in `metadata_dirtied`; i.e. what Calibre will regenerate/push at its next startup. Sorted, deduplicated; read-only (clearing the queue remains Calibre's job). |
| `get_annotations_dirtied_books()` | `list[int]` | The annotations sibling queue (`annotations_dirtied`): ids whose highlights/bookmarks Calibre will push to devices. Same read-only contract. |
| `get_dirtied_formats()` | `list[tuple[int, str]]` | The FTS sidecar's extraction queue (since 1.24.0): `(book_id, format)` pairs awaiting (re-)extraction and a pages rescan, sorted, formats uppercase. Read-only observation; empty when the sidecar is absent or predates the table. |
| `get_feeds()` | `list[dict[str, Any]]` | Registered news-download recipes from the `feeds` table: `[{id, title, script}]`. |
| `metadata_db_prefs_backup()` | `dict[str, Any] \| None` | Read the sidecar preferences JSON object and restore Calibre's tagged values. Returns None when no usable preferences object exists. |
| `tags_older_than(tag, days, now=None)` | `set[int]` | Return books with the tag whose added date is older than the requested interval. `now` is an optional Unix timestamp for the comparison. Naive stored timestamps are UTC. Since 3.13.1 (issue #386) the `0101-01-01`/`0100-01-01` sentinel timestamps are skipped like every other date consumer. |
| `find_identical_books(title, authors, *, language=None, fuzzy_title=True)` | `set[int]` | Find books with the normalized title and every specified author. Fuzzy titles ignore leading English articles. Optional language matches a stored code. Requires at least one author. |
| `get_page_metadata(book_id=None)` | `dict[int, dict[str, Any]]` | The full `books_pages_link` row per book: `{book: {pages, algorithm, format, format_size, timestamp, needs_scan}}`, provenance for the displayed count; `needs_scan=True` means Calibre has queued a recount. `{}` on schemas predating the native table. |
| `get_book_text(book_id, fmt)` | `dict[str, Any] \| None` | One format's extracted plain text from the `full-text-search.db` sidecar: the full `books_text` row (`searchable_text`, `format_hash`, `err_msg`, ...). `fmt` is case-insensitive; None when the sidecar is absent or the pair has no row. The FTS5 index tables are never touched (Calibre-only custom tokenizer). A locked sidecar's snapshot copy rides the reader's GC ownership and the refresh/close cleanup like the main snapshot (2.19.0, issue #221). |
| `get_text_extractions(book_id=None)` | `list[dict[str, Any]]` | Bulk extraction-status rows WITHOUT the texts (`searchable_text` omitted; it can be megabytes per format): `err_msg` audit and format-hash change detection. `[]` when the sidecar is absent. |
| `fts_indexing_progress()` | `tuple[int, int]` | Read the sidecar's pending-format count and the catalogue's format count. Returns `(0, 0)` when the indexing sidecar is unavailable. |
| `search_book_text(query, *, fmt=None, ids=None, snippets=False, match_start="", match_end="", snippet_size=64)` | `dict` | Search extracted text with case- and accent-folded substring matching. The default maps book IDs to sets of matching formats. With snippets, each format maps to an excerpt with optional match markers. A query that folds to empty text raises `ValueError`. |
| `get_tag_browser_counts()` | `dict[str, list[dict[str, Any]]]` | Calibre's own browse-sidebar rollups from the `tag_browser_*` views: `{category: [{id, name, count, avg_rating, sort}]}`, custom columns rekeyed to `#label`. The `filtered_*` variants (GUI-state `books_list_filter()`) are skipped. Known upstream quirk (verified live): the ratings view's `avg_rating` is an uncorrelated cross join (every row carries the same value), so it is an artifact, not a per-row mean. |
| `get_categories(book_ids=None, sort="name", *, include_composites=False)` | `dict[str, list[dict[str, Any]]]` | The restricted tag browser (since 1.25.0, upstream `get_categories`, portable subset): `{category: [node, ...]}` over the builtin browse fields, the `identifiers` category (one node per identifier key, since 1.26.0), NORMALIZED custom columns keyed `#label`, and (when `include_composites=True`, since 2.3.0) scoped `display.make_category` composite columns. Each node carries `{id, name, sort, count, avg_rating, id_set, search_expression}`. `sort` accepts `"name"` (honoring `categories_using_hierarchy` and `categories_hierarchy_separators` since 2.3.0), `"popularity"`, or `"rating"`. Text-bucketed nodes carry an empty `search_expression` when no supported syntax can reproduce exactly their books (2.19.0, issue #227): names starting with the hierarchy operator dots, and names sharing an accent/case fold with a different stored spelling of the same category. Author names that differ only in padding around a comma share one exact query, so those nodes are empty too. Identifier nodes apply the same honesty to their keypair form since 2.19.2 (issue #246): empty keys, and keys holding whitespace, quotes, backslashes, parentheses, colons, a leading dot, or a fold shared with another identifier key carry the empty expression instead of one that raises or answers over-broad. |
| `composite_value(book_id, template, *, custom=None)` | `str` | Boolean book IDs raise `TypeError` even on cache hits. Evaluate a minimal read-only composite/template expression via `cquarry.template.evaluate_template` (since 1.31.0; since 1.32.0 auto-resolves `#label` custom-column references when `custom` is omitted, and composite columns with stored templates answer `#label:query` and bare-term `all:` searches directly). |

All of these degrade to `[]`/`{}` on databases whose schema predates the tables; the FTS sidecar reads likewise when `full-text-search.db` is absent.

#### Search and virtual library resolution

| Method | Returns | Description |
|--------|---------|-------------|
| `compile_search(query, *, safe_regex=False)` | `CompiledQuery` | Parse and validate the search without hydrating books. `safe_regex=True` screens unbounded nested repetition and alternation, including regex operands in stored references. See `CompiledQuery` for the result and operators. |
| `search(query, *, candidates=None, safe_regex=False)` | `set[int]` | Parse and evaluate a Calibre search expression, returning matching book IDs (optionally restricted to `candidates` since 2.2.0). Since 2.17.2 (issue #169) `safe_regex=True` refuses `~` regex operands (quoted or bare) carrying a variable-width quantifier (`*`, `+`, `?`, `{m,}`, `{m,n}`) inside an unbounded one (`(a+)+` and `(a?a?)+` shapes) with `ParseException`; fixed counts such as `(\d{4})+` pass: the match holds the GIL, so no timeout is possible. Since 2.19.2 the scanner's alternation/class/comment refinements (issue #249) and stored-body screening (issue #235: the regex operands of an expanded `search:`/`vl:` body pass through the same screen, so a catastrophic regex planted in a saved search or virtual library is refused from a screened entry point, while quoted literals that merely look like patterns still evaluate) apply here too; the default keeps exact parity with Calibre's own unguarded regex, including the `@category:` token's upstream whitespace-span lexer shape (verified upstream parity, see the programmer contracts). An empty query returns all IDs (or all valid IDs in `candidates`). Raises `ParseException` for unknown virtual libraries or saved searches, for a `vl:` whose stored expression is EMPTY (upstream's falsy probe), and for a `search:` whose stored expression is empty/whitespace (upstream's empty `_parse`); a `vl:` whose stored expression is whitespace-only matches everything (1.29.6, upstream drops the blank restriction; issue #30). Quoted operands bind to match-kind and relational prefixes since 1.29.6 (issue #30), and integer locations compare exactly since 1.29.6 (issue #32, spec §5.19). Validation covers every operand before any candidate filtering. |
| `resolve_vl(vl_name)` | `set[int]` | Resolve a virtual library by name to its set of book IDs. Case-insensitive, with surrounding padding and quotes stripped (since 1.16.0, matching the `vl_expression()` lookup); raises `ValueError` if the name is not found. |
| `resolve_saved_search(name)` | `set[int]` | Resolve a saved-search name to its set of book IDs. Case-insensitive, with surrounding padding and quotes stripped (since 1.16.0, matching the `saved_search()` lookup); raises `ValueError` if the name is not found. |

#### Lifecycle

| Method | Description |
|--------|-------------|
| `close()` | Close the database connection and remove any temporary snapshot files. |
| `refresh()` | Drop every cache, close sidecar connections and discard their snapshots, and reset the external data-version baseline so subsequent reads re-query the database; the coherence boundary for long-lived holders after an external write (since 1.16.0). One boundary: when the connection rides a locked-database snapshot copy, the snapshot is NOT retaken; the next read still answers from the copy taken at open time; reopen the `CalibreDB` for truly current data in that situation. |
| `__enter__()` / `__exit__(*exc)` | Context manager support. Calls `close()` on exit. |

#### Composed reads

| Method | Returns | Description |
|--------|---------|-------------|
| `get_book_dossier(book_id, *, include_comments=False, include_link_maps=False, include_user_categories=False)` | `dict[str, Any] \| None` | The composed deep fetch detail views hand-assembled before this existed: `book` (standard row), `cover_path`, `formats`, `custom_columns` keyed `#label` as `{name, datatype, value}`, `annotations`, `reading_positions`, `plugin_data`, `conversion_overrides`, plus optional `comments` (`{html, plain}`), `link_maps`, and `user_categories` (since 2.3.0). `None` for unknown books. |
| `format_path_index()` | `dict[str, int]` | Every catalogued format file path → book id, one `data ⋈ books` query, paths built exactly as `get_format_path()` builds them, `normcase(normpath())` keys, cached. Invalid catalogue paths are skipped. |
| `find_book_by_path(path)` | `int \| None` | Reverse the index: the book owning this file, tolerant of relative spellings and redundant separators. `None` when nothing catalogued resolves there. |
| `find_candidate_duplicates(title, authors, isbn=None)` | `list[dict[str, Any]]` | Library-side duplicate screening for the creation path (since 1.17.0): ISBN rule first (separator/case-insensitive match on the book's `isbn` identifier), then title+author (normalized title: folded, subtitle and leading article scrubbed, plus folded first author, both exact; since 1.29.3 both author sides are unpiped, so a comma-spelling probe matches Calibre's piped-stored rows, issue #23). Returns `{"id", "matched_by": "isbn" \| "title_author"}` per match, id-sorted; a book matching both reports `isbn`. Pure over the cached rows. |
| `export_rows(*, ids=None, include_custom=True, include_comments=False, include_composites=False, include_paths=False)` | `list[dict[str, Any]]` | Flat one-dict-per-book rows for exporters and CSV writers (since 1.17.0): the hydrated row with every non-composite custom column flattened in as `#label` (plus `#<series>_index` for custom series columns since 2.3.0; `None` when absent). Optional flags add raw `comments`, evaluated composite `#label` columns, and `cover_path`/`format_paths` (since 2.3.0). `ids` restricts. Format paths load through the cached bulk index. |

### `SearchEngine` (from `cquarry.search`)

#### Constructor and methods

| Member | Returns | Description |
|--------|---------|-------------|
| `SearchEngine(provider, hierarchy_separators=None, safe_regex=False)` | `SearchEngine` | Construct over any `MetadataProvider`. An explicit `hierarchy_separators` map overrides the per-category level separators; when omitted, the provider's optional `hierarchy_separators()` hook supplies them. `safe_regex=True` turns on the `~` regex screen (the catastrophic nested-quantifier shapes raise `ParseException`); the default keeps exact parity with Calibre's own unguarded regex. |
| `search(expr, *, candidates=None)` | `set[int]` | Parse and evaluate a search expression, optionally restricted to `candidates`; an empty expression returns every id in `candidates` (or the whole library). |
| `compile(expr)` | `CompiledQuery` | Parse and statically validate without hydrating book rows; `CompiledQuery.evaluate(candidates)` runs the evaluation. |
| `hierarchy_separator(location)` | `str` | The level separator one location's hierarchical values use (issue #147); locations outside the separator map keep the default dot. |

#### Constants

| Name | Returns | Description |
|------|---------|-------------|
| `CONTAINS` | `int` | Match kind 0. |
| `EQUALS` | `int` | Match kind 1. |
| `REGEXP` | `int` | Match kind 2. |
| `ACCENT` | `int` | Match kind 3. |
| `DT_TEXT` ... `DT_VL` | `str` | Datatype constants. |

The boolean vocabularies are `BOOL_TRUE_WORDS` and `BOOL_FALSE_WORDS`.

#### Helpers

| Function | Returns | Description |
|----------|---------|-------------|
| `canonical_language(name)` | `str` | Canonicalize one language name to its ISO 639-2 code (e.g. `English` -> `eng`). Unknown tokens pass through untouched. |
| `CompiledQuery` | `dataclass` | Frozen compiled search query returned by `SearchEngine.compile(expr)` and `CalibreDB.compile_search(query, *, safe_regex=False)` (since 2.2.0): `expression`, `locations`, `vl_refs`, `saved_search_refs`, `uses_all`, `uses_lazy_fields`, and `evaluate(candidates=None) -> set[int]`. Combine queries from one engine with `&`, `\|`, and `~`. |

The search engine can be used standalone by implementing the `MetadataProvider` protocol. `CalibreDB` implements this protocol, so most consumers never touch `SearchEngine` directly.

```python
from cquarry.search import SearchEngine, MetadataProvider

engine = SearchEngine(provider)  # provider implements MetadataProvider
results = engine.search("tags:Fiction and rating:>3")
```



#### `MetadataProvider` protocol

Any object implementing these methods can serve as a search backend:

| Method | Returns | Description |
|--------|-----------|----------|
| `all_ids()` | `set[int]` | Return every book ID in the collection. |
| `field(book_id, location)` | `Any` | Return a book's value for a canonical location. See datatype contract below. |
| `vl_expression(name)` | `str \| None` | Return a virtual library's search expression, or `None` if unknown. |
| `saved_search(name)` | `str \| None` | Return a saved search's expression, or `None` if unknown. |
| `grouped_search_terms()` | `dict[str, list[str]]` | Return grouped search terms *(optional hook)*. |
| `user_categories()` | `dict[str, list]` | Return user categories for `@Name` searches *(optional hook)*. |
| `hierarchy_separators()` | `dict[str, str]` | Return hierarchical categories mapped to their level separator, read once at construction *(optional hook, since 2.12.0, issue #147; an explicit `SearchEngine(hierarchy_separators=...)` map overrides)*. |
| `lazy_locations()` | `frozenset[str]` | Return the locations whose values are expensive to hydrate, so compiled queries flag `uses_lazy_fields` for them *(optional hook; defaults to `{"comments", "annotations"}` when absent)*. |
| `custom_locations()` | `dict[str, str]` | Return `{location_token: datatype}` for custom columns (e.g. `{"#read": "bool"}`). |

**`field()` return contract by datatype:**

| Datatype | Expected return |
|----------|----------------|
| `text` | `str` or `None`; `list[str]` is accepted too |
| `text_multi` / `hier` | `list[str]` |
| `rating` / `int` / `float` | number or `None` |
| `date` | raw date string or `None` |
| `bool` | `bool` |
| `identifiers` | `dict[str, str]` |

#### `ParseException`

Raised for malformed search expressions, including (since 3.18.1) every regex that Python cannot compile. Callers of `CalibreDB.search()` should catch this. Quote a regex that contains parentheses, as in `title:"~(a|b)"`: unquoted ones are grouping.

```python
from cquarry.search import ParseException

try:
    results = db.search("tags:(unclosed")
except ParseException as e:
    print(f"Bad query: {e}")
```

#### Datatype constants

Exported from `cquarry.search` for consumers building custom `MetadataProvider` implementations:

`DT_TEXT`, `DT_TEXT_MULTI`, `DT_HIER`, `DT_RATING`, `DT_INT`, `DT_FLOAT`, `DT_DATE`, `DT_BOOL`, `DT_IDENTIFIERS`, `DT_ALL`, `DT_VL`

### Helpers (from `cquarry.helpers`)

Utility functions used across the ecosystem. All are importable from `cquarry.helpers`.

#### Database discovery

| Function | Returns | Description |
|----------|-----------|-------------|
| `find_db(explicit=None)` | `str` | Locate `metadata.db` in order from the explicit argument, saved config (`~/.config/cquarry/config.json`), default paths (`./metadata.db`, `~/Calibre Library/metadata.db`, `~/calibre/metadata.db`), or an interactive TTY prompt. Raises `FileNotFoundError` if nothing is found. An explicit argument applies only to the current invocation. Default and prompted paths are saved when possible. Since 1.33.1, a save that raises `OSError` produces a note on stderr and discovery still returns the resolved path. |
| `construct_book_path(title, authors, book_id)` | `str` | Return the relative directory the writer uses for a new book, including author display normalization and filename sanitization. |
| `title_sort(title, order=None, lang=None, *, articles=None)` | `str` | Generate Calibre's title sort key by moving leading articles to the end (language-aware since 1.32.0, issue #35, using `PER_LANGUAGE_TITLE_SORT_ARTICLES` or an explicit `per_language_title_sort_articles` mapping; `order="strictly_alphabetic"` skips article movement). Quote-opening titles keep both quotes or the lone quote in place (spec section 5 item 24 records the deliberate corner where upstream's own output is malformed). Companion exports: `PER_LANGUAGE_TITLE_SORT_ARTICLES`, `get_title_sort_pat(lang=None, articles=None)`. |
| `db_uri_ro(path, *, immutable=False)` | `str` | Build a percent-encoded read-only SQLite `file:` URI. Handles paths containing `?` or `#` that would otherwise be parsed as URI syntax; `immutable=True` adds SQLite's `immutable=1` (a never-written snapshot read). |

#### Rating and display

| Function | Returns | Description |
|----------|-----------|-------------|
| `normalize_rating(rating)` | `float \| None` | Canonical name for converting Calibre's internal 0-10 scale to 0.0-5.0 stars; returns `None` for unrated (0 or `None`). |
| `format_stars(rating)` | `str` | Render a 0.0-5.0 rating as Unicode star glyphs (★★★½☆☆) with a numeric suffix. Half-stars use U+00BD. Returns an empty string for `None`. |
| `strip_html(html)` | `str` | Reduce comments HTML payloads to safe plain text (tags stripped, entities unescaped, whitespace collapsed). Run any raw HTML through this before terminal or GTK rendering. |
| `tags_to_tree(tags, sep=".")` | `dict[str, Any]` | Build a nested tree from hierarchical tags (`["Fic.Scifi"]` → `{"Fic": {"Scifi": {}}}`). `sep` (since 2.12.0, issue #147) is the category's hierarchy separator; the default keeps the dot shape. |
| `tag_rollup(counts, sep=".")` | `dict[str, int]` | Roll up leaf/partial dot-path counts into subtree totals: every node carries its own count plus everything below it (render-identical with Hermitage's `_total_count` and Carrel's category union). `sep` (since 2.12.0, issue #147) is the category's hierarchy separator. |
| `isbn_normalize(raw)` | `str` | Strip separators, uppercase, keep a trailing `X`. No validity judgement. |
| `koreader_partial_md5(path)` | `str` | KOReader's lowercase MD5 lookup fingerprint (since 3.15.0). Accepts a string or path-like object, reads at most 12 KiB, and propagates I/O errors. Use full-file SHA-256 for fixity. |
| `isbn_check_digit_is_valid(isbn)` | `bool` | Validate an ISBN-10 (mod 11) or ISBN-13 (EAN) check digit; wrong lengths are invalid, not errors. |
| `to_isbn13(raw)` | `str \| None` | ISBN-10 → 13 via the 978 prefix with a recomputed check digit; a 13-digit input passes through; anything else `None`. Deliberately no source check-digit validation (the LibraryThing exporter's contract); pair with `isbn_check_digit_is_valid` for strictness. |
| `normalize_author_display(authors, primary_only=False)` | `str` | Format an author string (comma-separated or `list[str]`) for display. With `primary_only`, returns only the first author. Returns `"Unknown Author"` for empty input. |
| `author_sort_key(author_sort, primary_only=False)` | `str` | Generate a lowercase sort key from `author_sort`. With `primary_only`, splits on `&` and uses the first segment. |
| `author_to_author_sort(author)` | `str` | Upstream's `author_to_author_sort` under the default `author_sort_copy_method = 'comma'` tweaks (since 1.26.0): an author already carrying a comma sorts verbatim, otherwise the surname-prefixed tokens flip to the front (`Ann Leckie` -> `Leckie, Ann`, `Paul S. Kemp` -> `Kemp, Paul S.`), honoring the default prefixes/suffixes/copywords tables; non-flippable authors (one token, copywords like `Institute`, all-prefix strings) sort verbatim and a lone usable token sorts as itself with prefixes dropped (`Dr Plato` -> `Plato`). `None`/empty in, `""` out. This is what the writer applies when a new author row is created. |
| `unpipe_author(name)` | `str` | Resolve Calibre's legacy pipe separator in one author display name (since 1.25.0): the `"\|"` -> `","` flattening, render-identical with the consumer copies it promotes (Carrel/Hermitage). None-safe: `""` in, `""` out. |
| `identifier_link(id_type, value)` | `tuple[str, str] \| None` | `(label, url)` for a known identifier type (since 1.25.0), None when unknown; the type is normalized before lookup and the raw value substituted unescaped. ISBN resolves to Open Library, the 2026-09-29 canonical call (Carrel's WorldCat mapping switched here in the 2026-10-02 consumer wave, Carrel 0.6.43). The table is `IDENTIFIER_LINKS` (isbn/goodreads/google/amazon/asin/mobi-asin/barnesnoble/storygraph/hardcover/fictiondb/doi/url/uri), Hermitage's canonical mapping promoted. |

#### Series analysis

| Function | Returns | Description |
|----------|-----------|-------------|
| `detect_series_gaps(indices_str, max_index, *, cap=1000)` | `list[int]` | Given a comma-separated string of series indices and the maximum index, return the sorted list of missing integer entries (e.g. indices `"1,3,5"` with max 5 returns `[2, 4]`). The gaps walk the sorted present indices (since 1.30.0, issue #31); a non-finite `max_index` returns `[]` instead of crashing. Since 2.17.2 (issue #184) the flattened list is CAPPED at `cap` entries (1000 by default; the cap exists because one bad index could otherwise materialize a multi-gigabyte list; a `cap` of zero or less returns `[]`), and `detect_series_gap_runs(indices_str, max_index)` returns the compact `(start, end)` runs carrying the full truth. |
| `detect_series_gap_runs(indices_str, max_index)` | `list[tuple[int, int]]` | The compact truth behind `detect_series_gaps` (since 2.17.2, issue #184): ascending inclusive `(start, end)` missing runs, never expanded. Indices `"1,10000000"` reports `[(2, 9999999)]` as two integers. The below-range run is not a gap, so a year-indexed lone book reports nothing. |

#### Image dimensions

| Function | Returns | Description |
|----------|-----------|-------------|
| `sniff_image_format(data)` | `str \| None` | The bytes-level sibling (since 1.14.0): `'jpg'`, `'png'`, or `None` from the same signatures, no file needed; `add_book`'s cover sniff-or-raise builds on it. |
| `get_image_size(filepath)` | `tuple[int, int] \| None` | Return `(width, height)` for a JPEG or PNG by sniffing the file signature. Returns `None` for unrecognized formats or read errors. |
| `get_jpeg_size(filepath)` | `tuple[int, int] \| None` | Seek through JPEG segment markers to find the SOF frame dimensions. Handles large EXIF/ICC blocks that a fixed header read would miss. Stops at the first scan or image boundary and returns `None` if the declared frame segment cannot contain the dimensions. |
| `get_png_size(filepath)` | `tuple[int, int] \| None` | Read the IHDR chunk of a PNG for its dimensions. |


#### Path and hierarchy constants

- `cquarry.helpers.SENTINEL_DATE_PREFIXES` contains the two Calibre date
  sentinels used for absent timestamps. `cquarry.helpers.safe_data_relpath(relpath, *, strict=False)`
  returns validated components for a relative `data/` path or `None`.
  `strict=True`, which the write verbs use, also refuses names that Windows
  cannot store.
- `cquarry.helpers.is_safe_book_path(path)` (since 2.10.1, issue #143) is
  True when a catalogued relative path stays inside the folder it joins to on
  every platform; `cquarry.helpers.is_safe_file_name(name)` is True when a
  value is a single safe path component. Upstream's 9.21 guard shapes,
  shared by the cache blanking/skipping and the format-row registrars.
- `cquarry.helpers.DEFAULT_HIERARCHY_SEPARATOR` (`"."`) and
  `cquarry.helpers.HIERARCHY_SEPARATORS` (the `(".", "/", " / ", ">", " > ", "|", " | ")`
  vocabulary) drive the per-category hierarchy separator (since 2.12.0,
  issue #147). `cquarry.helpers.hierarchy_separators_from_pref(val)` filters
  a stored `categories_hierarchy_separators` payload to its valid entries,
  and `cquarry.helpers.hierarchy_components(name, sep)` splits one
  hierarchical value into its levels (a non-clean value is one single
  level), both upstream 9.21's shapes. `tags_to_tree(tags, sep=".")` and
  `tag_rollup(counts, sep=".")` accept the category's separator.

### Config (from `cquarry.config`)

Persistent configuration for database path discovery.

| Name | Returns | Description |
|------|------|-------------|
| `VERSION` | `str` | Package version string. |
| `CALIBRE_RATING_SCALE` | `int` | The divisor for Calibre's internal rating (2, since Calibre stores 5 stars as 10). |
| `DEFAULT_DB_PATHS` | `list[str]` | Paths checked during auto-discovery: `./metadata.db`, `~/Calibre Library/metadata.db`, `~/calibre/metadata.db`. |
| `CONFIG_FILE` | `str` | Location of the saved config: `~/.config/cquarry/config.json`. |
| `load_config()` | `dict` | Load the config file. Returns `{}` on missing or corrupt files. |
| `save_config(config)` | `None` | Write the config dict to disk, creating parent directories as needed. |
| `get_db_path()` | `str \| None` | Read the saved `db_path` from config. |
| `set_db_path(path)` | `None` | Save an absolute, expanded `db_path` to config. Propagates save errors to the caller. |

### Package metadata

```python
import cquarry

print(cquarry.VERSION)  # The installed release.
assert cquarry.__version__ == cquarry.VERSION
```

### Writes (from `cquarry.write`)


#### Properties

- `wdb.db_path` (`str`): The normalized absolute path to `metadata.db`.
- `wdb.conn` (`sqlite3.Connection`): The active read/write SQLite connection object.

#### Library lifecycle

| Member | Returns | Description |
|--------|---------|-------------|
| `create_library(dest_dir, *, prefs=None, custom_columns=None, allow_nonempty=False)` | `str` | Create a Calibre v28 catalogue and preferences backup in a new or empty directory. `allow_nonempty=True` admits existing unrelated files. Publication refuses existing metadata and uses a no-clobber copy on filesystems without hard links. Since 3.13.1 (issue #384) a symlinked destination (including a dangling symlink) raises the documented `ValueError` before the directory is touched. |
| `clone_library(source, dest_dir)` | `str` | Create a new empty catalogue from the reader or source database path. Copy preferences and custom definitions and allocate a fresh library identity. Since 2.11.0 (issue #146) raises `ValueError` for a source whose custom columns include a legacy `_index` label (the schema rebuild goes through the guarded creator; heal the source with Calibre first). |
| `restore_database(library_dir, *, dry_run=False)` | `dict` | Recover original IDs, metadata, formats, covers, and annotations from OPF sidecars. Preview reports recoverable books, custom columns, scan errors, `conflicts`, and `unrecognized_meta`. A linked `metadata.opf` is never read: its folder is listed in `errors` and the other books still recover. Since 3.18.1 (issue #512) the scan skips the `data` folder of a book whose OPF is missing or unreadable. Apply validates the rebuilt catalogue and keeps the prior database as `metadata_pre_restore.db`. With Calibre closed, apply atomically swaps the catalogue without moving book directories. |
| `add_book(title, authors, *, formats=None, cover=None, identifiers=None, language=None, pubdate=None, publisher=None, tags=None, series=None, series_index=None, rating=None, comments=None, languages=None, author_sort=None, title_sort=None, timestamp=None, automerge="disabled", merge_into=None, apply_defaults=True, dry_run=False)` | `int \| dict` | Create a book and copy seed files atomically. Supply `language` or `languages`. Pass `series_index="auto"` to use the numbering preference. Explicit tags override new-book tag defaults. Enabled automerge requires an explicit matching book ID and installs missing formats. Overwrite mode replaces conflicts. New-record mode creates a distinct edition on conflict. Byte-identical seeds raise. A preview returns the proposed row and files, or the format changes for an existing book. For new books, active import defaults appear as `new_book_tags` and `custom_column_defaults` when present. Explicit tags, including an empty list, suppress the default tags. Boolean identifier values raise `TypeError`. A directory already sitting at the computed book path refuses the add with `ValueError` (2.19.0, issue #229): it is never adopted, so a later rollback cannot delete files the batch never created, while a batch-created directory still compensates away. |
| `remove_book(book_id, delete_files=None)` | `None` | Full book removal: custom columns (both patterns) + all dirtied queues cleaned (metadata, annotations, and the FTS sidecar's `dirtied_formats` for the book's formats when the sidecar exists; since 1.20.1), cascade trigger fires, orphaned entities pruned. Irreversible (the rows). `delete_files` extends the removal to the book's on-disk directory (since 1.17.0): `"trash"` moves it into the library-local `.caltrash/b/<id>/` (upstream's own layout, recoverable by hand), `"permanent"` deletes it outright, `None` leaves the files for the caller. Permanent-removal filesystem errors remain reportable and retryable after commit (an absent directory is an idempotent success). File removal lands only after the rows COMMIT; inside a `batch()` it defers to the outermost commit, so a rollback never leaves resurrected rows fileless. An occupied whole-book trash destination raises before commit or holds a queued move if the collision appears after commit. Since 3.21.1 (issue #521) both file-removal modes raise `ValueError` when another book uses the same folder; rows-only removal remains available. Since 3.23.3 (issue #587) the same applies when another book's folder is inside this one. |
| `merge_books(dest_id, src_ids, *, metadata=True, replace_cover=False, save_alternate_covers=False, sources="trash", uncarried="refuse", dry_run=False)` | `dict` | Merge other books into the one you name, then remove them (since 3.21.0, issue #513). Follows Calibre 9.22: missing formats are added, tags and multi-value columns are combined, comments are appended, and other empty fields are filled, with the kept book winning every conflict. Extra files are copied, and a used name goes to a `merge conflict` folder. Annotations follow `merge_book_annotations()`. `sources` is `"trash"`, `"permanent"`, or `"keep"`; `metadata=False` merges only formats, extra files, and annotations. Raises `ValueError` before writing when a removed source holds something that cannot be carried (pass `uncarried="drop"` to accept that), when the kept book's own file for a format is missing or empty and a source to be removed has a good copy (with `sources="keep"` this is a warning), when the trash folder is occupied, when a source folder is shared by another catalogue row or contains another book's folder, or when a filled title or author would move the kept book into an occupied folder. `metadata=False` with `replace_cover=True` or `save_alternate_covers=True` also raises. Unreadable source extra files or directories block a merge in every source-removal mode. A shared kept folder also blocks a plan that would install or move files there. The shared-folder check (since 3.21.1, issue #521) applies to every `sources` mode, and `uncarried="drop"` does not override it. Identifier types match in any case, and a blank sort key on a source is replaced by a computed one (since 3.22.5, issue #541). Returns `dest_id`, `sources`, `formats`, `fields` (old and new values), `conflicts`, `cover`, `files`, `annotations`, `removed`, `problems`, and `warnings`. `dry_run=True` returns the same report without writing, and lists what would be refused under `problems`. `conflicts` (since 3.23.0, issue #557) lists each single value a source loses because another book's value won, as `field`, `kept` (the kept book's own value, or None), `chosen`, and `incoming`, a list of `book` and `value`. A series entry in `incoming` also has the `index` the source gave it. Values have the same form as in `fields`, so the built-in `rating` is on Calibre's 0-10 scale: halve it for `set_rating()`, which takes stars. Combined fields, such as tags and comments, have no conflicts, and neither do sort keys. It only reports: to keep a source's value, set it on the kept book after the merge, in the same `batch()`. One `batch()`: a failure before the catalogue commits changes nothing. A file operation that fails after the commit raises with the merge already in the catalogue: fix the cause and call `flush_pending_file_operations()` on the same handle, or after reopening call `recover_interrupted()`. Do not run the merge again, because its sources may be gone. Merge before other changes to the same books' files, or in a separate batch. Not available inside `dry_run()`. Since 3.23.4 (issue #584) an unreadable source cover, or an unreadable kept cover that would be saved as an alternate, blocks a merge the same way. |
| `copy_book_from_library(src_db, book_id, *, preserve_timestamp=True)` | `int` | The blessed cross-library copy (since 1.25.0, upstream `copy_one_book` composed from sanctioned reads + writes): core fields, format FILES (through `add_book`'s seed path), cover bytes (since 1.28.3 read `cover.jpg`-only from the source, like upstream's `COVER_FILE_NAME` read; a legacy png-only source book copies WITHOUT a cover, `has_cover=0`; heal the source first, issue #10), per-author sort keys then the book-level `author_sort` verbatim, the timestamp unless `preserve_timestamp=False`, and conversion options (unwrapped from the source's stored frame and re-framed by the writer; plugin data stays put like upstream's copy). One `batch()` on the destination; any failure rolls everything back. Not carried, each for a recorded reason: annotations (the postprocess decline; `merge_book_annotations()` works within one library), `data/` extras, custom columns, and the uuid (always fresh, upstream's default). Duplicate policy stays with the frontend; byte-identical re-imports raise. |

#### Handle and transactions

| Member | Returns | Description |
|--------|---------|-------------|
| `WritableCalibreDB(db_path)` | `Handle` | Read/write handle. Registers Calibre's trigger dependencies (`title_sort()`, `uuid4()`, `PYNOCASE`) before any statement; context-manager supported. The database path accepts `str \| os.PathLike[str]`. |
| `__enter__()` | `Self` | Context manager entry. |
| `__exit__(*exc)` | `None` | Context manager exit: commits on a clean exit; rolls back when an exception is in flight (`BaseException` included, so Ctrl-C unwinds instead of committing a torn edit); commit failures propagate; then closes the connection. |
| `close()` | `None` | Close the database connection and context. |
| `register_udfs(conn, *, order=None, articles=None)` | `None` | Register the trigger-required SQL functions/collations on any read-write connection. |
| `uuid4(_arg=None)` | `str` | SQL-callable UUID generator matching Calibre's `uuid4()` UDF. |
| `title_sort(title, order=None, lang=None, *, articles=None)` | `str` | Re-exported from `cquarry.helpers`. |
| `dry_run()` | `ContextManager` | Yield `(preview, plan)`. Use the restricted writer for metadata, entity, custom-column, preference, and deferred cover, path and format operations. A successful exit fills the plan and rolls back the snapshot. |
| `batch()` | `ContextManager` | Defer commits across a multi-book, multi-field pass. The outermost entry opens `BEGIN IMMEDIATE`, nested batches join it, and every setter keeps its signature and semantics. A state setter runs in its own savepoint: a caught failure discards that call's rows and queued file work, and the pass continues. Composite verbs (renames, covers, formats, trash moves, `add_book`, `copy_book_from_library`, `create_custom_column`) are atomic as a whole, so a caught failure in one poisons the pass. A rejected outermost commit rolls back the rows, drops the queue, removes directories `add_book` created, and raises again. Deferred file work runs in call order after the outermost commit, and a retried flush is idempotent. When SQLite itself rolls back the transaction (`SQLITE_FULL`, `IOERR`), the original `sqlite3.Error` surfaces and the pass is poisoned, so its file work never runs. |

#### Metadata and entities

| Member | Returns | Description |
|--------|---------|-------------|
| `update_title(book_id, new_title)` | `None` | Rename with refreshed sort key and `last_modified`; re-lays the on-disk layout (directory + format files move to the new stems; since 1.18.0). Since 1.29.8 (issue #27) a distinct file already occupying the new format stem is preserved beside the book as `<stem>.collision-<n>.<ext>` instead of being silently overwritten (case-only renames rename in place). The fs half lands only after the rows commit: after the outermost batch commit inside a `batch()`, right after the setter's own commit otherwise (since 1.20.1 a failed commit leaves rows and files in agreement). Refuses an occupied book directory before commit. A late collision leaves the committed move queued for retry. |
| `add_tag(book_id, tag)` / `remove_tag(book_id, tag)` | `bool` | Idempotent tag mutation following Calibre's link-table sequence; returns whether state changed. Since 1.28.0 (issue #6) `add_tag` resolves the row NOCASE when the exact spelling is missing and re-cases a case-different hit to the requested spelling (upstream `change_case`), touching every linked book; the old shape INSERTed a duplicate case-variant row; True therefore also covers a re-case with the link already present. `remove_tag` resolves the exact spelling first with the NOCASE lowest-id match as fallback, so removing `"roc"` reaches a `ROC` row. |
| `set_tags(book_id, tags)` | `bool` | Replace tag links, applying the case handling of `add_tag()` and pruning unused rows. Returns False when the set and spelling already match. Since 3.13.1 (issue #384) bytes and non-string elements raise `TypeError`. |
| `clear_tags(book_id)` | `int` | Detach every tag from the book (since 1.13.0): links deleted, orphaned tag rows pruned after (the `fkc_delete_on_tags` order), OPF resync queued only on change. Returns the count of links removed; an already-untagged book is an honest 0. |
| `set_identifier(book_id, id_type, val)` | `bool` | EAV upsert honoring `UNIQUE(book, type)`; `None` deletes. Returns `True` if state changed. Since 2.19.4 (issue #251) non-string values stringify first, so a raw `0` stores `"0"` instead of tripping the falsy-delete probe and a repeated raw integer is an honest `False`; a `bool` value raises `TypeError`. |
| `set_identifiers(book_id, pairs, *, replace=False)` | `int` | Apply identifier edits atomically. With `replace=True`, delete stored types omitted from the mapping. Returns the number of changed entries. An empty update still verifies that the book exists. |
| `clear_identifier(book_id, id_type)` | `bool` | Delete one identifier pair (since 1.9.0). The type is normalized exactly like `set_identifier` (stripped, lowercased; empty raises); a pair already absent is an honest no-op. Deletion queues OPF regeneration. |
| `set_authors(book_id, names)` | `bool` | Replace the author list from an iterable of names (a bare string raises `TypeError`). Recomputes `books.author_sort` from the per-author sort keys joined with " & ", prunes orphans, and re-lays the on-disk layout after the commit when the first author changes, with the same collision checks as a title change. Pipes in a name become commas, and a comma-bearing name resolves against both the raw and the stored piped spelling. The layout shows the display form (`Leckie, Ann/...`). A spelling that differs only by case re-cases the shared row, touches and re-lays every linked book, and returns True even when this book's list did not change. The row's own `sort` stays as it was (use `set_author_sort_name()` to change it), and a linked book's `author_sort` updates only when it matched the value computed from the stored sort keys, ignoring case. |
| `rename_entity(kind, old, new, *, restrict_to_book_ids=None, split_multi=True, use_series_preference=False)` | `int` | Rename an author/series/publisher/tag everywhere by default (since 1.19.0): case-variant spellings merge (colliding links dropped, old row deleted), author merges recompute `author_sort` and re-lay paths, an author renamed in place gets a new sort key from the new name since 3.19.1 (issue #517; a key set by hand is replaced, and a merge keeps the surviving author's key), series merges renumber incoming books. Author names also resolve the piped display form since 1.27.0 (old name and merge target), and a comma new-name merges into an existing piped row with the survivor keeping its stored name (upstream's replace path). Returns the affected book count. Since 2.0.0 a partial scope changes only selected books, preserving other links and the original row. An empty match returns zero. A partial case-only rename that resolves to the shared source row raises `ValueError`. Omit the restriction to recase it everywhere. Both item verbs (this and `remove_entity_everywhere`) also accept editable normalized text, enumeration, and series columns by `#label`. Since 3.19.0 (issue #511) a new name for a multi-valued kind is split by default, as in Calibre: tags and multi-text values on commas, authors and name columns on ampersands. Blank parts are dropped. The first name renames the original row, which keeps its ID, notes, and link, and the others are added to the same books. `split_multi=False` stores the new name literally. A blank new name changes nothing and returns 0; it raised `ValueError` before 3.19.0. A custom-column split that keeps the source value applies its new case only when every linked book is selected; a partial scope keeps the shared spelling; since 3.13.1 (issue #384) a tag split re-cases the source row under the same whole-scope rule, and an author rename to a piped spelling also merges into a stored comma-form row (one display name, one row); `use_series_preference=True` numbers merged builtin and custom series using `series_index_auto_increment`, including `no_change` and numeric constants. |
| `set_author_sort_name(name, sort, *, update_books=True)` | `int` | Set one author's per-author sort key (since 1.25.0, upstream `set_sort_for_authors`): `authors.sort` with its ends stripped (empty raises), then every book of the author recomputes `books.author_sort` (" & "-joined, link order) and queues OPF resync. `update_books=False` (since 1.26.0, upstream's postprocess shape) writes the sort ROW only. Exact-spelling-first NOCASE name resolution with the piped display form as a final stage since 1.27.0 (a comma name reaches a piped row); an equal stored sort is an honest no-op returning 0 (1.26; the 1.25 body never compared); returns the affected book count. |
| `set_link_map(kind, value_to_link, *, only_set_if_no_existing_link=False)` | `int` | Write link URLs per value (since 1.25.0, upstream's generic `set_link_map`): `{value: link}` over authors/series/publishers/tags or a custom column by `#label` (the per-value `link` column of its value table). Names resolve exact-spelling-first with NOCASE fallback; author names also resolve the piped display form since 1.27.0. Unknown values raise (upstream skips silently); `None` clears; the fill-in-the-blanks mode leaves values that already carry a link. Touched books queue OPF resync; returns the affected book count. |
| `remove_entity_everywhere(kind, name, *, restrict_to_book_ids=None)` | `int` | Remove an author/series/publisher/tag from every book (since 1.19.0): links first (the fkc order), then the row; series removal also resets `series_index` to 1.0 (the NOT NULL column's no-series value). Author names also resolve the piped display form since 1.27.0. Returns the affected book count; an unknown name is an honest 0. With scoped removal, unselected links keep the item alive; both item verbs (this and `rename_entity`) accept editable normalized text, enumeration, and series columns by `#label`. Entity kind names accept surrounding whitespace and case variants. |
| `set_author_sort(book_id, value)` / `set_title_sort(book_id, value)` | `bool` | Verbatim sort corrections (since 1.19.0); empty raises; a later `set_authors`/`update_title` recomputes over them. |
| `set_timestamp(book_id, value)` | `bool` | Set the addition timestamp (since 1.19.0), normalized like `set_pubdate`; `None` writes the sentinel. |
| `set_series(book_id, name, index=None)` | `bool` | Assign/clear series + `series_index` (defaults 1.0 fresh, preserves on reassign). Clearing (`name=None`, or an empty/whitespace-only string since 1.29.2) deletes the link and resets `series_index` to 1.0; the column is NOT NULL in real libraries (`REAL NOT NULL DEFAULT 1.0`), so Calibre's no-series state is index 1.0 with no link row, never NULL. The name is normalized like upstream's `single_text` adapter (since 1.29.2): ends stripped, breaking-whitespace runs collapsed (the three non-breaking spaces preserved), an empty result clearing; it never writes a ghost row with an empty name. Since 1.28.0 a name matching an existing row only by case re-cases the shared row and touches every linked book; indexes are untouched by a re-case, exactly like an in-place `rename_entity`. Since 1.29.4 (issue #19) resolution is exact-spelling first, so a table holding both case variants resolves the requested spelling's own row instead of colliding at the rename. Pass `index="auto"` to apply the library numbering preference. |
| `set_series_index(book_id, index)` | `bool` | Set the series index verbatim (since 1.23.0): updates `books.series_index` in place, the link row untouched, no delete-and-reinsert. The book must already belong to a series (`set_series` assigns one); `None` raises. Honest no-op on an equal value. |
| `set_publisher(book_id, name)` | `bool` | Replace/clear publisher; case-insensitive match; orphans pruned. Clearing is `name=None` or an empty/whitespace-only string (since 1.29.2), and the name is normalized like upstream's `single_text` adapter (ends stripped, breaking-whitespace runs collapsed with the three non-breaking spaces preserved); it never writes a ghost row with an empty name. Since 1.28.0 (issue #6) a name matching an existing row only by case re-cases the shared row to the requested spelling (upstream's `allow_case_change=True` write default) and touches every book linked to it, so `set_publisher(id, "DAW Books")` on a `Daw Books` row is a real consolidation instead of a silent already-so; since 1.29.4 (issue #19) resolution is exact-spelling first, so a table holding both case variants resolves the requested spelling's own row instead of colliding at the rename. |
| `set_rating(book_id, stars)` | `bool` | 0-5 stars stored as x2; UNIQUE(rating) rows deduplicated via find-or-create. |
| `clear_rating(book_id)` | `bool` | Self-documenting alias of `set_rating(book_id, None)` (since 1.13.0); the orphaned rating row prunes with it. False when the book was already unrated. |
| `set_languages(book_id, codes)` | `bool` | Replace languages (supports `list[str]` or comma-separated `str`); English names canonicalized to ISO 639-2 via the search engine's map. Since 3.13.1 (issue #384) `None` elements are skipped (a stringified `None` used to insert a `"None"` row) and `bytes` or non-string elements raise `TypeError`. |
| `set_comments(book_id, text)` | `bool` | 1:1 upsert/clear of the comments HTML row. |
| `set_pubdate(book_id, value)` | `bool` | Publication-date setter accepting `str` / `date` / `datetime` / `None` (sentinel); stored as Calibre TEXT in UTC. |
| `set_pages(book_id, pages, *, algorithm=0, format="", format_size=0)` | `bool` | Set the page-count row (since 1.25.0, upstream `set_pages`): a frontend that computes page counts itself records the value and clears `needs_scan`. A real value is what the pending rescan waited for. The `book` column is the table's PRIMARY KEY, so an existing row is replaced; the book queues OPF resync. Honest no-op on an identical row with a clean flag (a pending scan always rewrites). Raises `ValueError` for negative `pages`, an unknown book, or a schema predating the native table. In `dry_run()`, the full native page-row delta appears as `native_pages` in `ChangePlan.books`. |
| `set_plugin_data(book_id, name, val)` | `bool` | Upsert one `books_plugin_data` row (since 1.25.0, upstream `add_custom_book_data` per book); `None` deletes. Every payload json.dumps's (since 1.26.0, replacing the 1.25 str-verbatim shortcut stored unquoted strings upstream's json.loads reader cannot decode). Not OPF-visible, so nothing queues. |
| `set_conversion_options(book_id, data, *, fmt="PIPE")` | `bool` | Upsert one `conversion_options` blob (since 1.25.0, upstream `set_conversion_options`); `None` deletes. Since 1.26.0 the payload stores inside upstream's deterministic protocol-2 BINSTRING frame (10 bytes of stdlib struct: magic + LE length + payload + stop), so Calibre's unpickling reader decodes fresh cquarry-written rows; the 1.25 raw passthrough left them answering None. |
| `conversion_options_payload(book_id, fmt="PIPE")` | `Any \| None` | Read the conversion recipe through a restricted decoder, or return None if it is missing or unreadable. |
| `set_book_storage(book_id, fmt, data, *, user_type="local", user="viewer")` | `bool` | Upsert one `book_storage` entry (since 1.25.0, upstream `update_book_storage_for_book`, the viewers' per-book localStorage); `None` deletes. The `data` column stores ONLY the str->str payload map, JSON-encoded with `ensure_ascii=False` exactly like upstream (the timestamp is its own column). Upstream's guards reproduced: non-str keys/values raise, the 1 MiB cap raises (counted since 1.29.9, issue #34, as the sum of UTF-16 code units of keys and values exactly like upstream's `book_storage_size`), and an older entry never overwrites a newer one (False). Schemas predating the table raise `ValueError`. The read half is `CalibreDB.get_book_storage()`. |

#### Custom columns

| Member | Returns | Description |
|--------|---------|-------------|
| `create_custom_column(label, name, datatype, *, is_multiple=False, editable=True, display=None)` | `int` | Create a custom column with upstream's exact DDL (since 1.20.0); returns the column number. Label rules are upstream's (lowercase word chars, letter first); since 2.11.0 (issue #146) a label ending in `_index` raises `ValueError` outright, exactly like Calibre 9.21's `create_custom_column` and calibredb (the suffix is reserved for a series column's `#<label>_index` index location and a column under one can leave the library unable to reopen). The former `strict` opt-in flag is removed: the refusal is unconditional, and pre-existing `_index` columns still read. Because `clone_library()` and `restore_database()` rebuild column schema through this creator, they refuse the same way for a library holding a live legacy `_index` column (upstream 9.21's restore path behaves identically). |
| `delete_custom_column(label)` | `bool` | Flag the column `mark_for_delete=1` (since 1.20.0). The physical purge is Calibre's next-startup job; the column stays functional until then. |
| `set_custom_column_metadata(label, *, name=None, editable=None, display=None)` | `bool` | Modify an existing column's name, editable flag, or display payload (since 1.24.0, upstream `backend.py:1407`): the verb that populates an enumeration's `enum_values` without Calibre open (the display dict replaces the stored payload wholesale). Honest no-op on equal values; a change sets `update_all_last_mod_dates_on_start` like upstream so the next Calibre start refreshes every book. No datatype or label parameter: type is baked into the storage layout and the label is the `#label` search token, so both are refused by omission. |
| `set_custom_series_index(book_id, label, index)` | `bool` | Set one custom series column's index for a book (since 1.26.0, upstream `custom_series_index`): updates the link row's `extra` float in place; `None` writes the schema's no-index value 1.0. The book must already hold a series in the column (fresh assignments seed `extra` at 1.0 since 1.26.0, matching upstream). Honest no-op on an equal value; unknown books/columns, non-series columns, and unassigned books raise `ValueError`. |
| `set_custom_column(book_id, label, value, *, series_index=None)` | `bool` | Write or clear one custom-column value. The storage layout is detected (link table or direct), and an unknown datatype, a datatype on the wrong layout, or a non-editable or composite column raises. Enumerations validate against `display.enum_values`, and an empty list rejects every value. Booleans may be tristate. Ratings take 0 to 5 stars, where 0 clears. Datetimes normalize like `set_pubdate`. `int`, `float`, and `rating` columns refuse `bool` and non-finite floats. Text values collapse whitespace but keep the three non-breaking spaces, and a blank value clears. A text value that matches a stored row only by case re-cases the shared row and touches every book showing it, except in enumerations. Multi-valued items dedupe case-insensitively and keep the first spelling. `series_index="auto"` applies the library numbering preference. A new series gets index 1.0 unless one is supplied, and re-casing the same series preserves its index. |
| `add_custom_column_values(book_id, label, values, *, split=False)` | `int` | Append to a multi-valued column. Values normalize like `set_custom_column()`, dedupe case-insensitively against the input and the book's existing values, and only new links are inserted and counted. A no-op changes nothing. A case variant of a linked value re-cases the shared row, touches every linked book, and counts 0. Single-valued and direct-storage columns raise. A bare string raises `TypeError` unless `split=True`, which splits name columns on ampersands and other text columns on commas. `None` entries are skipped, and enumeration values are validated. |

#### Formats and covers

| Member | Returns | Description |
|--------|---------|-------------|
| `update_path(book_id)` | `bool` | Repair the catalogued directory and format names from current metadata. Returns False for an unchanged layout. Refuses occupied destinations and restores moved files on batch failure (since 1.34.0). Preview and live repair check each source format and destination stem. |
| `set_cover(book_id, data)` | `bool` | Write the cover file (JPEG/PNG sniff-or-raise; since 1.19.0) and set `has_cover`; a stale `cover.png` is removed. Since 1.28.3 the file is ALWAYS `cover.jpg` (upstream reads only `COVER_FILE_NAME`; a `cover.png` was invisible in the GUI, issue #10) with the validated bytes stored verbatim. PNG source included, no stdlib transcode (upstream's default path re-encodes via PIL; §5.18). The file lands only after the commit. Since 3.22.5 (issue #549) raises `ValueError` when another book shares the folder. |
| `remove_cover(book_id)` | `bool` | Clear the cover (since 1.19.0): both cover files swept, `has_cover` cleared, OPF resync queued. True when the flag actually changed. Since 3.22.5 (issue #549) raises `ValueError` when another book shares the folder; `set_has_cover()` changes only the flag. |
| `replace_format_file(book_id, fmt, source, *, expected_digest=None, expected_source_digest=None, preserve_original=False)` | `bool` | Replace a catalogued format from a verified file, retain its path, sync stored and page-cache sizes, and queue re-extraction. If supplied, `expected_digest` checks the SHA-256 of the existing catalogued file before swapping in `source`. Preserves the first `ORIGINAL_<FMT>` when requested. Source input must remain available until its enclosing batch exits (since 1.33.0). Commit queued work that changes this format's path or bytes in a separate batch before replacing it. Run removal of the book or replaced format in a separate batch. Pass `expected_source_digest` to pin a reviewed candidate; cquarry verifies staged bytes before publication. Since 3.22.5 (issue #549) raises `ValueError` when another book shares the folder. |
| `last_format_install_receipts()` | `tuple[FormatInstallReceipt, ...]` | The most recent committed format batch on this handle (since 2.21.0). Each receipt carries `book_id`, `format`, `destination`, `size`, and the `sha256` verified during installation. The receipt lives on the writer and reflects the install at commit time. |
| `save_original_format(book_id, fmt)` | `bool` | Copy the format as an `ORIGINAL_<FMT>` row + file (since 1.19.0) for undo-able repair; False when the format/file is missing; saving an original of an original raises. Since 1.20.1 the sidecar is attached before the save's transaction opens, so the ORIGINAL row's queue entry lands even when the save is the connection's first format verb. Run this in a separate batch from queued layout or format work for that format. Since 3.22.5 (issue #549) raises `ValueError` when another book shares the folder. |
| `restore_original_format(book_id, original_fmt)` | `bool` | Swap the ORIGINAL bytes back into the format (since 1.19.0), remove the original row/file/queue entry, and queue the restored format for FTS re-extraction. Run this in a separate batch from queued layout or format work for that format. Since 3.22.5 (issue #549) raises `ValueError` when another book shares the folder. |
| `refresh_format_sizes()` | `int` | Recalculate catalogue sizes for existing format files. Returns how many rows changed. Rows with missing codes or files are skipped. |
| `pending_file_operations()` | `tuple[FileOperation, ...]` | The unflushed post-commit tail as preview-shaped records (since 2.20.0, issue #254): after a flush failure the queue keeps the committed batch's remaining file work, and this is the public inspection half of recovering from it. Entries that carry no book id in the queue report `book_id=0`; queued cover and format verbs pass their plan previews through verbatim. Trash restore records include the book and the source path, plus the destination and format where applicable. |
| `flush_pending_file_operations()` | `int` | Retry a failed post-commit tail outside a write (since 2.20.0, issue #254): runs the same causal-ordered flush the batch exit runs and returns the number of operations completed. Refuses inside an active `batch()`, where the queue belongs to the batch's own exit. |
| `add_format(book_id, fmt, name, size)` | `bool` | Register a format row. The caller owns the file placement. Supply the filename stem without the extension. Since 2.10.1 (issue #143) raises `ValueError` on a format value or name that is not a single safe path component (traversal, separators, drive or colon spellings), matching upstream 9.21's `add_format` guard. |
| `remove_format(book_id, fmt, *, delete_files=None)` | `bool` | Drop a format row, clear its FTS extraction queue entry, and request a pages rescan. With `"trash"` or `"permanent"`, move or unlink the file after the outermost commit. Refuses removal while the queue contains work for that format, including a pending original-format copy. Since 3.22.5 (issue #549) raises `ValueError` when another book shares the folder and `delete_files` is set; row-only removal still works. |
| `add_format_file(book_id, fmt, source, *, replace=True, preserve_original=False, expected_digest=None, expected_source_digest=None, adopt_untracked=False)` | `bool` | Install a missing format or replace an existing one through the reversible file journal. A pathless book gets its normal library directory. Keep the source readable through the outermost batch exit. Since 2.14.0 (issue #154) `adopt_untracked=True` stages the source over an untracked file already at the destination inside the same transaction, the pre-existing file restored if the batch fails (row-loss recovery); the default refuses the occupied destination, a non-regular untracked path raises even with the flag, and the flag raises on an existing tracked format. Captures the candidate SHA-256 at planning. An explicit `expected_source_digest` must match both the source and staged bytes. Since 3.22.5 (issue #549) raises `ValueError` when another book shares the folder and the install would replace or adopt a file. |
| `catalogued_format_path(book_id, fmt, verify=True)` | `str` | The write handle's public catalogue reader (since 2.14.0, issue #154): the absolute filesystem path of a catalogued format file, the write-side twin of `CalibreDB.get_format_path()` with the identical errors (`ValueError` unknown book/format, `FileNotFoundError` when `verify` is set and the file is missing), read through the writer's connection so callers inside a batch resolve uncommitted rows. |
| `book_dir_path(book_id)` | `str \| None` | The write handle's public book-directory reader (since 2.16.0, issue #156): `<library root>/<books.path>` read through the writer's connection (batch-visible). None for an unknown book or an empty path column; the caller distinguishes "book missing" from "uncatalogued row"; `catalogued_format_path()` raises for the former. |
| `set_format(book_id, fmt, name, size)` | `bool` | Replace one format row in one transaction. The file swap stays the caller's atomic-replace job. Returns True when a row was written and False when the identical row exists. Both cases touch the book, queue FTS re-extraction when the sidecar exists, and flag a page rescan, because the bytes may differ at the same size. Raises `ValueError` for a `name` that carries the format's own extension, or for a format or name that is not a single safe path component. |
| `set_has_cover(book_id, has_cover)` | `bool` | Toggle the catalogued flag. |

#### Trash and extra files

| Member | Returns | Description |
|--------|---------|-------------|
| `list_trash()` | `list[dict[str, Any]]` | Inventory the trash newest-first (since 1.20.0; rich fields and read-only `CalibreDB.list_trash()` since 2.3.0): `{category, book_id, mtime, files, title, author, formats, restorable}` per entry across `.caltrash/b` and `.caltrash/f`. |
| `empty_trash()` | `int` | Permanently remove every trash entry and recreate the empty directories (since 1.20.0); returns the count. |
| `expire_trash(older_than=None)` | `int` | Remove trash entries older than the age (since 1.20.0; seconds or `timedelta`; upstream's 14-day default; `<= 0` expires all). Boolean and non-finite ages are refused. |
| `copy_format_from_trash(book_id, fmt, dest)` | `str` | Copy a trashed format file (stored under its bare extension in `.caltrash/f/<id>/`) out to `dest` (since 1.24.0); returns the absolute path. Pure filesystem; raises when the entry or file is missing. Accepts a string or an `os.PathLike[str]` destination. |
| `copy_book_from_trash(book_id, dest)` | `str` | Copy a trashed book directory (OPF sidecar, covers, format files) out to `dest` (since 1.24.0); returns the absolute path. Pure filesystem; raises when the entry is missing. Accepts a string or an `os.PathLike[str]` destination. |
| `move_format_from_trash(book_id, fmt)` | `bool` | Undelete one trashed format into its live book (since 1.24.0): re-registers the `data` row under the book's shared filename stem, places the file after the commit, queues FTS re-extraction, and removes the trash entry once only `metadata.json` remains. A conflicting format restore or layout operation requires a separate batch. Since 3.22.5 (issue #549) raises `ValueError` when another book shares the folder. |
| `move_book_from_trash(book_id)` | `None` | Restore the original ID and the metadata from the entry's OPF, including matching custom values, annotations, sorts, and UUID. Register formats and move the directory after commit. An occupied destination, on disk or claimed by another book, raises `ValueError` before anything commits; one that appears after the commit is kept, and the restore stays queued for retry. Since 2.19.3 (issue #248) an entry carrying a symlink or junction anywhere beneath it raises `ValueError` instead of promoting the untracked link into the live library (the rescue copy's faithful link-preserving semantics are untouched). |
| `delete_trash_entry(book_id, category)` | `bool` | Remove one trash entry outright (since 1.24.0; `category` is `'b'` or `'f'`). Irreversible; honest `False` when absent. |
| `add_data_file(book_id, relpath, data, *, replace=False, auto_rename=False)` | `str \| None` | Write one extra file into the book's `data/` directory (since 1.25.0, upstream `add_extra_files`): `data` is bytes or a source path, parents created, the relpath actually written returned. Existing target: `replace` overwrites, `auto_rename` writes beside it under `merge conflict[N]/` (upstream's layout), neither answers None. Pure filesystem: extra files have no database rows. Unsafe relpaths and pathless books raise. Since 1.28.1 the write goes through a temp file + atomic replace, so a failure part way cannot truncate an existing target (upstream 9.17's fix). Since 3.13.1 (issue #384) `replace=True` over a directory target raises the contract `ValueError` instead of surfacing `IsADirectoryError` from the atomic replace. Since 3.23.3 (issue #589) raises `ValueError` when another book shares the folder. |
| `rename_data_file(book_id, relpath, new_relpath, *, replace=False)` | `bool` | Move one extra file within `data/` (since 1.25.0): False when the source is absent or the target exists without `replace`. Unsafe paths and directory replacement targets raise `ValueError`. Since 3.23.3 (issue #589) raises `ValueError` when another book shares the folder. |
| `remove_data_files(book_id, relpaths)` | `dict[str, Exception \| None]` | Delete extra files from `data/` permanently (since 1.25.0; the recycle-bin mode is a GUI concept with no library-side form): `{relpath: None}` on success, the `OSError` per failure. Accepts the same names as `list_data_files()`, including ones Windows cannot store. Since 3.23.3 (issue #589) raises `ValueError` when another book shares the folder. |

#### OPF and annotation writes

| Member | Returns | Description |
|--------|---------|-------------|
| `merge_annotations(book_id, fmt, annotations_or_collection, *, user_type="local", user="viewer")` | `dict[str, int]` | Import into an existing book format and account. Newer timestamps win for each highlight UUID or bookmark title. Returns imported, unchanged, and skipped counts. |
| `merge_book_annotations(dest_id, src_ids, *, dry_run=False)` | `dict` | Copy the highlights and bookmarks of other books into `dest_id`, for use before removing duplicates (since 3.20.0, issue #513). Follows Calibre 9.22: each reader's annotations move only when both books hold the byte-identical file, the newest version of a highlight wins, and a bookmark whose title is taken at another position becomes `Title (2)`. The sources keep theirs, and last-read positions are not copied. Returns `written`, `carried` (per source, format, and reader: `written`, `unchanged`, `renamed`), and `uncarried` with a `reason`: `no_format`, `file_missing`, `file_differs`, or `unreadable`. Check `uncarried` before removing a source. A format added earlier in the same `batch()` counts. `dry_run=True` returns the same report without writing. `ValueError` for an unknown book, no sources, or `dest_id` among them, and when a move of either book's files is queued in the batch. |
| `delete_annotations(annot_ids)` | `int` | Tombstone active IDs, clear indexed text, and queue device synchronization. Boolean IDs raise `TypeError`. Returns the count changed. |
| `backup_metadata(book_ids=None, *, all_books=False)` | `dict` | Write OPFs for dirty, selected, or all books. Each successful per-book transaction clears its dirty entry. Returns written IDs, failures keyed by ID, and skipped IDs. |
| `set_metadata_from_opf(book_id, opf_source, *, cover=None, allow_case_change=False)` | `bool` | Apply supplied fields and matching custom columns in one batch. Retain the destination UUID. Inline XML may start with a BOM. Imported user category members match by value and location, preserving extra fields on existing entries. Cover paths from a supplied OPF file must stay below its directory. Accepts both publisher link map spellings, `publisher` and `publishers`. Since 3.13.1 (issue #384) a custom-column slot whose `#value#` is null is skipped, so a sparse OPF cannot wipe the destination book's populated columns. |
| `apply_opf_contributors(book_id, evidence, *, author_indices)` | `bool` | Set the authors from explicitly selected contributor records. See [OPF and export](#opf-and-export). |
| `reindex_annotations(book_ids=None)` | `int` | Rebuild both annotation FTS5 indexes from the annotations table in one transaction. Since 2.17.0 (issue #160) `book_ids` scopes the rebuild itself: in-scope annotations are rebuilt per row (indexed rows removed and reinserted through their stored text, rows the index is missing reinserted directly) and out-of-scope books stay untouched; presence comes from the `*_docsize` shadows, and a schema without them (`columnsize=0`, which neither Calibre nor cquarry produces) degrades to the library-wide rebuild. Out-of-band drift between stored text and indexed tokens still needs `book_ids=None`. `None` keeps the library-wide rebuild and returns the library-wide count. An empty list skips the rebuild and returns 0. Raises `ValueError` if either index is missing. |

#### Preferences and maintenance

| Member | Returns | Description |
|--------|---------|-------------|
| `fts_reindex_book(book_id, fmts=None)` | `int` | Queue a book's formats for FTS re-extraction and a pages rescan (since 1.24.0, upstream `reindex_fts_book`): `fmts=None` queues every catalogued format, explicit formats queue verbatim, already-queued pairs do not duplicate. Returns the inserted count; 0 when the sidecar is absent (nothing to write to). |
| `fts_reindex_all()` | `int` | Queue every catalogued format for re-extraction (since 1.24.0, upstream's `dirty_existing` sweep): the close cousin of upstream's delete-the-sidecar `reindex_fts` that keeps the index tables untouched and lets Calibre's extraction pool re-write every row through its own triggers. |
| `fts_queue_clear(book_id=None, fmt=None)` | `int` | Remove FTS extraction-queue entries (since 1.24.0): everything, one book's, or one pair (`fmt` without `book_id` raises). The queue half of upstream's `fts_unindex`/`remove_dirty`/`clear_all_dirty`; the index rows themselves are process-bound (the `books_text` delete triggers tokenize through Calibre's custom FTS5 tokenizer), so removing indexed text stays Calibre's job. |
| `write_metadata_db_prefs_backup()` | `str` | Write a JSON preferences snapshot beside the library database and return its path. Calibre rewrites this sidecar on GUI exit. |
| `maintain(*, vacuum=True, analyze=True, integrity_check=False, include_fts=True)` | `dict[str, Any]` | Vacuum / analyze / integrity-check the library DB and its attached FTS sidecar (since 1.24.0, upstream `backend.py` `vacuum` plus the two statements calibredb users run by hand; the notes DB stays out of scope). Returns `{vacuumed, analyzed, fts_attached, integrity_check, fts_integrity_check}`; the check rows are `["ok"]` on a healthy file and `None` when not requested. Raises `RuntimeError` inside `batch()` or mid-transaction (VACUUM cannot run in a transaction). |
| `set_preference(key, value, *, validate=False)` | `bool` | Typed upsert of one search-grammar preference row (since 1.24.0): `saved_searches`, `virtual_libraries`, `user_categories`, `grouped_search_terms` (each validated by key before anything lands), or `categories_using_hierarchy` (a list of category names), `categories_hierarchy_separators` (category -> separator from `HIERARCHY_SEPARATORS`, since 2.12.0, issue #147), `fts_enabled` (bool). Pass `validate=True` (since 2.2.0) to compile-check `virtual_libraries` or `saved_searches` expressions and reject syntax or cycle errors. Stored as one JSON row in Calibre's shape; an equal payload is an honest False. |
| `saved_search_add(name, expression, *, validate=False)` / `saved_search_delete(name)` / `saved_search_rename(old_name, new_name)` | `bool` | Single-entry saved-search mutations (since 1.24.0, the calibredb `saved_searches` parity item): add is a stripped upsert (with optional `validate=True` since 2.2.0), delete pops the exact stored spelling (an unknown name is an honest False), rename resolves case-insensitively to the stored spelling and REFUSES to overwrite an existing name where upstream silently overwrites. Since 2.19.4 (issue #251) add re-cases a case-variant entry instead of shadowing it (the engine resolves names case-insensitively), and rename's refusal folds case: renaming onto a case-variant of a DIFFERENT entry refuses, a case-only re-case of the same entry stays allowed. |
| `virtual_library_add(name, expression, *, replace=False, validate=True)` / `virtual_library_rename(old_name, new_name)` / `virtual_library_delete(name)` / `virtual_libraries_delete(names)` | `bool` / `int` | Single-entry and multi-entry virtual-library mutations (since 2.2.0): enforce non-empty names and the `*`-prefix guard, refuse overwrites unless `replace=True`, statically validate syntax and cycle safety when `validate=True`, and synchronize `virtual_lib_on_startup`, `virt_libs_order`, and `virt_libs_hidden` inside the same transaction. `virtual_libraries_delete(names)` fails loudly if any name is missing and returns the deleted count. |
| `plan_virtual_library_changes(...)` / `apply_virtual_library_plan(plan)` | `VirtualLibraryPlan` / `bool` | Preview and apply linked virtual-library edits. See [Virtual library management](#virtual-library-management-from-cquarryvirtual_libraries). |
| `mark_for_pages_recount(book_ids)` | `int` | Flag existing books for Calibre to rescan page counts. Accepts an ID, list, or tuple and returns the number newly queued. |
| `pages_needs_scan()` | `list[int]` | Return sorted IDs queued for a page count scan. |

Every state-changing mutation also inserts the book id into `metadata_dirtied` (`INSERT OR IGNORE`; the table's `UNIQUE(book)` keeps it one row per book), which is what tells Calibre to regenerate that book's sidecar `.opf` and re-push metadata to wireless readers on its next startup. No-op mutations queue nothing, and databases predating the table keep working (the insert is guarded by a cached existence check).

### Integrity (from `cquarry.integrity`)

Pure predicates over the cached rows; the one shared definition of "incomplete"
(mined from CalibreQuarry's `--audit` frontend). No SQL of their own; the two
cover checks resolve paths from cached book rows. The low-resolution
check reads image headers via `get_image_size()`. Every id list is sorted.

| Function | Returns | Description |
|----------|---------|-------------|
| `find_untagged(db)` | `list[int]` | Books carrying no tags. |
| `find_unrated(db)` | `list[int]` | Books with no rating (`None` or `0`). |
| `find_authorless(db)` | `list[int]` | Books with no authors, or only the `Unknown` placeholder. |
| `find_formatless(db)` | `list[int]` | Books with no catalogued format rows. |
| `find_coverless(db)` | `list[int]` | Books whose `has_cover` flag is unset (the catalogued answer). |
| `find_missing_cover_files(db)` | `list[int]` | Flag set but no cover file resolves on disk (empty `books.path` skipped; nowhere to look). |
| `find_failed_text_extraction(db)` | `dict[int, dict[str, str]]` | Return extraction errors grouped by book ID and format. Empty when the FTS sidecar has no recorded failures. |
| `find_missing_format_files(db)` | `list[int]` | Books with a missing catalogued format, using the bulk `format_path_index()`. Skips books with no valid path. |
| `check_library_disk(db, *, name_ignores=(), extension_ignores=(), parity=False, listing=None)` | `dict[str, list[dict[str, Any]]]` | The extra-side disk checks of upstream's `check_library` (since 1.24.0): one walk over the library tree, categorized findings (`extra_titles`, `extra_authors`, `malformed_paths`, `malformed_formats`, `extra_formats`, `extra_files`, `extra_covers`, `failed_folders`), each entry `{"book_id", "title_dir", "path"}` (plus `"error"` on failed folders; `book_id` 0 when the finding belongs to no catalogued book). The missing side is deliberately not re-answered by default (`find_missing_format_files`/`find_missing_cover_files` own it); with `parity=True` it is answered (below). POSIX case sensitivity assumed; the format-vs-unknown-file classifier is structural (a token extension minus the image/OPF/junk set), not upstream's curated book-extension list. At the library root, both modes ignore the `.calrelations` catalogue and CalibreQuarry's `.cq-quality-cache` and `.cq-quality-work` directories. With `parity=True`, return all twelve Calibre categories (adding `invalid_authors`, `invalid_titles`, `missing_formats`, `missing_covers`) and apply case-sensitive glob matching to ignored names. Since 3.18.0 (issue #504) `listing` reuses a caller's `LibraryListing` instead of reading the folders again; the findings are the same, and a listing of a different library raises `ValueError`. |
| `LibraryListing(db)` | `LibraryListing` | Folder listings of one library, each read from disk at most once, so your own checks and `check_library_disk()` can share one walk (since 3.18.0). `entries(path="")` returns a folder's `os.DirEntry` objects sorted by name; `path` is relative to the library root with `/` separators, and `""` is the root. A failed read is remembered and raises the same `OSError` each time. Absolute paths and `..` raise `ValueError`. Linked folders are followed. Nothing expires, so make a new listing after the library changes. |
| `find_deprecated_formats(db, formats)` | `list[int]` | Books whose whole format set sits inside the caller's deprecated set (case-insensitive). Pass a collection such as `["EPUB"]`. A bare `str` or `bytes` raises `TypeError`. cquarry owns the subset mechanism; what counts as deprecated is a curation opinion. Formatless books excluded. |
| `find_low_res_covers(db, min_dimension=500)` | `dict[int, tuple[int, int]]` | `{id: (w, h)}` for resolvable, parseable covers under the dimension floor. Missing files are `find_missing_cover_files`' answer; unreadable images are skipped. |
| `find_duplicate_books(db)` | `dict[tuple[str, str], list[int]]` | `(title.lower(), primary_author.lower())` groups with more than one member. |
| `find_duplicate_groups(db, *, keys=("title_author",), strict=True, tiebreak=None)` | `list[DuplicateGroup]` | Multi-key duplicate clustering (`title_author`, `fuzzy_title_author`, `isbn`, size-prefiltered `format_hash`) with deterministic canonical survivor ranking by metadata completeness or custom `tiebreak` fields (since 2.3.0). Each record carries `rule`, `key`, `book_ids`, and `canonical_id`. |
| `find_series_gaps(db)` | `dict[str, list[int]]` | `{series: [missing indices]}` composing `get_all_series()` and `detect_series_gaps()`. The default gap scan caps each series at index 1000. |
| `find_identifierless(db)` | `list[int]` | Books carrying no identifiers at all (since 1.17.0; promoted from Hermitage's inline Insights predicate). |
| `find_invalid_uuids(db)` | `list[int]` | Books whose `uuid` is empty or does not parse as a UUID (since 1.21.0; the reader degrades pre-`uuid`-column schemas to `""`, which reports honestly). |
| `find_sentinel_pubdates(db)` | `list[int]` | Books whose `pubdate` is the undefined-date sentinel `0101-01-01` (or the `0100-01-01` ancestor, the same pair the search engine treats as dateless; since 1.21.0). |
| `find_bad_language_codes(db)` | `list[int]` | Books linked to a language code that is not an ISO 639-2 code (not exactly three lowercase ASCII letters: bare names like `English`, two-letter codes, empty strings; since 1.21.0; shape check only, so a valid rare code never false-positives). |

#### Integrity reports

| Member | Returns | Description |
|--------|---------|-------------|
| `run_integrity_checks(db, *, checks=None, book_ids=None, min_cover_dimension=500, deprecated_formats=())` | `IntegrityReport` | Run named checks and return their findings in one shape. With no `checks`, every default check runs, plus `deprecated_formats` when that argument is given. An unknown check name or book ID raises `ValueError`. |
| `INTEGRITY_CHECKS` | `tuple[IntegrityCheck, ...]` | The available checks, each with `name`, `category` (`"metadata"`, `"sidecar"`, or `"disk"`), `description`, `default`, and `remediation`. Names match the functions above without `find_` or `check_`. Checks that read files are never defaults. `remediation` (since 3.23.0, issue #558) is a tuple of `WritableCalibreDB` method names that can settle some or all of what the check reports, and is empty when none can. They are names only: this module never writes. |
| `IntegrityReport` | Frozen report | `scope` (sorted IDs, or None for the whole library) and `results` in registry order. `to_dict()` gives JSON-compatible data. |
| `IntegrityCheckResult` | Frozen result | `check`, `category`, and `findings`. The `book_ids` property lists every book named by a finding. |
| `IntegrityFinding` | Frozen finding | `check`, `book_ids`, and `detail`, a sorted tuple of `(name, value)` pairs. `detail` is empty when the check's description already says everything. |

These checks fill `detail` (the last four since 3.23.0, issue #558):

| Check | `detail` |
| --- | --- |
| `low_res_covers` | `width` and `height` in pixels |
| `failed_text_extraction` | `format`, and `error`: the stored message |
| `duplicate_books` | `title` and `author`, the shared match key |
| `duplicate_groups` | `rule`, `key`, and `canonical_id` |
| `series_gaps` | `series`, and `missing`: the absent whole numbers |
| `library_disk` | `kind`, `path`, and `title_dir`, plus `error` when a folder could not be read |
| `bad_language_codes` | `codes`, and `suggested` in the same order: the code each one stands for, or None when the language map does not know it |
| `invalid_uuids` | `uuid`, and `reason`: `"empty"` or `"malformed"` |
| `missing_format_files` | `formats`, and `paths` in the same order, relative to the library |
| `sentinel_pubdates` | `pubdate` |

With `book_ids`, a check about one book reads only the selected books.
`duplicate_books`, `duplicate_groups`, `series_gaps`, and `library_disk` look
at the whole library and keep a finding that involves a selected book. Those
findings can name books outside the selection. Disk findings that belong to no
book appear only in a whole-library report.

```python
from cquarry.integrity import run_integrity_checks

report = run_integrity_checks(db, checks=["untagged", "series_gaps"])
for result in report.results:
    print(result.check, len(result.findings))
```

### Curation evidence (from `cquarry.curation`)

Read-only evidence for curating a batch. Records cite the books they came from,
and nothing here chooses a tag, an edition, or a value.

| Member | Returns | Description |
|--------|---------|-------------|
| `curation_dossiers(db, *, book_ids=None, query=None, max_books=200, max_tags=12, max_examples=5, max_neighbours=2, max_candidates=10)` | `tuple[CurationDossier, ...]` | One dossier per selected book, ordered by ID. Pass exactly one of `book_ids` and `query`. An unknown ID or a selection above `max_books` raises `ValueError`. |
| `author_precedents(db, authors, *, exclude_ids=(), max_tags=12, max_examples=5)` | `tuple[AuthorPrecedent, ...]` | How each named author's books are tagged, one record per stored author. Exclusion IDs may be any single-pass iterable of integers. `precedent_tags()` remains the plain list of names. |
| `find_similar_entities(db, kind, *, threshold=0.84, max_candidates=200)` | `SimilarEntities` | Pairs of stored names that may be two spellings of one thing (since 3.17.0). `kind` is `authors`, `publishers`, `series`, or `tags`. `threshold`, from 0.5 to 1, applies to `"spelling"` pairs. Pairs are for review and are never a reason to merge by themselves. An unknown kind or an invalid number raises `ValueError`. |

| Type | Attributes |
| --- | --- |
| `CurationDossier` | `book`, `precedents`, `series`, `candidate_count`, `candidates`; `to_dict()` |
| `HeldBook` | `book_id`, `title`, `authors`, `tags`, `series`, `series_index`, `formats`, `languages`, `publisher`, `pubdate`, `identifiers` |
| `AuthorPrecedent` | `query`, `author_id`, `author`, `match` (`"exact"` or `"folded"`), `book_count`, `tag_count`, `tags`, `examples` |
| `TagCount` | `tag`, `count` |
| `SeriesPlacement` | `series`, `index`, `book_count`, `before`, `after`, `conflict_count`, `conflicts` |
| `EditionCandidate` | `match` (`"exact"`, `"work"`, or `"ambiguous"`), `evidence`, `book` |
| `SimilarEntities` | `kind`, `threshold`, `entity_count`, `pair_count` (the full total), `pairs`; `to_dict()` |
| `SimilarEntityPair` | `reason`, `score`, `first`, `second` |
| `NamedEntity` | `entity_id`, `name`, `book_count` |

A `"folded"` author differs by accents and may be a different person. Two
people who share one stored name cannot be told apart, so check the examples.
An `"exact"` candidate shares an edition identifier and a title or author. A
`"work"` candidate shares the full title and an author. Anything weaker is
`"ambiguous"`, including titles that agree only up to a colon. Edition
identifiers are valid ISBNs in either length, ASINs, DOI, Goodreads, Google,
and OCLC. A shared classification number is never evidence. The count fields
are full totals when a list is shortened.

Similar pairs are ordered by reason, then by score:

| Reason | Meaning |
| --- | --- |
| `"same-words"` | Only word order, case, accents, or punctuation differ |
| `"same-letters"` | Only spacing differs as well, as in `Sci-Fi` and `SciFi` |
| `"spelling"` | The score reached `threshold` |
| `"contained"` | None of the above, but one name has every word of the other, as in `Tor` and `Tor Books`. A one-word name must come first in the longer one. Not reported for tags |

Names whose numbers or symbols differ, such as `Part 3` and `Part 4` or `C` and
`C++`, can only be `"contained"`. Two tags with the same parent compare by
their last part, and a tag is never paired with its own parent. The search can miss an unusual pair.

### Full-text evidence (from `cquarry.fulltext`)

`search_book_text()` returns an empty result both when nothing matches and when
nothing was indexed. These functions check an explicit scope and keep the two
apart. They read and hash each indexed format file, write nothing, and queue
nothing.

| Member | Returns | Description |
|--------|---------|-------------|
| `text_coverage(db, *, book_ids, formats=None, max_books=500)` | `TextCoverage` | Compare every catalogued format's extracted text with the file on disk. |
| `search_text_evidence(db, query, *, book_ids, formats=None, offset=0, limit=50, snippet_size=32, max_books=500)` | `TextSearchReport` | Search the extracted text and report whether the answer can be relied on. Matching ignores case, accents, and differences in white space. |

An empty scope, a blank query, an unknown ID, or a scope above `max_books`
raises `ValueError`.

| Type | Attributes |
| --- | --- |
| `TextSearchReport` | `query`, `outcome`, `total_matches`, `verified_matches`, `offset`, `limit`, `matches`, `coverage`; `to_dict()` |
| `TextMatch` | `book_id`, `format`, `status`, `snippet` |
| `TextCoverage` | `library_uuid`, `sidecar` (`"available"`, `"missing"`, or `"unreadable"`), `scope`, `formats`, `entries`, `uncovered_ids`; `counts`, `complete`, `to_dict()` |
| `FormatTextEvidence` | `book_id`, `book_uuid`, `format`, `status`, `reason`, `indexed_sha1`, `indexed_size`, `indexed_at`, `text_sha1`, `source_sha1`, `source_sha256`, `source_size` |

| Status | Meaning |
| --- | --- |
| `verified` | Extracted from the bytes now on disk, and the text is intact |
| `dirty` | Queued for extraction |
| `stale` | The file changed after extraction |
| `failed` | Calibre recorded an extraction error |
| `absent` | No extraction is recorded, which also covers a file with no text |
| `unreadable` | The format file could not be read |
| `unsupported` | A comic format, which Calibre does not extract |
| `unknown` | The recorded hashes or the index cannot be checked |

The outcome is `"found"` when a verified format matches, and `"no_matches"`
only when every scoped book and format is verified. Anything else is
`"inconclusive"`. The answer is about Calibre's extraction, which can itself
lose or garble text.

### Metadata graph (from `cquarry.graph`)

Exact links from the catalogue's own link tables. Similar names stay separate
nodes, a dotted tag is one node with no parent, and no relationship is inferred.

| Member | Returns | Description |
|--------|---------|-------------|
| `metadata_graph(db, seeds, *, hops=1, fields=None, book_ids=None, max_nodes=500, max_links=100, max_seconds=None)` | `MetadataGraph` | Walk outward from the seeds. One hop goes from books to entities or from entities to books. `max_links` applies to one node in one field. |
| `linked_nodes(db, ref, field=None, *, book_ids=None, offset=0, limit=100)` | `LinkPage` | Page through one node's direct links in a fixed order. |
| `find_entities(db, field, label)` | `tuple[GraphNode, ...]` | Every entity whose label matches, ignoring case and accents, exact label first. More than one result means the name is ambiguous. |

| Type | Attributes |
| --- | --- |
| `NodeRef` | `kind` (`"book"`, `"authors"`, `"series"`, `"publisher"`, `"tags"`, `"languages"`, or a custom `#label`), `id` |
| `GraphNode` | `ref`, `label`, `uuid` (books only) |
| `GraphEdge` | `id`, `book_id`, `target`, `link_id`, `position`, `index` |
| `MetadataGraph` | `library_uuid`, `scope`, `seeds`, `nodes`, `edges`, `coverage`, `truncated`, `limits`; `complete`, `to_dict()` |
| `TruncatedLinks` | `ref`, `field`, `shown`, `total` |
| `LinkPage` | `library_uuid`, `ref`, `field`, `offset`, `total`, `edges`, `nodes` |

IDs are valid only within the library named by `library_uuid`. Unknown nodes,
fields, and book IDs raise `ValueError`. `book_ids` limits every step of the
walk. Custom columns appear when Calibre stores their values as shared rows.
The catalogue records no contributor roles, so none are given.

### Expected series (from `cquarry.expected_series`)

Compares the library with a series list you supply. `find_series_gaps()` still
answers the narrower question about numbers already held.

| Member | Returns | Description |
|--------|---------|-------------|
| `compare_expected_series(db, expected, *, confirmations=(), as_of=None, max_age_days=None)` | `SeriesCoverage` | One result per expected entry, plus unexpected books and a completeness answer when the evidence supports one. Since 3.13.1 (issue #386) a `datetime` `as_of` normalizes to its date and a non-date one raises `TypeError`. |

| Type | Attributes |
| --- | --- |
| `ExpectedSeries` | `name`, `source`, `checked` (date or None, datetimes become calendar dates), `entries`, `authors=()`, `exhaustive=False` (must be a real boolean since 3.13.1, issue #386); `to_dict()`, `from_dict()` |
| `ExpectedEntry` | `key`, `title`, `position=""`, `order="core"` (or `"optional"`, `"branch"`, `"alternate"`), `release="unknown"` (or `"released"`, `"announced"`, `"cancelled"`), `identifiers=()`, `authors=()`, `excluded=""` |
| `Confirmation` | `key`, `book_id` (a real integer since 3.13.1, issue #386: booleans raise `TypeError`), `relation="equivalent"` (or `"contains"`) |
| `SeriesCoverage` | `library_uuid`, `series`, `entries`, `unexpected`, `wanted`, `covered`, `complete`, `blockers`; `to_dict()` |
| `EntryCoverage` | `entry`, `holding`, `matches` |
| `SeriesMatch` | `evidence`, `numbering`, `book` |

`holding` is `"held"` (shared edition identifier), `"confirmed"`, `"contained"`,
`"other_edition"` (same title and author), `"ambiguous"`, or `"absent"`.
`numbering` compares the library's own number with the expected position.
`"differs"` is a metadata problem, not a missing book.

`complete` is None unless the list is exhaustive and dated, every core entry has
a known release status, and no wanted entry is ambiguous. `blockers` lists what
is missing. `wanted` counts released core entries that are not excluded.

```python
from datetime import date

from cquarry.expected_series import ExpectedEntry, ExpectedSeries

expected = ExpectedSeries(
    name="Example Saga",
    source="publisher's series page",
    checked=date(2026, 12, 1),
    entries=(ExpectedEntry("1", "First Book", position="1", release="released"),),
    authors=("Example Author",),
)
```

### Reading-state snapshots (from `cquarry.reading_state`, since 3.1.0)

What reading state exists for one book format, tied to the bytes on disk. Nothing
here writes, and no verdict gates a write.

| Member | Returns | Description |
|--------|---------|-------------|
| `snapshot_reading_state(db, book_id, fmt, *, include_payload=False)` | `ReadingStateSnapshot` | Presence, counts, and coverage for the format. `include_payload=True` adds anchors, annotation rows, and last-read rows (the reviewed local export). Unknown book raises `ValueError`; unknown format raises `ValueError` with the available names. |
| `snapshot_digest(snapshot)` | `str` | Deterministic SHA-256 over exactly what the snapshot captured; a summary snapshot does not commit to payload it never retained. Raises `ValueError` for text that cannot be encoded as UTF-8. |
| `diff_reading_state(old, new, mapping)` | `ReadingStateDiff` | Grades an old-to-new CFI map (`None` = known unmappable; absent = unassessed) between two payload snapshots. Any unmappable or unassessed live anchor, last-read included, is `hold_required`. |
| `format_replacement_impact(db, book_id, fmt)` | `ReplacementImpact` | The pre-flight check: `"none"`, `"recorded_state"`, `"live_positions"`, or `"unknown"` (a source table could not be read, so presence cannot be answered). |

| Type | Attributes |
| --- | --- |
| `ReadingStateSnapshot` | `book_id`, `book_uuid`, `format`, `format_digest`, `format_state` (`"verified"`/`"absent"`/`"unreadable"`), `sources`, `annotations_split`, `annotations_kinds`, `anchors`, `annotations_payload`, `last_read_payload` (all three None unless included); `annotations_dirty` (book-scoped property; the dirtied table has no format column), `counts`, `to_dict()` |
| `SourceCoverage` | `source`, `status` (`"available"`/`"table_missing"`/`"unreadable"`), `count`, `detail`; `to_dict()` |
| `LiveAnchor` | `kind`, `cfis`, `identity`, `live`; `to_dict()` |
| `ReplacementImpact` | `book_id`, `book_uuid`, `format`, `format_digest`, `impact`, `counts`, `sources`; `to_dict()` |
| `ReadingStateDiff` | `verdict` (`"unchanged"`/`"applicable"`/`"hold_required"`), `mapped`, `unmappable`, `unassessed`, `orphans`, `holds`; `to_dict()`. The four counts are CFIs, not anchors: one highlight with a start and an end is two. |

`counts` never contains text and is the same in summary and payload modes. Sources
are the `annotations`, `last_read_positions`, `book_storage`, and
`annotations_dirtied` tables; a missing or unreadable table is that source's
status, never an empty answer (#285).

### Passage locators (from `cquarry.locators`, since 3.1.0)

One passage in one exact representation, verified against the bytes on disk.
Resolution is injected: cquarry never parses book markup.

| Member | Returns | Description |
|--------|---------|-------------|
| `make_locator(*, book_uuid, format, representation_digest, anchor, library_uuid=None, extraction_version=None, quote=None, max_quote_chars=1000, max_context_chars=200)` | `PassageLocator` | Total construction: malformed digests, unparseable CFIs, oversize quotes, unstated quote conventions, non-finite coordinates, and witness mismatches raise (`TypeError` for wrong types, `ValueError` otherwise). Since 3.23.4 (issue #580) a CFI range may have an endpoint without a step, as `build_cfi_range()` writes. |
| `Representation(book_id, format, digest, path)` | plain class | The exact representation a locator pins: the book's numeric id, the format code, the file's SHA-256, and its path. |
| `AnchorResolver` | protocol | The caller-injected resolver `verify_locator()` calls for each anchor: `resolver(anchor, representation, locator)` returns a `ResolverAnswer(outcome, passages, detail)` with `"resolved"`/`"unresolved"`/`"ambiguous"`/`"unsupported"`. |
| `verify_locator(db, locator, resolvers=None, *, check_text_index=True)` | `LocatorVerification` | Reads the file once: SHA-256 must match (`"stale"` otherwise), the extraction index's freshness is checked, then a registered resolver must resolve uniquely and the quote witness must match. Since 3.13.1 (issue #385) a format queued in `dirtied_formats` before its first extraction reports `text_index="dirty"` (not `"absent"`, matched case-insensitively). |
| `locators_from_snapshot(db, snapshot, *, extraction_version=None, max_quote_chars=1000)` | `tuple[PassageLocator, ...]` | One locator per live payload anchor whose CFI parses as EPUB CFI; requires payloads and a verified format digest. The positive integer quote limit is validated even for an empty snapshot. Since 3.13.1 (issue #385) lone surrogates in stored `highlighted_text` raise `ValueError` instead of a raw `UnicodeEncodeError`. |
| `utf16_units(text, index)` / `codepoint_index(text, units)` | `int` | Offset-convention conversions between code points and UTF-16 units; a mid-surrogate offset raises `ValueError`. |
| `href_key(href)` | `str` | Comparison key for a spine href: percent-decoded, fragment-free, opaque to content. |
| `to_readium_locator(locator)` | `dict` | Advisory Readium Locator-shaped projection (since 3.14.0, issue #392). The book is named by URN and the quote and its context become the `text` object. PDF locators include a physical page fragment and position in `locations` and any recorded coordinates in the `cquarry` extension. |
| `anchor_identity(anchor)` | `str` | Position-only canonical key for receipts and reanchor maps. |

| Type | Attributes |
| --- | --- |
| `PassageLocator` | `book_uuid`, `format`, `representation_digest`, `anchor`, `library_uuid`, `extraction_version`, `quote`; `digest()`, `to_dict()` |
| `Anchor` (union) | `EpubCfi(cfi)`, `EpubTextOffset(spine_index, offset, offset_convention, href=None)`, `PdfPage(page, printed_label=None, coordinates=None)`, `DjVuPage(page)` |
| `BoundedQuote` | `text`, `offset_convention` (`"code_points"` or `"utf16_units"`), `witness_digest` (SHA-256 of the text), `before=None`, `after=None` (bounded context since 3.14.0, omitted from the serialized form and the digest when absent); `to_dict()` |
| `ResolverAnswer` | `outcome` (`"resolved"`/`"unresolved"`/`"ambiguous"`/`"unsupported"`), `passages`, `detail` |
| `ResolvedPassage` | `text`, `offset_convention`, `offset=None` |
| `LocatorVerification` | `locator`, `status` (`"verified"`/`"stale"`/`"ambiguous"`/`"unresolved"`/`"unsupported"`/`"unknown"`), `reason`, `representation_state`, `text_index` (`"aligned"`/`"stale"`/`"absent"`/`"dirty"`/`"failed"`/`"unreadable"`/`"not_checked"`), `resolved`; `to_dict()` |

Printed page labels are recorded, never inferred. `resolvers` is one callable for
every anchor kind or a mapping by anchor type; without a resolver the status is
`"unsupported"` with representation facts still verified.

### Annotation observations (from `cquarry.observations`, since 3.2.0)

The additive canonical observation schema beside the unchanged Calibre-parity
annotation reads.

| Member | Returns | Description |
|--------|---------|-------------|
| `observe_annotations(db, *, book_ids=None, user_type=None, user=None, include_text=False)` | `ObservationSet` | Canonical records for the annotation surface. The default carries metadata and locators only; `include_text=True` adds the bounded excerpt and the note. Unknown book ids raise `ValueError`. Since 3.13.1 (issue #385) `book_ids` may be any iterable including a generator (it used to exhaust itself in validation and answer an empty scope), and the returned `ObservationSet` records its capture shape (`include_text`, `user_type`, `user`). Since 3.13.9 (issue #413) a lone surrogate in stored text surfaces as the contract `ValueError` (from the witness and from `digest()`), never a raw `UnicodeEncodeError`. Since 3.23.2 (#582), captured notes are also checked before observations are returned. |
| `compare_observations(before, after)` | `ObservationDiff` | Identity-keyed comparison. Removals from an incomplete `after` are `removed_partial`, never deletions; representation-digest changes are reported separately, each carrying its identity key. Note and excerpt comparisons need `include_text` snapshots. Since 3.13.1 (issue #385) the recorded capture shape drives the classification: differing `user`/`user_type` filters make out-of-filter absences `removed_partial`, never deletions, and the capture-mode `capture_scope` kind fires only on a recorded `include_text` change, so clearing the last note between two text-capturing snapshots reports `note`. Adding or clearing an excerpt between two text-capturing snapshots reports `excerpt`. |
| `to_web_annotation(observation)` | `dict` | Conservative W3C projection (advisory only): id, type, motivation for the two known kinds, body values when present. Recorded CFIs ride as a `sourceLocator` extension without selector semantics; unknown kinds, styles, and fields are omitted, and no conformance is claimed. |

| Type | Attributes |
| --- | --- |
| `ObservationSet` | `observed_at` (UTC ISO of the capture), `coverage`, `observations`, `text_truncated`, `scope`, `include_text=False`, `user_type=None`, `user=None` (the recorded capture shape, since 3.13.1 issue #385, carried by `digest()` and `to_dict()`); `complete`, `digest()`, `to_dict()` |
| `AnnotationObservation` | `identity`, `kind`, `locator`, `style`, `note` (None without text), `excerpt` (None without text), `created` (as recorded, ISO when the row is an epoch), `tombstone`, `unknown_fields`; `to_dict()` |
| `ObservationIdentity` | `book_uuid`, `format`, `representation_digest`, `user_type`, `user`, `native_id`, `row_id` (local alias, never identity); `key`, `to_dict()` |
| `CapturedExcerpt` | `text`, `witness_digest` (SHA-256 of the exact text), `start_cfi`, `end_cfi`; `to_dict()` |
| `ObservationDiff` | `added`, `removed`, `removed_partial`, `changed`, `digest_changed` (each entry carries its identity key); `to_dict()` |
| `ObservationChange` | `key`, `kinds` (subset of `note`/`style`/`locator`/`tombstone`/`created`/`excerpt`/`capture_scope`), `before`, `after` |

### Safe evidence projection (from `cquarry.safe_export`, since 3.2.0)

The separate, explicitly safe profile; the Calibre-parity exports stay verbatim.

| Member | Returns | Description |
|--------|---------|-------------|
| `escape_markdown_literal(text)` | `str` | One untrusted run rendered literally: line-start structure, inline specials, GFM tables and tilde fences, wiki/transclusion shapes, HTML, control characters, and the invisible bidi/separator characters all lose their powers. |
| `render_safe_markdown(observations, *, heading=None)` | `str` | A reading journal from observation records: escaped quotes with witness lines, escaped notes with their own witnesses. A note that cannot encode as UTF-8 raises `ValueError` (since 3.23.2, issue #582). |
| `render_safe_note_html(db, colname, item_id, *, max_attachment_bytes=2 MiB, max_total_attachment_bytes=16 MiB)` | `SafeNoteExport` or None | The safe companion to `export_note_html`: stored note HTML rebuilt from a tag allowlist, event handlers/script content/remote resources/link targets gone, bitmap `calres://` images (png/jpeg/gif/webp only) inlined only as bounded `data:` URIs charged per emission. `item_id` must be an integer and the caps positive integers. None when the note is absent, mirroring the parity exporter. |

| Type | Attributes |
| --- | --- |
| `SafeNoteExport` | `html`, `inline_bytes` (emitted data-URI characters, charged per reference since 3.6.0), `coverage`; `to_dict()` |
| `NoteCoverage` | `kind` (`"active_content_dropped"`, `"remote_resource_dropped"`, `"attachment_oversize"`, `"attachment_missing"`, `"attachment_malformed"`, `"attachment_unreadable"`, `"attachment_not_image"`, `"total_budget_exceeded"`, `"unknown_tag_flattened"`, `"attribute_dropped"`, `"markup_dropped"`), `detail`; `to_dict()` |

### Write recovery (from `cquarry.write` and `cquarry.recovery`, since 3.3.0; every deferred write since 3.5.0)

| Member | Returns | Description |
|--------|---------|-------------|
| `WritableCalibreDB.recovery_status()` | `tuple[RecoveryReport, ...]` | Classify every unresolved journal against the real files and rows; forged or symlinked records and a non-directory journal root hold instead of crashing (3.6.0). Refuses inside `batch()` (3.6.0). Reads only. |
| `WritableCalibreDB.recover_interrupted()` | `tuple[RecoveryReport, ...]` | Restore converged-before transactions to their recorded prior state, replay a committed queue's uninstalled work forward (idempotent, the way a retried flush always was), reap converged-after records, and leave held records untouched. Multi-op journals take the strictest per-op verdict (3.6.0). Refuses inside `batch()`. Idempotent. Since 3.23.3 (issue #589) a record is held when its remaining work would reach a folder that another book now uses: repair the catalogue and call it again. |
| `WritableCalibreDB.acknowledge_held(tx_id)` | `bool` | The sanctioned human escape for a held record: its bytes move to `<tx>.acknowledged` (kept on disk, no longer scanned). `tx_id` must be a single safe path component (ValueError otherwise, 3.6.0). False when the id names no live journal. Refuses inside `batch()`. |

| Type | Attributes |
| --- | --- |
| `RecoveryReport` | `tx_id`, `library_uuid`, `created`, `ops`, `verdict` (`"converged_before"`/`"converged_after"`/`"held"`/`"recovered"`), `reasons`, `foreign`; `to_dict()` |
| `RecoveryOp` | `kind` (`"format_swap"`, `"path_repair"`, `"opf_write"`, `"format_create"`, `"book_stage"`, `"file_create"` (since 3.21.0, a book merge's extra files), or the queue kinds `"relayout"`, `"cover_write"`, `"cover_remove"`, `"format_remove"`, `"format_sweep"`, `"format_restore"`, `"trash_cleanup"`, `"book_restore"`, `"original_save"`, `"original_restore"`, `"book_removal"`), `book_id`, `fmt`, `stage`, and the fields its kind uses (the rest are None or empty); `to_dict()`. Swaps: `target_rel`, `old_sha256`, `new_sha256`, `new_size`, `backup_rel`, and since 3.6.0 `old_size`, `original_rel`, `stage_dir_rel`. Moves: `old_rel_dir`, `new_rel_dir`, `renames`, `new_stem`. Queue work: `mode`, `name`, `dir_rel`, `src_rel`, `dest_rel`, `entry_rel`, `consumed_rel`, `stage_rel`, `original_fmt`, `witness_value`. Creation: `files`, `created_dirs` |
| `RecoveryPendingError` | Raised when a write names a book an unresolved journal covers (a writer's own mid-batch staging records never block its own verbs), or any journal is unreadable. Since 3.13.2 the guard also covers `refresh_format_sizes()`, the trash verbs, the data-file verbs, and `restore_database()`'s real `scan_journals()` gate; `acknowledge_held()` refuses a symlinked journal path, journal ids carry a monotonic creation sequence, and a rename-only `update_path()` journals its renames like any other repair |

### Interrupted-transaction inspection (from `cquarry.recovery`, since 3.3.0)

| Member | Returns | Description |
|--------|---------|-------------|
| `interrupted_transactions(db)` | `tuple[dict, ...]` | The read-side recovery plan: one JSON-ready record per unresolved journal with its verdict and reasons, classified exactly as the writer would. Never blocks a read, never writes. The report types re-export here since 3.6.0. |

### Preservation receipts (from `cquarry.preservation`, since 3.4.0)

| Member | Returns | Description |
|--------|---------|-------------|
| `make_receipt(*, library_uuid, record_uuid, action, outcome, objects=(), predecessors=(), started=None, completed=None, tool=None, facts=None, claims=None, invariants=(), approval_plan_digest=None, recovery_ref=None, idempotency_key=None, event_id=None, superseded_by=None)` | `EventReceipt` | Total construction: unknown actions/outcomes/algorithms, bad digests, escaping or credential-shaped fields (at any depth, since 3.6.0), non-ISO timestamps, malformed invariants, non-receipt object entries, and unserializable payloads raise; an idempotency key and event id are minted when absent. |
| `supersedes(original, *, correction, **builder_kwargs)` | `EventReceipt` | A correction receipt naming the event it supersedes; identity and action inherit, and `builder_kwargs` pass to `make_receipt()` and win. History is append-only. |
| `PreservationStore(path)` | store | The append-only JSONL ledger at the caller-configured path. `append(receipt, *, library_uuid=None)` returns the event ID and refuses duplicates, missing predecessors, foreign events, self- or dangling-superseding receipts, and unknown schema versions; `read(*, library_uuid=None, record_uuid=None)` reports torn lines (torn UTF-8, NaN constants, and unhashable ids included since 3.6.0), foreign lines, and duplicates as coverage; `chain_digest(*, library_uuid)` gives tamper evidence; `export_events(*, library_uuid)` and `import_events(blob, *, library_uuid)` move canonical JSONL without executing anything, and `import_events()` checks predecessor and supersede order before the first append, so a refusal anywhere leaves the ledger untouched (3.6.0). |
| `PreservationStore.verify(*, library_uuid, db=None, fixity_mode="full")` | `LedgerVerification` | One structured pass over the ledger returning a frozen `LedgerVerification` (`path`, `library_uuid`, `valid`, `receipt_count`, `chain_digest`, `findings`, `fixity_checked`, `fixity_mode`, `fixity_objects_skipped`, `.to_dict()`). Every defect is collected, never first-error: `LEDGER-TORN`, `LEDGER-SCHEMA`, `LEDGER-DUPLICATE-EVENT`, `LEDGER-IDEMPOTENCY-REUSE`, `LEDGER-MISSING-PREDECESSOR`, `LEDGER-FORWARD-REF`, `LEDGER-PREDECESSOR-CYCLE` (once per cycle, across every predecessor edge), `LEDGER-SUPERSEDE-SELF`, `LEDGER-SUPERSEDE-DANGLING`, `LEDGER-SUPERSEDE-DUPLICATE`, `FIXITY-UNSAFE-REF` (lexically unsafe OR escaping the library through a link), `FIXITY-MISSING`, `FIXITY-MISMATCH`, `FIXITY-SIZE-MISMATCH` (stat mode), `FIXITY-UNREADABLE`. `LEDGER-FOREIGN` is informational and never breaks validity. Each finding is a frozen `LedgerFinding(code, line, event_id, detail)`. With `db` given, each ACTIVE object's bytes are checked through link-refusing containment (read-only; the ledger and database untouched): only the latest non-superseded verified receipt per object with both a digest and a storage reference is consulted, so a replaced format or superseded correction no longer fails fixity against history, and the skipped count rides `fixity_objects_skipped`; `fixity_mode="stat"` (issue #393) verifies containment, presence, and recorded byte size via lstat alone with no payload byte read, recorded on `fixity_mode` so a structural pass is never mistaken for cryptographic fixity. `valid` means no defect-class findings; findings branch on codes, never prose. |
| `check_plan(receipt, plan_digest)` | `str` or None | None when the receipt carries this plan's approval; otherwise the stale-plan or missing-approval reason. |
| `receipt_digest(payload)` | `str` | SHA-256 over the canonical serialization; tamper evidence only. |
| `synthetic_vectors()` | `list[dict]` | The six-receipt acceptance chain (import, stamp, repair, replace, rejected repair, restoration) with pinned digests for consumer schema-drift detection. |
| `to_premis_summary(payload)` | `dict` | A PREMIS-aligned structural view; advisory, no conformance claim. |

| Type | Attributes |
| --- | --- |
| `EventReceipt` | `schema_version`, `event_id`, `idempotency_key`, `library_uuid`, `record_uuid`, `action`, `outcome`, `objects`, `predecessors`, `started`, `completed`, `tool`, `facts`, `claims`, `invariants`, `approval_plan_digest`, `recovery_ref`, `superseded_by`; `to_payload()`, `digest()` |
| `EventObject` | `object_id`, `algorithm="sha256"`, `digest`, `size`, `storage_ref`, `provenance="verified"`; `to_dict()` |
| `LedgerCoverage` | `path`, `lines`, `torn_lines`, `foreign_lines`, `duplicate_events`, `receipts`; `to_dict()` |
| `LedgerFinding` | `code`, `line`, `event_id`, `detail`; `to_dict()` |
| `LedgerVerification` | `path`, `library_uuid`, `valid`, `receipt_count`, `chain_digest`, `findings`, `fixity_checked`, `fixity_mode`, `fixity_objects_skipped`; `to_dict()` |
| `ACTIONS` / `OUTCOMES` / `OBJECT_ALGORITHMS` / `SCHEMA_VERSION` | The receipt vocabulary constants |

### The relationship catalogue (from `cquarry.relations` and `cquarry.writerelations`, since 3.10.0)

The opt-in bibliographic relationship catalogue in `.calrelations/relations.db`.
Read-only code never imports the writer; the writer never touches
`metadata.db`. A missing or foreign-schema sidecar is recorded coverage
(`available is False`), never an empty answer, and every read that needs the
store raises a `ValueError` that says so. Since 3.13.9 (issue #409) a corrupt
or foreign sidecar is recorded coverage too, catalogue URIs survive `#`/`%`/`?`
library paths, `initialize()` refuses symlinked catalogue paths, and nested
`batch()` calls isolate through savepoints: a failed inner body rolls back its
own writes and the outer batch commits what it wrote after catching the
failure.

| Member | Returns | Description |
|--------|---------|-------------|
| `sidecar_path(library_path)` | `Path` | The catalogue file under the library's `.calrelations/` directory. |
| `schema_sql()` | `str` | The v1 schema DDL. |
| `RelationStore(library_path)` | store | The read surface, usable as a context manager (`close()` otherwise). `available` and `unusable_version` report coverage, and `store_identity()` returns both with the path. Reads: `entity(entity_id)`, `entities(level=None)`, `relationships_for_entity(entity_id, *, direction="both")`, `candidates(status=None)`, `aliases_for_digest(digest)`, `bindings_for_book(book_uuid)`, `bindings_for_entity(entity_id)`, `dossier(book_uuid)` (one batched read per table since 3.14.0), `graph(*, max_nodes=500)` (bounded projection with a truncation flag covering every section; negative or boolean `max_nodes` raises), and `evidence_digest()` (claim content only: `created`/`decided` stripped and the rows re-ordered by claim identity, so identical claim sets digest identically regardless of creation order, #410). |
| `WritableRelationStore(library_path)` | writer | `initialize(*, exist_ok=False)` creates the v1 sidecar (refusing a foreign file; links refused outright). Every mutation runs inside `with store.batch() as writer:`; the gate refuses missing or foreign-schema catalogues before the body runs, takes the write lock on outermost entry, and commits only on a clean outermost exit. A successful nested batch remains subject to outer rollback. Vocabulary is enforced with strict `ValueError`s. |
| writer verbs | ids | `mint_entity(level, *, evidence, provenance, effective_date=None)` (minted UUID4 ids only), `bind(book_uuid, entity_id, *, evidence, provenance)`, `relate(kind, source_id, target_id, *, evidence, provenance, uncertain=False, effective_date=None)`, `propose_candidate(kind, subject_id, object_id, *, evidence, provenance)`, `decide_candidate(candidate_id, decision, *, provenance, note=None, evidence=None)` (a decided candidate never flips), `record_byte_alias(digest_a, digest_b, *, provenance)`. |
| `LEVELS` / `RELATIONSHIPS` / `CANDIDATE_STATUSES` / `SCHEMA_VERSION` / `SIDECAR_DIR` / `SIDECAR_NAME` | constants | The vocabularies and layout facts. |
| record dataclasses | frozen | `EntityRecord` (`entity_id`, `level`, `effective_date`), `BindingRecord` (`book_uuid`, `entity_id`), `RelationshipRecord` (`relationship_id`, `kind`, `source_id`, `target_id`, `uncertain`, `effective_date`), `CandidateRecord` (`candidate_id`, `kind`, `subject_id`, `object_id`, `status`, `note`, `decided`), `ByteAliasRecord` (`alias_id`, `digest_a`, `digest_b`). All carry `provenance`, `created`, and `.to_dict()`, and all but `ByteAliasRecord` carry `evidence`. |

### Edition-bound citations (from `cquarry.citations`, since 3.11.0)

| Member | Returns | Description |
|--------|---------|-------------|
| `build_citation_record(row, *, edition_entity_id=None, contributors=None, edition=None)` | `CitationRecord` | Normalize one hydrated book row into a citation record keyed `cit-<uuid8>-<entity8>` (or `-unbound`). `contributors` carries the caller's `cquarry.opf.OPFContributor` evidence (since 3.14.0, issue #420): MARC relators trl/edt/ill/nrt match case-insensitively and map to translators/editors/illustrators/narrators. The catalogue row supplies authors and OPF author roles are skipped. Unknown roles, sentinel names, and invalid series indices produce loss entries. `edition` accepts text or `None`. Binary author names and non-text edition values raise `TypeError`. Malformed key components raise `ValueError`. |
| `to_csl_json(record)` | `dict` | CSL-JSON with absent facts as ABSENT KEYS; role arrays, `edition`, and `citation-key` ride only when populated (the key always exists). |
| `to_bibtex(record)` | `str` | The conservative BibTeX projection: `editor`/`translator` carry the standard fields (illustrators and narrators ride the CSL-JSON projection only), `edition` when present, and months render as the standard unenclosed three-letter macros (`month = jun`, #420). |
| `citation_losses(record)` | `tuple[str, ...]` | The explicit missing/uncertain list accumulated at build time. |
| `records_for_books(rows, *, entity_for_uuid=None)` | `list[CitationRecord]` | One record per row, with the #388 manifestation entity ids supplied as a uuid -> entity-id mapping. |
| `CitationName` / `CitationRecord` / `SENTINEL_VALUES` | types | `CitationName(family, given, literal)`; `CitationRecord` carries `key`, `book_uuid`, `edition_entity_id`, `title`, `authors`, `publisher`, `issued`, `language`, `isbn`, `doi`, `series`, `series_index`, `edition`, the role tuples `translators`, `editors`, `illustrators`, and `narrators`, and `losses`; `SENTINEL_VALUES` names the suppressed placeholder strings. |

### The version repository (from `cquarry.versionrepo`, since 3.12.0)

The opt-in, separately rooted store for retained representations. The root is
refused inside a Calibre library at any depth (symlinks resolved before the
ancestor walk, #407); objects are content-addressed by their own SHA-256,
deduplicated only within one root, and only after the stored bytes are
re-read and verified. A manifest's word is never proof: every `storage_ref`
resolves through link-refusing containment (#407), and since 3.14.0 (#419)
each manifest carries an OCFL-style `<id>.json.sha256` digest sidecar written
as the final atomic step of `acquire()` and `set_role()`; `verify()` reports
`MANIFEST-DIGEST-MISMATCH` as a defect and a missing sidecar as informational
on repositories that predate it.

A missing or foreign root is recorded on the handle instead of raising:
`available`, `unusable_reason`, `repository_uuid`, and `root`. The verbs then
raise `VersionRepoError` with that reason.

| Member | Returns | Description |
|--------|---------|-------------|
| `initialize_repository(root)` | `Path` | Create the root, refusing a non-directory, a non-empty directory, and any directory inside a Calibre library. |
| `VersionRepo(root)` | repo | `acquire(*, book_uuid, fmt, source_path, role, provenance="verified", library_uuid=None, predecessor=None, receipt_digests=(), note="")` (single-pass: the source streams into staging while it is hashed, #415; the format token, book UUID, and receipt digests are validated, #407/#408), `set_role(version_id, role, *, note="")` (terminal `master`/`rejected`; malformed manifests raise), `manifest(version_id)`, `history(book_uuid)` (newest first, `version_id` ascending on ties, #408), `verify(*, book_uuid=None)` (every active object byte-checked; book-scoped runs never flag other books' objects as prune candidates, #407), `diff(version_id_a, version_id_b)`, `retention_plan(*, book_uuid=None)` (DRY RUN ONLY, `shared_with_versions` lists each other version once in sorted order, per-object sharing, #408), `restore_plan(version_id, target_dir)`, `restore(version_id, target_dir)` (digest-verified new files; a mid-copy failure leaves nothing behind, #407/#408). |
| `VersionRepo.acquire_from_bag(bag_dir, *, book_uuid, role, fmt=None, provenance="verified", library_uuid=None, predecessor=None, receipt_digests=(), note="")` | `dict` | Store one payload file of a BagIt bag as a new version (since 3.24.0, issue #595). The bag must pass the full `verify_bag()` check, and the copied bytes are compared with its manifests again. `fmt` picks the file with that extension. Without it the bag must hold one payload file, and its extension in upper case becomes the format. Any bag that verifies is accepted, including one whose only digests are MD5. The other arguments are those of `acquire()`. Every refusal raises `VersionRepoError` and records nothing. |
| `export_version_bag(repo, version_id, destination, *, algorithms=("sha256",))` | `BagExport` | Write one version as a BagIt 1.0 bag in a new or empty directory (since 3.24.0, issue #595), without a Calibre library. Each file is `data/<first 12 digits of its SHA-256>.<format>`. `bag-info.txt` gives `Calibre-Book-UUID`, `Calibre-Library-UUID` when known, `Version-ID`, and `Version-Role`, and `metadata/version.json` is the whole manifest. A missing or damaged object, a destination that is not empty, and one inside a library or the repository raise `VersionRepoError`. An unknown algorithm raises `ValueError`. A failed export removes what it wrote. In `files`, `book_id` is 0. |
| `manifest_digest(manifest)` | `str` | SHA-256 over the canonical form minus `created`. |
| `VersionRepoError` | error | Every refusal carries its reason. |
| `ROLES` / `PROVENANCES` / `VERSIONS_SCHEMA_VERSION` / `REPOSITORY_SCHEMA_VERSION` | constants | The vocabularies. |

`VersionRepo.verify()` returns `scope`, `versions_scanned`, `findings`,
`valid`, and `notes`. Each finding is a dict with a `code`:

| Code | Defect | Meaning |
| --- | --- | --- |
| `OBJECT-MISSING` | yes | A manifest names an object that is not stored |
| `OBJECT-CORRUPT` | yes | The stored bytes do not match the recorded digest |
| `OBJECT-UNREADABLE` | yes | The object could not be read |
| `OBJECT-UNSAFE-REF` | yes | A reference leaves `objects/` or crosses a link |
| `MANIFEST-UNREADABLE` | yes | The manifest could not be read or parsed |
| `MANIFEST-FOREIGN` | yes | The manifest has another schema version or shape |
| `MANIFEST-DIGEST-MISMATCH` | yes | The digest sidecar is linked, unreadable, malformed, or does not match the manifest |
| `MANIFEST-DIGEST-MISSING` | no | The manifest has no digest sidecar |
| `OBJECT-UNREFERENCED` | no | No manifest names the object, so it is a prune candidate |

### Analytics (from `cquarry.analytics`)

Derivations promoted from CalibreQuarry's `--analytics` frontend so every
consumer shares them; the frontend keeps formatting. APIs that already exist
(`get_format_stats`, `get_entities`, `get_tag_counts`) deliberately do not
appear here.

| Function | Returns | Description |
|----------|---------|-------------|
| `addition_timeline(db, granularity="month")` | `dict[str, int]` | Books added per calendar bucket, chronological: `"YYYY-MM"` (or `"YYYY"` with `granularity="year"`). Books without a timestamp are skipped; anything but `month`/`year` raises `ValueError`. |
| `author_stats(db)` | `list[dict[str, Any]]` | Per primary author: `{author, book_count, avg_rating, rated_count, formats}`; star-scale average over rated books only (`0.0` when none), sorted count-descending then name; authorless books skipped. |
| `genre_distribution(db, sep=None)` | `GenreDistribution` (a `dict` subclass) | Share of the whole library per hierarchical-tag node: subtree rollup (a book counted once per node even when its tags share an ancestor, so multi-genre books can push the sum over 1.0), depth-first with parents before children, siblings share-descending then name. Parents derive from `hierarchy_components()` since 2.19.2 (issue #245, the last #196 survivor), so a non-clean tag like `A..B` is its own root node instead of silently dropping out of the DFS. Since 2.17.2: `sep` (issue #183) reads the library's tags separator when omitted, and the return is a dict subclass carrying `.untagged` (the synthetic no-tags share, separate from a literal `untagged` tag's node share, issue #214) and `.total`. The mapping holds only real tag paths since 3.0.0 (issue #228). |
| `rating_distribution(db)` | `dict[float \| str, int]` | Books per star rating, ascending on the half-step scale, `"unrated"` last. |
| `vl_overlap(db, names=None, *, max_arity=None)` | `dict[tuple[str, ...], list[int]]` | Books shared by two or more virtual libraries, wing names sorted in each key. `names` restricts the wings (unknown names raise through `resolve_vl`); single-wing books appear nowhere. `max_arity` (since 1.30.0, issue #31) caps the combination size: a book in W wings contributes 2^W-W-1 keys; None (the default) stays unbounded; since 3.13.1 (issue #386) booleans and values below 2 raise `ValueError` instead of silently answering an empty dict. |


### Annotations export & CFI sort (from `cquarry.annotations`, since 1.32.0)

Pure-stdlib EPUB CFI reading-order sort keys and chapter-grouped Markdown/plain-text rendering (issue #35).

| Member | Returns | Description |
|--------|---------|-------------|
| `cfi_sort_key(cfi, only_path=True)` | `CFISortKey` | Parse one EPUB CFI path (`/4/2/1:12`) or full `epubcfi(...)` (`only_path=False`) into `(step_nums, (temporal_offset, reversed(spatial_offset), text_offset))`. Malformed CFIs degrade quietly. |
| `parse_cfi(cfi)` | `ParsedCFI` | Validate a complete `epubcfi(...)` point or range (since 3.15.0). The frozen record has `path`, `start`, and `end`. Points have `start=end=None`. For ranges, `path` is the common path and `start` and `end` are relative strings. `str(result)` reproduces the fragment. Raises `ValueError` for invalid syntax and `TypeError` for other input types. |
| `build_cfi_range(start_cfi, end_cfi)` | `str` | Factor the deepest usable shared step of two full point CFIs into a range (since 3.15.0). Requires ordered endpoints, a common parent step, and range-compatible assertions. Malformed or incompatible fragments raise `ValueError`. |
| `collapse_cfi(cfi, *, to_end=False)` | `str` | Validate the fragment and return a wrapped point CFI (since 3.15.0). Selects the start by default and the end with `to_end=True`. A point is returned verbatim. |
| `bookmark_sort_key(bookmark)` / `highlight_sort_key(highlight)` / `annotation_sort_key(annot)` | `CFISortKey` | Reading-order sort keys accepting either raw `annot_data` dicts or `get_annotations()` rows. Missing CFIs sort last under `NO_CFI_SORT_KEY`. |
| `validate_annotation_collection(data, fmt)` | `tuple[list[dict], int]` | Validate a Calibre v1 collection for a single source book and account. Returns sanitized annotations for the target format and the number skipped. |
| `sort_annotations(annots)` | `list[dict[str, Any]]` | Return a new list of annotations sorted in EPUB CFI reading order. Entries with an unusable position or spine index sort last. |
| `format_annotation_timestamp(ts, *, local=False)` | `str` | Format an ISO-8601 annotation timestamp as `YYYY-MM-DD HH:MM` (UTC by default; `local=True` converts to system local time). |
| `render_highlight_as_text(hl, lines, render_timestamp=format_annotation_timestamp, *, as_markdown=False, link_prefix=None)` | `None` | Append one highlight to `lines`. A link prefix adds a Markdown link when the location resolves. |
| `render_bookmark_as_text(bookmark, lines, render_timestamp=format_annotation_timestamp, *, as_markdown=False, link_prefix=None)` | `None` | Append one bookmark to `lines`. A link prefix adds a Markdown link for an EPUB CFI. |
| `ChapterGroup` | `Class` | Group annotations by `toc_family_titles` into a chapter tree. Fill it with `add_annot(annot)`, reach a child with `group_for_title(title)`, and render via `render_as_text(lines, as_markdown=True, link_prefix=None)`. `render_timestamp(ts)` formats one date, and a subclass may override it. Each node has `title`, `level`, `subgroups` (title to child), and `annotations`. |
| `annotations_to_markdown(annots, *, as_markdown=True, link_prefix=None, sort_by_cfi=True, include_removed=False)` | `str` | High-level renderer returning chapter-grouped Markdown or plain text. |


- `cquarry.annotations.NO_CFI` is the fallback path for unsortable annotations.
  `CFISortKey` describes the tuple of path steps and offset components returned
  by `cfi_sort_key()`.


### Notes-sidecar writes (from `cquarry.writenotes`, since 2.15.0)

An opt-in write tier, separate from `cquarry.write`. Pure
stdlib; it never opens `.calnotes/notes.db` for writing. The writes
themselves run inside Calibre's own interpreter through a shipped runner
(`calibre-debug -e`), because the `notes_fts` tokenizer ships only inside
Calibre. The engine owns mechanics (plan, snapshot, dispatch, verify); the
frontend keeps the policy rails (closed-Calibre guard, backup-dir location,
dry-run default, exit codes, gate wiring) exactly as it does for
`cquarry.write`.

| Member | Returns | Description |
|--------|---------|-------------|
| `NotesWriter(reader, *, calibre_debug=None, snapshot_dir=None, dispatch_timeout=300.0)` | `NotesWriter` | Planner/executor over a `CalibreDB` reader opened on the library. `calibre_debug` names the executable (resolved via `PATH` when None); `snapshot_dir` is the timestamped backup root (default `<library>/.calnotes-snapshots/`). |
| `NotesWriter.plan_notes(*, normalize_colnames=False, nfc_normalize_docs=False, set_notes=None, repoints=None, gc_resources=False)` | `NotesWritePlan` | Build a plan from the stdlib reads. `normalize_colnames` emits `RenameColname` per stored spelling differing from the `field_supports_notes()` canon (case-insensitive match); `nfc_normalize_docs` emits `SetNote` per non-NFC doc; `set_notes` takes `{"colname", "item", "doc"}` directives (canon colnames; empty doc deletes-and-retires, orphan items allowed); `repoints` takes `{"colname", "from_item", "to_item"}` directives where the source is an orphan and the target is live; `gc_resources` appends the resource GC (always ordered last). Raises `NotesPlanError` (a `ValueError`) listing available names for unknown colnames, missing live entities, non-orphan sources, and missing targets; since 2.19.4 (issue #242) entity ids that are `bool` raise, and a plan deleting an item a same-plan repoint sources from is rejected outright (the delete would run first and starve the repoint). The plan also reports `drifted_colnames` and `orphaned_notes` without emitting ops. |
| `NotesWriter.dry_run(plan)` | `list[dict]` | Preview rows (`kind`, `target`, `effect`). Nothing is written or dispatched. |
| `NotesWriter.apply(plan)` | `ApplyResult` | Snapshot `.calnotes/` in a unique backup directory, dispatch the runner, and verify by fresh read-back. An empty plan is a no-op. A missing executable discovered before dispatch raises `CalibreUnavailable` before taking a snapshot. Startup errors, timeouts, invalid UTF-8, and nonzero runner exits after snapshotting trigger restoration and raise `CalibreUnavailable` or `NotesDispatchError`. For resource GC, invalid hashes or unsafe resource paths raise `NotesPlanError` before dispatch. A verification mismatch raises `NotesVerifyError` and retains the snapshot for manual recovery. |
| `NotesWriter.restore(snapshot_dir)` | `None` | Replace the live `.calnotes/` with a snapshot. Snapshot and restore refuse symlinks and junctions in the notes trees. Restore validates a staged copy containing `notes.db` before moving the live tree aside. If installation fails and the previous sidecar cannot be put back, `NotesSnapshotError` reports its recovery path. |
| `NotesWritePlan` | `dataclass` | Ordered ops plus `drifted_colnames` / `orphaned_notes` reports. The planner builds the ops: `RenameColname(old, new, item_ids, existing_new_items=())`, `SetNote(colname, item, doc, existed_before, orphan=False)`, `RepointNote(colname, from_item, to_item, item_value, source_doc)`, `GcResources(unreferenced)` (a tuple of resource hashes). |
| `ApplyResult` | `dataclass` | `snapshot_dir` (the retained backup) and the runner's per-op `results`. |
| `NotesWriteError` | `Exception` | Base class of the tier's typed errors; `NotesPlanError` (itself a `ValueError`), `CalibreUnavailable`, `NotesDispatchError`, `NotesSnapshotError`, and `NotesVerifyError` all derive from it, so one except clause can catch every notes-write failure. |

Verified Calibre behaviors the tier is built around (9.21): `rename_note` is
a silent no-op against an occupied target and a copy against a free one, so
a re-point copies and then retires the orphan source; the public empty-doc
delete cannot retire an orphaned entity (its field-id lookup raises
`KeyError` in a fresh session); Calibre deletes a resource's file when the
note is rewritten without it and the GC removes the orphaned `resources`
table row; the sidecar's `colname` is `COLLATE NOCASE`, so the
spellings-distinguishing comparisons here use `COLLATE BINARY`.


### Minimal composite templates (from `cquarry.template`, since 1.31.0)

Scoped read-only evaluator for `{field}`, `{field:format}`, and core non-Python functions (`ifempty`, `strcat`, `list_union`, `switch`).
Since 3.22.0 (#524), `{identifiers:select(key)}` renders only the value
for that exact, case-sensitive identifier key. A missing key renders empty.
An unsupported call in `{function(...)}` or `{field:function(...)}` form
renders the entire template empty, including any surrounding text.
On a date field, `{pubdate:year(%Y)}` is a date format and renders
`year(2024)`. Since 3.23.4 (#581), a prefixed, nested, or chained call such as
`{pubdate:year(%Y):uppercase()}` is unsupported even when it holds a `%`.

| Member | Returns | Description |
|--------|---------|-------------|
| `evaluate_template(template, row, custom=None)` | `str` | Evaluate one template against a hydrated book row and optional `{#label: value}` custom map; formats booleans as the strings `1` and `0`. Unquoted nested braces in function arguments raise `TemplateError`. Since 2.19.2 (issues #252, #247): quoted literals may carry parentheses (`{ifempty(series, '(standalone)')}`), undefined-date sentinels suppress with or without a `%` spec so `{pubdate}` and `ifempty` probes agree with `{pubdate:%Y}`, `list_union` splits string arguments on the separator, and `#label` references resolve case-insensitively as a fallback (exact key first). Since 2.20.1 (issue #274), `list_union` rejects an empty separator with `TemplateError`, skips undefined-date sentinels (including list elements), and renders scalar bools as `1`/`0`. |
| `TemplateError` | `Exception` | Subclass of `ValueError` raised on malformed templates, including empty `list_union` separators. |


### Virtual library management (from `cquarry.virtual_libraries`)

| API | Result | Behavior |
| --- | --- | --- |
| `inspect_definitions(db, *, safe_regex=True)` | `tuple[DefinitionStatus, ...]` | One row per virtual library and saved search. Reports direct and transitive references, transitive dependents, missing targets, members of reachable cycles, and expression errors. |
| `export_definitions(db, *, include_layout=False)` | `VirtualLibraryDefinitions` | Version 1 ordered `(name, expression)` entries and optional sidebar state. Use `to_dict()` and `from_dict()` for JSON exchange. The destination needs any referenced saved searches and custom columns. |
| `analyze_membership(db, names, *, candidates=None, max_wings=64, max_pairs=0, include_rollups=False, safe_regex=True)` | `VirtualLibraryAnalysis` | One catalogue view over the selected names and candidate IDs. Reports per-library IDs, counts, exclusive membership, fractions, exact groups, histogram, covered and unassigned IDs. Optional author rollups count the primary author by display name after converting legacy pipes to commas. Pairwise reports are optional and bounded. Candidate IDs must be integers. |
| `VirtualLibraryLayout(order=None, hidden=None, startup=None)` | Frozen layout | Use tuples of names. An omitted setting keeps its existing value. An empty hidden tuple unhides all known names. An empty startup string clears the startup library. Explicit ordering puts listed names first and preserves other entries. |
| `WritableCalibreDB.plan_virtual_library_changes(definitions=None, *, rename=None, delete=(), layout=None, mode="merge", conflict="error")` | `VirtualLibraryPlan` | Preview preference changes, definition diagnostics, and membership deltas. Merge preserves destination entries. Replace removes entries absent from the imported set. Conflicts can raise, keep the destination expression, or overwrite it. Remaining references to a deleted name cause a refusal. An imported definition that reuses the name of a renamed or deleted one is reported as new: `previous_name=None` with no prior members. |
| `WritableCalibreDB.apply_virtual_library_plan(plan)` | `bool` | Rebuild and compare the plan under the write lock, then update the native preference rows atomically. Stale previews raise `StaleVirtualLibraryPlan`. Supported in `dry_run()` and in a write batch. |

The frozen types and their attributes:

| Type | Attributes |
| --- | --- |
| `VirtualLibraryDefinitions` | `definitions`, `layout=None`, `schema_version=1`; `to_dict()`, `from_dict()` |
| `DefinitionReference` | `kind` (`"vl"` or `"search"`), `name` |
| `DefinitionStatus` | `reference`, `direct`, `transitive`, `dependents`, `missing`, `cycle`, `error` |
| `VirtualLibraryPlan` | `preferences`, `membership`, `dependencies` |
| `PreferenceChange` | `key`, `before_json`, `after_json` |
| `MembershipChange` | `name`, `previous_name`, `before`, `after`; `added`, `removed` |
| `VirtualLibraryAnalysis` | `universe`, `wings`, `covered_ids`, `unassigned_ids`, `histogram`, `groups`, `pairs`, `complete`; `coverage` |
| `VirtualLibraryMembership` | `name`, `book_ids`, `exclusive_ids`, `fraction`, `error`, `rollup`; `count` |
| `MembershipGroup` | `names`, `book_ids` |
| `VirtualLibraryPair` | `left`, `right`, `intersection`, `left_only`, `right_only`; `symmetric_difference`, `jaccard`, `left_contained`, `right_contained` |
| `VirtualLibraryRollup` | `formats`, `format_bytes`, `tags`, `additions_by_month`, `authors`, `series`, `integrity` |

Names follow the search engine's case and quoting rules. Reference migration
uses the parsed query and edits the source spans of actual `vl:` operands.
`VirtualLibraryError` reports invalid operations. The writer protects the affected
graph on a lifecycle edit and validates the entire candidate graph on import.
The plan records original and resulting IDs for affected virtual libraries.
An empty set is known and `None` means membership could not be resolved.

An incomplete analysis gives observed coverage as a lower bound. The exact
partition, exclusive IDs, and unassigned IDs are unavailable in that case.
`max_pairs` is an opt-in ceiling for all selected pairs. Valid pairs report
intersection, each directional difference, symmetric difference, Jaccard,
and set containment. Rollups include format counts and catalogue bytes,
tags, additions by month, primary authors, series, and selected integrity findings.

### Catalogue evidence (from `cquarry.catalogue`)

| API | Result | Behavior |
| --- | --- | --- |
| `capture_catalogue(db, *, book_ids=None, detail_book_ids=(), include_sidecars=False)` | `CatalogueSnapshot` | Capture logical fields in a consistent read of `metadata.db` and bind the evidence to the library UUID. Optional notes and FTS metadata use independent sidecar read snapshots. |
| `CatalogueSnapshot.to_dict()` / `CatalogueSnapshot.from_dict(payload)` | JSON-compatible dict / verified snapshot | Portable version 1 artifact with coverage, field digests, and an envelope digest. Book IDs and field names remain visible. Text, paths, preference values, and the library UUID are hashed by default. |
| `diff_catalogues(before, after, *, policy=None)` | `CatalogueDiff` | Compare snapshots from the same library and scope. Report observed changes, unexpected and cascade book IDs, missing expected additions/removals, and unknown coverage. |
| `catalogue_field(domain, name)` | `str` | Find the hashed field key for a custom column label or preference key. Domains are `"custom"` and `"preference"`. |

`CatalogueEvidenceError`, a `ValueError`, reports invalid arguments, a
malformed or altered snapshot, and snapshots that cannot be compared.

| Type | Attributes |
| --- | --- |
| `CatalogueSnapshot` | `schema_version`, `library_id`, `scope`, `coverage`, `book_fields`, `books`, `catalogue`, `digest` |
| `BookEvidence` | `book_id`, `fields` |
| `FieldEvidence` | `field`, `digest`, `detail_json=None` |
| `CatalogueDiff` | `before_digest`, `after_digest`, `books`, `catalogue`, `unknown_coverage`, `cascade_book_ids`, `missing_add_ids`, `missing_remove_ids`; `unexpected_book_ids`, `verified` |
| `BookChange` | `book_id`, `operation` (`"add"`, `"remove"`, or `"update"`), `fields`, `expected` |
| `FieldChange` | `field`, `before`, `after`, `disposition` (`"expected"`, `"unexpected"`, `"bookkeeping"`, or `"unknown"`) |

`CatalogueDiffPolicy` accepts expected `added` and `removed` ID sets,
`updates` as `(book_id, allowed_fields)` pairs, an allowlist of
`catalogue_fields`, and `queue_changes="report" | "ignore" | "forbid"`.
`report` treats supported dirtied queues and book modification timestamps
as bookkeeping. `verified` requires comparable coverage, the expected
additions and removals, and no unexpected changes. Missing optional tables
remain unknown. Unrequested sidecars are outside the evidence scope.
Sidecar coverage includes catalogue-linked FTS extraction metadata and
entity note records, independent of book scope for entity notes.

Hashes compare logical values. They are not signatures or an anonymity
guarantee. `detail_book_ids` includes canonical JSON values for those book
IDs. Keep such artifacts within the appropriate sharing scope. This API
compares SQLite evidence. Format bytes and external resource files are
outside its scope.

### OPF and export

`cquarry.opf.parse_opf(xml, *, include_contributors=False)` reads a Calibre OPF
document supplied as bytes or a string. `cquarry.opf.metadata_to_opf(book_dossier, *, custom_column_defs=None, cover_href="cover.jpg", link_maps=None, user_categories=None, annotations=None, contributors=None)` renders one.

`include_contributors=True` adds a tuple of frozen `OPFContributor` records in
source order, with the attributes `name`, `element`, `namespace`, `locator`,
`role`, `effective_role`, `role_defaulted`, `file_as`, `element_id`,
`attributes`, and `issues`. Multiple records for a person remain visible. The author
projection keeps its existing behavior.

Pass evidence as `contributors` to render the supported OPF 2.0 elements in
that order. Invalid or unsupported evidence raises `ValueError` during export.
A record built in code with empty `attributes` renders its `role`, `file_as`,
and `element_id`. When both are given they must agree.
`contributor_authors(evidence, *, select) -> tuple[str, ...]` projects explicitly
selected zero-based evidence rows to author names. `WritableCalibreDB.apply_opf_contributors(book_id, evidence, *, author_indices)` passes that projection through the ordinary author setter and supports `dry_run()`. Calibre sidecar evidence does
not interpret EPUB 3 refinements.
Both accept Calibre's custom-column payloads and annotation envelopes.
The parsed mapping carries the core fields (`title`, `title_sort`,
`authors`, `author_sorts`, `author_sort`, `tags`, `identifiers`,
`calibre_book_id`, `uuid`, `comments`, `publisher`, `languages`,
`pubdate`, `timestamp`, `series`, `series_index`, `rating`),
`custom_columns` keyed `#label`, `annotations`, `user_categories`,
`link_maps`, `cover_href`, and `unrecognized` (issue #257): every
`<metadata>` child the parser did not consume, by name, so recovery and
downstream tools can see what will not survive a round-trip (new
`calibre:*` fields, plugin `<meta>` entries, non-author `dc:creator`
roles).
Since 2.19.3 every rendered text node and attribute is sanitized to
well-formed XML 1.0 (illegal control characters and non-characters
stripped; tab, newline, and valid Unicode preserved, issue #238), a
language-less book emits no `<dc:language>` at all while a legacy bare
`C` parses as the absence it was (issue #243), custom-column keys
normalize `#` prefixes before dedup, and non-finite `series_index`
values parse as `None`. The module also exports two
namespace constants: `OPF` (`http://www.idpf.org/2007/opf`) and `DC`
(`http://purl.org/dc/elements/1.1/`).

`cquarry.export.plan_export(db, book_ids, destination, *, template=DEFAULT_EXPORT_TEMPLATE, formats=None, single_dir=False, asciiize=True, lowercase=False, replace_whitespace=False, write_opf=True, save_cover=True, save_extra_files=True)` returns a
tuple of `ExportFile` records (`book_id`, `destination`, `source`,
`data`) and validates every destination before copying. Book IDs can be any iterable. Multi-book plans use a bulk read and apply the same selected-format validation as single-book plans. `export_books(db, book_ids, destination, **options) -> tuple[ExportFile, ...]` applies the same plan outside the library and takes the same options. Both
support filename templates (the default is `DEFAULT_EXPORT_TEMPLATE`,
`{author_sort}/{title}/{title} - {authors}`), a single-directory mode, format filtering,
and independent switches for cover, OPF, and extra files. Generated
names fit the destination's per-component byte budget (the filesystem's
`PC_NAME_MAX` where reported, else 255 bytes; 2.19.0, issue #230),
reserving room for their longest suffix before the fit. A lone surrogate
in a generated name becomes `_` (3.23.4, issue #588). Caller-supplied
extra-file names are preserved as-is and reported in planning
(`ValueError`) when they cannot fit. Since 2.19.2 (issue #247) the
template splits on `/` only outside `{...}` (a strftime spec like
`%Y/%m` or a quoted `Fic/SF` literal stays in its segment; a slash the
evaluation renders still sanitizes to `_`), Windows reserved-name
guarding runs after byte truncation with the prefixed form re-fitted
inside the budget, and the `"Unknown"` fallback fits the budget too.
Publication uses `os.link` where
available and a no-clobber exclusive-create copy on filesystems without
hard links (issue #220), with whole-call rollback. Existing files and
conflicting targets raise.


### BagIt archives (from `cquarry.bagit`, since 3.16.0)

Export books as a standard [BagIt](https://www.rfc-editor.org/rfc/rfc8493)
folder with checksums, and check one later without the library.

```python
from cquarry.bagit import export_bag, verify_bag

export_bag(db, db.search("tags:Favourites"), "/mnt/backup/favourites")
result = verify_bag("/mnt/backup/favourites")
if not result.valid:
    for finding in result.findings:
        print(finding.code, finding.path, finding.detail)
```

| Member | Returns | Description |
|--------|---------|-------------|
| `export_bag(db, book_ids, destination, *, algorithms=("sha256",), include_preservation=None, **export_options)` | `BagExport` | Write a BagIt 1.0 bag to a new or empty directory outside the library. `export_options` are those of `plan_export()`. A non-empty destination raises `FileExistsError`; an unknown algorithm, a selection with no files, or a name a manifest cannot list raises `ValueError`. Pass a `PreservationStore` to add the exported books' receipts, and the events they name, as `metadata/preservation-events.jsonl`. |
| `verify_bag(bag_dir, *, fast=False, inventory=False)` | `BagVerification` | Check a BagIt 0.97 or 1.0 bag, read-only. `fast=True` skips the checksums and needs `Payload-Oxum`. `inventory=True` (since 3.23.0, issue #531) also skips them, but checks `Payload-Oxum` only when the bag has one. Neither opens a payload file. Both options must be booleans (`TypeError` otherwise); passing both as true raises `ValueError`. Defects are findings. Missing or non-directory paths raise. |
| `BAG_ALGORITHMS` | `tuple[str, ...]` | The algorithms `export_bag()` and `export_version_bag()` can write: `sha256` and `sha512`. Verification also reads MD5, SHA-1, SHA-224, and SHA-384. |

| Type | Attributes |
| --- | --- |
| `BagExport` | `path`, `algorithms`, `files` (the payload `ExportFile` records), `payload_bytes`, `tag_files`, `event_count`, `torn_event_lines` |
| `BagVerification` | `path`, `version`, `fast`, `inventory`, `check` (`"full"`, `"fast"`, or `"inventory"`), `algorithms`, `payload_files`, `payload_bytes`, `findings`; `ok` (no findings), `valid` (no findings and checksums checked); `to_dict()` |
| `BagFinding` | `code`, `path`, `detail`; `to_dict()` |

| Code | Meaning |
| --- | --- |
| `BAG-MISSING-TAG` | The declaration, every manifest, or a listed tag file is absent |
| `BAG-INVALID-TAG` | A tag file is malformed, incomplete, not UTF-8, or an unsupported version |
| `BAG-MISSING-PAYLOAD` | A listed payload file, or `data/` itself, is absent |
| `BAG-EXTRA-PAYLOAD` | A payload file is in no manifest |
| `BAG-DIGEST-MISMATCH` | The bytes do not match a manifest |
| `BAG-OXUM-MISMATCH` | The payload's total size or file count is wrong |
| `BAG-MISSING-OXUM` | A fast check found no `Payload-Oxum` to compare |
| `BAG-UNSAFE-PATH` | A link, a special file, or a manifest path outside its place |
| `BAG-UNSUPPORTED-ALGORITHM` | A manifest uses digests this module cannot check |
| `BAG-UNREADABLE` | A file or directory could not be read |

### Batch change plans

```python
with WritableCalibreDB(path) as writer:
    with writer.dry_run() as (preview, plan):
        preview.set_tags(42, ["Audited"])
    print(plan.books[42]["tags"])
```

`ChangePlan.books` maps IDs to `FieldDiff(old, new)` or
`SetDiff(added, removed, old_order, new_order)`. `ChangePlan.preferences`
maps preference keys, and `ChangePlan.custom_columns` maps custom-column
labels, to a `FieldDiff`. `file_ops` describes
planned paths in execution order, one frozen `FileOperation`
(`action`, `book_id`, `source`, `destination`, `format`,
`source_sha256`, `expected_target_sha256`) per entry,
re-exported from `cquarry.write` alongside the plan shapes.
`cascade_book_ids` lists changed books
outside the directly addressed book IDs.

Format-install operations carry `source_sha256` and, when supplied,
`expected_target_sha256`. A previewed `set_pages()` records a
`native_pages` field diff with the count, algorithm, format, format size,
and rescan state. A missing native row appears as `None`.


Start the preview outside a transaction with a fully checkpointed
catalogue. Use the yielded writer for edits. Book creation, trash
restoration, maintenance, and immediate filesystem operations require the
ordinary writer.

## Search Grammar

cquarry implements a three-stage pipeline (lexer, recursive-descent parser, candidate-set evaluator) ported from Calibre's `search_query_parser.py` and `calibre/db/search.py`.

### Operators

| Syntax | Meaning |
|--------|---------|
| `and` | Logical AND (also implicit: `title:foo author:bar` is `title:foo and author:bar`) |
| `or` | Logical OR |
| `not` | Logical NOT |
| `( )` | Grouping |

### Match prefixes

| Prefix | Meaning |
|--------|---------|
| *(none)* | Substring match (case- and accent-folded) |
| `=` | Exact match (case- and accent-folded) |
| `=.` | Subtree match on all text fields |
| `=..` | Component exact match on all text fields |
| `~` | Regular expression (stdlib `re`, case-insensitive) |
| `^` | Accent-folded substring |
| `\` | Escape the next character (treat literally) |

*(Note: presence vocabulary is split by datatype (since 1.18.0, upstream parity): numeric, rating, and date locations take exactly `true`/`false` as presence/absence words, and any other word must parse as a number or date or the query raises `ParseException`. Boolean locations are the ones that accept the full tristate set: `true`/`yes`/`checked`, `false`/`no`/`unchecked`/`blank`/`empty`, and the `_`-prefixed variant of each; anything else on a boolean location raises. An empty query after ANY location matches nothing, never everything (since 1.16.0). Dates accept both `-` and `/` separators, and undefined date sentinels (`0101-01-01`, `0100-01-01`) evaluate as `None`. Each `languages:` predicate takes one language name or code. Two-letter ISO 639-1 codes canonicalize too (`languages:ja` matches `jpn`).)*


### Field locations

| Location | Aliases | Datatype | Notes |
|----------|---------|----------|-------|
| `title` | | text | |
| `title_sort` | | text | |
| `authors` | `author` | text_multi | |
| `author_sort` | | text | |
| `series` | | text | |
| `series_sort` | | text | `"Series [index]"` |
| `publisher` | | text | |
| `tags` | `tag` | hierarchical | Anchored prefix: `Foo` matches `Foo` and `Foo.*` |
| `comments` | `comment` | text | |
| `annotations` | | text | Book's concatenated annotation text; `true`/`false` test presence |
| `rating` | | rating | Exact stars including fractions (`rating:=4.5`, `#stars:3.5`); `true`/`false` for presence |
| `series_index` | | float | |
| `formats` | `format` | text_multi | |
| `languages` | `language`, `lang` | text_multi | English names canonicalized to ISO codes |
| `size` | | float (bytes) | Total across formats; `k`/`m`/`g` suffixes |
| `pages` | | int | Native `books_pages_link` first; `#pages` custom column fallback |
| `pubdate` | | date | |
| `timestamp` | `date` | date | |
| `last_modified` | | date | |
| `identifiers` | `identifier`, `ids` | identifiers | Keypair search; see below |
| `isbn` | | identifiers | Shorthand for `identifiers:=isbn:<value>` |
| `cover` | | bool | Boolean-location words do NOT apply: only `true`/`false` (and numeric spells) are accepted, like the numeric presence rule. |
| `id` | | int | |
| `uuid` | | text | |
| `#<label>` | | *(per column)* | Custom columns by label |
| `vl` | | virtual library | Cross-reference: `vl:"Wing Name"` |
| `search` | | saved search | Cross-reference: `search:"Saved Name"` |
| `@Name` | | user category | Books holding any member value: `@Favorites:true`; leading `.` includes subcategories, `false` inverts |
| `all` | *(bare terms)* | | Searches builtin text fields, searchable text and composite custom columns, and identifier keys. Numeric fields use exact equality. The `true` and `false` presence sweep includes identifiers, cover and additional custom fields. |

Rating and float fields require finite numeric operands. A value such as `size:<inf` or a suffix that scales a number to infinity raises `ParseException`.

Multi-valued locations additionally accept the count operator: `tags:#>3`, `identifiers:#=0`, `formats:#<5`.

### Date queries

```
pubdate:>30daysago
timestamp:<2024-06
last_modified:=today
pubdate:>=yesterday
timestamp:thismonth
pubdate:lastmonth      # the previous calendar month (month precision)
pubdate:thisyear       # any date this year (year precision)
pubdate:lastyear       # the whole of last year
pubdate:>=3monthsago   # on/after the first of the month 3 months back
pubdate:<2yearsago     # before January of the year 2 years back (year precision)
pubdate:2024          # matches any date in 2024
pubdate:2024-06       # matches any date in June 2024
pubdate:2024-06-15    # matches that exact day
```

### Identifier queries

```
identifiers:isbn:true          # has any ISBN
identifiers:amazon:B0...       # specific Amazon ASIN
isbn:9780123456789             # shorthand for identifiers:=isbn:9780123456789
identifiers:true               # has any identifier at all
```

### Grouped search terms

Calibre lets users define groups (`preferences.grouped_search_terms`: group name -> member
locations). cquarry resolves them with upstream's semantics:

```
People:leckie        # union over the group's member locations
People:false         # books where NO member matches
```

Real field names always win over same-named groups, and nesting a group inside a group is a
parse error.

### User categories

Calibre lets users define tag-browser pseudo-categories (`preferences.user_categories`).
cquarry searches them with upstream's exact semantics:

```
@Favorites:true      # books holding any member value (exact match per member location)
@Favorites:false     # the inverse
@Favorites:.true     # include subcategories (category names starting with "Favorites.")
```

As in Calibre, any query text other than `false`/a leading `.` is ignored (the GUI always
writes `@Name:true`); groups and real fields win over same-named categories; unknown
`@Names` match nothing.

### Documented deviations from Calibre

See [spec.md §5](spec.md#5-documented-deviations-from-calibre) for the maintained list.
