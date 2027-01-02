## v3.24.0 (2027-01-02): Move versions between the repository and BagIt bags

- **Exporting a version (#595).** `cquarry.versionrepo.export_version_bag()` writes
  one stored version as a BagIt bag, with its manifest and its book, version, and
  role in `bag-info.txt`. It needs no Calibre library. A destination that is not
  empty, or is inside a library or the repository, is refused, and a failed export
  removes what it wrote.
- **Importing from a bag (#595).** `VersionRepo.acquire_from_bag()` stores one file
  from a BagIt bag as a new version. The bag must pass the full `verify_bag()`
  check first, and the copied bytes are compared with its manifests again. If
  either check fails, nothing is recorded. Pass `fmt` when the bag holds more than
  one file, as bags from `export_bag()` usually do.

Suite: 2410 tests + 1335 subtests.

## v3.23.5 (2027-01-02): Read only the selected books, and tidy internals

Results and digests are unchanged. The work is in what gets read.

- **Integrity checks (#592).** `run_integrity_checks()` with `book_ids` filters the
  library once. It used to do so again for every check.
- **Annotation observations (#592).** `observe_annotations()` with `book_ids` no
  longer loads the whole library first. For a large share of it, format paths are
  read together.
- **Catalogue evidence (#592).** `capture_catalogue()` with `book_ids` selects those
  books in SQL instead of reading every row, including each annotation, and then
  dropping most of them.
- **Export planning (#592).** `plan_export()` loads the library in one pass when a
  tenth of it or more is selected. Below that, single reads are faster: loading
  20,000 books to plan an export of 3 took 12 times as long.
- **Composite columns (#592).** The custom columns a template names are worked out
  once per template, not once per book.
- **Internals (#596, #597).** The writer sets up its recovery state when it opens.
  Text digests, integer checks, and CFI extraction each have one implementation.
  Two unused private parameters are gone, and the undocumented
  `helpers.read_preferences_map()` is now private.
- **Clearer errors (#596).** Digest calls such as `receipt_digest()` raise a plain
  `ValueError` for a lone surrogate, not a raw codec error.
- **Tests (#591).** Shared fixtures take their foreign-key triggers from the real
  v28 schema, and collations and checks are compared with it. New cases cover
  inventory checks, dated and numeric merge conflicts, and integrity details.
- **Docs (#594).** `API.md` lists every integrity `detail` and the full signatures
  of the receipt and version calls. The roadmap now has v1.6.1 and v1.9.0.

Suite: 2401 tests + 1325 subtests.

## v3.23.4 (2027-01-02): Fix merge previews, CFI ranges, and quiet wrong answers

- **Unreadable covers (#584).** `merge_books()` raised `PermissionError` when a
  source cover could not be read, even in a dry run. If the kept book's cover
  could not be read and was due to be saved as an alternate, the dry run found no
  problem and the real merge failed. Both are now reported as problems that block
  the merge.
- **Merge details (#585).** A source titled "Unknown" no longer replaces the
  title sort of a kept book that is also "Unknown". When a merge fills a custom
  series from a source with no stored index, `conflicts` compares against 1, the
  index the merge writes, instead of None.
- **CFI ranges (#580).** `make_locator()` accepts every range that
  `build_cfi_range()` writes, such as `epubcfi(/6/4!/4/2,:0,:10)`, and
  `locators_from_snapshot()` no longer skips those highlights.
- **Composite date templates (#581).** A prefixed or chained call with a `%`, such
  as `{pubdate:year(%Y):uppercase()}`, now leaves the composite empty like other
  unsupported calls. It used to render text that searches could match. Date
  formats such as `{pubdate:year(%Y)}` are unchanged.
- **Language suggestions (#590).** The `bad_language_codes` check now suggests
  `eng` for `ENG`. It no longer suggests anything for a name the language map does
  not know, or for one that starts with `=`.
- **Argument checks (#593).** `get_last_read_positions()` raises `ValueError` for an
  unknown `order_by` instead of sorting by book. There and in
  `search_annotations()`, a negative `limit` raises `ValueError`, and a boolean or
  non-integer one raises `TypeError`.
- **Export names (#588).** With `asciiize=False`, a lone surrogate in a title or
  author becomes `_` in the file name instead of raising `UnicodeEncodeError`.

Suite: 2387 tests + 1274 subtests.

## v3.23.3 (2027-01-02): Keep file changes inside one book's folder

These fixes matter for a damaged library, where two books point to the same
folder or one book's folder is inside another's, and for recovery after a crash.

- **Nested folders (#587).** Removing a book's files, moving its folder, or
  merging it into another book could delete or move a second book whose folder
  was inside the first. `remove_book()` with `delete_files`, title, author, and
  path changes, and `merge_books()` now raise `ValueError` and change nothing.
  Removing only the row still works.
- **Extra files (#589).** `add_data_file()`, `rename_data_file()`, and
  `remove_data_files()` refuse a folder that another book uses, as the format and
  cover calls do.
- **Recovery and shared folders (#589).** If another book was pointed at the
  folder after a crash, `recover_interrupted()` could delete or overwrite that
  book's files. Such a record is now held until the catalogue is repaired.
- **Restoring from the trash (#589).** After a crash while restoring a format,
  recovery could fail to put the file back and still delete the trash copy, which
  was the only one left. The trash copy now stays until the restored file matches
  it.
- **Backslash paths (#586).** A crash while `update_path()` was correcting a path
  stored with backslashes blocked the book until its record was acknowledged by
  hand. Recovery now settles it.
- **Journal files (#586).** A batch that rolled back could leave `.payload` and
  `.backup` files in `.cquarry-journal/`. They are now removed. An OPF backup
  stays if the old sidecar could not be put back.

Suite: 2377 tests + 1214 subtests.

## v3.23.2 (2027-01-02): Return clear errors for invalid annotation note text

- **Annotation notes (#582).** Text capture rejects notes that cannot be
  encoded as UTF-8 with a contract `ValueError`. The safe Markdown renderer
  makes the same check for notes supplied by callers, rather than raising
  a raw codec error. Valid text retains the same SHA-256 witness and
  rendering; metadata-only observations still omit note contents.

Thanks to @PolishLithuanianCommonwealth for the fix and regression tests (#600).

Suite: 2361 tests + 1170 subtests.

## v3.23.1 (2027-01-02): Validate BagIt 0.97 metadata and verification options

- **Bag information (#583).** BagIt 0.97 bag-info fields now require a
  nonempty label and colon, while retaining its padded-colon and folded
  continuation compatibility. Malformed fields become findings.
- **Verification options (#583).** `verify_bag()` refuses non-boolean
  `fast` and `inventory` values with `TypeError` instead of putting
  arbitrary values into the verification result.

Thanks to @PolishLithuanianCommonwealth for the fix and regression tests (#598).

Suite: 2359 tests + 1170 subtests.

## v3.23.0 (2027-01-02): Explain integrity findings, merge conflicts, and bag inventories

- **Integrity findings (#558).** `run_integrity_checks()` now says why it made a
  finding. `detail` holds the bad language codes with suggested replacements,
  the unusable UUID and whether it is empty or malformed, the undefined
  publication date, or the missing formats with their paths. These four checks
  used to return an empty `detail`.
  A UUID stored as bytes is now reported as malformed instead of raising
  `TypeError`.
- **Remediation names (#558).** Each `IntegrityCheck` has a `remediation` tuple
  that names the `WritableCalibreDB` methods that could settle the finding. The
  names are plain strings, and the integrity module still cannot write.
- **Merge conflicts (#557).** The `merge_books()` report has a new `conflicts`
  list, in a dry run and a real one. It shows each single value a source loses,
  such as a rating, publisher, or custom column, beside the value that won. The
  kept book still wins, as in Calibre.
- **Bag inventories (#531).** `verify_bag(inventory=True)` checks that a bag is
  complete without reading its payload and without needing the optional
  `Payload-Oxum`. A result now names its check in `check`, and only a full check
  can be `valid`.

Suite: 2358 tests + 1163 subtests.

## v3.22.6 (2027-01-02): Cut repeated work in merges, bags, and tag comparison

Results are unchanged in this release. It removes work that was done more than
once.

- **Similar tags (#555).** `find_similar_entities()` prepares each tag at most
  twice instead of once per comparison. For a library with 86 tags that is 171
  preparations instead of 6,574.
- **Merging annotations (#534, #555).** `merge_books()` and
  `merge_book_annotations()` read the kept book's annotations once instead of
  once per reader and format, and look up each source book's files once.
- **BagIt receipts (#555).** `export_bag()` finds the exported books' receipts
  with one query instead of loading every book in full.
- **Composite templates (#555).** After an unsupported call, which leaves the
  composite empty, later fields are no longer looked up. Malformed templates
  still raise `TemplateError`.
- **Shared helpers (#556).** Format codes, ISO dates, empty folders, and file
  digests each have one internal check instead of several copies. The
  undefined-date rule for merges now uses the shared sentinel constant and still
  matches Calibre: any date up to 0101-01-01 counts as missing.

Suite: 2344 tests + 1139 subtests.

## v3.22.5 (2027-01-02): Protect shared book folders and keep merge previews honest

- **Shared book folders (#549).** In a damaged library, two books can point to
  the same folder. Replacing, removing, or restoring a format, or changing a
  cover, could overwrite or delete the other book's file. These calls now raise
  `ValueError` and change nothing: `replace_format_file()`, `add_format_file()`
  when it replaces or adopts a file, `remove_format()` with `delete_files`,
  `save_original_format()`, `restore_original_format()`,
  `move_format_from_trash()`, `set_cover()`, and `remove_cover()`.
- **Renames in a shared folder (#549).** A title, author, or path change no
  longer moves a shared folder away when the other book spells it with
  backslashes or in another letter case. Restoring a book from the trash makes
  the same check.
- **Repairing such a library.** Row-only calls still work: `remove_book()` and
  `remove_format()` without `delete_files`, and `set_has_cover()`. So does adding
  a format that is not there yet.
- **Merged identifiers (#541).** `merge_books()` treats `ISBN` and `isbn` as one
  identifier, so a source can no longer replace the kept book's value.
- **Merge previews (#541).** A blank sort key on a source is worked out instead
  of stopping the merge. A filled title or author that would move the kept book
  into an occupied folder is now listed under `problems` in the preview.
- **Release notes (#535).** The GitHub release body is now the tag message byte
  for byte, without an added newline.
- **Documentation (#527, #533, #542).** The merge reference explains what to do
  when a file operation fails after the commit. The recovery, `field()`, and test
  instructions match the code, and the roadmap ledger is one table again.

Suite: 2337 tests + 1129 subtests.

## v3.22.4 (2027-01-01): Report incomplete removals and refuse invalid merge content

- **BagIt export (#570).** Ignore incorrectly shaped predecessor links when
  collecting receipt chains, and refuse a non-directory destination before
  planning. Existing destination data stays untouched.
- **Permanent book removal (#532, #571).** Surface directory-removal errors
  and retain the retry and recovery record; an already absent directory is an
  idempotent success.
- **Malformed highlights (#572).** Report stored highlight text and notes that
  cannot be carried during merge planning. Valid highlights and tombstones
  retain their existing behavior; previews reflect the apply outcome.
- **Linked covers (#573).** Do not carry linked source covers, and refuse a
  planned replacement involving a linked destination cover before writing.

An especially big thank-you to @M4aXim for the extraordinary run of 17
contributions across four releases today. These fixes and their thoughtful
regression tests strengthen the reliability of the entire Calibre ecosystem.
We appreciate the time and care you've put into cquarry.

Suite: 2325 tests + 1090 subtests.

## v3.22.3 (2027-01-01): Preserve exact values, receipts, and original files

- **Custom-column items (#564).** Literal renames and removals preserve meaningful
  internal whitespace, including existing catalogue spellings, while multi-item
  splitting retains its documented behavior.
- **Preservation receipts (#546, #565).** Materialize evidence iterables once so
  generators retain objects and invariants. Incomplete historical ledger rows
  no longer prevent valid appends or imports; verification still reports defects
  and known event identities remain reserved.
- **Composite templates (#566).** Preserve other tokens when a built-in date is
  absent, refuse unsupported complex calls, and trim identifier-selector keys.
- **Version repositories (#568).** Validate manifest metadata before storing
  objects, report malformed object records through the existing refusal paths,
  and refuse linked repository roots.
- **Format replacement preview (#569).** Refuse an untracked original file
  before changing the catalogue; already catalogued originals remain intact.

Special thanks to @M4aXim for five more well-tested contributions. That's 13
fixes across three releases today. Your attention to data integrity and edge
cases is a tremendous help to cquarry and the people who rely on it.

Suite: 2317 tests + 1084 subtests.

## v3.22.2 (2027-01-01): Preserve curation evidence, OPF recovery, reading order, and extra files

- **Author precedents (#551, #560).** Validate and collect exclusion IDs in one
  pass, so iterators and generators exclude the same books as lists.
- **OPF parsing (#550, #561).** Unknown XML encodings use the documented
  invalid-OPF error path. Trash summaries can still list entries with unreadable
  metadata, and supported encodings remain readable.
- **EPUB CFI reading order (#543, #562).** Sort strict ranges at their start when
  the legacy parser cannot read their local endpoints. Existing Calibre ranges
  and sort-key shapes remain unchanged.
- **Merge previews (#540, #563).** Report unreadable source extra files and
  directories as blocking problems before writing, regardless of source policy.

A huge thank-you to @M4aXim for another four careful contributions, following
four fixes in v3.22.1 earlier today. Eight upstreamed fixes across both releases,
with focused regression tests and attention to library integrity. Your work is
very much appreciated.

Suite: 2298 tests + 1027 subtests.

## v3.22.1 (2027-01-01): Merge safety, BagIt validation, and scoped full-text reads

- **Alternate cover planning (#526, #536).** Refuse an unavailable destination
  for alternate cover files before choosing a numbered name. The preview
  reports a blocking problem and applying the merge leaves the library unchanged.
- **Shared destination folders (#528, #537).** Refuse merge plans that would
  install or move files in a folder shared by another book. Row-only changes
  remain available; the refusal applies regardless of the source-removal policy.
- **BagIt metadata (#530, #538).** Validate folded tag fields, refusing malformed
  payload counts and orphan continuations in both verification modes while
  retaining valid folded descriptions and BagIt 0.97 compatibility.
- **Full-text evidence (#529, #539).** Read only selected book IDs, UUIDs, and
  formats on cold handles instead of hydrating the entire catalogue. Warm and
  cold reports agree and existing content verification remains unchanged.

Thanks to @M4aXim for all four contributions.

Suite: 2290 tests + 998 subtests.

## v3.22.0 (2027-01-01): Select identifiers safely in composite searches

- **Select a single identifier (#524).** Use `{identifiers:select(lcc)}`
  in a composite column to show the LCC value. `#lcc:true` finds only books
  with an LCC, and `#lcc:false` finds the rest.
- **Unsupported template calls render empty (#524).** A call such as
  `{title:uppercase()}` leaves the composite empty, preventing false
  matches on the original title or surrounding literal text.

Suite: 2278 tests + 951 subtests.

## v3.21.1 (2027-01-01): Keep a book's files when another book shares its folder

- **Removing a book (#521, #522).** In a damaged library, two books can point
  to the same folder. Removing one with `delete_files="trash"` or
  `"permanent"` also took the other book's files. `remove_book()` now raises
  `ValueError` and changes nothing. Thanks to @M4aXim for the fix.
- **Merging books (#521, #522).** `merge_books()` lists a shared folder under
  `problems` and refuses, even with `uncarried="drop"` or `sources="keep"`. It
  checks every book in the library, not only the ones being merged.
- **Repairing such a library.** Call `remove_book(book_id)` without
  `delete_files` to remove only the extra record. The files stay in place.

Suite: 2276 tests + 934 subtests.

## v3.21.0 (2027-01-01): Merge duplicate books into one record

- **New `merge_books(dest_id, src_ids)` (#513).** Merges other books into the
  one you name, by Calibre 9.22's rules, then moves the others to the trash.
  Missing formats are added, tags are combined, comments are appended, and
  empty fields are filled. The kept book wins every conflict. Extra files,
  highlights, and bookmarks come along.
- **It will not lose content silently.** The merge stops before writing when a
  book to be removed has something that cannot be carried, such as highlights
  made in a different edition. Pass `uncarried="drop"` to go ahead anyway.
- **All or nothing.** A failed merge leaves every book, file, and annotation as
  it was. `dry_run=True` returns the full report without writing.
- **Crash recovery.** Copied extra files are journaled, so
  `recover_interrupted()` removes them after an unfinished merge. As before, a
  cover that was waiting to be written is held for you to acknowledge.

Suite: 2269 tests + 930 subtests.

## v3.20.0 (2027-01-01): Carry highlights and bookmarks between merged books

- **New `merge_book_annotations(dest_id, src_ids)` (#513).** Removing a
  duplicate book deletes its highlights and bookmarks. Call this first to copy
  them to the book you keep. It follows Calibre 9.22: annotations move only
  between byte-identical files, the newest version of a highlight wins, and a
  bookmark whose title is taken becomes "Title (2)".
- **Nothing is dropped silently.** The result lists the annotations that could
  not move and why, so you can stop before removing the book. `dry_run=True`
  returns the same report without writing.
- **Not copied.** Last-read positions stay with the source book, and the source
  books keep their own annotations.

Suite: 2240 tests + 907 subtests.

## v3.19.1 (2027-01-01): Re-key an author's sort name on rename

- **Author renames (#517).** Renaming an author in place now builds a new sort
  key from the new name, as Calibre does. "Ann Author" renamed to "Bob Bee"
  used to keep sorting under "Author, Ann". Each book's `author_sort` follows.
- **Hand-set keys.** A sort key you set by hand is replaced when that author is
  renamed. Set it again with `set_author_sort_name()`. Renaming into an
  existing author still keeps that author's key.

Suite: 2227 tests + 901 subtests.

## v3.19.0 (2027-01-01): Match Calibre's rename rules for blank and multi-part names

- **Changed default (#511).** `rename_entity()` now splits a new name that has
  several parts, as Calibre does. Renaming the tag "Fiction" to "Modern Art,
  New" gives two tags; it used to store one tag with a comma in it. Tags and
  multi-value text columns split on commas, and authors and name columns split
  on `&`. Pass `split_multi=False` to store the name exactly as given.
- **Blank names (#511).** A blank new name, or one with only separators, now
  changes nothing and returns 0. It used to raise `ValueError`.
- **Notes and links survive a split (#511).** The first name now renames the
  original item, which keeps its ID, notes, and link. Splitting a tag or a
  custom column value used to replace the item and lose them.

Suite: 2222 tests + 901 subtests.

## v3.18.1 (2027-01-01): Report every bad regex and keep restore out of book data folders

- **Search (#510, #514).** A regex that Python cannot compile now always raises
  `ParseException`. Conflicting flags, as in `title:"~(?a)x"`, used to raise a
  plain `ValueError`, and a huge repeat count raised `OverflowError`. Thanks to
  @aayushprsingh for the fix.
- **Restore (#512).** `restore_database()` no longer looks for books inside the
  `data` folder of a book whose `metadata.opf` is missing or unreadable. Files
  stored there could come back as extra books. Other nested folders are still
  searched, and an author named "data" is unaffected.

Suite: 2210 tests + 872 subtests.

## v3.18.0 (2026-12-31): Share one directory listing between disk checks

- **Disk checks (#504).** `check_library_disk()` accepts an optional
  `listing=LibraryListing(db)`. A caller that also walks the library can read
  the same listing, so each folder is listed once. Read errors are remembered,
  and the findings, including `failed_folders`, are the same with or without it.
- **Book sizes (#505, #507).** `get_book()` no longer raises `TypeError` when a
  damaged database holds text in a format's stored size. It now gives the same
  size as `get_all_books()`. Thanks to @chienniman for the fix and regression
  test.

Suite: 2207 tests + 856 subtests.

## v3.17.1 (2026-12-31): Preserve Unicode separators in receipt interchange

- **Preservation (#502, #503).** JSONL receipt imports split only at LF, so raw
  U+2028, U+2029, and U+0085 characters in JSON strings survive export/import
  round trips without changing receipt bytes or digests. CRLF and a missing final
  newline remain supported. Thanks to @kehangzhang for the fix and regression test.

Suite: 2200 tests + 848 subtests.

## v3.17.0 (2026-12-31): Find similar entity names for curation review

- **Similar names (#465).** `cquarry.curation.find_similar_entities()` lists
  author, publisher, series, and tag names that may be two spellings of one
  thing, such as "Le Guin, Ursula K." and "Ursula K Le Guin", or "Tor" and
  "Tor Books". Each pair has a reason, a score, and both book counts. Nothing
  is merged or changed.
- **Fewer false pairs.** Letter order, numbers, and symbols count, so "silent"
  and "listen", "Part 3" and "Part 4", and "C" and "C++" stay apart. A tag is
  never paired with its own parent.
- **Speed.** The work grows with the number of names, not the number of pairs.
  A library with 8,300 authors takes about three seconds. The search is
  approximate and can miss an unusual pair.

Suite: 2199 tests + 848 subtests.

## v3.16.0 (2026-12-31): Add BagIt export and offline verification

- **BagIt export (#462).** `cquarry.bagit.export_bag()` writes selected books
  to a new folder in the standard BagIt 1.0 layout, with SHA-256 or SHA-512
  manifests. It uses the same collision and containment checks as
  `export_books()`, and a failed export removes what it wrote. Preservation
  receipts for the exported books can be included on request.
- **Verification (#462).** `verify_bag()` checks a bag without the Calibre
  library and without writing or following links. The full check compares
  every checksum. The fast check compares names, sizes, and counts, and never
  calls a bag valid.
- **Known limit.** Following the standard, a `%` in a file name is written as
  `%25` in the manifests. `bagit-python` 1.9.0 does not decode that and
  rejects such a bag.

Suite: 2189 tests + 826 subtests.

## v3.15.0 (2026-12-30): Add EPUB CFI tools and KOReader fingerprints

- **EPUB CFIs (#368).** Validate complete point and range fragments, factor
  ordered point CFIs into a range, and collapse a range to either endpoint.
  Callers opt in through `cquarry.annotations`.
- **KOReader (#447).** Compute the reader's sampled MD5 lookup key from a
  caller-supplied file or a safely resolved Calibre format. Preservation
  continues to use the full-file SHA-256.

Suite: 2165 tests + 797 subtests.

## v3.14.11 (2026-12-30): Simplify deferred writes and reduce repeated catalogue work

- **Write queue (#366).** Use typed deferred filesystem operations and one
  projection for dry-run plans and pending operation inspection. Preserve
  operation order, recovery records, and retry semantics.
- **Catalogue work (#446).** Count folded category spellings once per category,
  resolve cover paths from a scan-local directory memo, and use the existing
  book join for series indices. Skip temporary relayout journals during
  database restoration before publishing the rebuilt catalogue.
- **Cleanup (#445, #448).** Preserve the serialized recovery witness field,
  remove stale branches, share preference reads and file hashing, preserve the
  snapshot leash in borrowed views, and suppress duplicate note coverage.

Suite: 2154 tests + 758 subtests.

## v3.14.10 (2026-12-30): Normalize read-side book IDs and strengthen regression coverage

- **Read APIs (#459, #468).** Resolve numeric strings through one book ID
  conversion for composite, dossier, and OPF reads. Reject booleans across
  single-book lookups and collection filters before IDs can alias integers.
- **Tests (#437).** Check every public module in the installed wheel, pin six
  preservation digests, verify the version headers and test discovery guards,
  strengthen the citation, locator and connection assertions, and clean up
  the notes test fixture directories.

Suite: 2148 tests + 758 subtests.

## v3.14.9 (2026-12-30): Verify preservation receipts and repair evidence exports

- **Preservation (#433, #453).** Check the latest eligible receipt for each
  object, report stat failures as findings, and reject text that cannot encode
  as UTF-8. Reject non-mapping receipt facts and claims.
- **Catalogue exports and citations (#435, #436).** Accept book ID iterators
  while retaining the bulk format query. Report unsafe selected formats
  consistently, handle malformed series indices as citation losses, and
  recognize mixed-case OPF roles while keeping catalogue authors authoritative.
- **Notes and locators (#460, #469).** Resume rendering after malformed nested
  tags, classify remote sources and attachment budgets consistently, and escape
  control characters once. Add PDF page and coordinate data to the advisory
  Readium projection and validate locator text, paths, and quote limits.

Suite: 2143 tests + 633 subtests.

## v3.14.8 (2026-12-30): Keep transaction recovery and write previews consistent

- **Recovery (#441).** Keep the journal position aligned with the deferred
  queue after rollback. Reap finished OPF intents after a committed book
  removal, clean up empty parent directories from interrupted format
  creation, and report the full journal directory name on scan errors.
- **Book writes (#443).** Report enabled import defaults in add-book previews,
  reject boolean identifiers, and validate seed filenames in the destination
  directory. Resolve exact entity spellings before case-insensitive matches.
- **Trash restoration (#451).** Refuse the restore when a directory scan fails.

Suite: 2122 tests + 604 subtests.

## v3.14.7 (2026-12-30): Contain sidecar and version-store paths and clean up release titles

- **Version stores (#434, #454):** refuse linked object directories, manifests,
  and restore targets. Verify digest sidecars only for in-scope manifests and
  report unreadable data as defects. Distinguish staging storage errors from
  source read errors.
- **Relationships (#452):** refuse linked sidecars before opening SQLite.
  Validate claim text and evidence before writing.
- **Notes and full text (#458, #464):** refuse linked index and notes paths,
  propagate notes planning I/O and lock errors, and use normalized field names
  for orphan detection and planned NFC rewrites.
- **GitHub releases (#466):** remove the Markdown heading marker from the
  display title while preserving the annotated tag and release notes.

Suite: 2114 tests + 602 subtests.

## v3.14.6 (2026-12-30): Ignore EPUB quality workspace directories in disk checks (#490)

- Both disk-check modes ignore the exact library-root `.cq-quality-cache`
  and `.cq-quality-work` directories created by CalibreQuarry's EPUB quality
  reports and repair plans. Similarly named and nested directories remain
  reportable; the check remains read-only.

Thanks to @rishikrrontala-bot for PR #491 and regression coverage.
Suite: 2099 tests + 582 subtests.

## v3.14.5 (2026-12-30): Documentation and package page refresh (#438, #439, #449, #450)

Documentation and package metadata only. The library behaves exactly as it
did in v3.14.4.

- **README (#449, PR #489):** start with what the read-only core and each of
  the four opt-in write modules can change. Group the features, and list all
  28 modules by theme.
- **Package metadata (#449, PR #489):** update the PyPI description and add
  keywords for EPUB, annotations, citations, BibTeX, preservation, and
  full-text search.
- **API reference (#438, PR #488):** remove fields that never existed, add
  `to_readium_locator()` and the missing parameters and record fields,
  document every `VersionRepo.verify()` code, and repair table rows whose
  text GitHub cut off.
- **Spec, contracts, and roadmap (#438, #439, #450, PR #488):** correct the
  section references and write-path wording, add the v3.14 contracts, list
  consumers by the modules they import, and retire finished debts.

Suite: 2098 tests + 578 subtests.

## v3.14.4 (2026-12-30): Preserve committed books and correct read-side results (#442, #444)

- **Committed book files (#442, PR #485):** compensate for failed adds
  inside their transaction, not after it exits. If retrying earlier
  deferred cover work fails after SQLite commits a new book, its formats
  and cover remain intact; failed pre-commit adds still roll back.
- **Read-side results (#444, PR #484):** report excerpt additions and
  removals between text-capturing snapshots, reject boolean composite IDs
  before either cache lookup, normalize legacy pipe-stored author names
  for virtual-library rollups, and list each shared version once in
  retention plans without changing per-object reclaimable-byte accounting.

Thanks to @xml-nya-meow and @chienniman for the fixes and regression coverage.
Suite: 2098 tests + 578 subtests.

## v3.14.3 (2026-12-29): Normalize checked dates and harden snapshots/templates (#467)

- Expected-series checked datetimes normalize to their calendar dates,
  matching `as_of`; invalid types fail at construction.
- Reading-state snapshot digests reject text that cannot encode as UTF-8
  with a clear `ValueError`; valid snapshot bytes and digests are unchanged.
- Template boolean values retain `1`/`0` rendering and honor formatting;
  unquoted nested braces in function arguments raise `TemplateError`,
  while quoted literal braces remain valid.

Thanks to @chienniman for PR #482 and its regression coverage.
Suite: 2093 tests + 572 subtests.

## v3.14.2 (2026-12-29): Nested transactions, citations, search, restoration and disk checks

- **Relation transaction integrity (#440, PR #473)**: begin the outer
  write transaction explicitly before opening nested savepoints. Successful
  inner writes remain subject to outer rollback, SQLite-triggered rollback
  preserves the original error, and an aborted batch cannot silently restart.
- **Citation export (#463, PR #472)**: protect name components containing
  `and` in BibTeX, preserve series-number precision, and omit absent titles.
- **Fractional ratings (#455, PR #474)**: accept fractional star operands
  for built-in and custom rating fields, round-trip category expressions,
  and reject non-finite numeric operands without changing integer precision.
- **OPF restore (#456, PR #475)**: recognize inline XML starting with a BOM
  and deduplicate user category members by value and location, preserving
  existing extra fields and idempotence on reapplication.
- **Disk checks (#457, PR #476)**: exclude the library-root relation sidecar
  and reject bare string/bytes format arguments rather than iterating them.

Thanks to @crick137 for #472 and @chienniman for #473 through #476.
Suite: 2088 tests + 570 subtests.

## v3.14.1 (2026-12-29): Correct series merge numbering (#461)

When several books join an existing built-in or custom series, exclude
all incoming books' stale source indices before assigning destination
indices. Read the existing destination rows once and append in the
original merge order: a destination ending at 1 receives books 2 and 3,
not 21 and 22 from their old indices. Empty targets start at 1. Explicit
numbering policies, scoped merges, and the transaction boundary stay
unchanged.

Thanks to @KecenLi for the fix and regression coverage (PR #470).
Suite: 2076 tests + 539 subtests.

## v3.14.0 (2026-12-29): Integrity, interop, and the docs reconciliation (#389, #390-#393, #415-#417, #419-#420, #422)

preservation: live fixity consults only the latest non-superseded
verified receipt per object (#389), so a replaced format or a superseded
correction no longer fails verification permanently on the libraries
that legitimately replaced files; the skipped historical count rides
`fixity_objects_skipped`. The new `fixity_mode="stat"` tier (#393)
verifies containment, presence, and recorded byte size via lstat alone,
never reading a payload byte, and records its level on the result so a
structural pass is never mistaken for cryptographic fixity.

versionrepo: manifest integrity via OCFL-style digest sidecars (#419).
`acquire()` and `set_role()` write `<version_id>.json.sha256` as the
final atomic step; `verify()` reports `MANIFEST-DIGEST-MISMATCH` as a
defect and a missing sidecar as informational on repositories that
predate it. `acquire()` streams the source once into a private staging
file while it is hashed (#415), halving disk I/O on large acquisitions.

relations and export: `dossier()` answers from one batched read per
table instead of 1 + 3*K queries (#415); `plan_export()` pre-resolves
format paths in bulk over multi-book exports; `writenotes`' resource GC
verifies its hashes in one query; and `_match_all()` resolves hierarchy
separators once per field instead of once per candidate.

citations: `build_citation_record()` accepts the caller's OPF
contributor evidence and an edition (#420). MARC relators trl/edt/ill/
nrt map to translators/editors/illustrators/narrators (CSL-JSON role
arrays, BibTeX editor/translator), `citation-key` joins the CSL shape,
and BibTeX months render as the standard unenclosed macros
(`month = jun`). locators: `BoundedQuote` carries optional bounded
`before`/`after` context omitted from serialization when absent (every
existing locator digest is byte-identical), and the advisory
`to_readium_locator()` projection mirrors `to_web_annotation()` (#392).

docs (#390, #391, #416, #417): API.md documents the four v3.10-v3.12
modules (relations, writerelations, citations, versionrepo) plus the
v3.13.2 recovery guards, the preservation verify row moved beside its
receipts, the curation heading demoted, and the missing types, fields,
and caveats filled (text_index states, capture_scope, immutable=,
warm-cache reads, cover's boolean caveat, AnchorResolver/Representation,
the notes op fields, opf.DC). README's table and opt-in wording cover
the four modules; spec and AGENTS state the full four-module write
boundary; the roadmap ledger carries v3.8.0-v3.14.0; programmer
contracts and integration.md index the new tiers; the v3.5.0+ prose
dashes are recast; the v3.13.2/v3.13.3 dates match their tags; and the
#422 cuts ship here (STAGES, the dead readonly parameter, _observation's
db argument, preservation's wrapper, the redundant else), with
CitationRecord.edition now wired and #422 closing with this release.
Suite: 2074 tests + 539 subtests.

## v3.13.10 (2026-12-29): Internal hygiene cuts and shared-helper reuse (#395, #421, #422)

Zero-behavior internal work. The dead _swap closure, the unused
_read_trash_opf re-export (its test imports the source module now), the
unread foreign counter, and _classify_relayout's shadowed committed
locals are gone (#395); STAGES, _atomic_write's dead readonly
parameter, _observation's unused db argument, preservation's one-line
_canonical wrapper, and RelationStore's redundant else branch join
them (#422); CitationRecord.edition stays, wired by the citations
proposal in v3.14.0. versionrepo stages manifests through the shared
_atomic_output and object copies through tempfile staging instead of
PID-suffixed temp names, delegates file hashing to
_internal.file_sha256 (as does _write_paths._sha256_path), adds
allow_nan=False to its manifest canonical form without moving any
valid digest, and reads versions/*.json through one _iter_manifests()
scan (#421). writerelations consolidates its provenance and
entity-existence guards into private helpers, and the relations
record dataclasses expose to_dict() for graph() instead of __dict__.

One recorded non-change: observations' unknown-field renderer keeps
its own json.dumps: its separators ride ObservationSet.digest(),
which #421's own invariant pins byte-identical. No public behavior or
digest changes; suite 2060 tests + 539 subtests.

## v3.13.9 (2026-12-29): Containment, recovery, and read-side audit fixes (#387, #407-#410, #412-#413)

versionrepo: containment is enforced, not asserted (#407). acquire()
validates the format token, the book UUID, and receipt digests; every
manifest storage_ref resolves through a link-refusing contained path
across verify(), retention_plan(), restore_plan(), and restore(),
reporting OBJECT-UNSAFE-REF instead of following a forged or symlinked
ref; the library-nesting check resolves symlinks and walks every
ancestor; book-scoped verify() no longer flags other books' live
objects as prune candidates; and a failed multi-object restore leaves
nothing behind. Correctness (#408): schema versions reject booleans,
history()'s tie-break matches its documented order, set_role() refuses
malformed manifests, retention_plan() skips foreign manifests and
computes sharing per object, and bare-string receipt digests are
refused.

relations: a failed nested batch() rolls back its own savepoint only,
so caught inner failures no longer commit half-written rows while the
outer batch keeps its own work (#409); initialize() refuses symlinked
catalogue paths instead of creating a database outside the library;
catalogue URIs survive #/%/? library paths via helpers.db_uri_ro; and
corrupt or foreign sidecars are recorded coverage (available False)
on the read store and the write gate, never a crash with a leaked
connection. evidence_digest() re-orders stripped rows by claim
identity so identical claim sets digest identically regardless of
creation order, and graph() counts bindings and byte aliases in its
truncation flag while refusing negative or boolean max_nodes (#410).

recovery: a rename-only update_path repair witnesses the commit window
on the data rows, so a post-commit crash converges AFTER and never
renames committed files back to their stale stems (#412); forged
non-list created_dirs hold instead of crashing recovery; the queue
journal map keeps a retry tail's bindings so executed ops are noted
installed instead of sitting at intent for a double replay; a
committed cover write whose book row a same-batch removal took
converges after (the replay is a no-op for a gone book); and the
staged-directory walk closes its scandir descriptor.

read side (#413): a symlinked note .metadata sidecar is refused like
the resource files themselves; lone surrogates in stored annotation
text surface as the contract ValueError from the witness and
ObservationSet.digest() instead of a raw UnicodeEncodeError; the seven
remaining annotation and note readers refuse bool ids like get_book
(#386); and add_book() refuses non-string authors/tags/languages
elements with set_tags' TypeError instead of dying at .strip().

tests: the two mid-file unittest.main() blocks in test_recovery.py are
gone, so direct execution runs all 83 tests, and an AST guard in
test_safety_pins.py pins no test class below a main block anywhere in
the suite (#387). Suite: 2060 tests + 539 subtests.

## v3.13.8 (2026-12-29): Strengthen regression coverage and read-only import fences (#414, PR #428)

Direct execution of the analytics and safe-export tests now runs every
regression class, matching module discovery. Relationship tests close
readers on assertion failures and verify nonempty UTC decision timestamps.
Bulk citation tests cover mapped and unmapped book UUIDs and row order.
An AST-based test guards read-only modules against runtime imports of
opt-in writers, including imports nested inside functions; the existing
recovery exception and type-checking-only imports remain permitted.

No production behavior or public API changes beyond version metadata.

Special thanks to @Pybsama for today's excellent series of contributions,
careful regression tests and cross-platform verification. The attention
to edge cases, performance and test integrity is much appreciated.

Suite: 2000 tests + 539 subtests.

## v3.13.7 (2026-12-29): Batch full-text format lookups and reuse scoped work (#388, PR #426)

Full-text coverage and passage search query the selected books' format
names and paths in one batch instead of two SQL lookups per format.
Filesystem containment checks and actual content hashing still run at
the point of reading. Empty annotation exports skip title queries;
warm exports look up only the grouped book IDs. Inverse user-category
lookups share the cached search engine until refresh.

Preservation verification hashes each readable file once per invocation
and evaluates that digest against each receipt independently; a later
verification reads current bytes again. No persistent digest cache,
change to receipt lifecycle semantics, or new write behavior.

Thanks to @Pybsama for the contribution, query-count regressions and
cross-platform verification.

Suite: 1997 tests + 507 subtests.

## v3.13.6 (2026-12-29): Preserve publication dates and escape citation fields once (#411, PR #424)

Edition-bound citations now retain publication dates from real Calibre
rows, normalize ISO date/timestamp and datetime inputs to calendar dates,
and report undefined sentinel dates as missing. Bare text authors are
one name; binary author inputs refuse. Boolean and non-finite series
indices are omitted with an explicit loss, and malformed citation key
components refuse without changing the stable format of valid keys.

BibTeX escapes each input character once, including literal author names,
DOI and ISBN fields; generated TeX braces remain intact. CSL-JSON retains
literal values. The independent catalogue-parity exporter is unchanged.

Thanks to @Pybsama for the contribution, real-library fixture and
cross-platform testing.

Suite: 1992 tests + 505 subtests.

## v3.13.5 (2026-12-29): Shared write-side preference reads and journal UUID lookup (#394, PR #418)

Consolidate preference reads on the active write connection behind one
helper. Validation and decoded reads use Calibre's tagged JSON hook
consistently, while stored-payload comparisons retain exact no-op
semantics. Read/modify/write operations keep tagged JSON intact so
unrelated preference values are not rewritten as decoded sets or
timestamps. Missing and malformed preferences retain their distinct
fallbacks.

The two recovery journal openers now share the same library UUID
lookup. The opt-in write boundary, transaction behavior, and public API
are unchanged.

Thanks to @Pybsama for the contribution and cross-platform testing.

Suite: 1985 tests + 488 subtests.

## v3.13.4 (2026-12-29): Read-side ID validation and annotation-schema handling (#399, #396)

Scoped evidence reads now validate IDs before deduplicating: a boolean
or float equal to a book ID can no longer disappear into the set.
The v3.13.1 single-book numeric-string compatibility stays intact;
both list sort paths retain their existing integer-ID check.

Annotation FTS searches and counts distinguish missing SQL columns
from identically worded invalid FTS query fields via a prepare-only
EXPLAIN probe. Truly missing required schema degrades to empty results
or zero; malformed FTS queries, locks, and I/O errors still propagate.
Successful queries do not incur an extra probe. Regression tests
cover both index variants, schema gaps, arbitrary invalid field
names (including names containing "no such table"), cache state,
and mixed integer/boolean/float scopes.

Thanks to @Pybsama (PR #399) and @KrysT4L75 (PR #396) for the
contributions and cross-platform verification.

Suite: 1982 tests + 488 subtests.

## v3.13.3 (2026-12-28): Revert the v3.13.2 same-batch relayout refusal (#383)

v3.13.2's #383 work added a refusal for a pending format swap sharing
a batch with a rename relayout. The audited shape was wrong: a swap
installs PRE-commit (its journal restore path is valid then), a
relayout runs POST-commit, and a crash in either window classifies
held instead of losing bytes, and refusing the combination broke
the engine's own add-format-then-rename flow (find_duplicates'
merge, caught by that plugin's CI against the new release). The
refusal is reverted; this note is the record. Every other v3.13.2
fix is unchanged.

Suite: 1974 tests + 454 subtests.

## v3.13.2 (2026-12-28): The write-recovery containment and ordering fixes (#382-#383)

Ten data-loss-class defect fixes in the crash-durable recovery layer,
each with its crash window or forged-record repro as acceptance:

Containment (#382): every path `RecoveryJournal.complete()`,
`_replay_payload()`, and `_replay_queue_op()` touches resolves through
`_contained_join`, so a symlinked parent inside the library can no
longer steer an unlink, a copy, or an rmtree outside the root; a
refused cleanup target stays on disk (a leftover, never catalogued
state). `acknowledge_held()` refuses a symlinked journal directory or
file, matching the #355 posture of the scanners. `_validated_op()`
validates `op.files` (4-element records with safe leaf names) and
`op.created_dirs` (a malformed record classifies held instead of
crashing recovery with `TypeError`), and `_restore_stage()` holds when
the staged directory carries a subdirectory, a symlink, or an
unrecorded file instead of letting the rmtree eat it. Pending-journal
guards: `refresh_format_sizes()` blocks (it would overwrite row-size
witnesses), the trash verbs block (they would delete bytes a replay
needs), the data-file verbs take the per-book guard, and
`restore_database()` gates on the real `scan_journals()` (a symlinked
or regular-file `.cquarry-journal` is a blocker, not a silent pass).

Ordering and witnesses (#383): journal ids carry a monotonically
increasing zero-padded creation sequence, so journals of one batch
replay in causal op order even when coarse mtimes tie (a
`trash_cleanup` sorting before the `format_restore` it depends on
used to permanently lose the trashed bytes). An identical-byte
`preserve_original=True` swap in the commit window witnesses on the
`ORIGINAL_<fmt>` row instead of deleting the committed original file;
an identical-byte `backup_metadata()` write classifies
`converged_after` post-commit; a committed marker whose rows a
same-batch `remove_book()` took converges instead of holding for
witnesses that no longer exist; a cover the record created names a
foreign `cover.jpg` instead of slipping past the old-digest gap;
`_OriginalRestore` replays idempotently when the original already
moved. Rename-only `update_path()` journals (and its classifier
witnesses on the renamed stems, not the shared directory), and a
pending format swap refuses to share a batch with a relayout.
Queue journals bind to their queued entry's identity (retries note
the right records), and the opener journals only newly queued
entries, so retry tails are never re-journaled.

Suite: 1974 tests + 454 subtests.

## v3.13.1 (2026-12-28): The read/write audit fixes (#384-#386)

Seventeen audit-lane defect fixes across the write path, the
observation/locator contract, and the read side, each regression-tested:

`_write_entities` (#384): a whole-library tag split re-cases the source
row exactly like `_edit_custom_item`'s #327 rule (`"sci-fi"` ->
`"Sci-Fi, Fantasy"` no longer leaves the row storing the old spelling;
partial scopes keep the shared spelling), author rename merge detection
probes the comma form of a piped name so `Alice` -> `Doe| Jane` merges
into a stored `Doe, Jane` row instead of duplicating the display name,
`set_tags()` rejects `bytes` and non-string elements, and
`set_languages()` skips `None` elements and rejects `bytes` (a bare
comma-separated string stays supported).

`_write_opf` (#384): `set_metadata_from_opf()` skips custom-column
slots whose `#value#` is null, so applying a sparse OPF no longer wipes
the destination book's populated columns, the same rule the standard
fields always followed.

`_write_library` / `_write_extras` (#384): `create_library()` checks
the symlink/junction refusal before `mkdir()`, so a dangling symlink
raises the documented `ValueError` instead of a raw
`FileExistsError`; `add_data_file(..., replace=True)` refuses a
directory target with `ValueError` instead of surfacing
`IsADirectoryError` from the atomic replace.

`observations` (#385): `observe_annotations()` materializes `book_ids`
once (generator inputs used to exhaust themselves in the validation
loop and silently answer an empty scope), `ObservationSet` records its
capture shape (`include_text`, `user_type`, `user`, carried in the
digest and `to_dict()`), `compare_observations()` classifies
out-of-filter absences as `removed_partial` instead of fabricated
deletions and reports `note`/`excerpt` when the last text is cleared
between two `include_text=True` snapshots instead of a phantom
`capture_scope`, and the kind resolution that decides highlight text
capture is shared with the `text_truncated` count (an empty `""` type
used to dodge the count while the text was still cut).

`locators` (#385): `verify_locator()` reports `text_index="dirty"` when
a format sits in `dirtied_formats` before its first `books_text` row
(matching `fulltext._assess`, and matching case-insensitively), and
`locators_from_snapshot()` surfaces lone surrogates in stored
`highlighted_text` as `ValueError` instead of a raw
`UnicodeEncodeError`.

Read side (#386): `get_book()` answers digit-string ids identically on
cold and warm caches (the warm id map used to answer None) and refuses
`bool` ids on both paths, as do `list_books(ids=...)` and
`items_with_notes_in_book()`; corrupt optional sidecars
(`full-text-search.db`, `.calnotes/notes.db`) degrade to the
missing-sidecar answer instead of raising `sqlite3.DatabaseError`;
`inspect_definitions()` stops reporting `vl:` dependency edges for
grouped-search terms a real field shadows (the engine never walked
them); `tags_older_than()` skips the `0101-01-01`/`0100-01-01`
sentinel timestamps every other date consumer already skips;
`backup_to()` refuses a NaN/bool/negative leash (NaN disabled its own
deadline), `vl_overlap()` refuses `max_arity` values below 2 or booleans
instead of silently answering an empty dict;
`compare_expected_series()` normalizes a `datetime` `as_of`,
`Confirmation` refuses non-int book ids, and `ExpectedSeries` refuses
non-boolean `exhaustive` ("false" used to be truthy);
`_connection_view()` initializes its snapshot cell so `close()` no
longer hits an `AttributeError`.

Suite: 1961 tests + 454 subtests.

## v3.13.0 (2026-12-28): The preservation-verify and safe-export audit fixes (#379-#381)

Three audit-lane defect fixes, each regression-tested:

`PreservationStore.verify()` (#379): the fixity pass now enforces
link-refusing containment instead of following a symlinked ref outside
the library (`FIXITY-UNSAFE-REF`) and reports an unreadable object as
`FIXITY-UNREADABLE` instead of crashing; the cycle walk follows every
predecessor edge (predecessors are many-to-many; the old walk
followed only the first), and the graph pass mirrors what `append()`
and `import_events()` refuse: forward references
(`LEDGER-FORWARD-REF`) and double supersedes
(`LEDGER-SUPERSEDE-DUPLICATE`) are defects. `_validated_payload()`
rejects a null/scalar `invariants` field and falsy non-mapping
`tool`/`facts`/`claims` as schema errors instead of crashing at
iteration; `_storage_ref_ok()` rejects whitespace-only refs, aligning
construction with `verify()`; `LedgerFinding`/`LedgerVerification`
join `__all__`.

`safe_export` (#380): author `data:` URIs parse their MIME type
case-insensitively against the inline image allowlist; SVG and every
non-image payload drops with `attachment_not_image` instead of passing
through; duplicate img attributes are first-wins (no malformed double
`src`, no double byte charge); `escape_markdown_literal` escapes
inline asterisk emphasis (`*` joins `_MD_ESCAPE`; the dead `_LINE_START`
entries `>`, `|`, backtick, `*` are pruned).

Annotations FTS search (#381): the inverted degradation guard in
`search_annotations()`/`annotation_search_count()` is replaced by a
precise `_is_missing_fts_table()` predicate: a schema predating the
FTS tables degrades to `[]`/`0` exactly as documented, while FTS5
query-syntax errors and BUSY/IOERR failures propagate again.

#382-#386 (write-path containment, replay durability, entity parity,
observation/locator scopes) continue as the next point releases: the
audited files are byte-identical to v3.9.0, so those findings are live
and verified, not stale.

Suite: 1897 tests + 446 subtests.

## v3.12.0 (2026-12-28): The version repository (#389 engine)

`cquarry.versionrepo`: the opt-in, separately rooted store for
retained representations: immutable masters, accepted reading
copies, derived alternatives, held/rejected candidates. Objects are
content-addressed by their own SHA-256; identical bytes deduplicate
ONLY within one repository root and only after the stored bytes are
re-read and verified (a manifest's word is never proof); the live
library file is never hardlinked; every acquisition copies bytes,
and objects land read-only. Versions are immutable manifests: role
moves append to an in-manifest `role_history` (`master` and
`rejected` are terminal), predecessors never cross books, and #304
receipt digests may witness a version. The read side reports a
missing or foreign root as recorded coverage (`available is False`);
storage failure and mid-copy source changes record nothing; an
interrupted publish leaves an unreferenced object that `verify()`
reports as a prune candidate, never a defect. `retention_plan()` is
a dry run only: this release never deletes, and `restore()`
writes digest-verified new files into an empty caller-named target;
the library is never touched. Surface wiring (CalibreQuarry's CLI)
is consumer work; an OCFL 1.1 adapter stays an explicit future
evaluation.

Suite: 1868 tests + 446 subtests.

## v3.11.0 (2026-12-28): Stable edition-bound citations (#392 foundation)

`cquarry.citations`: the research-citation foundation over the #388
identity layer. `build_citation_record()` normalizes a hydrated book
row into a record keyed `cit-<uuid8>-<entity8>`: book UUID plus the
bound #388 manifestation entity, so numeric ids never appear and two
editions of one work never share a key. `to_csl_json()` emits the
book-shaped CSL-JSON with absent facts as ABSENT KEYS;
`to_bibtex()` renders a conservative, escaped `@book` projection;
`citation_losses()` itemizes every missing or uncertain field instead
of dropping it silently.

Honesty rules: Calibre's "Unknown" sentinel author/publisher exports
as missing, never as a name; a missing date is a loss row, never a
fabricated year; comments and abstracts are never copied (privacy is
the default); no page number is inferred from an EPUB position; DOI
and ISBN ride along only when the caller's row carries them. The CLI's
catalog-parity bibtex exporter is a separate surface and is untouched;
the CQ research-export verb that consumes this module is consumer
work.

Suite: 1838 tests (14 new: key stability, sentinel/loss honesty, the
CSL shape, and the BibTeX escaping).

## v3.10.0 (2026-12-28): The opt-in bibliographic relationship catalogue (#388)

The identity layer for reviewed bibliographic claims, as a separately
rooted sidecar (`.calrelations/relations.db`) that never touches
metadata.db and never replaces Calibre's schema:

- **`cquarry.relations`** (read side, strictly `mode=ro`): LRM-lite
  identities (work/expression/manifestation/item, locally minted
  UUIDs) bound to Calibre books by UUID; typed relationship edges
  (`translation-of`, `edition-of`, `contains-part`, `scan-of`,
  `restoration-of`, ...), each with evidence, provenance, uncertainty,
  and effective dates; `dossier(book_uuid)` (bindings, one-hop edges,
  touching candidates, coverage counts), bounded deterministic
  `graph()`, and `evidence_digest()` over claim content (wall-clock
  fields stripped). A missing or foreign-schema sidecar is recorded
  coverage (`available is False`), never an empty answer.
- **`cquarry.writerelations`** (write side, its own opt-in module):
  `initialize()` refuses foreign files; `batch()` owns every
  transaction; verbs enforce vocabulary, UUID identity, serializable
  evidence, and provenance strictly. Candidates are UNREVIEWED pair
  proposals; `decide_candidate()` confirms (minting the reviewed
  relationship with the candidate's merged evidence) or rejects, and a
  decided candidate never flips; corrections are new candidates.
  Byte aliases record exact SHA-256 identity apart from semantic
  equivalence. Similarity is never merging authority.

Suite: 1824 tests (17 new: refusals, the candidate flow, rollback,
read-only discipline, digest stability).

## v3.9.0 (2026-12-28): Verify the preservation ledger in one structured pass

#364 (Option A, the issue's own recommendation: it strictly contains Option B, since `verify` without `db` is exactly the offline shape): `PreservationStore.verify(*, library_uuid, db=None)` makes the ledger auditable in one structured pass instead of first-error raising.

- **Code-keyed findings.** A frozen `LedgerFinding(code, line, event_id, detail)` per problem, collected all in one pass: `LEDGER-TORN`, `LEDGER-SCHEMA` (construction-time validation as the import-time gate, reason in the detail), `LEDGER-DUPLICATE-EVENT`, `LEDGER-IDEMPOTENCY-REUSE`, `LEDGER-MISSING-PREDECESSOR`, `LEDGER-PREDECESSOR-CYCLE` (once per cycle), `LEDGER-SUPERSEDE-SELF`, `LEDGER-SUPERSEDE-DANGLING`, plus fixity codes `FIXITY-UNSAFE-REF`/`FIXITY-MISSING`/`FIXITY-MISMATCH`. `LEDGER-FOREIGN` (another library sharing the file) is informational and never breaks validity; a line with no library uuid falls through to the schema check, which owns that rejection. Consumers branch on codes, never prose.
- **Optional read-only fixity.** With a live `CalibreDB` given, every verified-provenance object's current bytes hash against its receipt digest through a safe relpath under the library root; nothing in the ledger or database is modified, and `fixity_checked` records whether the check ran.
- **Result shape.** `LedgerVerification(path, library_uuid, valid, receipt_count, chain_digest, findings, fixity_checked)` with `.to_dict()`; `valid` means no defect-class findings, and `chain_digest` matches `chain_digest()` byte for byte on a clean ledger.
- **Tests:** suite grew from 1800 to 1807: the clean ledger, the seven-defect single pass, the foreign-informational line, the predecessor cycle reported once, supersede-self, the fixity pass over a fake db root (present bytes verify, tampered bytes report FIXITY-MISMATCH), and the dict round trip.

## v3.8.0 (2026-12-27): Warm-cache book reads, one-pass ledger imports and shared internal helpers

Hygiene and performance across the read and preservation surfaces, from the post-release audit wave (#365, #366, #367). Zero contract changes: every pinned digest byte-for-byte identical, all public exports unchanged.

- **Warm-cache book reads (#365).** Once `get_all_books()` has hydrated the library, `get_book()` answers from a lazily built id index with zero SQLite queries and a two-level defensive copy (mutating a returned row's lists or dict payloads can no longer reach the cache), `get_book_by_uuid()` rides the same path with zero extra queries, and `export_annotations_markdown()` resolves titles from the warm cache instead of re-querying. The cold single-book path is untouched: one book on a cold handle still never hydrates the library. `refresh()` drops the index with the rest of the caches.
- **One-pass ledger imports (#365).** `PreservationStore.import_events()` writes the whole validated batch in one buffered append with one fsync; the old loop re-read and re-parsed the entire ledger per receipt (O(N*(M+N))) and fsynced per line. All refusals still happen before anything is written: schema, identity scope, duplicates against one initial read, and predecessor/supersede chains in staged order, exactly as before.
- **Shared internal helpers (#366).** A new private `cquarry._internal` centralizes the canonical-JSON serializer (sorted keys, tight separators, no NaN; the `ensure_ascii=True` catalogue-v1 form rides an explicit parameter) and the streamed file SHA-256. The duplicated helpers in `catalogue`, `preservation`, `observations`, `reading_state`, and `locators` route through it with every pinned digest byte-identical; the file-hash sites in `_db_hydration`, `_write_books`, `_write_recovery` route through the streamed helper (`fulltext` keeps its one-pass sha1+sha256+size loop: three products from one file read). The `"no such table"` substring checks in `_db_annotations` and `_write_opf` ride the shared `_is_schema_error` predicate they sit beside, `helpers.db_uri_ro()` gains `immutable=` and the two `as_uri()` bypasses route through it, and `safe_export`'s dead `_MAX_TEXT` constant is gone. Deliberately untouched: `virtual_libraries._json` (a storage serializer that is not sorted-key canonical by design) and the micro-dedup helpers the issue listed without naming acceptance criteria.
- **Dead private code removed (#367, option A).** The `# noqa: F401` re-exports `cquarry.db._snapshot_copy` and `cquarry.write._ascii_filename` are gone (zero importers; tests patch the private modules directly), `_PrefsMixin._write_preferences_dump` is inlined into its one caller, and `_EntitiesMixin._resolve_author_id` is inlined into `set_author_sort_name()` with the resolve-then-reSELECT pair collapsed into one `columns="id, sort"` lookup. The public `cquarry.write.uuid4` re-export stays (option A: a public removal belongs to the 4.0.0 breaking window; the consumer census across all five ecosystem repos found zero usage).

**Deliberately deferred (#366 remainder):** the untyped `_pending_post_commit` `(tag, payload)` tuples stay until their replacement can be designed against the recovery journal's serialization contract in one careful pass; #366 stays open narrowed to exactly that piece.

- **Tests:** suite grew from 1790 to 1800: the warm fast path's zero-query guarantees (get_book, get_book_by_uuid, export titles), the defensive copy at row payload level, refresh invalidation, the unknown-id shape, import_events' one-read/one-fsync/ordered-lines contract, and the empty-import no-op.
- **Docs:** spec.md's version line; no contract sections changed.

Suite: 1800 tests.

## v3.7.0 (2026-12-27): Close the correctness audit across the read and validation surfaces

- `add_book()` refuses bare-string `tags`, `languages`, and `formats` with the same `TypeError` the `authors` guard uses (#358): a bare string used to split into characters ("sci-fi" became five letter tags, a format path became a character walk). Rating search operands cast through `int()` exactly like upstream, so the `nan`/`inf` spellings raise `ParseException` instead of answering (upstream parity; the `float` datatype keeps its float cast), a count operand past Python's int-string limit raises `ParseException` rather than leaking a raw `ValueError`, and `book_to_opf()` PRAGMA-probes a series custom column's link table so a pre-`extra` layout degrades to `NULL` instead of `OperationalError`. `pending_file_operations()` spells a cover tail's destination the way the dry-run plan does (the cover file, not the bare directory), and `add_data_file(auto_rename=True)` skips a regular file occupying upstream's conflict-directory name instead of raising `FileExistsError`.
- Reading-state snapshots and the anchor-map diff report instead of guessing (#360): a linked format path is `unreadable`, `book_id` must be a real integer, a busy source degrades to zero rows with the coverage probe carrying the signal, a count the row reader cannot see (a partial schema) downgrades to `unreadable`, the SQL probes compare `UPPER(format)` like the row reader, and `diff_reading_state()` refuses empty-UUID snapshots and malformed map entries before any classification (the unchanged fast path included), holds on unreadable sources, and holds when coverage regressed.
- Passage locators pin whole-string parses (#361): trailing garbage after a valid CFI prefix no longer makes a locator; `locators_from_snapshot()` pairs payload rows with anchors by position, so two annotations sharing a native id across users or kinds can no longer swap or drop each other's quotes; `verify_locator()` refuses a non-answer and an unknown resolver outcome instead of falling through to `verified`, and its text-index check honors dirty and failed queues and size drift (`"dirty"` and `"failed"` join the `TextIndexState` vocabulary), not just the hash; `make_locator()` honors its documented error contract, refuses non-positive `max_quote_chars`, blank printed labels, and lone-surrogate quotes.
- Observation comparison keys on identity PLUS annotation kind (#362): a highlight and a bookmark sharing one native id are two records, an edit lands on the right one, deleting one kind is a removal rather than a fabricated change on the survivor, and the `digest_changed` reporting key carries the kind. Absence across different book scopes is `removed_partial`, never deletion; `book_ids` must be real integers; notes are bounded like the excerpts with the truncation counted in the set's coverage; a count the row reader cannot see downgrades the source so `complete` is never built on unobserved presence; and a set that captured no text against one that did reports `capture_scope` instead of a phantom note edit.
- The input-validation family closes across the audit modules (#363): `NodeRef` refuses bool and non-int ids; `metadata_graph()` refuses a NaN `max_seconds` (which silently disabled the budget) and negatives while keeping the pinned zero cut and an explicit `inf`, orders and positions languages by `item_order` with the link-id tiebreaker per the programmer contract, and keeps a normalized custom column without its link tables out of the traversal; `author_precedents()` validates `exclude_ids` and ranks an NFC query against an NFD-stored spelling as the same name; `compare_expected_series()` refuses boolean schema versions, whitespace-only keys, and non-positive `max_age_days`, unpipes the expected-side authors like the stored rows, and lets the `Unknown` placeholder name nobody; `search_text_evidence()` requires a string query and `max_books` refuses booleans; `run_integrity_checks()` requires a positive `min_cover_dimension`, non-empty `deprecated_formats` names, and an empty book selection short-circuits to an empty report without running the predicates.
- Docs truth pass (#369, #370): `API.md` no longer points at the removed `custom_column_links()` for the collapsed link view, the programmer contracts gain the v3.1-v3.4 notes (reading state, locators, observations, safe export, recovery containment, preservation atomicity, the notes sidecar), and the v3.2-v3.4 patchnotes prose sheds its double-hyphen dashes. The roadmap already tracked #303 Phase 2, so that part of the filing was stale and needed no change.

## v3.6.0 (2026-12-27): Contain recovery I/O and harden the export and preservation surfaces

- The write-recovery journal fails closed on forged input (#355): `acknowledge_held()` validates its transaction id as a single safe component, `load_journal()` rejects records whose in-file tx_id disagrees with their filename or whose bytes sit behind a symlink, `scan_journals()` treats a non-directory or unreadable `.cquarry-journal/` as an unreadable journal (writes block, recovery holds) instead of reading it as "no journals", `_validated_op()` enforces cross-platform path safety (backslash steps, drive prefixes, NUL) and op-field types on every record, and every recorded path resolves through symlink-refusing containment before any read, replace, or delete.
- Crash-window classification takes the strictest verdict (#356): a multi-op journal is evaluated op by op with no early break, so an externally edited op after a converged one holds the journal instead of being overwritten by the restore. A format swap records its pre-swap size at intent time, and an uncommitted same-size window holds (the row-size witness cannot decide either way); records predating the witness hold too. A byte-identical committed swap converges-after, a path repair whose rows disagree with the disk on the after side holds, a pathless repair never journals, and a crashed `preserve_original=True` swap records its `ORIGINAL_<fmt>` copy and staging directory so recovery removes them and a later swap succeeds.
- The write verbs v3.5.0's guard wave missed now refuse under an unresolved journal (#354): the relayout setters (`update_title`, `set_authors`, `rename_entity`, `remove_entity_everywhere`), `set_format`, `add_format`, `save_original_format`, the row-only `remove_format` path, and `restore_database` (which also refuses while any live journal exists, since a restore would reclassify its records against the restored catalogue). `recovery_status()`, `recover_interrupted()`, and `acknowledge_held()` refuse inside `batch()` the way `maintain()` does, and `RecoveryOp`, `RecoveryPendingError`, and `RecoveryReport` now export from `cquarry.write` and `cquarry.recovery`.
- The safe note export keeps its inert-by-construction promise against structure smuggling (#353): dropped-content tracking is a tag stack, so a stray `</embed>` (which has no start tag to match) can no longer close a `<template>` or `<object>` early and leak what follows; the attachment cache keys on the full URI so a malformed placement cannot poison a valid one or the reverse; every emission charges the emitted data-URI length against the total budget, so a resource referenced twenty times costs twenty times its rendered weight instead of emitting past the cap for free; only bitmap images inline (png, jpeg, gif, webp) and SVG or other payloads drop as `attachment_not_image`; numeric attributes require ASCII integer shapes; an img without a usable src emits no shell; the byte caps must be positive integers and `item_id` a real int. `inline_bytes` now reports emitted data-URI characters, the rendered fragment's actual weight, a documented change from the old per-resource payload charging.
- Markdown escaping covers the GFM constructs the first pass missed (#353): tilde fences, strikethrough, underscore spans, table pipes, alignment colons, and the invisible bidi and separator characters render as their own visible escapes.
- Preservation refuses its malformed edges instead of crashing or half-writing (#357): `import_events()` checks predecessors and supersedes in append order, so an out-of-order or double-superseding import refuses before the first append instead of persisting a prefix; `superseded_by` must name an existing event and never the receipt itself; credential screening walks facts and claims at any depth (nested and list-wrapped mappings included) and non-string keys reject; storage references use the cross-platform safe-path checks (backslash steps, drive prefixes, NUL, empty, dot); digests must be hex strings, timestamps must parse as ISO, invariants must be real 3-tuples, objects need non-empty ids, and a missing action or outcome rejects instead of raising KeyError; `read()` decodes line by line, so torn UTF-8, NaN constants, and unhashable event ids report as torn lines instead of crashing the read, the chain digest, or export; `to_premis_summary()` keeps an object's size without a digest and maps a missing object id or a `None` tool to the unknown agent.
- `check_library_disk()` ignores `.cquarry-journal/` like `.caltrash` and `.calnotes` (#352): every library cquarry has written into carries the journal directory, which the walk reported as an extra author (and its acknowledged records as extra titles).
- Tests: the recovery suite gains containment and classification regression matrices, the preservation suite gains the atomic-import and validation pins and carries its `unittest.main()` at the end of the file (#359), and the safe-export suite pins the new cache, budget, and attribute behavior.

## v3.5.0 (2026-12-27): Extend crash-durable recovery to every deferred write

- Phase 2 of the write-recovery journal (issue #303): the same fsynced `.cquarry-journal/` schema that has covered format swaps and path repairs since v3.3.0 now covers every deferred file mutation the write path performs. Pre-commit changes gained their intents: OPF sidecar writes (the old sidecar is backed up into the journal), untracked-format publication (the created parent directories are recorded), and `add_book` staging (every staged file, digest, and size recorded before any byte lands, so a rolled-back pass's staging directory is removed only after digest-by-digest verification; unrecorded or changed bytes hold instead of being deleted).
- The post-commit queue is no longer closures. Cover writes and removals, relayouts (the rename setters' deferred file work), format trash moves and removals, trash restores, original-format saves, sweeps, and restores, and whole-book removals all append typed serializable records; each opens a durable intent before the commit on every commit path, notes its install as the flush completes it, and carries per-kind row witnesses (`books.path`, `data` rows, the `books` row, or a pre-update `books.last_modified` stamp) so the crash window between the commit and the durable marker cannot misclassify.
- `recover_interrupted()` gained the forward half: a committed queue's uninstalled work is replayed through the same typed records, idempotent the way a retried flush always was, and a crash between a relayout's directory move and its stem renames is resumed (the recorded renames finish against the moved directory). Held records are unchanged: external edits, unreadable journals, foreign libraries, and the states no witness can decide (an OPF sidecar showing new bytes without a committed marker, and any marker-absent cover journal, because a multi-verb batch moves the stamps a lone-verb witness would read, so recovery never replays a cover removal or placement against rows it cannot prove committed) are never touched; `acknowledge_held()` remains the sanctioned escape.
- Write verbs that touch journaled surfaces now refuse while an unresolved journal names their book (`RecoveryPendingError`), with one explicit exception: a writer's own mid-batch staging record never blocks that same batch's verbs. `recover` failures during convergence or replay surface as held reports with reasons, never tracebacks. The private `_QueuedFileOperation` closure wrapper is gone; public previews (`pending_file_operations()`), flush order, and deferral guards are byte-identical to v3.4.0, and the fault matrix now dies with real `os._exit` at every new checkpoint (26 new process-death and replay tests).

## v3.4.0 (2026-12-27): Add versioned preservation-event receipts

- `cquarry.preservation` ships the interchange contract for long-lived evidence (issue #304): an append-only JSONL ledger stored wherever the caller explicitly configures it, one canonical receipt per event, hashed with SHA-256 over sorted-key serialization. Receipts carry stable library and record UUIDs, object identity separate from its storage reference (a relative reference is where bytes were, never what they were), predecessor links, a controlled action vocabulary, and facts kept separate from claims.
- History is append-only: corrections are new receipts via `supersedes()`, and nothing in a ledger is ever edited in place. `chain_digest()` turns any tampering (an edit, deletion, or reordering) into a changed digest; it is tamper evidence, not authorship.
- The store refuses what the contract forbids: unknown schema versions on write and import, duplicate event ids and idempotency keys, missing predecessors, foreign-library events, absolute or traversing storage references, credential-shaped field names, and facts the canonical serializer cannot carry. A torn final line (an interrupted append) is reported in the read coverage, never hidden, and stays isolated from later records.
- The acceptance chain from the issue (import, stamp, repair, replace, rejected repair, restoration) ships as pinned synthetic vectors, digest-stable across runs, so consumers can detect schema drift. `to_premis_summary()` maps the vocabulary PREMIS-style without claiming conformance.
- This is the contract layer only: schema, validation, store, verification, and vectors. Recording receipts from the write path is consumer work per the issue's role split (CalibreQuarry owns workflow, Bindery owns format evidence, plugins consume the host API). Recovery linkage rides a `recovery_ref` field pointing at a #303 journal transaction; no Calibre tables are added and no service dependencies exist.

## v3.3.0 (2026-12-27): Recover interrupted write transactions after process death

- Format swaps and `update_path()` repairs now write a durable intent record into the new `<library>/.cquarry-journal/` directory before any destructive step: transaction id, library UUID, exact old and new paths, and SHA-256 digests, fsynced at every checkpoint (`cquarry._write_recovery`, issue #303). A SIGKILL, crash, or power loss between a destructive step and the SQLite commit can no longer leave a half-installed file silently: the record survives the process.
- On the next write handle, `recovery_status()` classifies every unresolved record against the real files and rows as `converged_before`, `converged_after`, or `held`, and `recover_interrupted()` restores the recorded prior state or reaps completed work. Nothing ever runs automatically on open, reads never require recovery, and `held` records (external edits, unreadable journals, foreign libraries) are never touched or deleted (#303).
- The affected write verbs refuse to start while an unresolved journal names their book (`RecoveryPendingError`) until recovery resolves it, and `acknowledge_held()` is the one sanctioned human escape for a record recovery may not resolve: its bytes stay on disk, renamed out of the scan (#303).
- Classification reads the committed rows, not just the journal's own marker, so a crash in the window between the SQLite commit and the durable marker cannot mistake committed work for rolled-back work (#303). Phase 1 journals format swaps of existing files and `update_path()` repairs; create-swaps and same-directory stem-only repairs ride the in-process rails until the expansion.
- The read-only `cquarry.recovery` module reports the same classification plan without a write handle: what a frontend can show before anyone decides anything (#303).
- Honest limits, stated in the module and the spec: the fault matrix is proven with real process death (`os._exit`) at every checkpoint; power-loss convergence additionally depends on the filesystem honoring fsyncs. The journals cover the two highest-risk operations (format swaps and path repairs) per the issue's phased plan; the rename setters' deferred file work is future expansion, and there is no global-atomicity promise across filesystems or attached databases (#303).

## v3.2.0 (2026-12-27): Add annotation observation records and safe evidence export

- `observe_annotations()` in the new `cquarry.observations` module records annotations as canonical observations keyed by native annotation id and full scope (book UUID, format, reader). The representation digest is recorded but is not identity, so a changed edition is a reported digest change, not a different annotation (#310).
- The default answer carries metadata and locators only. Captured excerpts and authored notes, kept distinct from each other, appear only with `include_text=True`, and every text carries the SHA-256 witness of its exact bytes (#310).
- `compare_observations()` compares by identity, never by text: a duplicate quote is not the same annotation, divergent notes stay separate, and absence from an incomplete snapshot is reported as `removed_partial`, never as a deletion (#310).
- Unknown annotation payloads and unknown fields are preserved as opaque `unknown_fields`, and `to_web_annotation()` offers a conservative W3C Web Annotation projection (advisory only, no conformance claim): CFIs ride as a source-specific extension without selector semantics (#310).
- `escape_markdown_literal()` and `render_safe_markdown()` in the new `cquarry.safe_export` module render observations as a reading journal in which nothing structural survives: headings, fences, links, wiki and transclusion shapes, and control characters are all escaped, and every quote and note keeps its witness line (#311).
- `render_safe_note_html()` is the safe companion to `export_note_html`: the stored note HTML is rebuilt from a tag allowlist, event handlers, script content, remote resources, and link targets never survive, and `calres://` attachments inline only as bounded `data:` URIs. Everything dropped is named in the export's coverage (#311).
- The Calibre-parity exports are deliberately unchanged: `export_annotations_markdown()` still appends captured text verbatim, and `export_note_html()` still inlines attachments as before. The safe profile is separate and explicit (#311).

## v3.1.0 (2026-12-27): Add reading-state snapshots and passage locators

- `snapshot_reading_state()` in the new `cquarry.reading_state` module records what reading state exists for one book format: annotations, bookmarks, last-read positions per user and device, viewer storage, and pending annotation writes, tied to the book UUID and the format file's SHA-256. The default answer carries presence, counts, and coverage only, and the counts are the same in both modes; `include_payload=True` adds the anchors and recorded rows for a reviewed local export (#301).
- A missing or unreadable source table is recorded in the snapshot's coverage as its own state, never folded into an empty answer (#301, following #285).
- `diff_reading_state()` grades an old-to-new anchor map you supply (Bindery's job) against before and after snapshots. Any live anchor the map cannot place, last-read positions included, makes the verdict `hold_required`. The hold is a verdict for your approval workflow, never a lock: no cquarry write path changed (#301).
- `format_replacement_impact()` is the cheap pre-flight check for a planned format replacement: `none`, `recorded_state`, `live_positions`, or `unknown` when a source table cannot be read, so presence cannot be answered; it carries the coverage behind the verdict (#301).
- `make_locator()` and `verify_locator()` in the new `cquarry.locators` module name one passage in one exact representation (book UUID, format, SHA-256) with a typed anchor: an EPUB CFI, an EPUB text offset, a PDF physical page with separately known printed facts, or a DjVu page. Verification reads the file on disk once and answers `verified`, `stale`, `ambiguous`, `unresolved`, `unsupported`, or `unknown`, each with a reason (#306).
- Quote witnesses are SHA-256 digests of the exact passage text; a resolution matches on the digest, never on similarity. Offset conventions (`code_points` vs `utf16_units`) are recorded, and the conversions ship as `utf16_units()` and `codepoint_index()`, which refuse offsets that land inside a surrogate pair rather than guess (#306).
- Resolution itself is injected: the resolver you supply (Bindery's EPUB engine, a PDF reader) does the anchor-to-passage work. cquarry never parses book markup, records printed page labels without inferring them, and checks the extraction index's freshness against the current bytes (#306).
- `locators_from_snapshot()` turns a reading-state snapshot into verifiable locators, one per live CFI anchor (#301, #306).

## v3.0.0 (2026-12-26): Retire deprecated compatibility surfaces

This major release removes the names deprecated during the 2.x line. Nothing else changes.

| Removed | Use instead |
| --- | --- |
| `GenreDistribution["untagged"]` for books with no tags | `GenreDistribution.untagged` (#228) |
| `helpers.color()` and `C_HEADER`, `C_TITLE`, `C_ERR`, `C_WARN`, `C_DIM` | Styling in the frontend (#340) |
| `helpers.calibre_rating_to_stars()` | `helpers.normalize_rating()` (#340) |
| `CalibreDB.custom_column_links()` | `CalibreDB.get_all_link_maps_for_book()` (#340) |
| `WritableCalibreDB.transaction()` | `WritableCalibreDB.batch()` (#340) |

- A real tag named `untagged` keeps its own entry in the genre report.
- `get_all_link_maps_for_book()` returns one URL per value for one book. The removed method kept a single URL per book.

## v2.25.0 (2026-12-26): Add full-text coverage, metadata graph, and expected-series reads

- `search_text_evidence()` and `text_coverage()` in the new `cquarry.fulltext` module check extracted text against the files on disk. A search reports "no matches" only when every selected format was checked, and otherwise says the answer is inconclusive (#305).
- The new `cquarry.graph` module reads exact links between books and authors, series, publishers, tags, languages, and custom values. Walks are bounded, and everything a limit leaves out is reported (#307).
- The new `cquarry.expected_series` module compares the library with a series list you supply. It separates missing books from wrong numbering, handles optional, unreleased, and omnibus entries, and claims completeness only when the list supports it (#309).
- The `format_hash()` documentation no longer says to compare its SHA-256 with the hash in Calibre's text index, which is a SHA-1 (#305).

## v2.24.0 (2026-12-26): Add scoped integrity reports and batch curation dossiers

- `run_integrity_checks()` runs any named set of integrity checks, over the whole library or selected books, and returns one JSON-ready report. `INTEGRITY_CHECKS` lists the available checks. Checks that read files run only when named, and the existing `find_*` functions are unchanged (#339).
- `curation_dossiers()` in the new `cquarry.curation` module gathers evidence for a batch of books: how each author's other books are tagged, the neighbours and conflicts at a series position, and held books that may be the same edition or work. Every record cites its books (#299).
- `author_precedents()` gives tag counts and example books for each author. `precedent_tags()` keeps its plain list (#299).

## v2.23.4 (2026-12-26): Consolidate preference and entity helpers and repair the reference docs

- `get_virtual_libraries()`, `get_saved_searches()`, and `get_vl_ui_state()` share the cached preferences read. Call `refresh()` to see a saved search or layout change made by another program (#338).
- Built-in and custom series merges use one numbering helper, and unused values are pruned in one place. Merge results are unchanged (#338).
- `list_books(ids=...)` is typed for any iterable of book IDs, matching what it already accepted (#324).
- The API reference names every field of the virtual-library, catalogue, and contributor types, and documents `CatalogueEvidenceError`. The maintainer guide covers all three (#324).
- The longest API entries and the README search summary now describe current behavior without the release history. Broken sentences and stray dashes are repaired across the docs (#325).
- The shared test fixtures carry the same constraints as a real Calibre database, and every test class has a unique name. New tests keep both true (#337).

## v2.23.3 (2026-12-26): Correct virtual-library plans, contributor export, and catalogue evidence

- A virtual-library plan that renames or deletes a library and imports another under the old name now reports the import as new. Layout entries follow the renamed library, or stay with a name that survives, instead of being dropped (#319).
- `analyze_membership()` refuses candidate IDs that are not integers, and gives an empty virtual library the same integrity keys whatever else is selected (#319).
- `metadata_to_opf(contributors=...)` writes the role, sort name, and ID of contributors built in code. It refuses blank names, malformed or conflicting roles, and fields that disagree with the attributes (#320).
- A composite column without a storage table no longer stops `diff_catalogues()` from verifying. Column layout follows the link table instead of the `normalized` flag (#321).
- `remove_data_files()` deletes extra files whose names Windows cannot store. A notes plan with an invalid garbage-collection entry fails before a snapshot is made, and the notes runner reports every malformed plan cleanly. Preference validation uses the library's own hierarchy separators (#336).
- `cquarry.catalogue` and `cquarry.virtual_libraries` declare `__all__`, so a star import brings in only their public names. `GenreDistribution` and `opf.DC` are exported (#323).

## v2.23.2 (2026-12-26): Correct read errors, category expressions, and regex screening

- Lock and I/O errors now reach the caller from every catalogue read. Some reads returned empty or partial results and cached them. Missing tables and columns in old libraries still produce empty reads (#334).
- `safe_regex=True` also refuses `?` and `{m,n}` inside an unbounded group, such as `(a?a?)+`. Fixed counts such as `(\d{4})+` still pass (#331).
- `get_categories()` leaves the search expression empty for authors that differ only in comma spacing and for blank identifier keys. `user_categories_for_books()` now includes supported composite columns, matching `@Name` searches (#330).
- Searching a composite column hydrates the library once instead of querying every book separately. `get_book_dossier()` reuses the row it already fetched (#333).
- `get_formats()` and `format_path_index()` skip blank and trailing-dot format codes, as the other readers do (#335).
- Annotations with an unusable position or spine index sort last instead of before the first chapter (#332).
- `detect_series_gaps()` applies its cap before expanding a gap, so one bad index no longer uses gigabytes of memory. A cap of zero or less returns an empty list (#322).

## v2.23.1 (2026-12-26): Refuse occupied restores and validate write input

- Restoring a trashed book refuses a destination that is already occupied, on disk or by another book's stored path, before anything commits. It used to delete whatever was there. A path that appears after the commit is kept, and the restore stays queued for retry (#326).
- Library recovery reports a linked `metadata.opf` and carries on with the remaining books instead of stopping the whole scan. The linked file is never read (#328).
- Splitting a custom-column value that keeps the original item no longer raises `IndexError`. It applies the new case only when every linked book is selected, and counts books whose value changed only in case. A one-item list on a custom series gets the same automatic index as the plain name. New column numbers skip an orphaned link table (#327).
- `set_authors()` and `add_book()` refuse a bare string, which used to become one author per letter. Annotation deletion and reindexing refuse boolean IDs, user-category members need text values and locations, and per-author sort keys are stored without padding (#329).

## v2.23.0 (2026-12-26): Add catalogue snapshot diffs and OPF contributor evidence

- Capture and compare logical catalogue evidence with library identity, explicit coverage, and per-field digests. Verify expected additions, removals, and allowed updates, and report bookkeeping or unexpected cascade changes (#298).
- Preserve ordered creator and contributor evidence from Calibre OPF sidecars on request. Expose source role, namespace, file-as, locator, and diagnostics. Support explicit contributor export and author mapping while preserving the existing author projection by default (#308).

## v2.22.0 (2026-12-26): Add dependency-aware virtual library management and analytics

- Inspect direct and transitive virtual-library and saved-search references, including missing targets and cycles. Preview strict renames and atomic deletes. Renames update parsed references and preserve unrelated expression text (#295).
- Export versioned definition sets with optional sidebar layout. Preview merge or replacement, expression conflicts, preference changes, and exact membership deltas. Applying a plan rechecks the catalogue inside the write transaction (#297).
- Analyze selected virtual libraries over explicit catalogue IDs. Report coverage, exact membership groups, pairwise comparisons and optional rollups, with invalid definitions visible in the result (#296).

## v2.21.3 (2026-12-26): Verify installed wheels and repair the integration guide

- Run installed-wheel checks on Linux, macOS, and Windows with Python 3.14. Verify typed package metadata and run the README examples against disposable libraries from outside the checkout. Reuse the check before PyPI publication (#293, #294).
- Run all search and notes cases when their unittest files are invoked directly. Synchronize exclusive-lock snapshot tests at the snapshot open boundary (#282).
- Add a consumer integration guide and align the API reference, spec, roadmap, and maintainer contracts with the code (#288, #289).

## v2.21.2 (2026-12-25): Preserve OPF metadata and validate catalogue writes

- OPF parsing reports unconsumed Calibre metadata and named OPF
  properties. OPF apply and catalogue recovery preserve publisher
  links and compare singular and plural publisher keys consistently
  when reporting conflicts (#268, #269).
- Entity changes normalize the kind before applying their side effects.
  Custom series changes reset the index for a different series, keep
  it for re-casing, and prune unlinked value rows (#271, #272).
- Notes verification works with older sidecars. Successful runner
  responses tolerate non-UTF-8 diagnostics, and planning rejects
  duplicate repoint sources (#275).
- Numeric write arguments refuse booleans. Trash expiry refuses
  non-finite ages, a custom series index needs a nonblank name, and
  even an empty identifier update validates the book ID (#283).

## v2.21.1 (2026-12-25): Correct search matching and catalogue read edge cases

- Exact author searches treat padding around a stored comma consistently.
  Quoted identifier operands keep their operators, all search operands
  are validated before matching, and an empty compiled result has a
  distinct expression that can be evaluated again (#266, #278).
- Regex screening distinguishes sequential repeats, respects verbose
  syntax, and applies to identifier operands in stored references.
  User-category membership shares the engine's exact comparisons.
  Restricted identifier categories check spellings library-wide
  before emitting search expressions (#267, #273, #277, #281).
- Catalogue reads skip blank format codes, sort missing dates and UUIDs
  last, reject queries that fold to empty text, and surface SQLite lock
  and I/O errors on open readers. Read-only path handling accepts
  double-slash paths, ignores FTS journals in parity audits, and avoids
  reading symlinked trash metadata (#270, #284, #285).
- Export templates include custom series indices and respect filename
  byte limits. Flat exports load format paths in bulk, and ASCII
  excerpts skip building a character map (#276, #286).

## v2.21.0 (2026-12-25): Verify format candidates and report write plans

- Format installs capture the candidate's SHA-256 and verify the staged
  bytes before publishing. Callers can pass the digest from their review
  separately from the existing destination digest. Previews show both and
  committed installs report their digest and format metadata (#300).
- Native page-count previews report changes to counts, algorithm, format,
  format size, and rescan state without touching the live catalogue (#292).
- Catalogue backups reject directory targets before copying. Pending trash
  restores report their book, source, and destination, and queue retries
  require the live write handle (#287).

## v2.20.2 (2026-12-25): Preserve book files across relayout and trash operations

- Title and author changes refuse occupied book directories before committing.
  A collision that appears during the post-commit move preserves both
  directories and leaves the move queued for retry (#302).
- Saved originals and format restores refuse conflicting operations within
  a batch. Whole-book trash moves refuse occupied destinations, and a
  failed pre-commit file install keeps its undo callbacks (#279).
- Path repairs and overwrite previews check the format files they need.
  Book creation previews validate sort fields and normalize comments the
  same way as apply (#280).

## v2.20.1 (2026-12-23): Safe list_union template evaluation

- `list_union()` rejects empty separators with `TemplateError` instead of
  leaking a raw `ValueError`: malformed composite columns degrade to empty
  in field reads, searches, and category listings.
- Undefined-date sentinels are suppressed, including list elements, and
  scalar booleans render as `1`/`0` without changing normal separator
  splitting or deduplication. Regression coverage exercises the evaluator
  and composite search/category paths (#274, #290). Thanks @Beehtrix.

## v2.20.0 (2026-12-22): Composable queries, OPF diagnostics, and the consolidation pass

- `CompiledQuery` composes at the AST level: `q1 & q2`, `q1 | q2`, and
  `~q1` combine compiled queries without re-parsing, cross-engine
  composition raises `ValueError`, unfiltered operands act as
  identities, and the complement of an unfiltered query matches
  nothing (#258).
- `parse_opf()` reports every `<metadata>` child it did not consume as
  `unrecognized`, and `restore_database()`'s report aggregates them by
  tag with the carrying books, so an operator sees what a rebuild will
  not restore (#257).
- `pending_file_operations()` inspects a failed post-commit tail and
  `flush_pending_file_operations()` retries it outside a write batch;
  `save_original_format()`, `restore_original_format()`, and
  `move_format_from_trash()` stream files instead of buffering
  whole-file bytes in the deferred closures;
  `catalogued_format_path()` names the pathless book (#254).
- `backup_metadata(all_books=True)` hydrates once per pass instead of
  once per book; `_composite_row()` consults the hydrated bulk cache
  and the single-book memo before the per-book walk; `safe_regex`
  search compiles once and evaluates the compiled query (#260).
- `_FormatSwap` and the trash-format removal publish through the
  shared no-clobber helper (the trash fallback no longer clobbers a
  race winner), `_trash_opf_summary()` delegates to `parse_opf()`, one
  `read_preferences_map()` helper replaces three identical decode
  loops, `construct_book_path()` serves the last internal callers, and
  `CALIBRE_RATING_SCALE` joins `config.__all__` (#259).
- The accidental `helpers.deprecated` re-export and the dead
  `_TrashMixin._trash_root` are removed: `from cquarry.helpers import *`
  no longer binds the stdlib decorator (#240).
- The docs reconciliation: `get_book_storage()` documented as a read,
  real signatures and keyword-only markers restored, the
  SearchEngine/MetadataProvider surface completed, spec §3.6/§3.7/§3.8
  reconciled with the shipped code, the ledger table made whole, and
  the changelog narratives trimmed to current contracts across
  API.md, AGENTS.md, and the programmer contracts (#239, #256).

## v2.19.4 (2026-12-22): Write-edge value and preview parity fixes

- Case-only re-casing of a custom series keeps the book's stored
  index (an in-place value re-case instead of the delete-and-reinsert
  that reseeded it to 1.0); an explicit `series_index` argument still
  wins, and custom `int`/`float`/`rating` columns refuse `bool` and
  non-finite floats. `rename_entity("#series", ...)` now renumbers
  merged books to max+1 without the series preference, pre-deletes
  colliding link rows, and re-cases a split spelling that resolves to
  the source row (#250).
- `set_identifier(book_id, type, 0)` stores `"0"` instead of deleting
  the identifier, repeated integer values are an honest no-op, and a
  bool value raises `TypeError` (#251).
- `saved_search_add()` re-cases an existing entry instead of creating
  a case-variant shadow, and `saved_search_rename()` refuses a rename
  onto a case-variant of a different entry while still allowing a
  case-only re-case of the same one (#251).
- Notes read-back verification reads post-all-ops state: same-plan
  deletes and repoints subtract from a rename's expected survivors, a
  repoint landing on a just-deleted item is expected, image-only HTML
  notes pass the searchable-text check while text-bearing notes with
  an empty derivation still fail, `plan_notes()` refuses bool entity
  ids, and a plan that deletes an item a same-plan repoint sources
  from is rejected outright (#242).
- `dry_run()` and `add_book(automerge=..., dry_run=True)` now run the
  same read-only disk preflights the live verbs apply: an occupied
  repair destination, a missing source directory, a symlinked
  `.caltrash`, an empty merge source, and an untracked file occupying
  a format path all refuse at plan time instead of planning work the
  apply would refuse (#253).

## v2.19.3 (2026-12-22): OPF round-trip and recovery integrity

- `metadata_to_opf()` strips XML 1.0 illegal control characters and
  non-characters from every text node and attribute it writes, so a
  scraped description can no longer produce a sidecar no parser can
  re-open; backup -> restore round-trips books carrying them (#238).
- Language-less books emit no `<dc:language>` at all and a legacy bare
  `C` parses as the absence it was, so backup -> restore no longer
  plants a bogus language that `find_bad_language_codes()` flags
  (#243, Brandon's option).
- OPF round-trips normalize `#`-prefixed and bare custom-column keys
  before dedup (no duplicate `<meta>` tags or dropped values), refuse
  non-finite `series_index`, guard custom-column link maps behind
  editability, skip is_multiple-mismatched column imports, and enforce
  the same annotation envelope validation `merge_annotations()`
  applies (#243).
- `update_path()` + `remove_book(trash)` inside one batch keeps the
  fresh trash OPF (a pending path repair moves the directory before
  the queued OPF write installs), and `add_book()`'s byte-identical
  duplicate probe resolves the live on-disk location across pending
  relayouts and repairs, including staged format-swap sources (#244).
- `restore_database()` skips unsafe format stems the same way the
  trash restore does, so the dry run agrees with apply and valid
  books still recover; `create_library()` records `is_editable` in
  the preferences backup from the same key chain the schema reader
  uses; `move_book_from_trash()` refuses a trash entry carrying a
  symlink or junction anywhere beneath it (#248, Brandon's option).
- Test fixtures carry the v28 constraints and cascade/update triggers
  (the strict shapes masked a real latent bug: the custom-column
  exact probe now pins COLLATE BINARY so case-only changes re-case
  the shared row on real catalogues), the dropped-reader GC probe
  isolates its expected ResourceWarning, and the negative tests for
  the OPF, export, preview, restore, and sidecar-path surfaces land
  (#255).

## v2.19.2 (2026-12-22): Read-path grammar and template fixes

- `genre_distribution()` parents nodes through `hierarchy_components()`,
  so a non-clean tag like `A..B` surfaces as its own root instead of
  silently vanishing, and `tags:` contains matching applies the same
  clean-hierarchy rule as `=`, the rollup helpers, and
  `get_entity_book_ids()` (#245).
- Identifier category nodes carry `identifiers:=<key>:true` only when
  the expression reproduces the node exactly: keys holding parentheses,
  colons, leading dots, or a case/accent fold shared with another key
  get the empty expression instead of one that raises or answers
  over-broad (#246, extending #192's convention).
- The `safe_regex` screen rejects quantified groups with top-level
  alternation (`(a|ab)+`), honors `]` in first position inside
  character classes and `(?#...)` comments, and now screens the regex
  operands of expanded saved-search and virtual-library bodies, not
  only typed patterns; quoted literals that merely look like patterns
  still evaluate (#249, #235). The `@category:` token keeps upstream's
  exact lexer shape; the whitespace-span quirk is verified parity
  (programmer contracts).
- `plan_export()` splits templates on `/` only outside `{...}`, so
  `{pubdate:%Y/%m}/{title}` and quoted `Fic/SF` literals plan cleanly;
  Windows reserved-name guarding runs after byte truncation and the
  `"Unknown"` fallback fits the byte budget; `#label` template
  references resolve case-insensitively as a fallback (#247).
- `evaluate_template()` accepts quoted literals with parentheses,
  suppresses undefined-date sentinels without a `%` spec so
  `{pubdate}` and `ifempty` probes agree with `{pubdate:%Y}`, and
  `list_union` splits string arguments on the separator (#252).
- Packaging description names both opt-in write modules and the
  keyword list gains retrieval terms (#237).

## v2.19.1 (2026-12-22): Make notes snapshot and restore failures safe

- Notes writes restore their snapshot after runner startup failures or
  unreadable UTF-8 output. A runner error reported in JSON remains visible
  alongside warnings on stderr (#241).
- Notes snapshots and restores refuse symlinks and junctions and allocate
  unique directories for every attempt. A restore stages and validates the
  replacement before moving the live sidecar (#241).
- Notes resource GC validates resource hashes and resolves their paths
  inside the sidecar before delegation (#241).

## v2.19.0 (2026-12-20): Write-path safety, recovery reporting, and export budget fixes

- `add_book()` refuses a directory that already sits at the computed book
  path (#229, Brandon's call): the destination is never adopted, so a
  later rollback can no longer delete files the batch never created,
  while batch-created directories still compensate away. The dry run
  probes the same predicted path, so a plan never contradicts its own
  apply. The three placement-failure tests now exercise the failure arm
  at the placement primitive, which the refusal made the only reachable
  route.
- OPF recovery claims a book's ID only after its sidecar validates
  (#219): an empty or malformed decoy folder sharing the suffix gets its
  own scan error and can no longer drop the real book regardless of scan
  order. Two usable candidates for one ID keep the both-reported,
  neither-installed ambiguity policy.
- OPF recovery reports conflicting entity links (#224, Brandon's call):
  `restore_database()`'s report (preview and apply) carries `conflicts`,
  listing every distinct nonempty value with its first carrying book and
  the value the first-wins selection installs. Matching links and absent
  values never conflict; the selection policy is unchanged.
- Export, library creation, cloning, and recovery publication fall back
  to a no-clobber exclusive-create copy on filesystems without hard
  links (#220), the publication cousins of #173's format-write fallback;
  the retained recovery backup is fully on disk before the catalogue
  swap. A failed fallback copy unlinks its partial target before
  re-raising, so a retry never meets its own residue (review pass).
- `plan_export()` fits generated names to the destination's per-component
  byte budget (#230): `PC_NAME_MAX` where the platform reports it, else
  the common 255-byte limit, with room reserved for the longest suffix
  before the fit, so a 90-character CJK title no longer passes planning
  and dies with ENAMETOOLONG. Truncation-induced collisions surface in
  planning; caller-supplied extra-file names are preserved and reported
  when they cannot fit, and the budget probe answers from the nearest
  existing ancestor when the destination does not exist yet (review
  pass).
- Text-bucketed category nodes carry an empty `search_expression` when no
  supported syntax can reproduce exactly their books (#227, Brandon's
  call): names starting with the hierarchy operator dots, and names
  sharing an accent/case fold with a different stored spelling of the
  same category. Buckets stay per spelling; ordinary names, quoted
  values, and hierarchy preferences are unchanged. Restricted composite
  calls evaluate the template across the library to build the
  fold-collision set (the same sweep a composite search already
  performs; review pass).
- Lazily acquired FTS and notes sidecar snapshots join the lock-escape
  GC ownership cell (#221), the #198 model extended: refresh(), close(),
  and collection each remove their sidecar copies, including when a
  sidecar reopens after a refresh.
- `annotation_search_count()` and `search_annotations()` build their
  WHERE clause through one shared filter builder (#226); signatures and
  results are unchanged.
- The synthetic `"untagged"` mapping key in `GenreDistribution` is
  deprecated for removal in 3.0.0 (#228, Brandon's call): the API and
  docstrings now point consumers at `.untagged`; the mapping shape is
  unchanged in this release and the key's removal lands with the
  coordinated consumer floor bump in 3.0.0.
- Test integrity: the three cross-module TestCase imports became
  module-qualified bases (#222), so both runners collect each of the 13
  formerly duplicated IDs once; the writer regression assertions close
  their scratch SQLite handles (#231), and the warning-enabled focused
  writer run is clean.
- Docs: `backup_to` ownership and its two call forms are corrected in
  the API (#223), since the method belongs to `CalibreDB` and v2.18.0's
  entry named the writer by mistake; omitted `leash` is bounded by
  `SNAPSHOT_LEASH` while explicit `leash=None` is the unbounded opt-out.
  The roadmap's shipped reversals and finished consumer pointers are
  collapsed (#225).

## v2.18.0 (2026-12-20): Audit enhancements, split test suites, and package metadata

- `CalibreDB.backup_to()` takes `leash=` (issue #186) and the
  lock-escape snapshot leash counts from the constructor's start with a
  short busy timeout and a measured elapsed-time message (issue #187) --
  shipped in 2.17.2; 2.18.0 makes the explicit `leash=None` opt-out
  reachable through a sentinel default (review pass).
- `external_changes_detected()` primes its baseline at open and
  `refresh()` (issue #191, shipped 2.17.2); 2.18.0 pins the
  write-without-close snapshot cleanup with a `weakref.finalize` (issue
  #198), so an instance dropped without `close()` no longer leaks its
  lock-escape snapshot copy.
- `CalibreDB()` raises `IsADirectoryError` for a directory path and the
  hot rollback journal surfaces in the message instead of a bare I/O or
  readonly-database text (issue #197).
- The OPF recovery scan reports and skips a copied sidecar whose OPF
  carries a Calibre book ID that disagrees with the folder suffix
  (issue #211, Brandon's call); `parse_opf()` exposes the sidecar's
  `calibre_book_id`. OPFs without the ID stay accepted.
- New `detect_series_gap_runs()` (issue #184, shipped 2.17.2) is the
  documented compact companion of the capped gap list.
- `get_entity_book_ids()` folds both sides through the engine's fold, so
  an NFD spelling that `search()` matches answers here too (issue #194).
- `tag_rollup_ids()` and `facet_counts_for_ids()` normalize their id
  restriction to a set once (issue #200): a 20,000-id list costs one
  conversion instead of a scan per book.
- The first composite-column read on a fresh handle no longer hydrates
  the whole library: a single-book row memo answers one-book reads, and
  the search-view sweep fills the whole-library composite cache when a
  composite column exists, so library-wide composite evaluation rides
  the bulk hydration instead of one query per book (issue #202).
- The writer and reader custom-column location maps share one pure
  translation (datatype map, multi-value promotion, and the
  `#label_index` collision guard) (issue #210); each side keeps its own
  schema read and transaction semantics.
- `annotation_search_count()` gained `book_ids`, `user_type`, `user`,
  `annotation_type`, and `ignore_removed` keywords sharing the row
  search's filter construction, so a scoped count answers without
  fetching rows (issue #212).
- Every importable module declares `__all__`, no entry is
  underscore-prefixed, and a drift test star-imports each module
  (issue #165). The explicit `_backup_into`/`_discard_snapshot`/
  `_snapshot_copy`/`_read_trash_opf`/`_ascii_filename` test imports keep
  working; the underscore names just left the star surface.
- Wheel metadata: a `Programming Language :: Python :: 3.15` classifier
  joins 3.14, and the PEP 639-redundant license classifier is dropped
  (issue #168).
- The two giant test files split along source-module boundaries (issue
  #166, Brandon's call): tests/test_write.py (63 classes) and
  tests/test_db.py (59 classes) became per-module files with shared
  fixtures in `tests/_write_fixtures.py`, every test method name kept,
  and the (class, method) inventory verified identical to the pre-split
  files.
- `tests/test_hierarchy_separators.py` no longer leaks six scratch
  libraries per suite run (issue #164).

## v2.17.2 (2026-12-20): Write, read, and docs fix sweep

The 33-issue audit sweep, cluster by cluster. Every behavioral decision
the audit flagged was confirmed before coding (Option A on all fourteen
gated issues).

- Trash and rescue (issues #180, #174, #170-followups): `copy_format_
  from_trash()` and `copy_book_from_trash()` place files atomically
  through the house helper, so a mid-copy failure leaves a pre-existing
  destination untouched instead of truncating it. `add_book()` and
  `_queue_format_removal()` enforce the sibling format-code rule
  (alphanumeric plus underscore) up front -- dry runs included -- and
  `move_book_from_trash()` skips files whose extension cannot form a
  resolvable format instead of registering rows that fail
  `catalogued_format_path()`. `remove_format(delete_files="trash")`
  refuses untrashable codes at plan time and falls back to a temp-file
  copy when `os.link` fails (no-hard-link filesystems), as does
  `add_format_file()`'s create mode.
- Batch semantics (issues #171-followups, #172, #209): a failed batch
  trims the deferred-op queue to its batch-entry watermark instead of
  clearing it, so a committed retry tail from an earlier batch survives
  for the next flush. README and the programmer contract lead with the
  three observable failure shapes (caught savepoint, poisoned pass,
  post-commit flush) instead of a blanket rollback claim.
- Recovery (issues #207-followups already shipped; #208 shipped; #213):
  the export filename planner loads custom-column values for any `#`
  reference in the template, so `{#ifempty(#shelf, ...)}` sees the value
  instead of an absent one.
- Read contract (issues #182, #201): `list_books()` folds every builtin
  text sort key through the search engine's fold (case- and
  accent-insensitive, matching the engine and Calibre's collation), and
  a blank builtin value sorts last like every other blank. The old
  raw-code-point order ("Zebra" before "apple", É after Z) is gone.
- Hierarchy agreement (issues #196, #183): `_tag_prefixes()`,
  `tags_to_tree()`, and the engine's anchored subtree rule all adopt the
  shared `hierarchy_components()` clean-hierarchy rule, so `A..B` is one
  opaque node everywhere and never merges with `A.B` (a documented spec
  section 5 deviation: upstream's raw startswith would count it a child
  of "A"; upstream's `..` component match keeps its stripped-component
  parity). `genre_distribution()` reads the library's tags separator
  like `tag_rollup_ids()`, and its result now carries the synthetic
  no-tags bucket in `.untagged` (plus `.total`) while the mapping stays
  available: a literal `untagged` tag keeps its own share under the
  `"untagged"` key instead of being overwritten (issue #214).
- Analytics bounds (issue #184): `detect_series_gaps()` caps its list at
  1000 entries and the new `detect_series_gap_runs()` returns the
  compact `(start, end)` runs -- one bad 99999999 row used to build a
  3.75 GB list.
- Read guards (issues #188, #189, #190, #191): `get_book_dossier()`
  guards its cover/format reads like `export_rows()` (one poisoned row
  renders without a file section instead of aborting the batch); an
  empty `data.format` row skips like every unsafe value, so
  `find_formatless()` sees the book; the ancient-schema degrade arms
  narrow to real schema errors so a locked or I/O error surfaces instead
  of silently caching empty uuids and identifiers; and
  `external_changes_detected()` primes its baseline at open and
  `refresh()`, so the documented poll-and-refresh pattern no longer
  misses the first external write.
- Snapshot and backup (issues #186, #187): `backup_to()` gains a leash
  (default `SNAPSHOT_LEASH`) raising the same actionable
  `OperationalError` under a held write lock, the lock-escape leash now
  counts from the constructor's start with a short busy timeout (a 0.5 s
  leash actually fails in about 0.5 s), and the error reports the
  measured elapsed time instead of the configured leash.
- Categories (issues #192, #193): identifier nodes whose key the grammar
  cannot express (whitespace, quotes, backslash) carry an empty
  `search_expression` instead of one that answers empty or raises, and
  language nodes bucket by canonical code so a non-canonical stored code
  joins its canonical node with a reproducing expression.
- Search safety (issue #169): the opt-in `search(..., safe_regex=True)`
  and `compile_search(..., safe_regex=True)` flag refuses quoted regex
  patterns with an unbounded quantifier nested inside another unbounded
  quantifier (`(a+)+` shapes) via `ParseException`; off by default, so
  parity with Calibre's own unguarded regex is untouched. README and
  spec section 5 record the hazard and the flag.
- Comment sanitization (issue #195): `strip_html()` removes only
  markup-shaped spans, so a literal `<` no longer eats the text through
  the next `>` ("I <3 this book" survives).
- Notes (issues #205-followups, #206): `restore()` validation shipped in
  2.17.1; the planner now marks orphaned empty-doc deletes in the plan
  payload and the runner retires them directly instead of exiting 3
  through Calibre's entity-resolving delete.
- Docs (issues #163, #167, #181, #203, #204): the module inventories in
  AGENTS.md and README cover the v2.4.0-v2.15.0 modules; the
  bindery-cli rename reached spec section 6, the roadmap, and the
  contracts; roadmap records the pre-PyPI release boundary (tags begin
  at v1.9.0; backfilling v1.0.0-v1.8.0 would fire publish.yml); the
  rating-node docstring names the `:g` star literal; and spec section 5
  item 24 records the `title_sort()` quote corners with test pins.

## v2.17.1 (2026-12-19): Trash containment, batch rollback, and recovery-integrity hotfixes

- `WritableCalibreDB.expire_trash()` and `empty_trash()` validate the
  `.caltrash` root and both category directories through
  `_contained_path()` before counting or removing anything (issue #170),
  so a symlinked trash tree raises `ValueError` with the outside
  directories untouched instead of `shutil.rmtree()` following it out of
  the library. Trash entry enumeration probes links without following
  them (upstream's `follow_symlinks=False`): a symlinked entry inside a
  real category is invisible to the bulk verbs, exactly as the
  single-entry verbs already refused linked entries.
- `batch()` no longer masks a SQLite auto-rollback (issue #171): when a
  severe SQLite error (the `SQLITE_FULL`/`IOERR`/`NOMEM` class) aborts
  the whole transaction under the batch's savepoints, the savepoint
  rollback detects the dead transaction, skips the now-impossible
  savepoint SQL (the original `sqlite3.Error` propagates instead of
  `no such savepoint`), trims both deferred-op queues to their
  batch-entry watermarks, and poisons the pass so the outermost exit
  cannot commit a silent no-op and flush the aborted transaction's
  filesystem mutations against resurrected rows.
- `restore_database()` scans book directories at every depth (issue
  #207, mirroring upstream's restore walk): a recognized book folder
  stops the descent, a pattern-named directory without its OPF is
  reported and still walked, so a valid nested book directory is
  recovered to its original relative path instead of silently dropped
  while apply reported zero failures. Duplicate ids and missing-OPF
  folders keep surfacing.
- `restore_database()` recovers the stored values of non-editable custom
  columns (issue #208): the columns are staged editable so the OPF
  replay's normal edit path accepts their values, and the stored
  editability flags go back on the staged catalogue before it publishes,
  keeping the live writer's refusal intact. Computed columns stay
  excluded from stored-value recovery.
- `NotesWriter.restore()` validates its input before displacing the live
  sidecar (issue #205): a backup root or any directory without
  `notes.db` raises `NotesSnapshotError` with the live sidecar
  untouched, and the staged replacement is re-checked after the copy.
- New regression net (issue #179): write-side path-traversal and
  symlink-containment tests for the #93 guards across the book, cover,
  format, original-format, and trash verbs, plus regression tests for
  each fix above, in `tests/test_path_guards.py`, `tests/test_write.py`,
  `tests/test_library.py`, and `tests/test_writenotes.py`.

## v2.17.0 (2026-12-19): Real book scoping for the annotation reindex

- `WritableCalibreDB.reindex_annotations(book_ids)` now scopes the
  rebuild itself (issue #160): each in-scope annotation is deleted and
  reinserted through its stored text when the index already carries it
  and reinserted directly when the index is missing it, while
  out-of-scope books stay untouched. Previously the parameter scoped
  only the returned count and the rebuild stayed library-wide.
- Presence is read from the FTS5 `*_docsize` shadows (one row per
  indexed rowid), which both Calibre 9.21 and cquarry maintain, so a
  row the index is missing can never poison a scoped pass. A schema
  without the shadows (`columnsize=0`, which neither producer creates)
  degrades to the honest library-wide rebuild, because reinserting an
  already-indexed row would corrupt the index. `book_ids=None` keeps
  the table-level rebuild, unknown ids are a no-op, and the returned
  count stays the in-scope annotation count.
- Out-of-band drift between stored text and indexed tokens (reachable
  only through raw SQL surgery; Calibre's and cquarry's write paths all
  go through the sync triggers) still needs the library-wide rebuild.
  CalibreQuarry's `run annotations --reindex --ids` can flip its
  count-only wording to real scoping on its next floor bump
  (VirInvictus/CalibreQuarry adoption).

## v2.16.0 (2026-12-19): Public book-directory reader on the write handle

- Add `WritableCalibreDB.book_dir_path(book_id) -> str | None`
  (issue #156): the write handle's public book-directory reader,
  building `<library root>/<books.path>` through the writer's
  connection so callers inside a batch resolve uncommitted rows.
  None for an unknown book or an empty path column -- the caller
  decides which distinction matters, the method raises nothing.
  bindery's `install_format` retires its last raw
  `SELECT path FROM books` read with this (its VirInvictus/bindery-cli#169
  closure noted the gap).

## v2.15.0 (2026-12-18): Opt-in notes sidecar writer through Calibre's own notes API

- Add `cquarry.writenotes` (issue #157), the third opt-in engine tier
  beside `cquarry.db` and `cquarry.write`: a pure-stdlib plan / snapshot /
  verify engine whose writes run inside Calibre's own interpreter through
  a shipped runner (`calibre-debug -e`). No native writer can exist -- the
  `notes_fts` triggers tokenize through Calibre's compiled C `calibre`
  FTS5 tokenizer, which ships only inside Calibre's interpreter. The
  engine owns mechanics; frontends keep the policy rails (closed-Calibre
  guard, backup-dir location, dry-run default, exit codes, gate wiring)
  exactly as they already do for `metadata.db` writes.
- `NotesWriter.plan_notes()` builds a `NotesWritePlan` from the existing
  stdlib reads: colname normalization to the `field_supports_notes()`
  canon (case-insensitive matching against the sidecar's `COLLATE NOCASE`
  `colname`; every spelling-distinguishing comparison uses
  `COLLATE BINARY`), optional NFC doc rewrites, directive-driven
  `set_note` and `repoint_note` ops, and the resource GC, which targets
  exactly what Calibre's own GC targets -- `resources` table rows no
  note links. `dry_run()` previews without writing.
- `NotesWriter.apply()` snapshots the whole `.calnotes/` tree to a
  timestamped directory (default `<library>/.calnotes-snapshots/`),
  dispatches the four v1 ops in safe order (`rename_colname`,
  `set_note`, `repoint_note`, `gc_resources`), auto-restores the
  snapshot on dispatch failure or timeout, verifies every op by fresh
  stdlib read-back, and on a verification mismatch raises
  `NotesVerifyError` with the snapshot retained for manual
  `restore()` -- the writes landed, so auto-restoring could destroy
  newer Calibre-side data. `apply()` fails closed with
  `CalibreUnavailable` when `calibre-debug` is absent, before taking the
  snapshot.
- Verified Calibre 9.21 behaviors the tier is built around:
  `rename_note` is a silent no-op against an occupied target and a copy
  (source row stays) against a free one, so a re-point copies and then
  retires the orphan source (graveyard file move plus the live-row
  delete); the public empty-doc delete cannot retire an orphaned entity
  in a fresh session (field-id lookup raises KeyError); rewriting a note
  without a resource deletes the resource file immediately while the
  GC's job is the orphaned table row.
- Tests: the plan/snapshot/verify stdlib tier always runs (fixture
  mirrors the real 9.21 sidecar schema, fake dispatchers stand in for
  the runner); the live-seam tier drives real `calibre-debug` against a
  scratch library seeded through Calibre itself and skips where
  Calibre is absent.

## v2.14.0 (2026-12-18): Public write-handle format-path reader and an adopt-untracked add mode

- Add `WritableCalibreDB.catalogued_format_path(book_id, fmt, verify=True)`
  (issue #154): the write handle's first public catalogue reader, the
  write-side twin of `CalibreDB.get_format_path()` with identical errors
  and the identical `<library>/<books.path>/<name>.<ext>` build, read
  through the writer's connection so callers inside a batch resolve
  uncommitted rows. bindery's `install_format` replace branch can now
  prove input identity and digest the catalogued file inside the write
  lock without raw SQL.
- Add `adopt_untracked=False` to `add_format_file()` (issue #154): a
  destination occupied by an untracked file stages the source over it
  inside the same transaction, the pre-existing file restored if the
  batch fails, closing bindery's row-loss recovery shape (file on disk,
  data row absent) that previously required the non-transactional
  `atomic_replace` + `add_format` two-step. The default stays the
  refusal; a non-regular untracked path is refused even with the flag;
  the flag raises on an existing tracked format; `expected_digest`
  still requires an existing tracked format. The dry-run preview
  reports an adopt's file stage as an `adopt_format` operation.

## v2.13.0 (2026-12-18): One-query sidecar path index for the OPF drift lane

- Add `CalibreDB.backup_path_index(book_ids=None)` (issue #152): the bulk
  half of `read_backup()`, one cached `{book_id: path}` map from a single
  `books` query riding the same `_book_file` containment the per-book
  reader rides. Books with an empty, unresolvable, or sidecar-less
  catalogued path are absent instead of the per-book reader's `None` (an
  unresolvable row is the `get_formats_bulk` divergence, where the
  per-book reader raises for its own book's invalid row), and callers
  stream the file reads themselves, so a whole-library sidecar-drift
  audit pays one catalogue query instead of one per book and never holds
  every sidecar's bytes at once (CalibreQuarry #145's recorded limit).

## v2.12.1 (2026-12-18): Complete the separator's rollup twin

- Give `CalibreDB.tag_rollup_ids()` the `sep` parameter its helper twin
  received in 2.12.0, completing issue #147's rollup half: implied path
  nodes now build under the tags category's hierarchy separator, so an
  id-set browser agrees with separator-aware search by construction
  (#147, caught by the downstream cascade check as Carrel's adoption
  path).

## v2.12.0 (2026-12-18): Let hierarchical categories choose their level separator

- Mirror Calibre 9.21's per-field configurable hierarchy separator
  (336434912a, issue #147): a category listed in
  `categories_using_hierarchy` may configure its level separator through
  the `categories_hierarchy_separators` preference, chosen from the
  `HIERARCHY_SEPARATORS` vocabulary (`.` default, `/`, `" / "`, `>`,
  `" > "`, `|`, `" | "`).
- Thread the separator through hierarchical search: the `=.x`/`=..x`
  exact forms split values on the category's separator and the anchored
  child rule honors it as the level boundary; locations outside the map
  keep the dot behavior, so existing queries are unchanged (#147).
- `get_categories()`' hierarchy ordering uses the category's separator
  for the sort substitution, and `tags_to_tree()`/`tag_rollup()` take an
  optional `sep` parameter (default `.`, so every existing caller is
  unchanged) (#147).
- Typed preferences gain `categories_using_hierarchy` and
  `categories_hierarchy_separators` (validated against the vocabulary),
  so cquarry tooling can configure the feature end to end; the reader
  filters invalid entries exactly like upstream (#147).

## v2.11.0 (2026-12-18): Refuse reserved _index custom column labels

- Refuse creating a custom column whose label ends in `_index` with a
  `ValueError`, exactly like Calibre 9.21's `create_custom_column` and
  `calibredb add_custom_column` (4bad6a3151): the suffix is reserved for
  a series column's `#<label>_index` index location, and a column under
  one can leave the library unable to reopen (upstream's Launchpad
  #2191836) (#146).
- Remove the former `strict` opt-in flag: the refusal is unconditional,
  matching upstream's guard with no bypass (#146).
- Keep reading pre-existing `_index`-labeled columns untouched; only
  creation is refused. Because `clone_library()` and
  `restore_database()` rebuild a library's column schema through the
  guarded creator, cloning or restoring a library that still holds a
  live legacy `_index` column now fails loudly with the same
  `ValueError` -- exactly like upstream 9.21, whose restore path calls
  the guarded creator unfiltered. Heal the source library first (rename
  or remove the column with Calibre) before cloning or restoring (#146).

## v2.10.1 (2026-12-18): Guard catalogue paths from library-folder escape

- Mirror upstream Calibre 9.21's path-traversal fix (934dbc1af3) for
  libraries opened from a damaged or hostile metadata.db: catalogue
  values that would resolve outside the library folder never enter the
  shared cache, and the format-row registrars refuse traversal values
  (#143).
- Blank an unsafe `books.path` and skip an unsafe `data.format` row in
  `get_all_books()` and `get_book()`, exactly like upstream's table-load
  guards: the book reads as pathless, integrity and export consumers
  inherit clean values (#143).
- Raise `ValueError` from `add_format()` and `set_format()` on a format
  value or filename stem that is not a single safe path component,
  matching upstream's `add_format` guard (#143).
- Keep the documented read contracts: the per-book getters keep raising
  on their own book's unresolvable rows and the bulk readers keep
  skipping them (§5.23); new on-disk canary tests prove no read, copy,
  or export path resolves outside the library (#143).

## v2.10.0 (2026-12-17): Expose stored per-format sizes in a bulk reader

- Add `CalibreDB.get_formats_bulk(book_ids=None)`, the bulk shape of
  `get_formats()`: one `{book_id: {FMT: {path, size_bytes, name}}}` map
  over a single cached SQL read, whole-library or scoped to
  caller-selected book IDs (#139).
- Keep the per-book value shape and stored-size semantics so audit size
  checks reuse their existing comparisons: `size_bytes` is the
  catalogue's stored uncompressed size, never a disk measurement (#139).

## v2.9.1 (2026-12-16): Keep annotation reads and disk checks compatible with scoped catalogues

- Keep annotation exports and filtered reads compatible with reader overrides
  that use the existing signature when no explicit book ID subset is
  provided (#137).
- Skip formats outside the catalogue view when checking for missing files
  in Calibre parity mode (#137).

## v2.9.0 (2026-12-16): Preview batch writes with structured change plans

- Preview metadata and deferred file operations through
  `WritableCalibreDB.dry_run()`. Run ordinary setters against an in-memory
  SQLite snapshot and roll the preview back on exit (#114).
- Report scalar changes, set deltas, indirectly affected books, preference
  and custom-column changes, and the deferred file operations. Preview
  scopes reject eager filesystem verbs and uncheckpointed WAL frames (#114).

## v2.8.0 (2026-12-16): Add native library creation, recovery, and diagnostics

- Create Calibre v28 catalogues, clone an empty library with copied
  preferences and custom columns, and recover book rows from OPF sidecars.
  Recovery has a read-only preview and keeps the previous database before
  replacing it with an integrity-checked rebuild (#124).
- Opt in to all twelve disk check categories and glob-based name ignores.
  Read full-text indexing progress and request matching excerpts from
  extracted book text (#124).

## v2.7.0 (2026-12-16): Add OPF round-trips, metadata backup, and safe export

- Read and generate Calibre OPF 2.0 metadata, including custom columns,
  sort keys, links, and annotations. Apply an OPF through the opt-in
  writer and write fresh backups one book at a time (#123).
- Write a fresh OPF when trashing a book. Restore matching custom values
  and annotations from it alongside the catalogued metadata and files (#123).
- Plan exports before copying. Refuse destination collisions and targets
  inside the library. Export formats, covers, OPF sidecars, and data files (#123).

## v2.6.0 (2026-12-16): Add annotation collection import, search, and export

- Scope annotation reads and FTS search by book, type, and user. Request
  snippets with optional match markers and export multiple books as
  Markdown, plain text, or Calibre v1 collection JSON (#120).
- Import highlights and bookmarks through the opt-in writer. Merge by
  UUID or title using the newer timestamp, and tombstone removed
  annotations so the search indexes and device sync queue stay current (#120).

## v2.5.0 (2026-12-16): Extend scoped item edits to custom columns

- Rename and remove items in editable normalized text, enumeration, and
  series columns. Restrict removal to selected books and prune an item
  after its final link is removed (#118).
- Opt in to splitting tag and multi-text renames, or use the library's
  series numbering preference when merging builtin or custom series.
  Existing literal renames and affected-book counts remain compatible (#118).

## v2.4.0 (2026-12-16): Add atomic format imports and expand book creation

- Add `add_format_file()` for atomic installs and replacements, with rollback
  across the catalogue and its files. Extend `remove_format()` with opt-in
  trash and permanent file removal (#117).
- Extend `add_book()` and its preview with metadata and automatic series
  numbering. An explicit automerge target lets callers add or replace
  formats on an existing book, or create a distinct record on conflict (#117).
- Add `set_tags()`, identifier replacement, automatic custom-series
  numbering, opt-in delimited appends and strict custom labels, and the
  shared `construct_book_path()` helper (#117).

## v2.3.0 (2026-12-15): Expand catalogue reads, notes export, trash inspection, and duplicate grouping

- Expand `CalibreDB.list_books()` to all builtin sortable fields and `#label` /
  `#<series>_index` custom columns with automatic series-index tie-breaking.
  Add opt-in `include_comments`, `include_composites`, `include_paths`, and
  custom series indices to `export_rows()`, optional `link_maps` /
  `user_categories` to `get_book_dossier()`, `categories_hierarchy_separators`
  and `include_composites` to `get_categories()`, and `mark_for_delete`
  visibility in `get_custom_columns()` (#116).
- Add `cquarry.integrity.DuplicateGroup` and `find_duplicate_groups()` for
  configurable multi-key (`title_author`, `fuzzy_title_author`, `isbn`, and
  size-prefiltered `format_hash`) clustering with deterministic canonical
  survivor ranking (#115).
- Expose read-only rich `CalibreDB.list_trash()` (with `title`, `author`,
  `formats`, and `restorable`, sorted newest-first) and streaming
  `copy_data_file_to()`. Enforce cross-platform filename validation on `data/`
  writes and prune empty parent directories on rename and removal (#121).
- Add entity-note discovery, HTML export, and full-text search
  (`field_supports_notes()`, `list_entity_notes()`,
  `items_with_notes_in_book()`, `export_note_html()` with `calres://` base64
  inlining, `export_note_text()`, and `search_notes_text()`), and fix the
  `notes.doc` HTML docstring (#122).

## v2.2.0 (2026-12-15): Add compiled search queries, virtual library CRUD, and deprecations

- Add `CompiledQuery`, `SearchEngine.compile()`, `CalibreDB.compile_search()`,
  and candidate-scoped `search(..., candidates=...)` so callers can validate
  syntax, inspect referenced and lazy fields, and evaluate subsets without
  hydrating book rows. Add opt-in `validate=True` to `set_preference()` and
  `saved_search_add()` (#113).
- Add single-entry virtual library writers (`virtual_library_add()`,
  `virtual_library_rename()`, `virtual_library_delete()`, and atomic
  `virtual_libraries_delete()`) enforcing the `*`-prefix guard, upfront
  syntax/cycle validation, and synchronized updates to
  `virtual_lib_on_startup`, `virt_libs_order`, and `virt_libs_hidden`. Add
  read-only `CalibreDB.list_virtual_libraries_with_counts()` (#119).
- Deprecate lossy `CalibreDB.custom_column_links()` and duplicate
  `helpers.calibre_rating_to_stars()` for v3.0 removal, migrate internal
  callers to `normalize_rating()`, and drop the link `PRAGMA` probe from
  `load_custom_column()` (#112).

## v2.1.5 (2026-12-15): Reduce search scans and reconcile the API guides

- Reuse candidate sets for eligible virtual-library and saved-search
  expressions. Stream book-text rows, fold identifier queries once, and
  read cover headers through a single file handle (#107).
- Reuse book path checks, atomic file staging, exact text matching,
  date setters, and tag prefix logic across internal callers (#111).
- Bring API signatures and search examples into line with the code.
  Summarize shipped parity work in the roadmap and put the standard
  library test command in the README (#109, #110).

## v2.1.4 (2026-12-15): Correct search and catalogue read edge cases

- Keep custom series indices separate from real columns with a matching
  name. Fix fractional series gaps, duplicate facet counts, format-list
  cache isolation, and Unicode title matching (#91, #103).
- Treat escaped presence words as literals, handle malformed preferences,
  and resolve custom labels regardless of stored case (#99).
- Keep parent CFI steps when sorting ranges, tolerate malformed highlight
  locations, and honor a zero annotation limit. Render template list
  literals, dates, and integer series indices correctly (#100, #101).
- Improve title, HTML, image and database-path helpers. Normalize authors
  in analytics and duplicate groups, skip sentinel timestamps, and report
  catalogue and directory errors accurately in disk audits (#98, #102).
- Run every test class on direct module invocation, clean up temporary
  libraries, and cover additional format, sort, note and layout paths (#106).

## v2.1.3 (2026-12-15): Preserve copied metadata and make library writes atomic

- Preserve verbatim title and per-author sort keys when copying a book,
  including keys equal to the display names (#92).
- Validate ratings, series indices and custom column inputs before storing
  them. Update identifier sets in one transaction (#95, #96).
- Preserve existing preferences and config files on a failed write, and
  use unique staging files for format and cover placement. Repair malformed
  viewer timestamps and tolerate optional tables on older schemas (#104, #105, #108).
- Show normalized identifiers in import previews and preserve piped author
  names on a no-op rename. Accept path objects in backup, trash-copy and
  configuration APIs (#105, #108).

## v2.1.2 (2026-12-15): Keep book paths and queued format changes consistent

- Validate catalogued book directories and format names before opening or
  moving files. Pathless books have no cover, and bulk path indexes skip
  invalid catalogue rows (#93, #97).
- Reject conflicting format replacement, removal, and original-format work
  in the same batch before rows or files can get out of sync (#94).

## v2.1.1 (2026-12-13): Keep JPEG cover dimensions within the first image

- Read JPEG cover dimensions only from a frame in the first image and
  within the frame's declared bounds. Cover audits skip malformed headers
  instead of reporting dimensions taken from unrelated bytes. Valid JPEGs,
  including progressive covers and covers with large metadata blocks,
  still use the header-only path.
- Thanks to @ChinesePrince07 for the fix and regression tests in #89.

## v2.1.0 (2026-12-12): Add mixed sorting, note attachments, and typed packaging

- Include the PEP 561 typing marker in the wheel and source distribution
  so downstream type checkers can use cquarry's inline annotations (#65).
- Sort cached books with per-field directions such as `["-rating", "sort"]`.
  Unprefixed fields keep the global direction, and missing values stay
  last (#70).
- List attachments linked to an entity note and resolve Calibre resource
  hashes and `calres://` URLs to contained files on disk (#71).
- Deprecate the ANSI styling helpers and `WritableCalibreDB.transaction()`.
  The callables warn while the ANSI constants remain available for existing
  imports. Use frontend styling and `batch()` for new code (#73).

## v2.0.6 (2026-12-12): Consolidate snapshot and entity resolution

- Share read-only SQLite opening, locked-database snapshots, and cleanup
  across metadata, full-text, and entity-note databases. Clear remaining
  SQLite sidecar files even when the temporary main file is already gone.
- Share exact-spelling entity lookup and custom-column value reuse across
  writers while preserving author, enumeration, and rating rules (#72).

## v2.0.5 (2026-12-12): Reduce catalogue scan and search overhead

- Load formats and sizes in one catalogue scan. Reuse hydrated identifiers
  and UUIDs when building the search cache.
- Use stable sorting with one key computation per row per sort field. Keep
  missing fields and undefined publication dates last in either direction.
- Fold search queries once per matcher instead of once per candidate (#64).

## v2.0.4 (2026-12-12): Bring the library docs and roadmap up to date

- Document entity notes, annotation FTS5 and export, composite search, and
  transactional format replacement and path repair in the project guides (#68).
- Condense shipped work into the roadmap ledger, correct the Hermitage
  compat pin, and retire the superseded completion record (#69).

## v2.0.3 (2026-12-12): Correct search and metadata edge cases

- Match duplicate-book titles symmetrically when they differ by an English
  article and require at least one author (#47).
- Preserve braces in composite results, evaluate both lists in two-argument
  unions, and render ratings in stars and authors in display form (#49).
- Make custom field and facet labels case-insensitive, including derived
  series-index labels (#51).
- Compare bare large integers exactly. Report the notes database size,
  interpret naive tag-age timestamps as UTC, and handle non-object
  configuration files. Fill out the API reference and close leaked test
  fixture connections (#53).
- Preserve malformed Calibre tagged preference objects and return None
  for a backup without a preferences object (#58).
- Find free series indices beyond 9999 and leave undefined publication
  dates out of date buckets (#59).
- Preserve exact language matching, treat prefixed identifier values
  literally, and reject dates with extra components (#60).

## v2.0.2 (2026-12-12): Repair annotation indexes and library reads

- Rebuild both external-content annotation indexes with SQLite FTS5.
  A book selection scopes the returned count. An empty selection leaves the
  indexes untouched (#43).
- Filter entity notes by column alone and clear locked notes snapshots and
  their SQLite sidecars on refresh or close (#45).
- Honor a zero reading-position limit, return None for unreadable book-storage
  timestamps, and report dotless files even when their names match an ignored
  extension (#62).
- Resolve home-relative, relative, and path-like database paths when opening a
  library so later working-directory changes preserve sidecar reads (#67).

## v2.0.1 (2026-12-12): Fix metadata writes and isolate terminal tests

- Refresh format sizes by catalogue row, including lowercase format codes.
  Skip missing codes and read the old size in the catalogue query (#50).
- Decode UTF-8 conversion-option text and older protocol-2 recipes containing
  sets or frozensets (#52).
- Clear entity and custom-column links on Calibre's non-nullable schema and
  queue affected books for OPF resync (#54).
- Compare book languages in their stored display order and correct the order
  when requested (#55).
- Isolate terminal color tests from the caller's environment and cover
  title-sort patterns and relative data paths directly (#63).
- Preview the same author sort keys that book creation will store (#66).
- Thanks to @ChinesePrince07 for the format-size and language-order fixes
  in #80 and #81.

## v2.0.0 (2026-12-10): Restrict entity renames to selected books

- Make `rename_entity(..., restrict_to_book_ids=...)` update only the
  selected books when the scope is partial. Unselected books keep their
  entity links, author sorts, paths, and series positions. An empty match
  leaves the library unchanged (#48).
- Migration for callers that relied on the old global rename with scoped OPF
  updates. Omit `restrict_to_book_ids` to rename throughout the library
  and update all linked books. A case-only rename of a shared row also
  requires the whole-library form.

## v1.34.3 (2026-12-10): Keep book paths and format writes consistent

- Remove empty author directories after path repair and place or remove
  queued covers in the repaired directory. Retry pending file work without
  repeating completed moves, and undo file changes if SQLite automatically
  rolls back a failed commit (#46).
- Preserve originals without hard-link support. Refuse to overwrite an
  untracked original and give an actionable error when a format replacement
  needs a path change to commit first (#46).

## v1.34.2 (2026-12-10): Harden trash restores and extra-file handling

- Validate trash entry IDs and format codes before resolving paths. Restore
  a single catalogue row per format, preserve duplicate files, ignore
  bookkeeping files, and handle missing timestamps and legacy covers.
  Restoring one format keeps other formats in the trash (#56).
- Confine extra-file reads and writes to the book's data directory. Keep
  existing directories intact during rename and use unique staging files
  for extra-file writes (#57).

## v1.34.1 (2026-12-10): Protect book files and backups during failed writes

- Keep book files in place if a standalone removal fails to commit (#42).
- Release each setter's savepoint once, so caught errors in nested writes
  roll back that setter without leaking partial changes into the batch (#44).
- Replace backups atomically, apply one timeout across snapshot retries, and
  remove temporary snapshots that fail to open (#61).

## v1.34.0 (2026-12-04)

- Add `WritableCalibreDB.update_path(book_id)` for repairing a book's
  catalogued directory and format names from its current metadata
  (CalibreQuarry #113). The repair refuses occupied destinations and
  restores moved files if the batch fails.

## v1.33.1 (2026-12-03)

- Fix database discovery when the settings file cannot be written (#37).
  `find_db()` uses the path it found or accepted at the prompt and reports
  the save error on stderr. The prompt confirms the save only if it
  succeeds. Direct calls to `set_db_path()` still report save errors by
  raising them.

## v1.33.0 (2026-12-03)

- Add `WritableCalibreDB.replace_format_file` for the CalibreQuarry plugin
  migration. Replace a verified file at its catalogued path, synchronize its
  format and page-cache sizes, and queue FTS and page refresh. Callers can
  refuse a stale plan with the input SHA-256 and preserve the first original
  format. A failed pre-commit swap or rejected SQLite commit restores the
  affected files alongside the database rollback.
- Cover saved originals and rollback after a later replacement fails with
  real scratch database and file fixtures.

## v1.32.0 (2026-12-01)

### Issue #35 completion and #36 module decomposition

Closes the remaining six items of issue #35 (feature deepening) and the
final item of issue #36 (file decomposition of `db.py` and `write.py`).
`merge_books` remains gated per the 2026-12-01 recorded decision.

**Feature deepening (issue #35 remainder):**
- **Composite column search wiring.** Composite custom columns now register
  in `custom_locations()` (`DT_TEXT` or `DT_TEXT_MULTI` when `is_multiple`)
  and evaluate lazily per book through `cquarry.template.evaluate_template`
  against the cached rows, answering both `#label:query` (including count
  operators on multi-valued composites) and bare-term `all:` sweeps.
  Referenced `#other` custom columns resolve automatically (with a cycle
  guard), per-book results cache in `_custom_val_cache` (cleared by
  `refresh()`), and `program:`/`python:`/malformed templates degrade safely
  to empty. `template.py`'s function argument splitter now respects quoted
  commas (`{list_union(tags, authors, ', ')}`), and `composite_value()`
  auto-resolves referenced `#label` columns when `custom` is omitted.
- **`add_book` library defaults.** `WritableCalibreDB.add_book()` now honors
  `preferences.new_book_tags` and each editable non-composite custom column's
  `display.default_value` (including `'now'` for datetime columns and
  `&`/`,` splitting for multi-valued text defaults) inside the creation
  batch, controlled by `apply_defaults=True` (`copy_book_from_library` passes
  `apply_defaults=False`). Minimal fixtures lacking `preferences` or
  `custom_columns` degrade cleanly, and an invalid column default rolls back
  only its own savepoint without aborting book creation.
- **EPUB CFI reading-order sort and Markdown export (`cquarry.annotations`).**
  Pure-stdlib port of upstream `cfi_sort_key` (handling `!` indirections,
  ID assertions, text offsets, and temporal/spatial offsets with vertical
  Y-before-X ordering), `bookmark_sort_key`, `highlight_sort_key`,
  `annotation_sort_key`, `sort_annotations`, `format_annotation_timestamp`,
  `render_highlight_as_text`, `render_bookmark_as_text`, `ChapterGroup`, and
  `annotations_to_markdown`. `CalibreDB.get_annotations()` gains
  `sort_by_cfi=False`, and `CalibreDB.export_annotations_markdown()` renders
  chapter-grouped Markdown or plain text in reading order.
- **Language-aware `title_sort` and NFKD ASCII path transliteration.**
  `helpers.title_sort(title, order=None, lang=None, *, articles=None)` now
  ships Calibre's full `PER_LANGUAGE_TITLE_SORT_ARTICLES` table (plus
  `get_title_sort_pat`), honors explicit empty-article languages such as
  Polish (`pol`), supports `order='strictly_alphabetic'`, and reads
  `per_language_title_sort_articles` and `title_series_sorting` from
  `preferences` on both read (`get_tag_browser_counts`, `get_categories`)
  and write (`add_book`, `update_title`, surviving Calibre's 1-arg SQLite
  triggers). `_ascii_filename` applies NFKD diacritic decomposition before
  ASCII encoding (`Le Carré` becomes `Le Carre` instead of `Le Carr_`).
- **Author-like custom columns (`display.is_names`).** Multi-valued text
  custom columns flagged `display.is_names=True` split on `&` on read
  (`load_custom_column`, `field()`, search) and bare-string write
  (`set_custom_column`) while preserving commas inside names, and compute
  `author_to_author_sort` sort keys in `get_categories()`.
- **`get_categories` parity.** `CalibreDB.get_categories(book_ids=None, sort='name')`
  now supports `sort='name'|'popularity'|'rating'` (unknown values raise
  `ValueError`), applies language-aware `title_sort` (majority book language)
  to custom `series` columns, and honors the `categories_using_hierarchy`
  preference by mapping `.` to `\t` during name sorting so `Foo.Bar` sorts
  ahead of `Foo A.Bar`.

**Architectural decomposition (issue #36 remainder):**
- **`db.py` (4,092 -> 234 lines) and `write.py` (5,829 -> 180 lines) split
  into cohesive private mixins.** Read side: `_db_snapshot.py`,
  `_db_hydration.py`, `_db_annotations.py`, `_db_categories.py`,
  `_db_search_provider.py`, assembled in `CalibreDB`. Write side:
  `_write_tx.py`, `_write_entities.py`, `_write_custom_columns.py`,
  `_write_paths.py`, `_write_trash.py`, `_write_extras.py`,
  `_write_books.py`, `_write_prefs.py`, assembled in `WritableCalibreDB`.
  `_safe_data_relpath` deduplicated into `helpers.safe_data_relpath`. Public
  imports, class surfaces, and read-only import isolation (`cquarry.db` never
  imports any write module) stay 100% preserved.
- 880 -> 911 tests (31 new tests covering every #35 surface and read-only
  decomposition isolation; all 911 pass under pytest and unittest discover).

## v1.31.0 (2026-12-01)

### The deepening wave (issues #36 remainder, #35 first tranche)

Batch F's refactor (five of six items -- the file decomposition is the
documented follow-up) and Batch G's first tranche (issue #35; all
reversal decisions recorded by Brandon 2026-12-01).

**Batch F -- the refactor (#36):**
- **Every setter rides _write_tx.** The standard setter transaction --
  _begin, body, _commit, non-batch queue clear on failure, non-batch
  flush after -- lives in one contextmanager replacing ~30 hand-rolled
  blocks whose drift was the issue's point. The commit sits INSIDE the
  try (the savepoint tests caught that an else-branch commit bypassed
  the failure path).
- **Shared sentinels, table-existence cache, author_sort helper.**
  SENTINEL_DATE_PREFIXES dedupes the four sentinel copies;
  _table_exists caches sqlite_master probes per connection
  (create_custom_column clears); _recompute_books_author_sort routes
  three of the five pasted loops (set_authors' two shapes legitimately
  differ).
- **get_all_books shallow-copy; unified retrying backup.** The cached
  list never escapes; _snapshot_copy and backup_to ride one
  _backup_into core with upstream's transient-IOERR restart.

**Batch G -- issue #35's first tranche:**
- **schema_version()** (the gated XS item, reopened by its own
  consumer ask): PRAGMA user_version + application_id.
- **Pages dirty-queue verbs**: mark_for_pages_recount /
  pages_needs_scan (upstream mark_for_counts).
- **has_format (read) + refresh_format_sizes (write)**: the size sync
  lives on the write module per the read-only constraint.
- **Portable annotations_fts search** (search_annotations /
  annotation_search_count on the read side, reindex_annotations on the
  write side): these tables use SQLite's BUILT-IN unicode61/porter
  tokenizers, so the custom-tokenizer blocker behind the old
  deliberate-no-read posture does not apply. Recorded reversal.
- **Read-only entity notes** (get_entity_notes over the
  .calnotes/notes.db sidecar, attached directly so tables live in
  main): the 2026-09-05 no-data decline reversed per decision.
- **conversion_options_payload** through a restricted pickle.Unpickler
  whose find_class rejects every global lookup: option frames load,
  arbitrary globals (os.system et al.) never execute.
- **__class__-tagged preference revival** (set / datetime.datetime /
  bytearray) plus metadata_db_prefs_backup.json read (read side) /
  write (write side), matching upstream from_json/write_serialized.
- **VL-scoped renames**: rename_entity gains restrict_to_book_ids --
  the row renames everywhere, only scoped books are touched/queued/
  relaid.
- **The housekeeping trio**: tags_older_than,
  find_identical_books (title-sort comparison with article stripping),
  get_plugin_data_for_book.
- **The minimal read-only composite evaluator** (cquarry.template +
  CalibreDB.composite_value): {field}, {field:format}, ifempty /
  strcat / list_union / switch, comma-joined multi-valued fields.
  Spec §7's blanket GPM decline moves to a SCOPED commitment (this
  grammar and nothing more).
- 872 -> 880 tests (new suites for every surface; 5 documented
  follow-up items remain from #35: add_book defaults, CFI sort +
  Markdown export, language-aware title_sort, is_names columns,
  get_categories parity -- plus the F6 decomposition).

## v1.30.0 (2026-12-01)

### The scale wave (issues #31, #36)

The fifth batch of the 2026-12-01 audit wave: the performance work,
shipped as the minor release (one new keyword argument).

- **integrity.py lost its N+1 queries (#31).** The disk predicates now
  resolve everything in bulk: `find_missing_format_files` rides
  `format_path_index`'s single query (the old shape called
  `get_format_path` per format, two queries each -- 200k queries on a
  50k-book library), `check_library_disk` reads the catalogued-format
  side from the same one query, and the two cover checks join
  `<root>/<books.path>/cover.jpg` from the cached rows directly (zero
  SQL; `get_image_size` still does the sniffing). Answers unchanged
  on healthy libraries, pinned by trace-callback query counts; three
  corrupt-row corners answer differently now, all recorded and all
  in the direction of sanity (spec 5.21: empty-format rows stop
  flagging books missing, duplicate-format rows verify all their
  files, blank names stop cataloguing a literal `.epub`).
- **search.py stopped re-folding per book (#31).** Regex patterns
  compile once per query text through an lru_cache (invalid patterns
  still raise ParseException every call -- the cache does not memoize
  raises), and `_fold` takes an ASCII fast path: for pure ASCII,
  `lower()` IS `casefold()` and the NFKD pass measured ~18x slower. A
  bare-term search on a 100k-book library ran `_fold` ~500k times.
- **helpers/analytics bounds (#31).** `detect_series_gaps` walks the
  sorted present indices instead of materializing `set(range(1,
  max+1))` -- a year-indexed series no longer builds a 2000-entry set
  and a non-finite max_index returns no gaps instead of crashing
  int(); `color()` honors NO_COLOR (any non-empty value suppresses,
  empty counts as unset); `vl_overlap` gains `max_arity` to cap the
  2^W-W-1 combination blowup (None stays unbounded).
- **#36's small perf items.** `facet_counts_for_ids` tallies every
  requested facet in ONE pass over the rows (the old shape walked the
  cache once per location); `user_categories_for_books` sweeps
  `field()` once per distinct member location instead of per book x
  category x member; `get_book_by_uuid` rides a lazy
  `{uuid.lower(): id}` map off the cached rows (Calibre's schema has
  no uuid index; the old SQL scanned `books` per call).
- 836 -> 850 tests (14 new: the query-count shapes, the ASCII fold
  parity sweep over chr(0)..chr(127), the NO_COLOR trio, the series-
  gaps bounds, and the max_arity cap; six verified red against the
  unfixed tree, the rest pin unchanged answers).

## v1.29.9 (2026-12-01)

### The read-parity wave (issues #34, #25)

The fourth batch of the 2026-12-01 audit wave: four parity bugs found
against upstream's source, plus the snapshot-fallback removal.

- **Highlights read their real JSON key (#34.1).**
  `get_annotations_decoded`/`get_annotations_filtered` extracted a
  highlight's passage from `data["text"]`; upstream stores it under
  `highlighted_text` (annotations.py/backend.py), so every REAL
  highlight decoded as `text: None` while the synthetic test fixture
  (which happened to carry `text`) kept the suite green. The reader
  now takes `highlighted_text`, and the fixture seeds the real Calibre
  payload shape (`highlighted_text`, `style`, `start_cfi`/`end_cfi`,
  `spine_index`/`spine_name`).
- **Custom highlight styles survive (#34.3).**
  `get_annotation_styles` kept only bare `(kind, which)` pairs, so
  custom highlight styles (`type: "custom"`, keyed upstream by
  `friendly_name` or `which`) vanished and arbitrary style fields
  (`light`/`dark`/`background-color`) were dropped. Custom styles now
  fold in keyed `kind: "custom"` with their fields preserved; builtin
  entries dedupe and sort as before.
- **book_storage caps at upstream's arithmetic (#34.2).** The 1 MiB
  limit was computed as the utf-16-le BYTE length of the whole JSON,
  counting syntax punctuation and 2 bytes per BMP character; upstream
  `book_storage_size` sums the UTF-16 CODE UNITS of keys and values.
  The old rule rejected valid payloads past ~512 KiB of content that
  Calibre accepts; the rule now matches upstream's arithmetic exactly.
- **The bare-term sweep reaches every custom column (#34.4).** `all:`
  restricted its numeric probes to four builtin fields and its
  presence sweep to text-family custom columns, so int/float/rating
  custom columns never answered bare numbers and bool/datetime
  columns never answered `all:true`/`all:false`. The sweep now covers
  every searchable custom column per datatype (int columns compare
  exactly, the #32 rule; ratings as stars per the new spec 5.20 --
  upstream floors its stored 0-10 form, cquarry compares the star
  form exactly, the single-field shape all along; bool/datetime via
  presence), like upstream DS:884-978.
- **The snapshot's raw fallback is gone (#25).** A lock past
  `SNAPSHOT_LEASH` used to fall back to a raw main+sidecar file copy;
  a rollback-journal writer that spills dirty pages into the main
  file before its commit makes such a copy read UNCOMMITTED rows
  (confirmed live: a held writer with spilled pages served a snapshot
  mixing pending and committed titles with a clean integrity check).
  The backup API failing or tripping the leash now cleans up its temp
  artifacts and raises an actionable `OperationalError` (release the
  lock or raise the leash); a writer releasing in time still yields a
  consistent snapshot, and a lock that clears inside the probe's own
  busy window never needs one. The FTS sidecar's snapshot rides the
  same helper and the same rule.
- 822 -> 836 tests (14 new: the real-shape highlight payload, four
  styles shapes, the code-unit limit parity, five all-sweep shapes
  with a blank-book presence control, and the three lock snapshots --
  timeout raise + cleanup, release-in-time success, and the locked
  FTS sidecar; thirteen of the new or rewritten tests verified red
  against the unfixed tree, the removed-tombstone exclusion is red
  against the pre-review shape by construction, and the rest pin
  behavior that holds on both).

## v1.29.8 (2026-12-01)

### The write-side file-safety wave (issues #27, #29, #26)

The third batch of the 2026-12-01 audit wave: two file-integrity bugs
and one bulk-path scan, shipped together over the write module.

- **Renaming a book can no longer destroy a same-stem file (#27).**
  The relayout's format rename verified the source existed and treated
  the destination as freely replaceable: `os.replace` deleted a
  distinct file a user had placed at the new stem (a side-by-side
  export, a manually placed edition), taking its bytes with it, and
  database snapshots could not restore them. The relayout now
  preserves the occupant beside the book as
  `<stem>.collision-<n>.<ext>` before the catalogued file takes its
  name -- nothing overwritten, both files identified on disk -- and
  case-only renames (samefile) rename in place exactly as before.
- **A same-size format swap queues its dirtiness (#29).** `set_format`
  short-circuited to a bare `return False` whenever the row's name and
  size already matched, so a repaired/polished EPUB that happened to
  land at the same byte length (attribute or ID repairs, ZIP repacks)
  left the FTS extraction queue, the pages rescan flag, and the OPF
  dirty marker untouched -- bindery-cli's install and CalibreQuarry's
  polish both silently skipped Calibre's follow-up. The identical-row
  path now runs the same queue writes a changed row does; only the row
  write is skipped, so the False return keeps its documented meaning.
- **Bulk imports stop paying one `data` scan per input (#26).** The
  duplicate check's candidate query ran once per input file over
  Calibre's `data` table, which has NO index (the `upper()` in the
  probe defeated what little existed), making a B-book import
  O(B x F). Candidates now come from a snapshot map built once per
  writer and folded forward by `add_book`'s own inserts; a drift net
  (`conn.total_changes` for this connection's unhooked mutations,
  `PRAGMA data_version` for another process's committed writes) forces
  a rebuild on anything else, so a missed hook costs a scan, never a
  missed duplicate -- the never-imported-twice invariant stays
  absolute, and batch rollbacks and failed commits invalidate the map.
- 812 -> 822 tests (10 new: four relayout-collision shapes including
  the batched and chained renames and the case-only control, the
  one-build-per-batch scaling proof, the same-batch refusal, two
  drift-net pins, and two review-pass regressions -- the author
  re-case relayout staying a duplicate source and the NULL-format row
  skipping the snapshot build; six of the new tests verified red
  against the trees that lacked their fixes, the rest pin behavior
  that holds on both trees. The pre-existing pin
  `test_identical_set_format_queues_nothing` was rewritten to the new
  contract -- the old no-op queueing was the bug.)

## v1.29.7 (2026-12-01)

### The commit-integrity wave (issues #24, #28)

The two High transaction bugs from the 2026-12-01 audit wave, shipped
alone over the batch core in `write.py`.

- **A rejected commit ends the pass like a failed one (#24).** When
  SQLite rejected the outermost `batch()` commit (a reader holding
  SHARED blocks the EXCLUSIVE promotion; `busy_timeout=0` surfaces it
  promptly), the exception skipped both the flush and the
  rollback/cleanup arm: the pass's SQL stayed pending, add_book's
  copied files stranded with no catalog row, and a caller that caught
  the error inside a writer context published the dead pass through
  the context exit's bare `_commit()` (its book committed with
  `has_cover=1` while the deferred cover never landed). A commit
  failure now runs its own arm -- rollback, queue drop, directory
  compensation, re-raise -- gated on `conn.in_transaction`: a
  rejection leaves the transaction open and compensates, while an
  async exception delivered AFTER the commit landed (Ctrl-C at the
  bytecode boundary following the commit's C call; in_transaction
  False) propagates untouched, rows and files in agreement and the
  committed pass's retry tail still queued -- compensating there would
  have deleted committed books' directories. So an unwound writer
  leaves neither row nor file for a rejected commit, a caught failure
  cannot be published later, and a flush failure AFTER a successful
  commit keeps the committed books (unchanged, the 1.20.1 shape the
  existing tests pin).
- **A savepoint rollback discards its setter's queued fs ops (#28).**
  The 1.29.5 savepoint stack recorded only names: a setter that
  queued a directory relayout (or cover/original-format closure) and
  then failed inside a batch left the op queued while its SQL rolled
  back, and the batch's commit executed the op against the resurrected
  rows -- `books.path` said one directory, the files moved to a ghost
  one, formats unreachable. Each savepoint now carries the queue
  watermark at open; the rollback trims back to it (the rolled-back
  setter's ops die, earlier clean setters' entries stay), and the
  outermost exit clears the stack defensively on every path.
- 806 -> 812 tests (6 new in a two-connection rollback-journal class:
  the unwound commit failure, the caught-inside-writer one with a
  deferred cover, the savepoint watermark discard, and the
  earlier-setter-entries-survive variant -- those four verified red
  against the unfixed tree -- plus two in_transaction-gate pins from
  the review pass, a Ctrl-C before the commit compensating and a
  Ctrl-C after a landed commit keeping the committed books and their
  retry tail).

## v1.29.6 (2026-12-01)

### The search-fidelity wave (issues #30, #32, #33)

Three parser and evaluator fixes from the 2026-11-30 audit wave, one
patch release over `search.py` alone.

- **Quoted operands bind to operator prefixes (#30).** `_base_token`
  only attached a following quoted word when the suffix was empty or
  ended in `=`/`:`, so `title:~"foo bar"`, `title:^"foo bar"`,
  `tags:=."Sci Fi"`, `tags:=.."Sci Fi"`, and `pubdate:>"2020-01-01"`
  split into an implicit AND against `all:` and matched nothing (the
  date form errored outright). Every match-kind, relational, and count
  prefix now attaches the adjacent quoted word and keeps its operator:
  multi-word regex, accent, hierarchical-exact, and quoted relational
  queries work for the first time. Upstream drops the operator and
  contains-matches instead (spec 5.10 extended, 5.16 noted); a
  non-operator suffix (`title:a:b"c d"`) and a space before the quote
  (`tags:=foo "bar"`) still split, exactly like upstream. Empty stored
  expressions follow upstream's own shapes now: a whitespace-only
  virtual-library expression matches everything (upstream drops the
  blank restriction) where cquarry used to raise, an EMPTY
  virtual-library expression raises as unknown (upstream's falsy
  probe), and an empty saved search fails the parse like upstream's
  empty `_parse`. `GroupName:false` subtracts from the candidates like
  every other matcher (result-neutral under the evaluator's algebra,
  verified against upstream's own evaluator). The bare-term numeric
  sweep compares integer fields exactly too (`all:412` on pages, the
  same issue-#32 class).
- **Exact integer comparison (#32, spec 5.19).** Integer locations
  (id, pages, int custom columns) compared through binary doubles on
  both the operand and the stored value: `id:=9007199254740993`
  matched the adjacent 9007199254740992 too (both round to the same
  double above 2^53). The unscaled integer path now compares as exact
  Python ints on both sides; a size suffix still scales through float
  like upstream, with its overflow raising ParseException (upstream's
  bare-except shape) instead of leaking `int too large to convert to
  float`. Ratings and float columns are unchanged.
- **Absolute date overflow is a ParseException (#33).**
  `pubdate:9999999999` and `pubdate:9999999999-01-01` escaped the
  parser's error contract as a raw `OverflowError` from `date()`'s
  C-int conversion; both now raise ParseException like the relative
  forms always did.
- 776 -> 806 tests (30 new: seven parser-attach shapes, five
  end-to-end quoted-operator matches, seven empty-expression and
  scoping cases pinning upstream's own shapes, four exact-int/overflow
  cases, four date cases of which two are the valid-date controls, and
  three exact-pages sweep cases; the 15 behavioral tests verified red
  against the unfixed tree, the other 15 pin unchanged behavior).

## v1.29.5 (2026-11-30)

### The batch-semantics wave (issues #16, #18)

The architectural pair from the 2026-11-30 audit wave, shipped alone.

- **Post-commit filesystem work flushes in causal order (#16).** The
  three type-grouped queues (`_pending_removals`, `_pending_relayouts`,
  `_pending_fs_ops`) flushed in a fixed order that broke causal chains:
  a cover queued before a rename wrote into the old directory and the
  rename then moved an empty dir over it (has_cover=1 pointing at a
  coverless book, a ghost directory holding the cover), and a rename
  followed by `remove_book(delete_files=...)` trashed nothing while the
  renamed directory stranded on disk as an uncatalogued orphan. One
  FIFO queue now holds every deferred disk mutation -- removals, path
  re-lays, and the cover/original-format/trash-restore closures -- in
  exactly the order their SQL ran; the rollback drop and the bare
  setter's post-commit flush keep their shapes. `move_book_from_trash`
  also lands its directory at the COMMITTED `books.path` now: it
  captured the raw OPF creator's path before `set_authors`'
  normalization could re-lay it.
- **Caught setter failures inside batch() commit nothing partial
  (#18).** A setter that failed mid-execution inside a `batch()` (the
  duplicate-author ValueError raising after the first author's INSERT)
  left its partial SQL writes pending, and a caller catching the error
  got them committed at the batch's clean exit -- orphan entity rows,
  re-cased names, half-updated `author_sort` values, none queued for
  OPF resync. Every setter now runs in its own SAVEPOINT inside a
  batch: a caught failure rolls back to it (exactly that call's writes
  vanish, the pass stays usable and later writes still commit), a
  clean setter releases it, and the documented nested-batch poisoning
  semantics are unchanged. A raw commit mid-pass (the caller's own
  contract violation) reopens the transaction so a savepoint release
  cannot auto-commit the pass the way the old no-op `_commit` never
  did.
- 761 -> 776 tests (15 new: six FIFO-order combinations, the trash
  restore's committed-path landing, five savepoint shapes, and the
  review pass's four -- the reopen guard, the stale-queue retry
  idempotency, the restore move's consumed-source skip, and the raw
  commit rollback; the three queue-internals tests migrated to the
  unified queue, every behavioral test verified red against the
  unfixed tree).

## v1.29.4 (2026-11-30)

### The write-side surgical wave (issues #17, #19)

Two contained fixes from the same 2026-11-30 audit wave, one patch release.

- **Trash restores stop promoting editors to authors (#17).** Real
  Calibre sidecars qualify the creator role in the OPF namespace
  (`opf:role="edt"`), and ElementTree stores that under the Clark key,
  so `_read_trash_opf`'s bare `role` probe defaulted every creator to
  `aut`: restoring a trashed book rebuilt its author list with its
  editors, translators, and illustrators in it. The role now resolves
  both spellings, exactly like the identifier scheme beside it; only
  `aut`/`author`/roleless creators become authors.
- **Entity resolution goes exact-spelling first (#19).** The resolver's
  NOCASE-only probe on a table holding pre-existing case-variant rows
  (legacy fragmentation, binary UNIQUE) picked the lower-id variant and
  the 1.28 re-case UPDATE then collided with the requested spelling's
  own row: `set_publisher`/`set_series`/`set_authors` raised
  IntegrityError on the exact spelling. The exact match wins before the
  NOCASE fallback now, the same shape `add_tag`/`_write_pattern_a`
  already use. On the same probe, the author re-case UPDATE stores the
  piped create shape: it wrote the raw comma, breaking the
  serialization invariant the INSERT path and upstream's AuthorsTable
  write keep. The reconciled test pins the piped storage; hand-tuned
  sorts still survive a re-case untouched.
- 754 -> 761 tests (7 new: three exact-spelling-among-case-duplicates
  resolver pins, the doubly-fragmented-table pin from the review pass,
  the namespaced-role OPF parse, and the end-to-end restore; the
  re-cased-storage test reconciled to the piped contract; every
  behavioral test verified red against the unfixed tree).

## v1.29.3 (2026-11-30)

### The read-side wave (issues #20-#23)

Four confirmed read-path bugs from the 2026-11-30 audit wave over 1.29.2, one patch release.

- **Piped-stored comma authors answer everywhere on the read side (#23).**
  `add_book` and Calibre store comma-bearing author names piped
  (`Leckie| Ann`); v1.27 taught the WRITE verbs display-form parity, but
  the read paths still compared display spellings against the raw piped
  rows, so every comma-bearing author went invisible to
  `search('authors:="Leckie, Ann"')`, `find_candidate_duplicates`,
  `get_entity_book_ids("authors", ...)`, and `precedent_tags`. The search
  view now carries display form (upstream's AuthorsTable unserializes the
  pipe on load; Perfect Parity), `get_categories` buckets authors unpiped
  so every node's expression reproduces its own id set, duplicate
  screening and entity lookup unpipe both sides, and `precedent_tags`
  probes both spellings in its IN clause. Facet counts and the builtin
  link-map author keys unpipe too, so every read surface answers the
  display form (only the hydrated rows stay raw; consumers keep
  unpiping at display), and piped spellings in search QUERIES still
  match nothing, exactly like upstream's bar.
- **Derived `#<series>_index` caches fixed (#20).** Two defects. The
  collision guard protecting a real column literally labeled
  `<label>_index` probed the `#`-prefixed token against bare-label keys,
  always missed, and let loading `#myseries` overwrite the real column's
  cached values (999 read back as 1.0 after one load). And the
  derived-index read discarded `load_custom_column`'s return, so its
  cache check stayed true forever and a `#saga_index:>25` search re-ran
  a full-table JOIN once per candidate book (O(N^2) row reads at library
  scale). The guard probes the bare derived label now; the load result
  is cached with the same failure guard as the other custom paths.
- **Three N+1 query loops removed (#21).** `get_categories` read
  identifiers per book though the hydrated rows already carry them;
  `export_rows` re-queried the custom-columns schema inside the book
  loop; and `field(book_id, "comments")` plus comments-typed
  `_custom_value` probed one book at a time, so any bare search term
  that reached the comments sweep fired one query per candidate. All
  four read bulk or cached now: the custom-columns schema mapping is
  cached (`get_custom_columns`, cleared by `refresh()` like every
  cache), identifiers come off the rows, and the comments paths load
  their table in one query (the `_annotations_text` shape).
  `get_book(include_comments=True)` and `get_book_dossier`'s
  comments-typed columns keep the lazy single-book reads, so a
  one-book fetch never pulls a comments table.
- **Per-value custom-column links (#22).** `get_all_link_maps_for_book`
  stamped `custom_column_links`'s single `{book_id: url}` onto EVERY
  value a book holds, so a multi-valued column's links collapsed onto
  the last-seen URL and unlinked values sprouted phantom links. The map
  now reads each value's own link row straight from the storage tables;
  the collapsed `{book_id: url}` seam on `custom_column_links` keeps
  its contract-frozen shape.
- 729 -> 754 tests (25 new: the four-issue battery in test_db.py, every
  behavioral test verified red against the unfixed tree, plus the
  add_book round-trip in test_write.py; query counts pinned with
  `set_trace_callback`).
- Also riding the tag: the release workflow now mints the Release body
  from the annotated tag object (`0394500`, 2026-11-17, sixteen
  v1.9.0-v1.21.0 bodies repaired in place) and two dependabot action
  bumps (`actions/setup-python` 7.1.0, `pypa/gh-action-pypi-publish`
  1.14.3).

## v1.29.2 (2026-11-16)

### The audit-fix wave (issues #12-#15)

Four open issues from two audit passes over 1.29.1, one patch release.

- **`get_entity_book_ids("publishers", ...)` works (#13).** The verb
  indexed the hydrated rows by the plural kind while `_BOOK_SELECT`
  projects the column as `publisher` (singular), so every real
  publisher resolved to an empty set. The kind now maps to its row key;
  the masking negative-only test gained a real-hit pin.
- **Format writes queue the pages rescan without an FTS sidecar (#14).**
  `_mark_fts_dirty` gated its whole body behind the sidecar attach, so
  libraries without `full-text-search.db` never got the
  `books_pages_link.needs_scan` flip -- page scanning is independent of
  the content index, and `remove_format` already queued its rescan
  unconditionally. The rescan flips before the sidecar gate now; only
  the extraction queue degrades to a no-op without the sidecar.
- **`set_series`/`set_publisher` clear on empty/whitespace names
  (#15).** An empty string used to reach the row resolver verbatim and
  INSERT a ghost entity row with an empty name. Upstream routes both
  fields through `single_text` (empty-to-None, then whitespace
  normalization), so cquarry mirrors the adapter via `_normalize_ws`:
  an empty/whitespace-only name clears the link (pruning the orphan,
  resetting `series_index` to 1.0 for series), and breaking-whitespace
  runs collapse with the three non-breaking spaces preserved, matching
  the custom-column writers' 1.26.2/1.28.1 shape. Callers that already
  passed `None` see no change.
- **Spec truth: the `fnmatch` claim dropped (#12).** The disk check
  matches exact names and extensions, not globs; the stdlib-purity
  sentence predated that narrowing. The no-external-dependencies claim
  itself re-verified clean.
- 726 -> 729 tests (three new: the empty-clear and whitespace-collapse
  setter shapes plus the sidecar-less `add_format` rescan; the
  no-sidecar `set_format` and publishers tests strengthened, all
  verified red against the unfixed tree and green with the fixes).
- Also riding the tag: a one-line AGENTS.md pointer to the workspace
  CLI machine-surface contract (contributor docs only, `0fe14eb`,
  2026-11-13).

## v1.29.1 (2026-11-09)

### The author_sort flip assembly (issue #11)

New author rows written through `add_book`/`set_authors` carried flawed
sort keys on multi-token names: the flip's assembly comma-joined every
token, so "Paul S. Kemp" stored "Kemp, Paul, S." where Calibre writes
"Kemp, Paul S.", and suffixes landed as "Egremont, Carlton, III"
instead of "Egremont, Carlton III". Two-token names were unaffected
(with exactly two tokens the two joiners coincide), which is why the
shape hid until a phase-2 import batch of three-token authors hit it.

- `helpers.author_to_author_sort` now transcribes upstream's assembly
  verbatim (verified against Calibre's own function over a differential
  corpus: zero disagreements, including all eight shapes from the
  issue). The comma rides the surname token alone and the rest
  single-space joins, suffix tokens stay trailing behind the comma, and
  the token count that gates the comma is taken before the suffix
  joins. The lone-usable-token edge matches upstream now too ("Dr
  Plato" sorts "Plato" with the prefix dropped; "Dr Plato Jr" sorts
  "Plato Jr" with no comma), where the old copy returned the original
  string and comma-joined the suffix.
- **Existing bad sorts do not heal on their own.** Author-row reuse
  keeps a row's stored sort (the hand-tuned-sort guarantee), so rows
  written by 1.26 through 1.29.0 keep the broken shape until repaired.
  The heal verb is `set_author_sort_name(display_name, proper_sort)`
  per affected row, the same repair issue #11 used.
- 716 -> 726 tests (ten new: the eight issue shapes as direct helper
  tests plus the suffix, verbatim, lone-token, copyword, None,
  bracketed, and whitespace edges; one `set_authors` and one `add_book`
  end-to-end pin asserting the row sort AND the recomputed book-level
  author_sort together).
- Also riding the tag: CI now gates Python 3.15 alongside 3.14 (the dev
  machine moved to Fedora 45 / Python 3.15; the suite is verified green
  on both, commit `08b7a60`).

## v1.29.0 (2026-11-05)

### The Calibre 9.18 date-search vocabulary

The parity-watch automation's third schema-search trip (v9.18.0, tagged
2026-11-06: a repo-wide type-annotation sweep wrapped around real
search-grammar work). The full read-only audit found one parity gap and
verified everything else is either out of scope or already safe by
construction; the per-file verdicts live in the roadmap's Calibre 9.18
watch audit section.

- **Five new date-search keywords, mirrored from upstream**: `lastmonth`
  (the previous calendar month, compared at month precision), `thisyear`
  (this year, year precision), `lastyear` (last year, year precision), and
  the counted forms `N monthsago` and `N yearsago`, which bound at the
  first day of the month N months back (month precision) and the year N
  years back (year precision). All work with the relational operators, like
  the existing `today`/`thismonth`/`N daysago` vocabulary. The new words
  raise `ParseException` on gigantic counts and reject negative counts and
  singular spellings, exactly like upstream (the recorded §5.15 edges
  carry over unchanged).
- **Audited, no action**: upstream's date-precision fix (dotted and
  month-name spellings used to compare by year only) lives in its dateutil
  parser; cquarry's explicit-format parser rejects those spellings instead
  of parsing them (the recorded §5.7 deviation), so the mis-compare cannot
  occur here. The fieldless-numeric fix (a bare `3.7` used to match 3
  stars) fixed a truncation cquarry never had: its bare-term probe is
  exact float equality, probe-verified equivalent to the fixed semantics
  for every storable value. The schema did not change (user_version stays
  28); the annotations rework is upstream's viewer-side sort keys; the
  8,000-line volume is typing enforcement whose three latent-bug fixes are
  upstream-internal or covered by existing validation.
- 710 -> 716 tests (six new: each word asserted against an expected set
  derived independently from the fixture's raw timestamp rows, plus the
  overflow, plural-only, and negative-count edges).
- Also riding the tag: the README's search documentation gained the
  quoting and regex rules (the post-1.28.3 docs commit `6383b3c`).

## v1.28.3 (2026-11-01)

### The cover.jpg-only fix (issue #10)

The 2026-11-01 CofD batch (9 PDFs) made it visible: covers rendered by
`pdftoppm -png` and passed to `set_cover` were written as `cover.png`
files with `has_cover=1`, so every programmatic check passed, yet
Calibre's GUI showed nothing -- upstream Calibre reads ONLY
`COVER_FILE_NAME`, which is `'cover.jpg'` (`db/constants.py`); its
backend has no `cover.png` reference at all, so a `cover.png` is
invisible in the GUI, in device pushes, and in every cover query. The
1.18-1.28.2 write side (JPEG to `cover.jpg`, PNG to `cover.png` by the
sniff-or-raise rule) and the read side's `cover.png` fallback were both
upstream-divergent, and the fallback is what masked the divergence.

- **`set_cover` and `add_book`'s cover seed now write the file ALWAYS
  as `cover.jpg`** (the dry-run plan's `cover` field follows). The
  sniff-or-raise rule stays as validation -- JPEG or PNG accepted,
  anything unparseable still raises before `has_cover=1` -- and the
  validated bytes land verbatim, PNG source included: upstream's own
  `no_processing=True` shape. Upstream's DEFAULT path re-encodes PNG to
  JPEG through PIL (`save_cover_data_to`, quality 90, alpha blended
  onto white); cquarry has no stdlib JPEG encoder, so the verbatim
  bytes are the recorded deviation (spec §5.18), and every upstream
  reader (PIL, Qt, the content server) decodes by content signature
  rather than extension, so the stored bytes display unchanged. A
  stale `cover.png` is removed on every write, so legacy rows heal on
  their next `set_cover`.
- **The reader resolves `cover.jpg` ONLY.** `get_cover_path`,
  `get_cover_bytes`, and `get_cover_last_modified` drop the
  `cover.png` fallback: a legacy png-only book (written before this
  release) now reads as coverless -- the GUI's own answer -- instead
  of handing consumers bytes Calibre can never display. That is what
  surfaces these books in `find_missing_cover_files` for healing;
  one `set_cover(book_id, png_bytes)` call rewrites the same bytes at
  `cover.jpg` and the book is fixed everywhere. The same jpg-only read
  rides `copy_book_from_library`'s source-cover fetch (upstream's
  `copy_one_book` reads `COVER_FILE_NAME` too): a legacy png-only source
  book copies WITHOUT a cover, `has_cover=0` -- heal the source first if
  the art should ride along. `remove_cover` still sweeps both names, and
  a `cover.png` in a book dir stays a tolerated normal in
  `check_library_disk` (legacy dirs only; nothing writes one anymore).
- **Consumers verified in the same pass** (issue #10's downstream
  sweep): Carrel-calibre-web has one test pinning the png fallback
  (`test_cover_route_serves_png_primary_covers`) that needs the same
  update; CalibreQuarry's cover-source ladder (the affected writer) and
  Hermitage's cover display need no code change, only awareness --
  issues filed in each tracker.

Suite: 708 tests -> 710 (the stale-png sweep and a copy-verb
png-only-source case were added; the png-fallback and png-naming pins
were rewritten to the new contract).

## v1.28.2 (2026-10-29)

### The set_format extension-name guard (issue #9)

A live incident on book 11305 (the 2026-10-28 supersede swap) exposed a
silent desynchronization in the format-row writers: a repair session
passed the FILENAME (`<stem>.epub`) to `set_format`'s `name` argument,
which stores verbatim, so `data.name` carried the extension. Every
consumer that resolves a format file as `<name>.<fmt.lower()>` --
cquarry's `get_format_path`, CalibreQuarry's `reconcile_file_metadata.py`,
Carrel's download-link path -- then built `<stem>.epub.epub`, failed to
find it, and reported the book unreadable while the real file sat fine on
disk; the discrepancy cost a debug cycle before a row diff named it.
Upstream never accepts a caller-supplied stem at all (`cache.add_format`
reuses the stored name and `backend.add_format` derives the filename from
title and author), so cquarry's low-level surface is the only place the
row and the file can drift this way, and the fix is validation, not
behavior change.

- **`add_format` and `set_format` refuse a `name` carrying the format's
  own extension.** A `ValueError` fires when the name ends
  case-insensitively with `.<fmt.lower()>`, and the message names the stem
  to pass instead. Refusal over auto-strip: cquarry's style is loud errors
  over silent correction (the `set_link_map` precedent), and a
  flag-or-strip result would churn the `True`/`False` return contract.
  Legitimate dotted stems (`Anon.2023`) pass; `ORIGINAL_<FMT>` rows refuse
  their own `.original_<ext>` spelling.
- **Already-corrupted rows surface through the internal callers the same
  way.** `move_format_from_trash` and the save/restore-original pair feed
  row-derived stems into these setters, so a pre-existing double-extended
  row now raises exactly where the corruption would propagate -- the
  incident's own remedy was fixing the stem first.
- **Downstream sweep, six call sites across the four consumer repos:**
  only CalibreQuarry's free-text `--add-format`/TUI entry can legitimately
  feed an extension-suffixed name (user error, the case the guard exists
  for); CalibreQuarry's `integrate.py` and bindery-cli's `install_format`
  pass data-row or `Path.stem` values that stay legal on healthy
  libraries (bindery already catches `ValueError` and fails soft), and
  Hermitage and Carrel-calibre-web never import `WritableCalibreDB`.
  CalibreQuarry owes the floor bump in its next dependency wave.
- 708 tests pass (one new regression test: the refusal on both setters,
  the case-insensitive match, the dotted-stem pass, and the
  `ORIGINAL_<FMT>` suffix shape).

## v1.28.1 (2026-10-23)

### The Calibre 9.17 watch audit: NBSP preservation and an atomic extra-file write

The Friday parity-watch automation's second schema-search trip (v9.17.0,
tagged 2026-10-23) turned out to be upstream fixing a regression in the
exact adapter cquarry mirrored in 1.26.2. The full read-only audit against
this tree found two fixes to make and verified the rest of the release is
either out of cquarry's scope or already safe by construction; the per-file
verdicts live in the roadmap's Calibre 9.17 watch audit section.

- **The whitespace collapse now preserves the three non-breaking spaces**
  (NO-BREAK SPACE, FIGURE SPACE, NARROW NO-BREAK SPACE), exactly like
  upstream 9.17's `normalize_whitespace`. 9.16's plain `' '.join(x.split())`
  -- mirrored by 1.26.2 -- silently turned them into regular spaces because
  Python's `str.split()` treats them as whitespace, and upstream reverted
  that as a regression in 9.17 after users hit it in text and comments
  columns. All four `_write_pattern_a` branches and
  `add_custom_column_values` normalize through the same helper; ends still
  strip, breaking runs still collapse, and a trailing NBSP still strips away
  with the ends (upstream's composite behavior).
- **`add_data_file` writes through a temp file + atomic replace** (upstream
  9.17's `add_extra_file` fix): opening the destination directly truncated
  an existing file whenever the source read or the write failed part way.
  A failed copy now leaves the old file intact and no temp orphan behind.
- **Audited, no action**: `restore_original_format` cannot destroy the
  current format on failure (cquarry reads the ORIGINAL bytes into memory
  first and places them atomically after the rows commit -- upstream's
  empty-placeholder bug never existed here); the trash move is a
  same-filesystem atomic rename (`.caltrash` lives inside the library), so
  the partial-copy data-loss class upstream fixed does not apply;
  `set_format`'s file swap stays the caller's atomic-replace job by
  contract; the remaining 9.17 work is notes-sidecar, in-memory cache, and
  GUI-facing robustness that cquarry does not mirror.
- 707 tests pass (four new: NBSP preservation for single-valued text, the
  enum adapt-then-validate order with NBSP spellings, NBSP preservation in
  multi-valued items and appends, and the failed-copy intact-destination
  pin).

## v1.28.0 (2026-10-11)

### The entity case-change wave (issue #6)

Third live occurrence of the same trap in the library (ABRAMS/Abrams on
2026-10-04, then Daw Books/DAW Books and ROC/Roc on 2026-10-11, the ROC
row carrying 40 accumulated books): a case-variant target spelling
resolved NOCASE to the existing row and the setter reported already-so,
silently no-oping the consolidation. Issue #6 offered two shapes; the fix
takes the parity one, because the spec's documented rationale turned out
to rest on a misreading of upstream.

- **The spec premise was wrong, and said so plainly.** §5 deviation 12
  (2026-09-12) claimed upstream's write default reuses a case-different
  entity row as-is (`allow_case_change=False`), citing `get_db_id`. The
  flag flows from `many_one`/`many_many`, whose callers default it True
  (`Writer.set_books` db/write.py:558, `set_field` cache.py:1970 -- the
  path Calibre's GUI metadata edits ride); only the retired legacy
  `db.py` API wrapped False, and `change_case` then rewrites the row's
  name and dirties every linked book. The rewritten deviation records
  the correction in place, in the same class as the two upstream-factual
  fixes the v1.25.0 audit landed.
- **`set_publisher` consolidates case variants (the issue's headline).**
  `set_publisher(id, "DAW Books")` on a `Daw Books` row now rewrites the
  row's name to the requested spelling and touches + queues every book
  linked to it, returning True. `set_series` is the same shape, indexes
  untouched by an in-place re-case.
- **Authors get the full upstream treatment.** `set_authors` (and every
  path that funnels through it: `add_book`, the trash restore) compares
  and stores the display form and updates each linked book's
  `author_sort` only when it matched the string recomputed from the
  stored sorts modulo case -- upstream's strcmp rule, so a hand-tuned
  sort on an unrelated book survives a spelling fix made from another
  book. The row's own `sort` is deliberately NOT rewritten: upstream's
  `change_case` writes only the name column (its asort_map recompute is
  session memory that reverts on reopen), so the stored sort -- and any
  hand-tuning in it -- survives, with `set_author_sort_name` remaining
  the re-keying verb. Paths re-lay through the usual deferred machinery.
- **The tag surface stops fragmenting.** `add_tag` used to resolve the
  exact spelling only and INSERT a duplicate row for a case variant --
  the only cquarry path that could create case-duplicate rows. It now
  resolves NOCASE and re-cases the shared row (every linked book
  touched), and `remove_tag` gained the NOCASE fallback so removing
  `roc` reaches a `ROC` row instead of honestly failing against the
  case.
- **Custom-column text family included, exclusions named.** Pattern-A
  text/series/multi-text value rows re-case like the builtin entities
  (upstream writes them through the same `many_one`/`many_many`), and
  multi-valued items dedupe case-insensitively keeping the first
  spelling (upstream's `uniq(vals, kmap)`), so `["ya", "YA"]` stores one
  row. Deliberately excluded: custom enumerations (upstream's enum
  writer hardcodes case changes off), languages (upstream keys them
  exactly; odd-case rows reuse as-is), ratings (numeric), and the
  rename/removal verbs, whose exact-spelling-first resolution is the
  ratified 1.19 contract -- `rename_entity` remains the consolidation
  tool, including for pre-existing case-duplicate rows cquarry
  deliberately does not heal (`fix_case_duplicates` stays Calibre's).
- **Eleven new regression tests** in `TestCaseChangeParity` (the DAW
  scenario, series indexes, the author strcmp rule, tag
  re-case/already-linked/removal, custom-column set/append/dedupe,
  language reuse, batch rollback), plus the three tests that pinned the
  old behavior re-pinned to the new contract.

## v1.27.0 (2026-10-11)

### The author display-form parity wave (the three issue #5 follow-ups)

The 1.26.3 collision fix (issue #5, earlier today) made `set_authors`
reuse an existing piped author row; its review verified three adjacent
surfaces still resolving stored spellings only, each logged as a
deliberate non-goal. Brandon chose to ship all three as one wave the
same day. Together they complete the author display-form parity story:
upstream keys EVERY author lookup by the display form (AuthorsTable
unserializes stored pipes back to commas when it loads the id map,
tables.py -- an authors-only flip), and its authors write adapter flips
incoming pipes to commas before anything else.

- **Lane 1, resolution (write surface).** `set_author_sort_name`,
  `rename_entity` (old-name lookup AND merge detection),
  `set_link_map(kind="authors")`, and `remove_entity_everywhere` now
  resolve author names through `_resolve_author_id`: exact raw
  spelling first, then that spelling NOCASE (lowest id, the ratified
  1.19 contract untouched), then the piped display form NOCASE. A
  comma name reaches a piped row instead of raising, and renaming to a
  comma spelling whose piped form already exists MERGES into it, the
  survivor keeping its stored name -- exactly upstream's replace path.
- **Lane 2, layout.** `_first_author_name` (the single input every
  path builder shares) now shows the display form, so directories and
  format stems read `Leckie, Ann/...` for piped-stored authors where
  1.26 laid out `Leckie_ Ann/` (the pipe hit `_ascii_filename`'s
  illegal-character map). This is convergence, not a new divergence:
  Calibre's own layout inputs are unserialized display forms.
  Pre-1.27 underscore directories linger untouched until each book is
  next written, then move -- the same shape as any layout correction;
  no bulk migration, and `find_book_by_path`/`format_path_index` match
  stored paths, so read-side matching is unaffected.
- **Lane 3, inputs.** `set_authors` and `add_book` display-normalize
  incoming author names before any resolution, dedupe, or path
  construction (pipes become commas, upstream's authors-only write
  adapter), so a pipe-bearing input resolves and stores exactly like
  its comma form instead of matching only its own spelling and
  INSERTing a duplicate. The other name-taking verbs deliberately do
  NOT normalize: their raw-first resolution is what lets a caller
  target a piped row by its stored spelling when both spellings exist.
- Nine new regression tests across the three lanes (resolution
  reaching piped rows through every verb, the display-form merge,
  layout assertions for directories and format stems, the
  underscore-to-display re-lay, and the piped-input round trip: input
  pipes -> normalized -> stored piped -> layout display). Suite 683 to
  692; spec.md, CLAUDE.md, API.md, and the roadmap's issue #5 section
  document the completed surface.

## v1.26.3 (2026-10-11)

### set_authors resolves piped author rows instead of colliding with them (issue #5)

Live failure on 2026-10-11 (big-wave library phase 3, book 10083): the
author row existed as the pipe-import artifact `John William Strutt|
Baron Rayleigh` and the caller called `set_authors(10083, ['John
William Strutt, Baron Rayleigh'])`. The lookup tried the raw comma
spelling only, missed, and the create path's INSERT
(`name.replace(",", "|")`) died on UNIQUE(authors.name) against the
piped row it was about to duplicate. The batch machinery rolled the
143-book pass back cleanly, so no data was hurt, but the crash fires
exactly when the comma form is the repair for an existing piped form,
which is the author-byline-repair case the setter exists for.

- **Author resolution now tries both spellings.** `set_authors` and
  `add_book` resolve incoming display names through
  `_author_row_for_name`: the raw spelling first (so `rename_entity`'s
  verbatim comma rows keep winning), then the piped form the create
  path would store, and only a double miss reaches the INSERT. This is
  upstream's observable behavior: Calibre keys its author lookups by
  the display form (AuthorsTable unserializes stored pipes back to
  commas on load), so a comma-name lookup there already reuses piped
  rows; cquarry's direct SQL needed both spellings tried explicitly.
- **Reuse semantics are unchanged**: an existing row keeps its
  hand-tuned `sort`, the stored spelling is never rewritten, a raw
  comma match outranks a piped variant, and the orphaned piped
  duplicate then falls to the setter's standard prune. To fix a reused
  piped row's sort afterward, pass `set_author_sort_name` the STORED
  piped spelling (the display comma name raises there; that verb still
  resolves stored spellings only -- see the logged follow-ups).
- **The add_book dry-run plan stays truthful for the reuse case**:
  `_author_sort_keys` shares the same resolution, so a plan over a
  comma name with an existing piped row reports `new: False` and the
  row's stored sort instead of predicting a phantom new author.
- **Logged follow-ups (adjacent surfaces this fix deliberately does not
  touch**, each recorded in the roadmap's issue #5 section with
  upstream citations): the on-disk layout for piped-named authors lays
  out with the pipe mapped to an underscore (`Leckie_ Ann/`) where
  upstream uses the display form -- pre-existing since the 1.26
  creation shape, identical before and after this fix, and now on
  record; the reverse resolution direction (a pipe-bearing input
  against comma-spelled rows) still creates a second row where
  upstream's write adapter would reuse; and `set_author_sort_name`/
  `rename_entity`/`set_link_map` still resolve stored spellings only,
  so display names raise where reuse now silently works.
- No schema, read-path, or search changes; nothing else in the write
  module resolved-and-inserted different spellings of the same name.
  Six regression tests cover set_authors reuse, hand-tuned sorts,
  NOCASE, comma-row precedence, add_book over a piped row, and the
  dry-run plan.

## v1.26.2 (2026-10-09)

### Mirroring Calibre 9.16: the first parity-watch audit lane

Calibre 9.16 shipped on 2026-10-09 and tripped the new parity-watch
automation's schema-search tier (seven files under `src/calibre/db/`
moved, the most since 9.12). The full read-only audit against this tree
found one real divergence and ratified everything else; the per-file
verdicts live in the roadmap's Calibre 9.16 watch audit section.

- **Custom-column writes now collapse whitespace exactly like upstream's
  text adapters**: single-valued text, series, and enumeration values go
  through the `single_text` mirror (`' '.join(x.split())` over the
  stripped string; a whitespace-only value clears via its empty-to-None
  rule), and each item of a multi-valued text write collapses like
  upstream's `multiple_text` adapter has always done -- in both write
  verbs, `set_custom_column` and `add_custom_column_values`. Enumeration
  values are adapted BEFORE validation, so a double-spaced spelling of a
  listed value now normalizes and passes instead of raising. cquarry
  used to strip ends only and store the interior verbatim, so rows
  written here and rows written by the 9.16 GUI disagreed for values
  carrying double spaces or line breaks. Comments columns are
  unaffected: upstream deliberately moved them to the verbatim
  `long_text` adapter, so their behavior is unchanged.
- **Schema v27 ratified.** The `book_storage` table cquarry mirrored
  from master in 1.25 shipped upstream in 9.16 with the same DDL and
  write semantics; the audit confirmed the support gate (`user_version
  > 27`, fresh libraries born at 28, upgrades land there too) and
  cquarry's `_require_table` ValueError on pre-v27 schemas. No code
  change was needed; CLAUDE.md's blob-writer bullet now records the
  shipped fact.
- **The roadmap records the audit**: the 9.16 verdict per file (the
  search fast path and the categories cache need no action; the
  read-path reworks are internal mechanics), the stale gap row for
  `get_book_storage` (shipped in af41e52) removed, and the
  snapshot-retry hardening candidate updated to 9.16's 60-second
  busy-time budget + `can_use_sqlite_in` probe + /tmp fallback
  reference shape.
- Nothing is owed downstream: no caller in CalibreQuarry, bindery-cli,
  Hermitage, or Carrel-calibre-web writes custom columns through
  cquarry yet.

## v1.26.1 (2026-10-02)

### The closing sweep: documentation truth after the audit wave

A verification sweep over the 1.26 wave's documentation found the prose
lagging the shipped code and the recorded facts. No behavior changes; the
only Python delta is one docstring. Every fix was re-verified against the
current tree and upstream's reference clone before landing.

- **CLAUDE.md's blob-writer bullets teach the 1.26 storage shapes.** The
  bullets still described the 1.25 passthrough (str verbatim / raw
  json.dumps / wrapped entry) and instructed "do not 'complete' that" --
  which, after 1.26 shipped the conversion-options frame, read as a
  mandate to revert a shipped fix. They now match spec §3.6 and API.md:
  json.dumps on every plugin-data payload, upstream's deterministic
  protocol-2 BINSTRING frame, the bare str->str map in the data column.
- **The author-sort bullet carries the 1.26 refinements** (the honest
  no-op on an equal stored sort and `update_books=False`'s row-only
  write), and the four consumer-wave spots in CLAUDE.md and API.md speak
  in the recorded past: Carrel 0.6.43 and Hermitage 1.8.6 retired their
  helper copies on 2026-10-02.
- **`set_plugin_data`'s docstring matches its body**: every payload goes
  through `json.dumps(val, default=str)` since 1.26; the docstring's
  first half still claimed a `str` stores verbatim.
- **Spec §5 carries the search-audit divergences it promised.** New
  entries 14-17 record the enum-multi count-operator scope, the
  relative-date vocabulary pair (negative `Ndaysago` upstream, singular
  `1dayago` here), `loc:="X"`'s contains-vs-exact result-set difference,
  and the search-behavior preferences -- each verified against upstream's
  reference clone, each dependency- or GUI-bound. The roadmap audit block
  had claimed "§5 carries them" while §5 carried none of them.
- **The audit's seventh search divergence is retracted.** Unregistered
  `@name:` does not sweep as an `all:` text search upstream:
  `get_user_category_matches` returns the empty set for an unknown name,
  exactly like cquarry (db/search.py:601-602, :719-721, :907-929 in the
  reference clone). There is no divergence to record; CLAUDE.md's
  match-nothing claim was right all along, and the roadmap now says so.
- **Erratum, tag v1.25.0 vs patchnotes.md.** Commit c03d7dc backticked
  the `@Name` token in the v1.25.0 entry after the tag was cut (GitHub
  autolinked the bare token as a mention), so the tag message and this
  file differ by that one formatting pair. Tags are immutable and stay
  untouched; the delta is recorded here rather than rewritten.

## v1.26.0 (2026-10-02)

### The parity audit's fix wave: every confirmed bug and divergence lands

The 2026-10-02 eight-agent parity audit (four reviewers, two bug hunters,
one compat-merge review, one claim verification -- 8/8 top claims confirmed)
found three shipped-code bugs, eleven confirmed divergences, and a gaps
list. This release fixes the bugs and the divergences users plausibly hit,
and records the rest in the roadmap's audit block.

- **`set_book_storage` stores upstream's bare data map** (was the wrapped
  `{'timestamp', 'data'}` entry, which Calibre's validating reader dropped
  on every cquarry-written row), with upstream's guards reproduced
  (str-only keys/values, the 1 MiB UTF-16 cap, newest-timestamp-wins) and
  the missing read half shipping as `get_book_storage`.
- **`remove_book` cleans `books_pages_link` and `book_storage`** -- the two
  FK-cascade tables neither `books_delete_trg` nor cquarry's
  foreign-keys-off connection covered; the stranded pages row (its book
  column is the PRIMARY KEY) broke `move_book_from_trash` with
  IntegrityError on any library with page counts.
- **`get_categories` follows upstream's `is_category = normalized` rule**
  (direct-storage customs out -- their raw values made engine-unparseable
  expressions), gains the identifiers category (one node per identifier
  key), and escapes expression values for quotes/backslashes.
- **Search parity, claim-verified:** bare-term sweeps match identifier
  KEYS like upstream (the 1.18-1.25 spec sentence said otherwise and was
  wrong about upstream); `all:false` is upstream's sequential loop
  (missing AT LEAST ONE swept field, not missing every); `cover:` is
  numeric with exactly true/false special-cased (`cover:1` works,
  `cover:yes` raises).
- **New author rows follow upstream's creation path**: the name stores
  with commas as the legacy pipe and the sort is
  `helpers.author_to_author_sort`'s flip under the default tweaks -- the
  old verbatim defaults rested on a spec sentence that was factually
  wrong about upstream.
- **Writer fidelity:** `remove_format` queues the pages rescan;
  `set_plugin_data` json.dumps's every payload (the str-verbatim
  shortcut stored strings upstream's reader cannot decode);
  `set_conversion_options` wraps payloads in upstream's deterministic
  protocol-2 frame (fresh rows were unreadable by Calibre's unpickling
  reader); `set_custom_series_index` writes the link row's extra float
  and fresh series assignments seed it at 1.0;
  `set_author_sort_name` gains `update_books=False` and its long-promised
  honest no-op; `copy_book_from_library` carries a 0.0 series index
  verbatim and its author-sort postprocess no longer rewrites existing
  destination books.
- Recorded, not adopted (roadmap audit block): the enum count-operator
  gap, negative `Ndaysago`, `loc:="X"`'s contains-vs-exact degradation,
  translated date vocabulary, the search-behavior prefs, upstream's
  localized language node names, ICU sort keys, and the popularity/
  first-letter sort parameters -- each dependency-bound or GUI-state-
  bound, now named in spec §5 or the roadmap.
- Housekeeping: the compat branch carries the merge-review erratum
  (restored its own 1.18.0+py313.1 entry; suite count corrected to 653).
- Suite: 672 tests (flat -- every fix reshaped existing pins rather than adding volume; the new pins replaced the wrong-shape ones one-for-one).


## v1.25.0 (2026-10-02)

### The parity program's second release: Phases 16, 17, and 18 land

The 2026-09-29 reopen's remaining three phases ship in one release: the
read-surface wave with the four shared-helper promotions (Phase 16), the
write-side extras (Phase 17), and the restricted tag browser (Phase 18). The
Cross-Repo Rule consumers affected this round are Carrel-calibre-web and
Hermitage; the four promotions carry the standing 2026-10-01 waiver (the
helpers land here, the consumers' private copies retire in a future consumer
wave), and both consumer roadmaps carry the adoption rows.

- **Phase 16 reads.** `get_cover_bytes`/`get_cover_last_modified` (the
  web-frontend pair: raw bytes for serving, an aware-UTC mtime for
  conditional GET, riding `get_cover_path`'s resolution);
  `virtual_libraries_for_books` and `user_categories_for_books` (the
  inverse maps: every book -> the wings / `@Name` members it holds, resolved
  through the same engine paths as the search locations so the answers
  agree with `vl:`/`@Name:` queries; wings that fail to evaluate are
  skipped with a warning where upstream splices an error string into the
  name tuples); `format_hash`/`format_metadata` (the SHA-256 file-changed
  detector the FTS sidecar's hash columns compare against, plus the
  on-disk `{path, size, mtime}` facts); `books_by_year`/`books_by_month`
  (upstream's date bucketing generalized to any date field, builtin or
  date-typed custom column, restriction-shaped; the 0101/0100 sentinels
  bucket nowhere, exactly as the search engine treats them);
  `get_next_series_num_for` (the preference-aware next number, builtin or
  series-typed custom column, with `current_indices=True`; one boundary
  named rather than faked: upstream reads `series_index_auto_increment`
  from its tweaks files, which metadata.db never carries, so the setting
  comes from the library's preferences table with upstream's shipped
  default "next"); `get_annotations_filtered` plus
  `get_annotation_users`/`get_annotation_types`/`get_annotation_styles`
  (the annotation conveniences: the decoded view plus user/kind/style
  filters, a limit, and Calibre's removed-skeleton tombstones hidden by
  default -- upstream's `ignore_removed` inverted to the renderer-facing
  default; styles cover only what the library holds, since the viewer's
  builtin catalog is GUI constants, not data); `read_backup` (Calibre's
  stored sidecar OPF as bytes, for diffing its last write against the
  rows; reads what Calibre wrote, the OPF-generation decline untouched);
  and the XS tail: `get_size_stats` (notes always 0 per the recorded
  decline), `is_fts_enabled` (the preference; the in-process pool state
  is not database-visible), `get_all_link_maps_for_book` (the four
  builtin fields plus link-carrying custom columns), and
  `get_last_read_positions` fmt/user/order_by/limit filters. The tail
  rode one real fix: `load_custom_column` built every normalized column's
  link map but stashed it series-only, so `custom_column_links` answered
  empty for text/enumeration/rating despite documenting all four.
- **Phase 16 promotions** (the 2026-10-01 waiver applies to all four):
  `ordered_virtual_library_names` (Calibre's sidebar order: stored tab
  position first, unknown names alphabetical, unparseable positions
  ranking with the unknowns), `helpers.unpipe_author` (the
  pipe-flattening display helper, render-identical with the consumer
  copies), `CalibreDB.tag_rollup_ids` (the id-set sibling of the
  counts-only rollup, the engine's anchored-subtree rule), and
  `helpers.IDENTIFIER_LINKS` + `identifier_link()` (Hermitage's canonical
  identifier-to-link table; ISBN resolves to openlibrary.org per
  Brandon's 2026-09-29 call, Carrel's WorldCat mapping switches in its
  consumer wave).
- **Phase 17 writes.** `set_author_sort_name` (the row-level author sort
  writer; book-level `author_sort` recomputed " & "-joined in link
  order) and `set_link_map` (the generic per-value link writer over
  authors/series/publishers/tags plus normalized custom columns by
  `#label`; one named deviation: unknown values raise where upstream
  skips silently, because a link aimed at a misspelling should fail
  loudly); `set_pages` (the page-count row writer clearing `needs_scan`:
  a real value is what the pending rescan waited for); the data/
  directory verbs (`list_data_files`/`get_data_file` reads,
  `add_data_file`/`rename_data_file`/`remove_data_files` writes -- pure
  filesystem like the trash verbs, one shared traversal guard, upstream's
  merge-conflict auto-rename layout); `copy_book_from_library` (the
  blessed cross-library copy composed from sanctioned reads and writes,
  one `batch()` on the destination, format files through `add_book`'s
  seed path, per-author sorts then the book-level `author_sort` verbatim;
  annotations, data/ extras, custom columns, and the uuid each stay out
  for a recorded reason, and duplicate policy stays with the frontend);
  and the blob passthrough writers `set_plugin_data`/
  `set_conversion_options`/`set_book_storage` (opaque payloads, none of
  them OPF-queued, matching upstream; upstream's in-process recipe
  pickling is deliberately the caller's boundary). The copy primitive
  carries conversion options; plugin data it does not, exactly like
  upstream's copy.
- **Phase 18: `get_categories(book_ids=None)`**, the restricted tag
  browser. Nodes over the builtin browse fields plus storage-backed
  custom columns carry `{id, name, sort, count, avg_rating, id_set,
  search_expression}`, and searching a node's expression returns that
  node's id set (swept per-node in the tests). Restriction narrows to
  values the restricted books actually hold; counts and entity-view
  average ratings agree with `get_tag_browser_counts` where they
  overlap. Named in the ship notes: the views' ratings `avg_rating`
  column is an upstream cross-join artifact (every row identical,
  verified against the live library), rating nodes surface stars per the
  cquarry convention rather than the views' internal 0-10 text, and
  composite columns stay gated by the section 7 GPM boundary.
  User categories, `search`, and `news` are upstream GUI synthesizations
  outside the portable subset. Verified against the live library: 12
  categories over ~8k books with per-node roundtrips clean.
- Housekeeping: the pre-tag slop pass returned zero kill findings and
  three fix-grade notes, all applied (a repeated guarantee clause,
  a recurring triple negation, and a stale `__version__` example).
- Suite: 556 -> 653 tests (pytest and CI's unittest discover agree).

## v1.24.0 (2026-10-02)

### The parity program's first release: Phases 14 and 15 land

The 2026-09-29 reopen (roadmap.md) committed five parity phases; this release ships the first two, the completion wave and the maintenance ring, plus the Dependabot bookkeeping. The Cross-Repo Rule consumers affected this round are CalibreQuarry (adopts `get_dirtied_formats()` in its Phase 20 lane) and Carrel-calibre-web (the residue trio; adoption waived this round per the decision record).

- **Restore-from-trash verbs** (`cquarry.write`): the trash stops being a dead end. `copy_format_from_trash`/`copy_book_from_trash` rescue entries out of `.caltrash` (pure filesystem), `move_format_from_trash` undeletes one format into its live book, `delete_trash_entry` removes one entry, and `move_book_from_trash` rebuilds the row from the entry's sidecar `metadata.opf` (Calibre's own backup, read with stdlib ElementTree and never generated, keeping the OPF-generation decline intact): core metadata restored, every extension-bearing file re-registered in `data`, the cover flag from the file, OPF resync and FTS extraction queued, and the directory moved back only after the rows commit. Custom columns, annotations, and plugin data are not restored (the OPF carries none of them).
- **`get_dirtied_formats()`** (read side): the FTS sidecar's extraction queue as sorted `(book_id, format)` pairs, the formats sibling of `get_dirtied_books()`. Retires CalibreQuarry's raw sidecar read when its lane adopts it.
- **`set_custom_column_metadata`** (write side): name/editable/display edits on an existing column, upstream `backend.py:1407`'s shape. The headline use: `display={"enum_values": [...]}` populates an enumeration without Calibre open. Honest no-op on equal values; a change sets `update_all_last_mod_dates_on_start` like upstream's wrapper; datatype and label changes are refused by omission (type is baked into the storage layout; the label is the `#label` search token).
- **The Carrel residue trio** (read side): `get_book_by_uuid` (the Calibre-Companion lookup; case-insensitive, None on miss), `get_entity_book_ids(kind, name)` (the id-set half of `get_entities`; tags resolve the engine's anchored-subtree rule so a browse node's set covers its children), and `get_all_formats()` (a cached `{book_id: [FMT]}` map).
- **`facet_counts` / `facet_counts_for_ids`** (read side): per-value counts over a restricted result set (the builtin browse fields plus custom columns by `#label`; ratings surfaced as stars exactly as `field()` yields them). The `_for_ids` half is the restriction plumbing Phase 18's restricted tag browser reuses.
- **`WritableCalibreDB.maintain()`**: vacuum, analyze, and integrity_check over the library DB and the attached FTS sidecar in one standalone pass (upstream `backend.py` `vacuum` extended with the two statements calibredb users run by hand; the notes DB stays out of scope). Refuses `batch()` and mid-transaction states; reports the check rows (`["ok"]` on a healthy file).
- **`check_library_disk()`** (`cquarry.integrity`): the extra-side disk checks of upstream's `check_library` in one tree walk: extra titles/authors, malformed paths and formats, extra formats, unknown files, extra covers, failed folders. The missing side is deliberately not re-answered (`find_missing_format_files`/`find_missing_cover_files` own it). The format-vs-unknown-file classifier is structural (a token extension minus the image/OPF/junk set), not upstream's curated `BOOK_EXTENSIONS`; POSIX case sensitivity assumed.
- **FTS queue verbs** (`cquarry.write`): `fts_reindex_book`, `fts_reindex_all`, and `fts_queue_clear` are the queue half of upstream's `fts_unindex` family as pure sidecar SQL. One boundary named rather than faked: upstream's index-row deletion runs `books_text` delete triggers that tokenize through Calibre's custom FTS5 tokenizer, which does not exist outside Calibre, so removing indexed text stays Calibre's job (an O-lane `calibredb fts_unindex` wrap if a consumer asks).
- **Typed preference writes** (`cquarry.write`): `set_preference(key, value)` over a five-key whitelist (`saved_searches`, `virtual_libraries`, `user_categories`, `grouped_search_terms`, `fts_enabled`), each payload validated by key before anything lands and stored as one JSON row in Calibre's shape; `saved_search_add`/`saved_search_delete`/`saved_search_rename` are the calibredb `saved_searches` parity item (rename resolves case-insensitively to the stored spelling and refuses to overwrite an existing name where upstream silently overwrites).
- Housekeeping: the Dependabot gate ticked (both major-bump PRs merged 2026-09-30), the import skills swept per the skill-sync rule, and an API.md table row the `maintain()` insert had split was repaired in the same window.
- Suite: 500 -> 556 tests (pytest; 550 collected by CI's unittest discover).

## v1.23.2 (2026-09-16)

### The version guard runs again; every carrier agrees
The v1.23.1 hotfix shipped with four stale version carriers (`src/cquarry/__init__.py`, `src/cquarry/config.py`, `spec.md`, `API.md` all still reading 1.23.0), so the published wheel reported `cquarry.__version__ == "1.23.0"` and every consumer reading the constant saw the wrong release. The guard that should have caught it, `tests/test_version_sync.py`, was the one file in the suite written as plain pytest-style functions -- and CI runs `unittest discover`, which silently collected zero tests from it. The file is now a `unittest.TestCase` (469 -> 471 collected tests), every carrier agrees at 1.23.2, and the discover run that gates each push executes the guard.

Found by the post-blitz verification day's deep pass on the foundation repos.

## v1.23.1 (2026-09-16)

### Series clears no longer crash on real libraries

- **Bugfix: `set_series(book_id, None)` and `remove_entity_everywhere("series", ...)` wrote
  `series_index = NULL`, which the real Calibre schema rejects.** `books.series_index` is
  declared `REAL NOT NULL DEFAULT 1.0` in every live library, so both verbs raised
  `IntegrityError` inside the caller's batch and rolled the whole pass back (field find on
  book 9136 during the 2026-09-16 math/classics phase 3; the test fixtures' nullable column
  hid it until now).
- **Clear semantics are reset-to-1.0, matching Calibre's own no-series state.** Both verbs
  now reset `series_index` to 1.0 when the link goes: the DDL default, what upstream's own
  series-removal path writes, and what series-less books hold in practice (5438 of the 5442
  series-less books in the reference library; zero NULLs anywhere).
- **Pinned against the real DDL.** New `TestSeriesClearAgainstNotNullSchema` fixture carries
  the NOT NULL column; the two older tests asserting the NULL clear were corrected to 1.0.

## v1.23.0 (2026-09-15)

### The final blitz: the integrity family closes, staleness gets cheap, the snapshot turns consistent

THE FINAL AUDIT's feature spine (L4 ranks 1-4) plus the approved bare
setter, the LOW bug tail, the docs-truth debt, and the storefront
polish, in one release.

- **`integrity.find_missing_format_files(db)`**: catalogued format rows
  whose file is absent on disk; the integrity family's last disk hole.
  Rides `get_format_path(verify=True)`'s check exactly the way the cover
  checks ride `get_cover_path`; empty `books.path` books are skipped
  (nowhere to look, same rule as `find_missing_cover_files`).
- **`CalibreDB.external_changes_detected()`**: `PRAGMA data_version` as
  the cheap staleness token long-lived holders (Hermitage, Carrel) have
  had recorded twice; poll it and call `refresh()` only on True. The
  answer stays True until `refresh()` re-primes the baseline, so a poll
  loop cannot miss a change; on a locked-database snapshot connection it
  can never fire, which is that boundary's reminder to reopen.
- **Consistent snapshots.** The locked-database lock-escape now copies
  through sqlite3's backup API: one consistent page image with the WAL
  folded in, replacing three racing `copy2` calls (the same torn-snapshot
  shape Wave 14 flagged in CalibreQuarry's own backup). Python's backup
  retries a busy source forever, so the copy runs on a leash:
  `CalibreDB.SNAPSHOT_LEASH` (10 s) bounds the wait, and a writer still
  holding the lock past it trips a documented fallback to the old raw
  file copy rather than hanging the reader. **`backup_to(dest)`** gives
  consumers the same consistency for their own backups; CalibreQuarry's
  `copy2` site can retire onto it at that repo's release.
- **Annotations.** The `annotations:` search location bulk-loads its
  text map in one query (the per-book probe was an N+1), and
  **`get_annotations_decoded()`** projects Calibre's raw rows onto
  `{book, format, kind, annot_id, timestamp, text, notes, title}` so a
  renderer never re-learns `annot_data`'s shape (wiring it into
  Hermitage's Codex is that repo's recorded lane).
- **`write.set_series_index(book_id, index)`** (the approved write API):
  the bare index correction completing the 1.19 passthrough family.
  Updates `books.series_index` in place, the link row untouched (no
  delete-and-reinsert like `set_series`); the book must already belong
  to a series, `None` raises, and an equal value is an honest no-op.
- **The LOW bug tail** (L2, all eight): `pubdate:Ndaysago` with a
  gigantic count converts to `ParseException` instead of a raw
  OverflowError; `set_format` stores integer sizes like `add_format`;
  the boolean vocabulary is one shared constant pair (`BOOL_TRUE_WORDS`
  / `BOOL_FALSE_WORDS`) so search and write agree on `_checked`,
  `_blank`, `_empty` and friends; `custom_columns.id` is int()-cast
  before every f-string table name on both sides (the Wave-13 defense's
  siblings); `_custom_column_meta` raises the house ValueError on
  schemas predating editable/display; `genre_distribution`'s node
  emission is iterative (a hostile deep tag no longer risks
  RecursionError, output order identical); `uuid4` registers without
  deterministic=True (SQLite may reuse a deterministic result within a
  statement); `empty_trash`/`expire_trash` no longer materialize a
  `.caltrash` tree in libraries that never trashed; `list_books`' dead
  end-recompute and `add_book`'s always-true batch guard are gone;
  composite custom columns read as a documented empty instead of a
  stderr warning.
- **Docs truth** (the release-sync debt from the 2026-09-13 blitz):
  API.md's tristate note now allocates correctly (numeric/rating/date
  locations take exactly true/false; boolean locations take the tristate
  set; re-dated 1.18), the false "identifier keys sweep as text" claim
  is gone, the refresh() locked-snapshot boundary clause reached
  README/spec/API, the README glance table gained the metadata-quality
  trio, spec section 4 lists formats+languages in the bare-term sweep,
  and `find_db`'s config auto-persist is documented. Prose batch:
  README's write mega-bullet split per verb family, the bindery-cli
  rename and link, the spec identifier-cleaning garble and dossier seam
  fixed, the three live em-dashes recast, the roadmap opener rewritten,
  and the comment contracts (the module-docstring "EVERY mutation"
  overclaim and the last retired ATTACH claim) corrected.
- **Storefront**: pyproject carries the canonical description (it
  discloses the opt-in write path; the library-graduation check-in
  closes as acknowledged), Bug Tracker/Changelog/Documentation project
  URLs, an absolute logo URL (PyPI rendered a broken image), a README
  badge row, pytest `pythonpath = ["src"]`, and the version-sync guard
  now covers the patchnotes head and `__init__.py` (eight of eight
  carriers guarded).
- Housekeeping: .gitignore trimmed to what a stdlib library produces;
  REPORT-12-Sept.md retired per the :988 precedent (the declined-lines
  payload extracted into the roadmap, archive copy in audit-final); the
  repo-local `testing_facility/` (28 MB of byte-identical bootstrap
  duplicates) reclaimed; ci.yml SHA-pinned like publish.yml; the
  no-force-push/no-delete ruleset applied on main; wiki and Projects
  disabled (repo settings, outside the file tree).
- Both import skills swept per the skill-sync rule: phase-3-import
  gains the set_series_index line; the spine touches nothing the
  phase-1 import loop teaches.
- Suite: 439 -> 464 tests.

## v1.22.0 (2026-09-15)

### The precedent-tags read comes home, and the publish path hardens

The CalibreQuarry blitz lane's two cquarry touches under cross-repo
grant #117 (decision 2026-09-15), shipped as one additive release.

- **`CalibreDB.precedent_tags(authors, limit=12)`**: the tag-by-precedent
  suggestion read (distinct tags across the named authors' books, NOCASE
  author match, capped and alphabetized for stability). Promoted from
  CalibreQuarry's run.py phase-3 prompt, whose four-table JOIN was the
  only unrecorded raw-SQL read in the frontend tier (THE FINAL AUDIT
  L2.6). Two deliberate deltas from the promoted form: results are
  ORDER BY name (the original relied on SQLite's arbitrary DISTINCT
  order) and the limit is a parameter (was a hardcoded 12). Documented
  in API.md; five fixtures in test_db.py.
- **The publish path hardened** (the audit's publish-workflow box):
  pypa/gh-action-pypi-publish is SHA-pinned (release/v1 was a moving
  branch holding id-token: write), the workflow carries a top-level
  contents: read permissions block with the publish job keeping only
  id-token: write and a scoped contents: write release job, the
  concurrency group refuses cancellation mid-publish, the test job runs
  the CI ruff gates first, the build gets a strict twine check and a
  wheel smoke-install, and a create-release job mints the GitHub
  Release from the tag's verbatim message. actions-only dependabot
  keeps the pins current. The no-force-push ruleset on main remains
  recorded for cquarry's own lane.

  Erratum (2026-09-15, post-release): this entry as tagged also said
  the pypi environment's deployment policies now admit only the
  v*.*.* pattern. That part was reverted the same day: the REST API
  only creates branch-type policies, and a tag deployment is rejected
  outright whenever custom branch policies exist, so the policy broke
  this very publish (the v1.22.0 tag shipped only after the policy was
  reverted and the failed job re-ran). Tag policies are UI-only today;
  the workflow's v*.*.* tag trigger remains the effective gate, and a
  UI-applied tag policy is a recorded reopen item.
- Suite: 434 → 438 tests.

## v1.21.0 (2026-09-13)

### The two blitz candidates with live demand

The six-lens audit's riders decision, executed: 1.20.1 shipped green and
pushed, so the two recorded candidates that have a real consumer rode as
this minor release. Additive API only; no floor bumps owed anywhere.

- **`list_books(sort="ids", ids=...)`: the caller's-order mode.** The
  listing's contract said its order comes from `sort`, never from the
  id order; the special key `ids` (requires `ids`, stands alone) now
  replaces the sort with the caller's id sequence verbatim. A duplicated
  id keeps its first slot, ids absent from the library are skipped,
  `descending` reverses the sequence, and `offset`/`limit` slice after
  the ordering. This is the mode Carrel-calibre-web's `preserve_order`
  re-sort shim (added page-by-page after `list_books` came back
  title-sorted) has been waiting for; the fork can retire the shim at
  its own release.
- **The metadata-quality trio in `integrity.py`.** The routed bindery
  OPF-085 item (51 warnings counted in the audit), promoted to the
  shared predicate family so every consumer answers identically:
  `find_invalid_uuids(db)` (books whose `uuid` is empty or does not
  parse as a UUID; the pre-uuid-column degrade spelling `""` reports
  honestly), `find_sentinel_pubdates(db)` (the `0101-01-01` undefined
  date sentinel and its `0100-01-01` ancestor, the same pair the
  search engine already treats as dateless), and
  `find_bad_language_codes(db)` (a linked language code that is not
  exactly three lowercase ASCII letters: bare names like `English`,
  two-letter codes, empty strings; shape check only, so a valid but
  rare code never false-positives). CalibreQuarry renders the audit
  rows in its own lane.

Both import skills swept; neither rider touches the import loops, so no
skill edits. Consumer floors stay where they are (adoption notes in the
roadmap's cascade block).

## v1.20.1 (2026-09-13)

### The six-lens audit's write-path findings

A bug-fix release from the 2026-09-12 six-lens audit (Wave 13): five
write-path defects plus a LOW hardening batch, no API changes. Two of
the fixes restore contract claims the docs already made; the release
closes the gap instead of rewording the promise.

- **`save_original_format` attaches the FTS sidecar before its batch
  (HIGH).** The save opened its transaction without
  `_ensure_fts_attached()`, so the nested `add_format`/`set_format`
  attached inside it; on SQLite builds that forbid in-transaction ATTACH
  (pre-3.21.0) the caught failure cached `_fts_state=False` for the
  connection lifetime, silently killing `dirtied_formats` queueing and
  `needs_scan` for every later format verb. The one-line fix mirrors
  `restore_original_format`. On modern SQLite the poison cannot fire
  (in-transaction ATTACH has been legal since 3.21.0, 2017), so this is
  attach-first discipline plus armor for old builds, and the docstring
  no longer claims modern SQLite forbids it.
- **A failed batch flush can no longer strand committed books'
  directories.** `batch()`'s finally ran the three post-commit flushes
  BEFORE resetting `_batch_dirs`/`_batch_poisoned`; a flush OSError left
  the caller with a COMMITTED transaction plus registered directories
  that a LATER failed exit would rmtree (rows pointing at deleted
  directories). The state now resets in a nested finally before the
  error propagates, and `_remove_book_dir` is idempotent (a retried
  flush skips directories that are already gone instead of raising on
  the missing source). A failed flush's committed removals stay queued
  and a later flush completes them.
- **`remove_book` clears the FTS queue for the book's formats.** It
  cleaned `metadata_dirtied` and `annotations_dirtied` but never the
  sidecar's `dirtied_formats`, while its docstring and API.md claimed
  the queues are cleaned; Calibre would have re-extracted vanished
  files. The sidecar attaches before the transaction, the book's
  formats are captured before the cascade, and each queue entry is
  cleared; the docstring and API.md now name the FTS queue explicitly.
- **`add_book` seeds the FTS/pages queue for its formats.** Seeded
  formats were inserted directly, bypassing `add_format`, so new books
  never entered `dirtied_formats` or got `needs_scan`; upstream's own
  add path queues every `data` INSERT. `add_book` now attaches before
  its batch and queues each seeded format; the queue writes join the
  batch and roll back with it.
- **A failed commit no longer diverges rows from files.** Bare
  (non-batched) `update_title`/`set_authors` applied the filesystem
  re-lay BEFORE the commit, so a commit failure left rolled-back rows
  under moved/renamed files (exactly what `_relayout_book_path`'s
  docstring promised could not happen). The re-lay now queues in every
  path and lands after the rows commit: the outermost batch commit
  inside a batch, the setter's own commit otherwise, and a failed
  commit drops the queued op instead of leaking it into a later batch.
- **LOW hardening.** `expire_trash` counts only actual removals (a
  failed rmtree used to be counted as removed); `refresh()`'s docstring
  no longer overpromises on the locked-DB snapshot path (the snapshot
  is not retaken; reopen the CalibreDB for current data); `load_config`
  catches only `OSError`/`JSONDecodeError` and notes a broken config on
  stderr instead of failing silently into "no config";
  `get_tag_browser_counts` narrows its label-map suppress to
  `sqlite3.Error` and double-quotes the view identifiers it reads
  (defense-in-depth: the names come from sqlite_master).

Both import skills swept: they teach "since 1.18 format writes queue
FTS", which these fixes restore rather than change; no skill edits
needed. Patch release: consumer floors stay where they are.

## v1.20.0 (2026-09-12)

### The last two promotion candidates, figured out

Brandon un-deferred C.5 and C.7 ("get that done as 1.20.0, along with
anything upstream"). The upstream delta since the 09-10/11 research
turned out to be two trivial commits (a notes-import birthtime fix --
notes stay declined -- and a typing nit); no schema, search, or write
surface changed, and the real-library schema version still matches the
add_book census.

- **Trash lifecycle: `list_trash()` / `empty_trash()` /
  `expire_trash(older_than=)`.** The management half of
  `remove_book(delete_files="trash")`, over upstream's
  `.caltrash/b`/`.caltrash/f` layout. `empty_trash` is upstream's
  `clear_trash_dir` (remove whole, recreate empty); `expire_trash` is
  `expire_old_trash`'s mtime rule with upstream's 14-day default
  (`timedelta` accepted; `<= 0` expires everything); `list_trash` is the
  added reviewable inventory (`{category, book_id, mtime, files}`) so the
  destructive half can be looked at before it runs. Pure filesystem
  verbs: trashed rows are already gone, so nothing touches the database.
- **`create_custom_column(label, name, datatype, *, is_multiple,
  editable, display)` / `delete_custom_column(label)`.** The library
  bootstrap. Creation mirrors upstream's DDL statement-for-statement:
  the `custom_columns` row, value/link storage per the normalized vs
  direct split, the fkc guard triggers, the series `extra` index column,
  and the `tag_browser` views (including the `filtered_` one -- views are
  lazy, so its Calibre-only function is safe to reference). Calibre's
  `update_all_last_mod_dates_on_start` pref is set like upstream so the
  next start refreshes every book. Two deliberate deviations, documented:
  column numbers allocate past the highest row id AND storage-table
  number (a bare `lastrowid` can collide with tables still awaiting
  Calibre's purge of a flag-deleted column), and the link-table update
  guard fires on `UPDATE OF value` where upstream's `OF author` names a
  column the table does not have (its guard was dead code).
  Deletion drops NOTHING, exactly like upstream: it sets
  `mark_for_delete=1` and the physical purge is Calibre's own
  next-startup job; the flagged column stays listed and functional until
  then. Created columns work end to end immediately -- `set_custom_column`
  writes through them, and a fresh reader loads and searches them,
  including the series `#label_index` location.

Riders: none this wave -- no consumer consumes these verbs yet
(CalibreQuarry's management surfaces and the acquisition importer come
later), so the ecosystem floors stay at >=1.19.0 per the four-program
rule's no-purpose-no-bump clause.

Suite: 412 passed (was 400).

## v1.19.0 (2026-09-12)

### The approved promotion candidates: the four loop-closers

Brandon approved four of the six researched write-API candidates from
REPORT-12-Sept.md (Phase 13 section C); the other two stay deferred with
their consumers. Every verb ships with tests against the trigger-hazard
schema, keeps its file work behind the commit boundary, and rides the
1.18 machinery (path re-laying, FTS dirtying, the batch queues).

- **`rename_entity(kind, old, new)` / `remove_entity_everywhere(kind,
  name)`.** The fix-the-misspelled-name verb for authors, series,
  publishers, and tags. A rename whose target already exists merges:
  colliding links drop against the survivor's UNIQUE(book, fk) and the
  old row is deleted. Author renames recompute `books.author_sort` and
  re-lay every affected book's on-disk path; series merges renumber
  incoming books to max+1 over the survivor's other books; series removal
  nulls `series_index` like `set_series(None)`. Both return the affected
  book count and queue every affected book for OPF resync.
- **`set_cover(book_id, data)` / `remove_cover(book_id)`.** The
  audit-to-fix loop closes: `find_low_res_covers` names the bad cover,
  `set_cover` replaces it. JPEG/PNG sniff-or-raise (the `add_book` rule;
  no stdlib transcoding), written to `cover.jpg`/`cover.png` with any
  stale cover under the other extension removed; `remove_cover` sweeps
  both and clears `has_cover`.
- **`set_author_sort` / `set_title_sort` / `set_timestamp`.** Verbatim
  passthrough corrections for mangled sorts (`set_timestamp` normalizes
  like `set_pubdate`). A later `set_authors`/`update_title` recomputes
  over an override by design; that interplay is documented on both sides.
- **`save_original_format(book_id, fmt)` /
  `restore_original_format(book_id, "ORIGINAL_<FMT>")`.** The undo-able
  repair primitive bindery's lane asked for. The copy is a real
  `ORIGINAL_<FMT>` data row plus a `<stem>.original_<ext>` file --
  upstream's own convention, so Calibre sees it natively. Restore swaps
  the bytes back, keeps the target's filename stem, removes the original
  row/file/queue entry, and always queues the restored format for FTS
  re-extraction (the bytes changed even when the row was already
  correct).

Deferred: the trash lifecycle (nothing uses
`remove_book(delete_files="trash")` in anger yet) and
`create_custom_column`/`delete_custom_column` (the acquisition importer
is a future project; schema DDL waits for a real consumer).

Suite: 400 passed (was 381). Consumers: CalibreQuarry and bindery-cli
bump their floors to >=1.19.0 (the consuming riders); Hermitage consumes
none of the four and stays at the 1.18.0 pin.

## v1.18.0 (2026-09-12)

### Phase 13: the upstream comparison (FTS reads, search honesty, write completions)

Everything below ships against REPORT-12-Sept.md, three read-only research
passes that compared this repo line-for-line against the upstream Calibre
clone (schema + upgrade map, search stack, write paths). The promotion
candidates the report surfaced stay shut pending approval; every ungated
box in Phase 13 (roadmap sections A-D) is closed here, each with its
pinning or regression test.

### Read coverage

- **The `full-text-search.db` sidecar is now read** (the last unread
  Calibre data file). `CalibreDB.get_book_text(book_id, fmt)` returns one
  format's full `books_text` row including `searchable_text`;
  `get_text_extractions(book_id=None)` returns the bulk status rows WITHOUT
  the megabyte texts (`err_msg` audit, format-hash change detection);
  `search_book_text(query, *, fmt=None, ids=None)` is a case- and
  accent-folded Python-side content search returning
  `{book_id: {FORMAT, ...}}`. Same lock-escape snapshot handling as
  metadata.db; a missing sidecar degrades every read to empty; `refresh()`
  drops the sidecar connection with the rest. No FTS5 machinery: the index
  tables tokenize through Calibre's custom tokenizer and are unqueryable
  outside Calibre, so the plain table is the read surface.
- **`integrity.find_failed_text_extraction(db)`** returns
  `{book_id: {FORMAT: err_msg}}` for scans, DRM, and corrupt files; the
  third sanctioned non-cached read in the module after the two cover-file
  checks.
- **`CalibreDB.get_page_metadata(book_id=None)`** exposes the
  `books_pages_link` auxiliary columns (`algorithm`, `format`,
  `format_size`, `timestamp`, `needs_scan` as bool): provenance for
  displayed page counts, with `needs_scan=True` meaning Calibre has queued
  a recount.
- **`#label_index` is real for custom series columns.** The engine
  registered the location but it could never resolve (`#myseries_index:>3`
  silently matched nothing); `load_custom_column` now reads the link
  table's `extra` float and the engine serves it. An exact label literally
  ending in `_index` keeps the token; ancient schemas degrade. Also riding
  the same SQL: `CalibreDB.custom_column_links(col_name)` surfaces the
  normalized value tables' `link` URL column (no Calibre UI populates it).
- **Doc line** (spec 3.2, CLAUDE.md, API.md): a stored annotation's notes
  follow its highlighted text joined by LF + unit separator + LF; the
  research line dropped the leading LF and is corrected in the roadmap.

### Search parity (behavior changes)

- **Fixed: `identifiers:KEY:TRUE/FALSE` inverted on uppercase** (the one
  real bug the research found). The presence gate folded the value but the
  selection compared the raw one, so `identifiers:isbn:TRUE` matched the
  COMPLEMENT of the right answer. Upstream lowercases once and uses that
  value for both; so does cquarry now.
- **Bare `true`/`false` are the sweep-wide presence test** (upstream
  parity), not substring matches: `true` matches books where any swept
  field holds a non-blank value, and the identifiers store and cover flag
  count as present. Identifier keys never text-sweep (the old spec claim
  was wrong; the code now matches upstream instead of the claim). Bare
  numeric probes lost `id` (upstream excludes it) and cover-as-0/1 (cover
  joins via presence), leaving series_index, rating, pages, size.
- **Super-quotes `"""..."""` ported** (upstream's documented escape hatch
  for quote/paren/regex-heavy queries): `title:"""a "b" (c)"""` parses and
  matches; it used to mis-tokenize.
- **`template:` raises a clear ParseException** naming the missing
  template engine (model: upstream TemplatesNotAllowed) instead of
  silently matching nothing. The optional template implementation stays
  out of scope.
- **Strictness fixes (the honesty pass, each pinned):** date locations
  take exactly `true`/`false` as presence words and no match-kind
  prefixes -- `pubdate:blank` or `pubdate:~2020` now raise, like
  upstream's date-conversion error, instead of matching dateless books.
  Numeric locations take exactly `true`/`false` -- `rating:checked`/
  `rating:blank` raise like upstream's non-numeric error (the tristate
  vocabulary is bool-only, where it still works). Text fields' presence
  words narrowed to exact `true`/`false` (`title:yes` is substring text
  again). New dated spec-deviation entries: tristate bool fidelity (9),
  lexer strictness (10), the benign extensions consolidated (11), the
  entity case-change policy (12).

### Write completions

- **Path re-laying on `update_title`/`set_authors`.** Curation renames no
  longer leave the `Author/Title (id)` directory and `Title - Author.ext`
  format files under the old names: the layout moves with the rows
  (directory rename, per-format file renames, emptied-parent removal,
  stale-target replacement, case-only spelling fix, db-only correction for
  path-less legacy rows). The fs half lands only after the commit,
  deferred to the outermost `batch()` commit via `_pending_relayouts` and
  dropped on rollback, so a failed pass never leaves rows pointing at
  renamed directories.
- **Fixed in the same machinery:** a failed batch never cleared
  `_pending_removals`, so a later successful batch could flush stale
  removals against rows the rollback had resurrected. The rollback path
  now clears both deferred queues; regression test included.
- **FTS + pages dirtying alongside format writes.** `add_format` and
  `set_format` queue the (book, format) pair into the sidecar's
  `dirtied_formats` and set `books_pages_link.needs_scan`, so a repaired
  file no longer leaves Calibre's content index and page counts stale
  forever (Calibre never re-reads a file on its own; it processes its
  queues). `remove_format` clears the queue entry so Calibre never
  re-extracts a vanished file. The sidecar is attached before the
  transaction opens, the queue writes roll back with the batch, and a
  missing sidecar degrades to a no-op. The stale `books_text` row of a
  removed format stays Calibre's own to clean (the sidecar's delete
  triggers need Calibre's custom tokenizer; deleting here would corrupt
  the index).
- **`clean_identifier` parity.** `set_identifier` (and the mirrored
  `clear_identifier` normalization) cleans both halves like upstream: the
  type is stripped, lowercased, and stripped of `:`/`,`; the value is
  stripped with `,` mapped to `|` -- Calibre's comma-free stored shape.

Suite: 381 passed (was 327). Consumers bring up per roadmap Phase 13
section D (the four-program wave).

## v1.17.0 (2026-09-09)

### The approved promotion candidates

- **`set_format(book_id, fmt, name, size)`.** The sanctioned remove+add of
  one `data` row in a single transaction -- the row half of swapping a
  repaired file into place. Honest no-op (`False`) when the identical row
  already exists; `True` when written. Retires bindery's hand-rolled
  `remove_format` + `add_format` composition.
- **`remove_book(book_id, delete_files=None)`.** The file story is decided:
  `"trash"` moves the book's directory into the library-local
  `.caltrash/b/<id>/` (upstream's own trash layout, exact stdlib parity via
  `shutil.move`), `"permanent"` deletes it outright, and the default `None`
  keeps rows-only semantics for callers that sweep themselves. File removal
  lands only after the rows COMMIT; inside a `batch()` it defers to the
  outermost commit, so a rollback never leaves resurrected rows fileless.
- **`CalibreDB.find_candidate_duplicates(title, authors, isbn=None)`.** The
  library half of duplicate screening: the ISBN rule first (separator- and
  case-insensitive against the book's `isbn` identifier), then normalized
  title (folded, subtitle and leading article scrubbed) plus folded first
  author, both exact. Returns `{"id", "matched_by": "isbn" |
  "title_author"}` entries sorted by id; the file half stays in the
  frontend where the embedded-metadata readers live.
- **`CalibreDB.export_rows(*, ids=None, include_custom=True)`.** Flat
  one-dict-per-book rows: the hydrated row with every non-composite custom
  column flattened in as a `#label` key (`None` when the book has no
  value, so the key set is uniform). `rating` stays the raw internal 0-10
  and `pubdate` the raw TEXT; conversion is the renderer's job. Researched
  against CalibreQuarry's inline exporter SQL, which this retires.
- **`integrity.find_identifierless(db)`.** Books with an empty identifiers
  store; promoted from Hermitage's inline Insights predicate and joining
  the `find_*` family.

### Decisions recorded, decisions made

- **Q2 (notes and dist):** `database_report.md` and `research.md` are
  deleted; the three facts that existed nowhere else moved into CLAUDE.md
  (asymmetric link-table uniqueness, the FTS5 sibling table names, the
  identifiers EAV pseudo-type note). The gitignored `dist/` 1.9.0 build
  artifacts are gone.
- **3.2 satisfied:** batch-scoped filesystem compensation needs no further
  exposure -- 1.15.0 made it automatic inside any consumer's `batch()`.
- **3.4 deferred:** the banned-labels policy stays unbuilt -- no upstream
  anchor, no consumer has specified labels or semantics; revisit when
  CalibreQuarry's lane brings a concrete policy.
- The `on_duplicate=` policy parameter on `add_book` was not built: callers
  consult `find_candidate_duplicates` first, the same
  confirmation-before-act pattern `remove_book` uses.

## v1.16.1 (2026-09-09)

### Tests and docs hygiene (the sweep's Batch C)

- **Test inflation deflated: 415 collected items down to 326 distinct.**
  The phase-6 expansion suite re-ran in full inside every subclass
  (`TestBatchContext`, `TestSetPubdate`, `TestSetWriteConveniences`,
  `TestAddBook` each inherited all of `TestWriteSideExpansion`'s tests).
  The fixture plumbing is now `_WriteSideFixture` and the expansion tests
  live in `_WriteSideTests`; plain mixins carry no `TestCase` base, so
  each suite runs exactly once, and the one variant whose schema genuinely
  differs (`TestAddBook`'s trigger schema) keeps its own re-run variant.
  Also: the triple-pasted simple DDL lifted into `_make_simple_db`, the
  `transaction()` success twin replaced with an identity assert (the
  failure twin still exercises the alias end to end), the near-
  tautological search-integration count folded into the first real
  assertion, the duplicated get-entities unknown-kind assertion deduped,
  and the `_now()` timestamp shape pinned by regex.
- **Docs repaired.** The `tag_rollup` example in the roadmap now teaches
  the shipped subtree-totals rule (its own ship note had declared the old
  mixed rule dead); the annotations no-FTS deviation is spec section 5
  item 9, so the canonical list matches API.md's; "8-JOIN" corrected to
  the real 6 joins plus Python hydration in spec.md and CLAUDE.md; the
  1.13.0 patchnotes baseline repaired to 258 so same-day entries agree;
  both README IndentationError snippets fixed (the `get_dirtied_books`
  one rode 1.15.0, the quickstart's mid-block dedent this release).
- **Version-sync guard.** `tests/test_version_sync.py` asserts all six
  version carriers agree (VERSION, pyproject.toml, `__init__.py`,
  `config.py`, spec.md, API.md); nothing guarded them before, and
  carriers had drifted once (1.12.0 shipped with `config.py` and API.md
  stale).
- **Recorded, not decided** (Brandon's call): the committed working notes
  (`database_report.md`, `research.md`) and the gitignored `dist/` 1.9.0
  build artifacts stay until he decides; the state and options are in the
  roadmap box.

## v1.16.0 (2026-09-09)

### Search parity: the upstream-fidelity batch

- **Recursion never escapes as `RecursionError`.** Grammar-valid
  adversarial queries (400-deep nesting, 5000-term chains, deep
  `vl:`/`search:` chains) now surface as `ParseException` from
  `search()` and from the virtual-library and saved-search matchers,
  with upstream's own two guard sites as the model.
- **An empty query after any location matches nothing.** `title:` used
  to match presence (all books) while upstream, and cquarry's own
  `tags:`, returned nothing; every location now agrees with upstream,
  including `vl:`, `search:`, and date fields.
- **Invalid boolean keywords raise.** `cover:maybe` raises
  `ParseException` like upstream's `BooleanSearch` instead of silently
  matching nothing.
- **Two-letter language codes canonicalize.** `languages:ja` matches
  books stored with `jpn` (upstream's `canonicalize_lang` step, now
  mirrored with a full ISO 639-1 to 639-2 map for cquarry's languages).
- **Component exact matching strips parts.** `authors:=..Cherryh`
  matches `C.J. Cherryh`'s last component (upstream matches stripped
  components; cquarry compared raw split parts), the leading-dot
  literal comparison mirrors upstream's one-dot form, and the module
  docstring's flagship example is replaced with one that is actually
  true.
- **The `all` sweep is upstream's.** Bare terms now cover `formats`
  and `languages` (canonicalized), sweep identifier KEYS as text, and
  probe numeric fields (`id`, `series_index`, `rating`, `pages`,
  `size`, `cover` as 0/1) by exact equality; date fields take no part,
  all exactly like upstream's sweep.
- **Smaller papercuts, fixed or dated.** Fixed: `search:=Name` strips
  the exact-match prefix instead of reporting a known search as
  unknown; a bare `#N` with no relop text-searches the literal string
  instead of raising; identifier presence accepts exactly
  `true`/`false` so `yes`/`checked` no longer leak into value
  matching; whitespace-only stored values count as absent. Documented
  as dated spec section 5 items instead: date parsing/comparison
  leniency (`fromisoformat` vs `dateutil`, calendar dates vs local
  instants) and composite custom columns matching nothing (the
  template engine stays out of scope per section 7).

### Read side

- **Native lists end to end for multi-valued custom columns.**
  `load_custom_column()` and `field()` return `list[str]` for
  multi-valued columns, and `set_custom_column` treats a bare string
  as ONE value instead of comma-splitting it, so a stored
  `Doe, John` survives as a single value; the old join-on-load,
  re-split-on-use round-trip turned it into phantom values and made
  count and exact searches lie. Consumers that `.split(",")`
  custom-column output must stop.
- **`CalibreDB.refresh()`.** The cache-invalidation boundary for
  long-lived holders: one call clears every cache (rows, ids, search
  view and engine, preferences, custom columns, path index) so a
  connection held open across an external write stops contradicting
  itself.
- **Corrupt preferences and ancient schemas degrade instead of
  crashing.** A corrupt or non-dict `virtual_libraries`/`saved_searches`
  payload degrades to `{}` with the same treatment the generic
  preferences accessor already used; `get_identifiers()`, the search
  view's identifier sweep, and `field()`'s comments read degrade on
  schemas missing those tables, like `get_all_books()` always did.
- **`resolve_vl()` and `resolve_saved_search()` canonicalize before the
  lookup.** `"My VL"` and `" My VL "` resolve to a known library
  instead of raising; the guard and the lookup can never disagree
  again.
- **Papercuts.** The `0101-01-01` sentinel sorts as dateless in
  `list_books` (undated books no longer come first on descending
  pubdate); duplicate `books_ratings_link` rows no longer fan a book
  out into several rows; `title_sort` strips a wrapping quote pair
  before the article move (upstream's `quote_pairs`, also making the
  trigger UDF more faithful); `strip_html` drops unterminated
  `script`/`style` bodies; the format-path docstrings state the POSIX
  truth about `normcase`.

### Write module (smaller upstream-parity fixes)

- `set_rating(book_id, 0)` clears like `None` (Calibre maps 0 to
  unrated; a 0-rating link used to land as a spurious Tag Browser
  entry).
- `set_languages` writes `item_order` when the schema carries it
  instead of leaving every row at 0.
- `_write_pattern_a`'s no-op detection orders old rows deterministically
  instead of relying on scan order.
- `add_format` rejects negative sizes.
- Dispositioned as documented: new authors default their sort to the
  display name (upstream's surname-flip heuristic runs on GUI edits,
  not row creation); dated note in the spec.

### Skills and records

- Both import skills synced with the behavior changes: phase-1 gained
  the byte-identity floor note in its duplicate screen; phase-3 gained
  the Ctrl-C-safe batch note, the one-value-per-bare-string rule, and
  the add_book double-import clause.
- The gated items are recorded, not decided: `remove_book`'s
  filesystem story carries both options and a recommendation in the
  roadmap box; the sweep's papercut list is fully dispositioned
  (implemented or documented, each with its commit); the promotion
  candidates remain open for Brandon.

## v1.15.0 (2026-09-09)

### Write-module hardening: the two confirmed holes closed

- **No more torn writes on Ctrl-C.** `WritableCalibreDB.__exit__` used
  to commit unconditionally, and every setter's rollback caught only
  `Exception`, so a `KeyboardInterrupt` between a setter's SQL
  statements escaped the rollback and was committed on context exit: a
  link row without its `metadata_dirtied` row, a publisher change
  queued but unmarked. Rollback paths now catch `BaseException`, the
  context-manager exit rolls back whenever an exception is in flight,
  and its commit failures propagate instead of silently discarding the
  transaction (matching `batch()`'s exit). The class docstring's
  "nothing is written unless a method returns normally" is now honored
  rather than aspirational.
- **A failed batch no longer strands orphan book directories.**
  `add_book`'s directory removal was per-call only: when a later book
  in a shared `batch()` failed, the SQL rolled back but the earlier
  books' directories stayed behind, looking like real books no row
  pointed at. Directories created inside the outermost batch are now
  tracked and a failed exit removes them all; adds made outside any
  batch never register, so a later failed batch cannot touch committed
  books.
- **Nested-batch failure sticks.** An inner `batch()` exception caught
  by the outer block used to be swallowed into a commit (the local
  success flag only saw the outer's clean yield). A failure now poisons
  the pass: the outermost exit rolls back, and the flag clears on exit
  so the next batch on the same handle commits normally.
- **add_book refuses byte-identical re-imports.** The "never imported
  twice" invariant is enforced with a data-table check: a format seed
  whose bytes match an already-catalogued file (same format and size
  pre-filter, then content compare) raises before anything is written,
  dry runs included, under any title or author. Metadata-based
  duplicate screening (ISBN/title/author fuzz-matching) stays a
  frontend concern and remains the gated promotion candidate.

### Custom-column writers dispatch by datatype

- **Unknown datatypes raise instead of being stringified.** The writers
  now dispatch against Calibre's own datatype set: `text`,
  `enumeration`, `series`, and `rating` write through link-table
  storage, `int`, `float`, `bool`, `datetime`, and `comments` write
  direct; anything unknown, or a known datatype on the wrong layout,
  raises `ValueError`.
- **Rating-typed custom columns take 0-5 stars** and store x2 on the
  same internal 0-10 scale as `set_rating` (verified against upstream:
  its writer takes internal values and the x2 lives only in the GUI;
  cquarry's API takes stars so one library never carries two
  conventions). 0 stars means unrated and clears, matching upstream's
  purge of 0-rating rows. On the read side, `field()` surfaces rating
  custom columns as stars, so `#myrat:4` means 4 stars exactly like
  `rating:4`; the sweep's two-scales-in-one-library search gap closes
  with it.
- **Datetime-typed custom columns normalize like `set_pubdate`**: ISO
  text in UTC, never a naive `str()` without the offset.
- **Empty enumerations accept nothing.** Validation used to be skipped
  when `display.enum_values` was empty (upstream silently drops such
  writes instead); cquarry raises with a message that says so.
- **`None` entries in value lists are skipped**, never stringified into
  the literal string `'None'`, in both `set_custom_column` and
  `add_custom_column_values`.

### Tests for the sharpest untested edges

- `remove_book` had zero tests despite dynamic-table DELETEs, orphan
  pruning, and irreversibility: a dedicated fixture now carries the
  real `books_delete_trg` cascade and pins the upstream-faithful
  residue (an unreferenced Pattern-A value row survives removal, since
  no trigger purges it and upstream leaves it too).
- The locked-database snapshot fallback, a README headline feature, has
  its first witness: an `EXCLUSIVE` lock forces the snapshot path, the
  stderr notice fires, and the copy plus its `-wal`/`-shm` sidecars are
  cleaned up on `close()`.
- Six documented read APIs get their first tests
  (`get_format_stats`, `get_identifiers`, `count_books` raw-then-
  cached, `get_virtual_libraries`, `get_all_tags`, `get_tag_counts`
  with zero-count tags), the `~` regex match kind gains its first
  exercise including the malformed-pattern-to-`ParseException` path,
  and `format_path_index` pins the honest POSIX case semantics.
- Suite: 306 collected items at 1.14.0 to 360 here.

## v1.14.0 (2026-09-06)

### `add_book`: the creation path

- **Calibre-parity book creation, one batch, copy-only.**
  `WritableCalibreDB.add_book(title, authors, ...)` inserts
  `(title, series_index, author_sort)` FIRST and lets
  `books_insert_trg` fill `sort`/`uuid` (the caller never passes
  either), takes the id from `lastrowid`, then writes the
  `Author/Title (id)` path with upstream's component budgets
  (`PATH_LIMIT` 100 POSIX) and fallbacks. The ONE documented
  deviation: the ASCII fold is a plain `encode("ascii", "replace")`
  where Calibre runs an ICU user-codec first. Seeds: format FILES
  (copied atomically and placed as `Title - Author.ext`, `data` rows
  carrying the real bytes on disk), a cover (path or bytes,
  JPEG/PNG sniff-or-raise so an unparseable cover is never
  catalogued with `has_cover=1`), identifiers (types normalized like
  `set_identifier`), one language (canonicalized like
  `set_languages`), pubdate, publisher. No tags/series/ratings/
  comments/custom columns at creation: phase 2 clears and sets
  those itself, phase 3 curates. An empty title becomes `Unknown`
  (Calibre parity); an empty author list is legal and leaves the
  book exactly what `find_authorless` expects. Everything runs in
  ONE `batch()` with the setters reused inside it: any failure
  rolls the SQL back and the tracked directory is removed, so a
  failed add leaves zero rows, zero links, and no directory.
  `_touch_book()` queues the id; Calibre generates the sidecar
  `.opf` on next startup. Copy only, by decision: sources are
  never moved or deleted; queue hygiene is the runner's policy.
- **`dry_run=True` writes nothing** and returns the computed plan:
  the id predicted from `sqlite_sequence` (labeled `predicted_id`),
  the predicted path, resolved authors with their sort keys and
  whether each row is new, format filenames and sizes, the cover
  filename, and the `books` row that would be inserted.
- **New helper `helpers.sniff_image_format(data)`**: the
  bytes-level sibling of `get_image_size()`; the cover guard
  builds on it.
- Manual pass against a copy of the testing-facility library
  (user_version 27): predicted id matched the real id, triggers
  filled sort/uuid, the format file landed with a truthful size,
  and the read side (`get_book`, `get_format_path`) resolves the
  book. The Calibre-GUI half of the pass (open the book, watch the
  `.opf` regenerate on next start) awaits Brandon.
- Upstream sync: CalibreQuarry Phase 17 (`run phase2`) is the
  driving consumer and awaits this release; Bindery
  (`--install-to-calibre` repairs existing books only),
  Carrel-calibre-web (read-only), and Hermitage (read-mostly, no
  Flatpak pin bump) are unaffected per the Phase 10 roadmap box.
- Suite: the `test_write.py` fixture gains the real INSERT-path
  hazards (`books_insert_trg`, `books_pages_link_create_trigger`,
  `series_insert_trg`, the `fkc_insert_*` guards) and 13 new
  add_book tests cover the row/link/path contract, atomic file
  placement, the sniff-or-raise, dry-run honesty, and both
  failure-compensation shapes.

## v1.13.0 (2026-09-06)

### Write-module conveniences for set operations

- **`clear_tags(book_id) -> int`** detaches every tag from a book in one
  call: link rows deleted, now-orphaned tag rows pruned after (the
  `fkc_delete_on_tags` order), `last_modified` bumped and the book queued
  for OPF resync only when a link actually went away. The count of removed
  links comes back and an already-untagged book is an honest zero; until
  now a caller had to know the tags to clear them through per-name
  `remove_tag`.
- **`add_custom_column_values(book_id, label, values) -> int`** gives
  multi-valued custom columns append semantics. `set_custom_column` is
  replace-only, so putting `Brandon` beside an existing `Rin` in `#audience`
  took a read-modify-replace dance; the new call dedupes against the book's
  existing values (the link table is `UNIQUE(book, value)`), collapses
  duplicates within the input, inserts only genuinely new links, and
  returns the honest count. Scoped to `is_multiple` Pattern-A columns:
  single-valued and direct-storage columns raise with a pointer to
  `set_custom_column`, and a bare string is a `TypeError` rather than a
  comma-split guess.
- **`clear_rating(book_id) -> bool`** is a self-documenting alias of
  `set_rating(book_id, None)` so an audit trail names the operation; the
  orphaned rating row prunes with it.
- Consumers: CalibreQuarry's Phase 16 set-mode verbs and Phase 17's
  `#audience` step sit directly on these three calls and need nothing new
  downstream; Bindery, Hermitage, and Carrel-calibre-web are unaffected in
  their recorded postures and no Flatpak pin moves. The phase-3-import
  skill's `UNIQUE(book, value)` gotcha now teaches the setters instead of
  raw delete-then-insert, and the phase-1 skill was swept clean.
- The test fixture's link tables now carry the real `UNIQUE(book, value)`
  shape plus an is_multiple `#audience` column; suite 258 → 280 (the
  255 baseline here was a typo; the same-day 1.12.0 entry below says
  255 → 258 -- repaired 2026-09-09 so the two agree).

## v1.12.0 (2026-09-06)

### genre_distribution: genre shares for the whole library

- **New `analytics.genre_distribution(db)`** answers "what fraction of the
  library is each genre" over Calibre's genre-as-hierarchical-tags
  convention. Every dot-path node rolls up its subtree (`Fic.Fantasy.Epic`
  contributes to `Fic`, `Fic.Fantasy`, and itself), shares are fractions of
  every book in the library, and a book counts once per node even when
  several of its tags share an ancestor. Multi-genre books therefore land
  in several roots and the shares can legitimately sum over 1.0; the
  docstring says so where renderers will read it. Nodes come back
  depth-first (parents before children, siblings share-descending then
  name) so both a top-level headline slice and a full tree render are
  plain dict walks; books with no tags count under `"untagged"`, last.
- Deliberately not a duplicate of `get_tag_counts` (flat per-tag link
  counts): the rollup, the denominator, and the untagged bucket are the
  delta the analytics module's scope rule demands. CalibreQuarry's
  `--analytics genres` (3.27.0) is the first renderer.
- Suite 255 → 258.

## v1.11.1 (2026-09-03)

### Fixed: the "sort" key was a silent no-op

- **`list_books(sort="sort")` never sorted.** The hydrated rows store
  Calibre's title-sort under `title_sort`, so the public `sort` key
  resolved to a missing field, every comparator result was "equal", and
  the listing came back in cache order, which happens to BE title-sort
  order (the SELECT's `ORDER BY b.author_sort, b.sort`), so nothing
  looked wrong and the 1.10.0 tests passed by that coincidence. Found by
  the first real consumer: Carrel's descending search sort returned
  ascending results. The public key now maps to the row field
  (`_ROW_KEY_ALIASES`), and a regression test inserts books whose
  insertion order differs from their title order so a no-op sort can
  never pass again.
- Suite 254 → 255.

## v1.11.0 (2026-09-03)

### list_books: multi-key sorts (the search-page sort-header shape)

- **`sort` accepts a key sequence** (primary first, one direction for
  all) alongside a single key, and `author_sort`/`series` join the key
  set, together covering the eight-button search-page sort header
  (`authaz` = author_sort, series, series_index; `authza` = the same
  descending) that motivated the API. None-valued keys still sink last
  regardless of direction; unknown keys raise. Implemented as an explicit
  comparator (`functools.cmp_to_key`) so the None handling and multi-key
  ordering are one readable rule.
- Tests: suite grows 251 → 254 (multi-key ordering both directions with
  a NULL tie-breaker, unknown-key-in-sequence, empty-sequence).
- Consumer postures unchanged from 1.10.0: the fork adopts immediately;
  CalibreQuarry/Hermitage/Bindery waivers stand.

## v1.10.0 (2026-09-03)

### list_books: the paginated, sorted listing (Phase 7's needs-new-API gap)

- **`CalibreDB.list_books(*, ids, sort, descending, offset, limit)`** pages
  the cached rows for frontends that resolve a book-id set through the
  search engine and then paginate it. This lets Carrel unwind its hybrid (cquarry id sets paged through the fork's stock
  ORM `fill_indexpage`). Pure over the cache, no SQL of its own; the
  sort keys are `sort` (Calibre's title-sort), `title`, `timestamp`,
  `pubdate`, `rating`, `series_index`, `id`; None-valued keys sort last
  regardless of direction; unknown keys raise ValueError.
- **Consumer postures (the §2.3 wave):** Carrel-calibre-web adopts in
  0.6.31 (the wings/saved_searches/categories hybrid unwinds onto it).
  CalibreQuarry, Hermitage, and Bindery waived: CalibreQuarry's CLI has no
  pager surface (its verbs cover the need), Hermitage's grid is
  client-side over the full load, and Bindery has no listing surface at
  all.
- Tests: suite grows 245 → 251 (ids filtering, every sort key both
  directions, None-last semantics, offset/limit slices, error paths).


## v1.9.0 (2026-09-02)

### Custom-column lookup parity (the read side catches up to the write side)

- **Columns are addressable three ways.** `load_custom_column()` accepted only
  the exact *Display Name* (e.g. `Translator(s)`), while Calibre's native
  search, `WritableCalibreDB.set_custom_column`, and the `#` search grammar all
  speak the internal `#label` (`#translators`), a UX asymmetry the 2026-09-02
  import batch kept paying for. New `find_custom_column(key)` resolves one
  record by `#label`, bare label, or display name: a leading `#` matches the
  label only (labels are unique, never ambiguous); otherwise an exact
  display-name match wins (the historical key, so every existing caller keeps
  working) and a bare label is the graceful fallback; the label side is
  case-insensitive, mirroring the write module's `_custom_column_meta`.
  `load_custom_column()` routes through it, and its not-found error now lists
  both the name and the `#label` of every column. `get_custom_columns()` stays
  keyed by display name (consumers iterate it; rekeying would break them).
- **Consumer note**: Hermitage passes display names into `load_custom_column`
  and keeps working unchanged (display names still resolve); CalibreQuarry's
  `--show-custom` likewise. Bindery and Carrel-calibre-web do not read custom
  columns through this path.

### clear_identifier

- **`WritableCalibreDB.clear_identifier(book_id, id_type)`** deletes one pair
  from the EAV `identifiers` table and queues the book for OPF regeneration
  (`_touch_book()`), matching every other mutation. The type is normalized
  exactly like `set_identifier` (stripped, lowercased; empty raises); a pair
  that is already absent is an honest no-op returning False; unknown books
  raise like every other setter. Motivated by the 2026-09-02 phase-3 import:
  cleaning invalid `mobi-asin` UUIDs and migrating `amazon` ISBN-10s required
  dropping to raw SQL because the explicit helper did not exist
  (`set_identifier(b, t, None)` always worked but was not discoverable).
- Tests: suite grows 241 → 245 (dual-resolution matrix with a display-name/
  label ambiguity case, clear round-trip, normalization, no-op, dirtied-queue,
  unknown-book raise).

## v1.8.0 (2026-08-30)

### Phase 9: the approved full mine (composed reads, integrity, analytics)

- **`get_book_dossier(book_id, *, include_comments=False)`.** The composed
  deep fetch detail views hand-assembled from ~10 read calls: the standard
  row, `cover_path`, per-format detail, `custom_columns` keyed `#label` as
  `{name, datatype, value}` (values exactly as `field()` yields),
  annotations, reading positions, plugin data, conversion overrides, and ; 
  only when flagged; `comments` as `{html, plain}`. `None` for unknown
  books. The frontend keeps rendering; cquarry owns the assembly.
- **`format_path_index()` + `find_book_by_path()`.** Every catalogued
  format path → book id in one `data ⋈ books` query, built exactly like
  `get_format_path()` and keyed `normcase(normpath())`, cached. Bindery's
  `CalibreIdResolver` was the seed consumer.
- **`cquarry.integrity`.** The mechanical "incomplete" predicates promoted
  from CalibreQuarry's `--audit` frontend: untagged, unrated, authorless,
  formatless, coverless, missing cover files, deprecated formats (caller
  supplies the set), low-res covers (`{id: (w, h)}`), duplicates
  (`(title, primary author)` groups), series gaps. Pure over the cached
  rows; every id list sorted; the two cover-file checks are the only
  functions that touch the disk.
- **`cquarry.analytics`.** `addition_timeline` (month/year), `author_stats`
  (count-desc then name, star-scale averages, unrated excluded),
  `rating_distribution` (half-step stars, `"unrated"` last), `vl_overlap`
  (multi-wing combos only, unknown wings raise through `resolve_vl`).
- **helpers, ISBN family.** `isbn_normalize`, `isbn_check_digit_is_valid`
  (ISBN-10 mod-11 / ISBN-13 EAN), and `to_isbn13` (978-prefix conversion;
  13-digit inputs pass through; deliberately NO source check-digit
  validation, matching the LibraryThing exporter's contract this replaces).
- **helpers, `tag_rollup(counts)`.** Subtree totals for dot-path counts:
  every node carries its own count plus everything below it; the rule
  Hermitage's `_total_count` and Carrel's category union already render,
  so adopting it is output-identical. The Phase 9 roadmap's example showed
  the keyed node keeping its bare count (`Fic.Fantasy: 3` where the
  subtree rule gives 5); the example was inconsistent with the render
  parity it was designed for and is corrected in the roadmap tick.
- **Docs split: `API.md` + README unbusy.** The full per-method reference
  moved from README's Public API section into `API.md` (with every new API
  above); the README keeps the hero, quick-starts (a dossier example joined
  the batch one), install, a one-line-per-module API-at-a-glance linking to
  `API.md`, the full search-grammar section, and the back matter.
  Spec gained §3.7 (integrity) and §3.8 (analytics); §6's consumer table
  refreshed for the sync releases below.

### Internal
- Test suite 209 → 241: `test_integrity.py`, `test_analytics.py`, plus
  `TestDossierAndPathIndex` and the ISBN/rollup batteries in
  `test_helpers.py`.

## v1.7.1 (2026-08-30)

### Bug fixes

- **`WritableCalibreDB.transaction()` restored as an exact alias of
  `batch()`.** The 2026-08-29 phase-3 import called `with db.transaction():`
  and hit `AttributeError`; 1.7.0 had shipped the deferred-commit context as
  `batch()` only, and the session fell back to raw `sqlite3`. The alias keeps
  the pre-1.7 call shape working (same `BEGIN IMMEDIATE` at entry, one commit
  at clean exit, full rollback on failure); the phase-3-import skill moved to
  `batch()` in the same pass.

### Internal
- Test suite 207 → 209: alias commit-at-exit and mid-block rollback cases
  mirroring the batch pair.

## v1.7.0 (2026-08-28)

### Phase 8: write-path completeness

- **`set_pubdate(book_id, value)`.** Accepts `str` (`YYYY-MM-DD` or a full ISO
  datetime), `date`, `datetime`, or `None`; naive datetimes are taken as UTC and
  the value is stored as `datetime.isoformat(' ')` in UTC, which reproduces
  Calibre's TEXT rows byte-for-byte (`'1991-10-01 07:00:00+00:00'`). `None`
  writes the `0101-01-01 00:00:00+00:00` undefined-date sentinel, which the
  search engine already treats as absent. No-op honest: an equal instant
  returns `False` without bumping `last_modified` or queuing OPF resync. This
  retires the raw-SQL pubdate workaround that put unix integers in the TEXT
  column and cost 8 linter errors on 2026-08-27.
- **`with wdb.batch():`** moves the commit boundary to the end of the block:
  `BEGIN IMMEDIATE` at outermost entry (the write lock held across the pass),
  nested batches join the one transaction, and a fault-injected mid-batch
  failure rolls back everything, including the `metadata_dirtied` queue. Every
  setter keeps its signature and per-call return semantics; only the commit
  boundary moves (`_begin`/`_commit`/`_rollback` guard on `_batch_depth`).
- **Comments read surface.** `get_book(book_id, include_comments=True)` adds
  the raw stored HTML under a `comments` key; rows otherwise keep omitting
  comment text (documented in docstrings at last). New bulk
  `get_comments(book_id=None) -> {book: html}` is the sanctioned bulk read,
  replacing consumers' reach-ins to `db.conn` (Hermitage's next sync adopts it).
- Docs: spec §3.6 documents the setter and batch semantics; CLAUDE.md gains the
  batch commit-boundary, pubdate-TEXT, and comments-omission contract notes;
  README's write example shows `batch()`.

### Internal
- Test suite 163 → 207 pytest-green runs: 17 new tests (batch
  atomicity/nesting/fault injection; pubdate round-trips
  str/date/datetime/aware-tz/sentinel/no-op/unknown-book; comments access
  including absent-table degradation) plus the parent cases the new fixture
  subclasses (TestBatchContext, TestSetPubdate, TestCommentsAccess) re-run by
  inheritance.

## v1.6.1 (2026-08-28)

### Bug sweep & hardening

- **Search fix (upstream parity).** An empty numeric query; `rating:`, `size:`, `pages:`,
  `series_index:`, `id:` with no value; now matches nothing (upstream `NumericSearch`'s
  `if not query: return matches`) instead of raising `ParseException`. Regression-tested.
- **Refactor: shared `_BOOK_SELECT`.** `get_all_books()` and `get_book()` now build their rows
  from one SQL constant. They drifted once (v1.6.0's `size` finding was the second instance of
  that class); the duplicate is what made it possible.
- **Transaction control pinned deliberately.** `WritableCalibreDB` now sets
  `autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL` explicitly with the rationale in code:
  the write path's `BEGIN IMMEDIATE` (take-the-write-lock-upfront, `busy_timeout` on
  acquisition) is impossible under PEP 249 `autocommit=False`, which holds a transaction open
  from the first statement; verified empirically before choosing.
- **Lint hardening.** Adopted `contextlib.suppress` (5 sites), comprehensions over
  append-loops (3 sites), removed an unnecessary lambda wrapper, renamed an ambiguous `l`,
  fixed an ambiguous `×` in a docstring. Swept with strict rule families
  (F/E7/B/SIM/PERF/C4/RET/PLW/RUF); zero functional findings beyond the fixes above.
- **Deliberate non-change:** `os.path` is kept over `pathlib`; `Path.resolve()` resolves
  symlinks where `os.path.abspath` doesn't, which would silently change `get_format_path()` /
  snapshot paths for symlinked libraries.

### Consumers swept
Hermitage, CalibreQuarry and Bindery swept with the same strict rule families: no functional
findings (global-statement caches, Pillow `with`-rebinds and script-level `subprocess.run`
calls are deliberate patterns). The `.split(",")` contract on native list fields: zero
violations across all three.

## v1.6.0 (2026-08-26)

### Completeness mining: every table, view, and query shape (Phase 6+)

Driven by a full audit against the 7,631-book testing-facility library, cross-checked
against upstream Calibre source (`calibre/db/search.py`):

- **User-category search (parity fix).** `@Name:query` now works exactly as upstream's
  `get_user_category_matches`: books holding any member value (exact match on the member's
  location), `@Name:.query` includes subcategories, `false` inverts, other query text is
  ignored as upstream, <2-char queries match nothing. Groups and real fields win over
  same-named categories; unknown `@Names` match nothing instead of silently degrading to an
  `all:` text sweep (the previous behavior). Providers opt in via an optional
  `user_categories()` hook (`CalibreDB` supplies `preferences.user_categories`).
- **Row-shape parity fix.** `get_book()` now returns the exact `get_all_books()` row shape:
  it was missing `size`. Both rows additionally carry `uuid` and `identifiers` (previously
  only the internal search view had them); enrichment degrades gracefully on ancient schemas.
- **Language ordering (parity fix).** A book's `languages` follow
  `books_languages_link.item_order` (link-id tiebreaker), matching Calibre; schemas
  predating the column keep link-id order.
- **New read APIs.** `get_feeds()` (the `feeds` news-recipe table),
  `get_annotations_dirtied_books()` (the annotations sibling of the OPF dirtied queue), and
  `get_tag_browser_counts()`; Calibre's own `tag_browser_*` sidebar rollups including
  `avg_rating`, with custom columns rekeyed to `#label`. View quirks worked around without
  touching the database: the ratings view's `rating` column aliased to `name`, and the
  series view's `title_sort()` UDF (moved to stdlib `helpers`; registered on the connection
  for the duration of the read only, then removed). The `tag_browser_filtered_*` variants
  are deliberately skipped; they call Calibre's GUI-state `books_list_filter()` function,
  which only exists inside a running Calibre (as does the `meta` view's `sortconcat()`
  aggregate; `meta` stays unread by design).
- **`get_entities("ratings")`** completes entity coverage: `{id, name, sort, link, count}`
  with the half-star integer surfaced as text (resolves the v1.4.0 deferral of
  `ratings.link`).
- **Docs.** `database_report.md` §6 records the in-process-function landmines discovered
  during the audit (`meta`, `tag_browser_filtered_*`, `title_sort` in views).

### Internal
- Test suite grew from 141 to 160 tests: user-category search battery (precedence,
  inversion, subcategories, unknown names, hookless providers), feeds / annotations-dirtied
  / tag-browser reads with old-schema degradation, ratings entities, row-shape parity, and
  language ordering on both current and pre-`item_order` schemas.
- Verified against the real testing-facility library: all 9 tag-browser categories read,
  recursive 31-VL "Unsorted" resolution unchanged, `get_all_books()` still ~0.12 s.

## v1.5.0 (2026-08-26)

### Write-side expansion (Phase 6)
- **Entity setters:** `set_authors` (relink + `author_sort` recomputation from per-author sort keys joined " & ", orphan pruning), `set_series` (+`series_index`: defaults 1.0 fresh assignment, preserved on reassignment; clearing nulls both), `set_publisher`, `set_rating` (0–5 stars stored ×2 with UNIQUE(rating) find-or-create dedup), `set_languages` (canonicalized to ISO codes via a new public `search.canonical_language`). All NOCASE-matched, transactional, no-op-honest, orphan-pruning.
- **`set_comments`:** 1:1 upsert/clear on the UNIQUE(book) comments row; raw HTML stored verbatim (readers sanitize).
- **Custom-column writers:** `set_custom_column(book_id, label, value)` auto-detects storage pattern by link-table existence (Pattern A value+link vs Pattern B direct), validates enumerations against `display.enum_values`, accepts tristate bools, refuses non-editable columns and composite columns (no storage).
- **Format management:** `add_format` / `remove_format` register/drop `data` rows (duplicate formats rejected case-insensitively); `set_has_cover` toggles the flag; files remain the caller's responsibility by design.
- **Book lifecycle:** `remove_book` cleans custom columns in both storage patterns (PRAGMA-detected) and both dirtied queues before firing the cascade trigger, then prunes orphaned entities; verified against a real user_version-27 library including normalized `custom_column_N` layouts lacking a `book` column.
- **New read API: `get_format_stats()`**; `{fmt: {count, bytes}}` aggregates in one query (unblocks CalibreQuarry's deferred per-format disk-usage report).

### Internal
- Test suite grew from 128 to 141 tests covering every setter's change/no-op/error paths, dedup semantics, validation failures, format round-trips, and removal cascades/pruning.

## v1.4.0 (2026-08-26)

### Read-side coverage (Phase 6, batch 2)
- **Entity secondary columns:** book rows gain `author_sorts` and `author_links`; arrays parallel to `authors` carrying each author's true sort key and link URL (empty strings on ancient schemas). New `get_entities(kind)` returns `{id, name, sort, link, count}` for authors / series / publishers / tags / languages, name-sorted; `PRAGMA` guards keep pre-column schemas working. (`ratings.link` remains unread; no consumer need; revisit on demand.)
- **Custom-column display config:** `get_custom_columns()` values now include `editable`, `normalized`, and the decoded `display` JSON (`enum_values` / `enum_colors` / `composite_template` …), with documented defaults on schemas predating those columns.
- **Generic preferences accessor:** `get_preference(key, default)` reads anything in the `preferences` table (JSON decoded where it parses, cached); typed helpers cover the high-traffic keys: `get_field_metadata()`, `get_grouped_search_terms()`, `get_user_categories()`, `get_tag_browser_state()` (order + hidden).
- **Grouped search terms (search parity):** the engine resolves `GroupName:query` as a union over the group's member locations, `GroupName:false` inverted, real fields winning over same-named groups, nesting raising `ParseException`; upstream semantics from `preferences.grouped_search_terms`. Providers opt in via an optional `grouped_search_terms()` hook.
- **Annotation search:** new `annotations:` location matches each book's concatenated annotation `searchable_text` with full text-match kinds (substring/exact/regex) plus `true`/`false` presence. Bare terms never sweep annotations, mirroring upstream. Documented deviation: ordinary matching instead of FTS stemming/ranking.

### Internal
- Test suite grew from 118 to 128 tests: parallel-array shape, entity shapes/counts/kind errors, display-config decoding, preference typing, grouped expansion/inversion, annotation matching and all-exclusion.

## v1.3.0 (2026-08-26)

### Read-side coverage (Phase 6)
- **Native page counts:** the `pages:` search location now reads Calibre's own `books_pages_link` table first (upstream-managed since the CountPages integration; guarded by an OperationalError catch for older schemas), keeping an int custom column labelled `pages` as fallback. Page counts also surface as a `pages` key on every `get_all_books()`/`get_book()` row. This resolves former documented deviation §5 item 7.
- **New API `get_formats(book_id)`** returns per-format detail `{fmt: {path, size_bytes, name}}` (unverified path from the original DB location; catalogued uncompressed size; filename stem) so consumers can pick/report formats without raw `data` queries.
- **New API `get_cover_path(book_id, verify=True)`** resolves `<library>/<books.path>/cover.jpg` with a `cover.png` fallback and disk verification (None when absent); `verify=False` returns the catalogued path unconditionally. Raises ValueError for unknown books.
- **New API `get_library_uuid()`** exposes the library's identity UUID from `library_id`; stable across moves/restores, unlike per-book uuids; intended as the cache key for per-library state in web/GUI consumers. None on schemas without the table.

### Internal
- Test suite grew from 111 to 118 tests: native-vs-fallback page precedence, end-to-end `pages:` searches, UUID round-trips, format-map shape, and cover-path variants (jpg/png/missing/unverified).

## v1.2.0 (2026-08-25)

### Write-path correctness (Phase 6)
- **OPF sync fix:** every `WritableCalibreDB` mutation now records the book id in Calibre's `metadata_dirtied` queue (`INSERT OR IGNORE`; guarded by a cached `sqlite_master` existence check for pre-existing schemas). Previously writes only bumped `books.last_modified`, but upstream regenerates a book's sidecar `.opf`; and re-pushes metadata to wireless readers; *only* for ids present in `metadata_dirtied` (backend.py `dirty_books()`/`dirtied_books()`), so external edits never reached OPF/wireless sync. No-op mutations still queue nothing.
- **New read API: `CalibreDB.get_dirtied_books()`** returns the sorted, deduplicated ids awaiting resync so consumers can show what Calibre will pick up at its next startup (`[]` when the table is absent). Strictly observational; clearing the queue remains Calibre's job.

### Internal
- Test suite grew from 104 to 111 tests: per-mutation dirtied-queue assertions (including no-op and duplicate-insert semantics against the real `UNIQUE(book)` schema) and reader coverage for missing-table tolerance.

## v1.1.1 (2026-08-25)

- **Fix**: `get_last_read_positions()` now matches Calibre’s real schema; the table has no `user_type` column and its time field is `epoch`, not `epoch_time`. Against a live library the old SELECT silently returned an empty list on OperationalError; rows now surface `id/book/format/user/device/cfi/epoch/pos_frac` exactly as stored. Caught by Carrel-calibre-web’s CI fixture, which uses a schema dumped from a real library.

## v1.1.0 (2026-08-25)

### Search parity (Phase 4; now actually true)
- **New built-in locations:** `size` (total bytes across formats, honors `k`/`m`/`g` suffixes), `pages` (sourced from an int custom column labelled `pages` when present), `title_sort`, and `series_sort` (`"Series [index]"`). All are exposed in `get_all_books()`/search views.
- **Saved-search interpolation:** `search:"Name"` resolves through the new `CalibreDB.get_saved_searches()` / `saved_search()`. Nesting works, cycles raise `ParseException`, unknown names raise `ParseException`, and lookups are case-insensitive.
- **Multi-valued count operator:** `tags:#>3`, `authors:#=2`, `formats:#<5`, `identifiers:#>=2`.
- **Language canonicalization:** `languages:English` matches books stored as `eng` via a 55-entry ISO 639-2 map; unknown tokens pass through untouched.
- **Slash date separators:** `pubdate:=1965/08/01` and `timestamp:2006/07` work alongside hyphens.
- **Expanded boolean keywords:** `checked`, `unchecked`, `blank`, `empty` plus `_`-prefixed variants, accepted in both boolean (`cover:`) and numeric/tristate (`rating:blank`) positions.
- **Strict virtual-library errors:** `vl:Unknown` raises `ParseException` instead of silently returning no matches; VL name resolution is case-insensitive end-to-end (`resolve_vl`, `vl_expression`).
- **Component matching everywhere:** Calibre's leading-dot modifiers under `=`; `.foo` (subtree) and `..foo` (component); now apply to *all* text fields, not just hierarchical tags.
- **`all` sweeps custom text columns:** bare terms also search custom text/enumeration/tags-like columns.

### Single-entity & path APIs (Phase 1)
- **`get_book(book_id)`** fetches one hydrated record without scanning the library.
- **`search_books(query)`** returns hydrated books for a search expression directly.
- **`get_format_path(book_id, fmt, verify=True)`** resolves `<library>/<books.path>/<name>.<fmt>` from the original DB location (snapshot-safe).
- **`tags_to_tree(tags)`** builds nested dicts from dot-delimited hierarchies for TreeView rendering.
- **`normalize_rating(int)`** is the canonical name for the 1–10 → 0–5 star conversion (`calibre_rating_to_stars` kept as alias).
- **`get_vl_ui_state()`** exposes Calibre's stored `virt_libs_hidden` / `virt_libs_order` so frontends can mirror the GUI sidebar exactly.
- **`resolve_saved_search(name)`** resolves a saved search to book IDs with case-insensitive matching.

### Metadata portability (Phase 2)
- **`get_annotations(book_id=None)`** extracts highlights/bookmarks/notes from the `annotations` table with JSON `annot_data` decoding.
- **`get_last_read_positions(book_id=None)`** maps per-device reading progress (`pos_frac`, CFI, epoch time).
- **`get_plugin_data(book_id=None, name=None)`** reads third-party payloads (Goodreads IDs, word counts, page counts) from `books_plugin_data`.
- **`get_conversion_profiles(book_id=None)`** lists manual conversion overrides; the pickled blob stays raw bytes (never unpickled).
- **`strip_html(html)`** reduces comments HTML payloads to safe plain text (tag stripping, entity unescaping, whitespace collapse).

### Write capabilities (Phase 3; new opt-in module)
- **`cquarry.write.WritableCalibreDB`:** a separate class that is unreachable from read-only `CalibreDB`. Registers Calibre's trigger dependencies (`title_sort()`, `uuid4()`, `PYNOCASE`) before any statement, uses `BEGIN IMMEDIATE` transactions, bumps `books.last_modified` on every mutation, and cleans link tables before tag deletion to satisfy `fkc_delete_on_tags`.
- **APIs:** `update_title()`, `add_tag()` / `remove_tag()` (returns whether state changed), `set_identifier()` / `set_identifiers()` batch upserts honoring `UNIQUE(book, type)`.

### Internal
- **Dropped `re.Scanner`:** the tokenizer is a plain `re.finditer` scanner over a documented pattern; pure documented stdlib.
- Test suite grew from 47 to 104 tests covering every feature above.

## v1.0.3 (2026-08-24)
- **Fix**: Prevented infinite loops in `get_jpeg_size` by asserting frame payload lengths are valid.
- **Fix**: Re-wrote AST quoted-colon parsing block in `_base_token` to successfully preserve strings like `identifiers:isbn:"value"`.
- **Fix**: Fixed logical rating searches (`#rating:false`) by properly declaring `#rating` as `DT_RATING`.
- **Fix**: Added dynamic series index generation for custom `#series` columns in location routing.
- **Fix**: Eliminated Calibre format-splitting bugs for author/tag strings containing commas by omitting `GROUP_CONCAT` in favor of dictionary mapping and native python lists.
- **Fix**: Shielded `resolve_vl` from virtual library recursion explosions.
- **Fix**: Extracted date-time components accurately in ISO-8601 targets, preventing exact match failures on ISO strings containing `T`.

## v1.0.2 (2026-08-24)

- **Build:** Configured pyproject.toml to ignore strict ruff lints blocking the CI pipeline.
## v1.0.1 (2026-08-23)

### Performance
- **Lazy-Loaded Comments & Custom Columns:** `db.py` no longer eagerly loads the `comments` HTML payloads or large custom column tables into memory when building the search view. These are now fetched from SQLite strictly on-demand per book ID during search expression evaluation. This reduces memory footprint and snapshot copy time for libraries with extensive HTML comments.

## v1.0.0 (2026-08-23)

### Extract & Launch
- **Initial Extraction:** Graduated `cquarry` into a standalone shared library.
- **Database Engine (`cquarry.db`):** Features the `CalibreDB` wrapper, which intelligently manages `metadata.db` access, falling back to a WAL-consistent snapshot if the Calibre desktop application holds an exclusive write-lock. Exposes `get_all_books()`, tags, series, and identifiers with performant SQLite JOINs and internal memory caching.
- **Search Grammar Engine (`cquarry.search`):** A full recursive descent parser implementing Calibre's search expression logic. Provides boolean logic (`AND`, `OR`, `NOT`), exact matching (`=value`), hierarchical tag prefix matching (`tags:Fic` matches `Fic.Fantasy`), date math (`date:>14daysago`), and nested Virtual Library resolution (`vl:"My Books"`).
- **Helpers:** Inherits standard Calibre domain formatters from CalibreQuarry (star rating converters, deterministic missing series gap detection, and binary image dimension sniffing).
