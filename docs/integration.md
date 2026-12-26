# Integrate cquarry

Install `cquarry` to use the Python APIs. CalibreQuarry is a separate
distribution, `calibrequarry`, which installs the `cquarry` CLI.
[Choose a Calibre tool](https://virinvictus.github.io/calibre-tools/).

- Open an explicit `metadata.db` with `CalibreDB` and use its context manager
  for cleanup. Start with the [tested quickstart](../README.md#read-a-catalogue)
  and [read API](../API.md#calibredb-from-cquarrydb). Call `refresh()` after an
  external change. Reopen if the reader is using a snapshot.
- Use `list_books()` for bounded results and inspect the library's own
  virtual-library, saved-search, and custom-column names before constructing a
  query. See the [grammar](../API.md#search-grammar) for quoting and operators.
- Catch `cquarry.search.ParseException` for invalid search expressions.
  `resolve_vl()` and `resolve_saved_search()` raise `ValueError` for unknown
  names. Propagate database and filesystem failures to the caller as read errors.
- Import `WritableCalibreDB` explicitly for catalogue edits. Close Calibre,
  back up the catalogue and book files, preview with `dry_run()`, then use
  `batch()` for the approved write. See the [disposable example](../README.md#try-a-write-on-a-disposable-library)
  and [batch change plans](../API.md#batch-change-plans).
- Entity-note changes use [the separate notes writer](../API.md#notes-sidecar-writes-from-cquarrywritenotes-since-2150)
  and Calibre's interpreter. Use the notes plan and snapshot before applying.

Read `cquarry.VERSION` (also available as `cquarry.__version__`) for
the installed version. Open `API.md` and `spec.md` at the corresponding
[`vX.Y.Z` release tag](https://github.com/VirInvictus/cquarry/tags).
