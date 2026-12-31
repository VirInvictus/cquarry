"""Tests for pure helpers: rating display, series-gap detection, image sizing."""

import os
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cquarry.helpers import (
    author_to_author_sort,
    db_uri_ro,
    detect_series_gap_runs,
    detect_series_gaps,
    format_stars,
    get_image_size,
    get_jpeg_size,
    get_png_size,
    get_title_sort_pat,
    identifier_link,
    isbn_check_digit_is_valid,
    isbn_normalize,
    koreader_partial_md5,
    normalize_rating,
    safe_data_relpath,
    strip_html,
    tag_rollup,
    tags_to_tree,
    title_sort,
    to_isbn13,
    unpipe_author,
)


class TestKOReaderFingerprint(unittest.TestCase):
    def test_luajit_reference_vectors(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "book.epub"
        # Reference samples generated with LuaJIT bit.lshift and md5sum.
        for data, expected in (
            (b"", "d41d8cd98f00b204e9800998ecf8427e"),
            (b"short EPUB", "07ca6b332663ecdbf4da880cc355032d"),
            (b"a" * 1024, "c9a34cfc85d982698c6ac89f76071abd"),
            (bytes(range(251)) * 83, "04a4d10f5e5583d7173cce0782769cb1"),
        ):
            with self.subTest(size=len(data)):
                path.write_bytes(data)
                self.assertEqual(koreader_partial_md5(path), expected)

    def test_sparse_sample_past_four_mebibytes(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "book.pdf"
        with path.open("wb") as file:
            file.write(b"head")
            file.seek(4096)
            file.write(b"middle")
            file.seek(4194304)
            file.write(b"tail marker")
        self.assertEqual(
            koreader_partial_md5(os.fspath(path)), "48af1dd1519b3462c2efe39e9abc7d41"
        )

    def test_missing_path_reports_an_io_error(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "missing.epub"
        with self.assertRaises(FileNotFoundError):
            koreader_partial_md5(path)


class TestTagRollup(unittest.TestCase):
    def test_rolls_up_onto_implied_ancestors(self):
        self.assertEqual(
            tag_rollup({"Fic.Fantasy": 3, "Fic.Fantasy.Epic": 2}),
            {"Fic": 5, "Fic.Fantasy": 5, "Fic.Fantasy.Epic": 2},
        )

    def test_existing_partial_counts_add_their_own(self):
        # A node that is itself counted AND an ancestor of others keeps both.
        self.assertEqual(
            tag_rollup({"Fic": 1, "Fic.Fantasy": 3}),
            {"Fic": 4, "Fic.Fantasy": 3},
        )

    def test_empty_is_empty(self):
        self.assertEqual(tag_rollup({}), {})
        self.assertEqual(tag_rollup(None), {})


class TestIsbnFamily(unittest.TestCase):
    def test_normalize_strips_separators_keeps_x(self):
        self.assertEqual(isbn_normalize("978-0-06-085398-3"), "9780060853983")
        self.assertEqual(isbn_normalize("0-8065-0740-4"), "0806507404")
        self.assertEqual(isbn_normalize("0-19-852663-6"), "0198526636")
        self.assertEqual(isbn_normalize("99921-58-10-7"), "9992158107")

    def test_normalize_empty_is_empty(self):
        self.assertEqual(isbn_normalize(""), "")
        self.assertEqual(isbn_normalize(None), "")

    def test_check_digit_validates_10_and_13(self):
        # Valid ISBN-10s (including an X check digit) and ISBN-13s.
        self.assertTrue(isbn_check_digit_is_valid("0-306-40615-2"))
        self.assertTrue(isbn_check_digit_is_valid("0-19-852663-6"))
        self.assertTrue(isbn_check_digit_is_valid("978-0-306-40615-7"))
        # A flipped digit breaks both flavours.
        self.assertFalse(isbn_check_digit_is_valid("0-306-40615-3"))
        self.assertFalse(isbn_check_digit_is_valid("978-0-306-40615-8"))
        # Wrong lengths and junk are invalid, not errors.
        self.assertFalse(isbn_check_digit_is_valid("12345"))
        self.assertFalse(isbn_check_digit_is_valid("not-an-isbn"))

    def test_to_isbn13_converts_10(self):
        self.assertEqual(to_isbn13("0-306-40615-2"), "9780306406157")

    def test_to_isbn13_valid_13_passes_through(self):
        self.assertEqual(to_isbn13("978-0-306-40615-7"), "9780306406157")

    def test_to_isbn13_no_source_check_validation(self):
        # The contract deliberately skips validating the SOURCE check digit
        # (the LibraryThing exporter's rule); conversion still happens.
        self.assertEqual(to_isbn13("0-306-40615-9"), "9780306406157")
        # A 13-digit input passes through even when its check digit is wrong.
        self.assertEqual(to_isbn13("978-0-306-40615-8"), "9780306406158")

    def test_to_isbn13_garbage_is_none(self):
        self.assertIsNone(to_isbn13("12345"))
        self.assertIsNone(to_isbn13(""))
        self.assertIsNone(to_isbn13(None))


class TestDbUri(unittest.TestCase):
    def test_plain_path_keeps_its_separators(self):
        self.assertEqual(
            db_uri_ro("/home/x/Calibre Library/metadata.db"),
            "file:/home/x/Calibre%20Library/metadata.db?mode=ro",
        )

    def test_uri_syntax_in_the_path_is_escaped(self):
        # '#' starts a fragment and '?' starts a query: unescaped, SQLite opens
        # a different file than the one asked for.
        self.assertEqual(
            db_uri_ro("/lib/Books #2/m.db"), "file:/lib/Books%20%232/m.db?mode=ro"
        )
        self.assertIn("%3F", db_uri_ro("/lib/what?ever/m.db"))

    def test_it_is_always_read_only(self):
        self.assertTrue(db_uri_ro("/x/m.db").endswith("?mode=ro"))

    def test_a_database_under_such_a_path_actually_opens(self):
        with tempfile.TemporaryDirectory() as tmp:
            odd = os.path.join(tmp, "Books #2")
            os.makedirs(odd)
            path = os.path.join(odd, "metadata.db")
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE books (id INTEGER)")
            con.execute("INSERT INTO books VALUES (7)")
            con.commit()
            con.close()
            ro = sqlite3.connect(db_uri_ro(path), uri=True)
            try:
                self.assertEqual(ro.execute("SELECT id FROM books").fetchone()[0], 7)
            finally:
                ro.close()


class TestRatings(unittest.TestCase):
    def test_internal_to_stars(self):
        self.assertIsNone(normalize_rating(None))
        self.assertIsNone(normalize_rating(0))
        self.assertEqual(normalize_rating(10), 5.0)
        self.assertEqual(normalize_rating(5), 2.5)

    def test_half_star_is_visually_distinct(self):
        # The 2.5 half must not render identically to 2.0 (the old bug).
        self.assertNotEqual(format_stars(2.0), format_stars(2.5))
        self.assertIn("½", format_stars(2.5))
        self.assertNotIn("½", format_stars(2.0))

    def test_none_rating(self):
        self.assertEqual(format_stars(None), "")


class TestSeriesGaps(unittest.TestCase):
    def test_no_gaps(self):
        self.assertEqual(detect_series_gaps("1.0,2.0,3.0", 3.0), [])

    def test_gap(self):
        self.assertEqual(detect_series_gaps("1.0,2.0,4.0", 4.0), [3])

    def test_novellas_ignored(self):
        # Half-index novellas do not create phantom gaps.
        self.assertEqual(detect_series_gaps("0.5,1.0,2.0,2.5,3.0", 3.0), [])

    def test_empty(self):
        self.assertEqual(detect_series_gaps("", None), [])


def _write(data: bytes) -> str:
    fd, path = tempfile.mkstemp(suffix=".img")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def _jpeg(width: int, height: int, lead: bytes = b"") -> bytes:
    """A minimal JPEG: SOI, an optional leading segment, then an SOF0 frame."""
    sof = (
        b"\xff\xc0"
        + struct.pack(">H", 17)
        + b"\x08"
        + struct.pack(">HH", height, width)
    )
    return b"\xff\xd8" + lead + sof + b"\xff\xd9"


def _png(width: int, height: int) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
    )


class TestImageSizing(unittest.TestCase):
    def test_jpeg_basic(self):
        p = _write(_jpeg(640, 400))
        try:
            self.assertEqual(get_jpeg_size(p), (640, 400))
        finally:
            os.unlink(p)

    def test_jpeg_standalone_marker_and_invalid_dimensions(self):
        for payload, answer in (
            (_jpeg(400, 600, lead=b"\xff\x01"), (400, 600)),
            (_jpeg(0, 600), None),
            (_png(300, 0), None),
            (_png(300, 500)[:8] + b"\0\0\0\x08" + _png(300, 500)[12:], None),
        ):
            with self.subTest(answer=answer):
                p = _write(payload)
                try:
                    self.assertEqual(get_image_size(p), answer)
                finally:
                    os.unlink(p)

    def test_jpeg_dimensions_must_come_from_the_frame_header(self):
        cases = {
            "second image after EOI": b"\xff\xd8\xff\xd9" + _jpeg(100, 100),
            "second SOI": b"\xff\xd8" + _jpeg(100, 100),
            "scan before frame": _jpeg(
                100, 100, lead=b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
            ),
            "SOF ends before width": b"\xff\xd8\xff\xc0\x00\x05\x08\x00\x64\xff\xd9",
        }
        for name, data in cases.items():
            with self.subTest(name):
                p = _write(data)
                self.addCleanup(os.unlink, p)
                self.assertIsNone(get_jpeg_size(p))
                self.assertIsNone(get_image_size(p))

    def test_jpeg_sof_past_1kb(self):
        # A large APP1 (EXIF) block ahead of the SOF would defeat a fixed 1 KB
        # header read; the seeking scanner must still find the dimensions.
        big = b"\xff\xe1" + struct.pack(">H", 2000) + (b"\x00" * 1998)
        p = _write(_jpeg(1200, 800, lead=big))
        try:
            self.assertEqual(get_jpeg_size(p), (1200, 800))
            self.assertEqual(get_image_size(p), (1200, 800))
        finally:
            os.unlink(p)

    def test_comments_and_spaced_script_end_tags_are_removed(self):
        self.assertEqual(strip_html("<!-- a > b --><p>Keep</p>"), "Keep")
        self.assertEqual(strip_html("<script>x=1</script ><p>Keep me</p>"), "Keep me")

    def test_png(self):
        p = _write(_png(300, 500))
        try:
            self.assertEqual(get_png_size(p), (300, 500))
            self.assertEqual(get_image_size(p), (300, 500))
        finally:
            os.unlink(p)

    def test_get_image_size_opens_each_header_once(self):
        for payload, dims in (
            (_jpeg(400, 600), (400, 600)),
            (_png(300, 500), (300, 500)),
        ):
            with self.subTest(dims=dims):
                p = _write(payload)
                try:
                    with mock.patch("builtins.open", wraps=open) as opened:
                        self.assertEqual(get_image_size(p), dims)
                    opened.assert_called_once_with(p, "rb")
                finally:
                    os.unlink(p)

    def test_not_an_image(self):
        p = _write(b"not an image at all")
        try:
            self.assertIsNone(get_image_size(p))
        finally:
            os.unlink(p)


class TestHtmlSanitizer(unittest.TestCase):
    def test_strips_tags_and_unescapes_entities(self):
        self.assertEqual(strip_html("<p>Hello <b>world</b>!</p>"), "Hello world !")

    def test_block_tags_become_newlines(self):
        out = strip_html("<div>One</div><div>Two</div>")
        self.assertEqual(out, "One\nTwo")

    def test_script_and_style_dropped(self):
        self.assertEqual(
            strip_html("<style>p{}</style><p>Text</p><script>x()</script>"), "Text"
        )

    def test_entities_and_nbsp(self):
        self.assertEqual(strip_html("A&nbsp;&amp;&nbsp;B"), "A & B")

    def test_empty_and_none(self):
        self.assertEqual(strip_html(None), "")
        self.assertEqual(strip_html(""), "")

    def test_unterminated_script_block_does_not_leak(self):
        # Malformed converter HTML with no closing tag used to leak the
        # whole script body into the plain text.
        self.assertEqual(strip_html("<script>alert(1)"), "")
        self.assertEqual(
            strip_html("<p>Hi</p><style>p{}"),
            "Hi",
        )
        self.assertEqual(strip_html("<p>A</p><script>x()</script><p>B</p>"), "A\nB")


class TestTitleSortQuotePairs(unittest.TestCase):
    """Calibre strips a wrapping quote pair before the article move
    (ebooks/metadata.py quote_pairs); cquarry missed that until the
    2026-09-09 sweep."""

    def test_straight_quote_pair_strips_then_moves_article(self):
        self.assertEqual(title_sort('"The Foo"'), "Foo, The")
        self.assertEqual(title_sort("'Foo'"), "Foo")

    def test_curly_pairs(self):
        self.assertEqual(title_sort("“Foo”"), "Foo")
        self.assertEqual(title_sort("„Foo“"), "Foo")

    def test_unpaired_quote_stays(self):
        self.assertEqual(title_sort('Foo"'), 'Foo"')

    def test_plain_titles_unchanged(self):
        self.assertEqual(title_sort("The Foo"), "Foo, The")
        self.assertEqual(title_sort("Foo"), "Foo")


class TestTagTree(unittest.TestCase):
    def test_builds_nested_dict(self):
        tree = tags_to_tree(["Fiction.Science Fiction.Space", "Fiction.Fantasy"])
        self.assertEqual(
            tree,
            {"Fiction": {"Science Fiction": {"Space": {}}, "Fantasy": {}}},
        )

    def test_handles_empty_and_flat(self):
        self.assertEqual(tags_to_tree([]), {})
        self.assertEqual(tags_to_tree(["NonFic"]), {"NonFic": {}})


class TestNormalizeRating(unittest.TestCase):
    def test_scale_and_unrated_values(self):
        for raw, expected in ((None, None), (0, None), (10, 5.0), (8, 4.0), (5, 2.5)):
            self.assertEqual(normalize_rating(raw), expected)


class TestUnpipeAuthor(unittest.TestCase):
    """unpipe_author: the promoted pipe-flattening display helper (1.25)."""

    def test_pipes_flatten_to_bare_commas(self):
        self.assertEqual(unpipe_author("John Smith|Jane Doe"), "John Smith,Jane Doe")

    def test_plain_names_pass_through(self):
        self.assertEqual(unpipe_author("John Smith"), "John Smith")

    def test_none_safe(self):
        self.assertEqual(unpipe_author(None), "")
        self.assertEqual(unpipe_author(""), "")


class TestIdentifierLink(unittest.TestCase):
    """identifier_link / IDENTIFIER_LINKS: the Open Library canonical map (1.25)."""

    def test_isbn_resolves_to_open_library(self):
        label, url = identifier_link("isbn", "9781841499789")
        self.assertEqual(label, "Open Library")
        self.assertEqual(url, "https://openlibrary.org/isbn/9781841499789")

    def test_type_lookup_is_normalized(self):
        self.assertEqual(identifier_link(" ISBN ", "x"), identifier_link("isbn", "x"))
        self.assertEqual(
            identifier_link("ASIN", "B00X"),
            ("Amazon", "https://www.amazon.com/dp/B00X"),
        )

    def test_unknown_type_is_none(self):
        self.assertIsNone(identifier_link("kobo", "x"))
        self.assertIsNone(identifier_link("", "x"))

    def test_url_and_uri_pass_the_value_through(self):
        self.assertEqual(
            identifier_link("url", "https://a.example"), ("Link", "https://a.example")
        )


class TestAuthorToAuthorSort(unittest.TestCase):
    """author_to_author_sort: upstream's flip under the default tweaks.
    Issue #11: the assembly used to comma-join every flipped token
    ("Kemp, Paul, S."), where upstream puts the comma after the surname
    token only and single-spaces the rest."""

    def test_issue11_shapes_space_the_middle_tokens(self):
        # The eight shapes from issue #11 with Calibre's own stored forms.
        cases = [
            ("Paul S. Kemp", "Kemp, Paul S."),
            ("Erin M. Evans", "Evans, Erin M."),
            ("Robert Lynn Asprin", "Asprin, Robert Lynn"),
            ("Richard Lee Byers", "Byers, Richard Lee"),
            ("A. K. Dewdney", "Dewdney, A. K."),
            ("Gary William Flake", "Flake, Gary William"),
            ("Clifford A. Reiter", "Reiter, Clifford A."),
            ("Carlton Egremont III", "Egremont, Carlton III"),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(author_to_author_sort(name), expected)

    def test_suffixes_ride_behind_the_comma(self):
        # The suffix tokens stay trailing, after the surname's comma.
        self.assertEqual(
            author_to_author_sort("Carlton Egremont III"), "Egremont, Carlton III"
        )
        self.assertEqual(author_to_author_sort("John Smith Jr."), "Smith, John Jr.")
        self.assertEqual(
            author_to_author_sort("John Q. Public Jr. Sr."), "Public, John Q. Jr. Sr."
        )

    def test_two_token_flips_unchanged(self):
        self.assertEqual(author_to_author_sort("Ann Leckie"), "Leckie, Ann")
        self.assertEqual(author_to_author_sort("Lynn Abbey"), "Abbey, Lynn")
        self.assertEqual(author_to_author_sort("Timothy Zahn"), "Zahn, Timothy")

    def test_comma_form_sorts_verbatim(self):
        # Already-sorted inputs (incl. piped-adjacent comma spellings)
        # never re-derive.
        self.assertEqual(author_to_author_sort("Leckie, Ann"), "Leckie, Ann")
        self.assertEqual(
            author_to_author_sort("Stover, Matthew Woodring"),
            "Stover, Matthew Woodring",
        )

    def test_lone_usable_token_drops_prefixes(self):
        # With only one non-prefix token the flip has nothing to join;
        # upstream sorts the bare token, prefixes dropped, suffix kept
        # commaless (the pre-1.29.1 copy returned the original string and
        # comma-joined the suffix).
        self.assertEqual(author_to_author_sort("Dr Plato"), "Plato")
        self.assertEqual(author_to_author_sort("Dr Plato Jr"), "Plato Jr")
        self.assertEqual(author_to_author_sort("Plato"), "Plato")

    def test_copywords_and_degenerate_inputs_sort_verbatim(self):
        self.assertEqual(author_to_author_sort("Acme Inc."), "Acme Inc.")
        self.assertEqual(
            author_to_author_sort("Random House Publishing"), "Publishing, Random House"
        )
        self.assertEqual(author_to_author_sort(None), "")
        self.assertEqual(author_to_author_sort(""), "")

    def test_bracketed_text_dropped_before_the_flip(self):
        self.assertEqual(
            author_to_author_sort("Brandon (the Bold) LaRocque"), "LaRocque, Brandon"
        )

    def test_whitespace_runs_collapse_in_the_flip(self):
        self.assertEqual(author_to_author_sort("  Paul   S.  Kemp  "), "Kemp, Paul S.")


class TestDetectSeriesGapsBounds(unittest.TestCase):
    """Issue #31: the gap walk no longer materializes the whole expected
    set, a year-indexed series answers fast, and a non-finite max_index
    returns no gaps instead of crashing int()."""

    def test_year_indexed_series(self):
        gaps = detect_series_gaps("1,3,5", 2025.0)
        self.assertEqual(gaps[:3], [2, 4, 6])
        # Capped at 1000 entries (issue #184): the year tail used to
        # materialize all 2022; the runs form carries the full truth.
        self.assertEqual(len(gaps), 1000)
        runs = detect_series_gap_runs("1,3,5", 2025.0)
        self.assertEqual(runs[0], (2, 2))
        self.assertEqual(runs[1], (4, 4))
        self.assertEqual(runs[-1], (6, 2025))
        self.assertEqual(sum(end - start + 1 for start, end in runs), 2022)

    def test_non_finite_max_index_returns_no_gaps(self):
        self.assertEqual(detect_series_gaps("1,2", float("inf")), [])
        self.assertEqual(detect_series_gaps("1,2", float("nan")), [])

    def test_title_sort_quote_corners(self):
        # Issue #204, spec section 5 item 24: a wrapping quote pair stays,
        # an unbalanced opening quote stays, and the Dutch article `'n`
        # still moves under its language -- where upstream's own output
        # drops or strays a quote.
        from cquarry.helpers import title_sort

        self.assertEqual(title_sort("'n Boeke"), "'n Boeke")
        self.assertEqual(title_sort('"The Foo'), '"The Foo')
        # Quotes wrapping only part of the title keep both: only a pair
        # wrapping the WHOLE title strips (the rule the helpers implement).
        self.assertEqual(title_sort('"Wrapped" Title'), '"Wrapped" Title')
        self.assertEqual(title_sort("'n Boeke", lang="nld"), "Boeke, 'n")

    def test_present_index_above_max_is_ignored(self):
        # Review pass: the walk must not report gaps past the declared
        # top (the old expected-set subtraction ignored such indices).
        self.assertEqual(detect_series_gaps("5", 3.0), [1, 2, 3])
        self.assertEqual(detect_series_gaps("1,9", 3.0), [2, 3])

    def test_normal_shapes_unchanged(self):
        self.assertEqual(detect_series_gaps("1,2,4", 5.0), [3, 5])
        self.assertEqual(detect_series_gaps("1,2,3", 3.0), [])
        self.assertEqual(detect_series_gaps("2,3", 3.0), [1])


class TestLanguageAwareTitleSort(unittest.TestCase):
    """Issue #35: language-aware title_sort honoring per_language_title_sort_articles
    and title_series_sorting (upstream ebooks/metadata/__init__.py:155-236)."""

    def test_french_german_spanish_articles(self):
        self.assertEqual(title_sort("Le Petit Prince", lang="fra"), "Petit Prince, Le")
        self.assertEqual(title_sort("L'Étranger", lang="fra"), "Étranger, L'")
        self.assertEqual(title_sort("Der Prozess", lang="deu"), "Prozess, Der")
        self.assertEqual(title_sort("Der Prozess", lang="de"), "Prozess, Der")
        self.assertEqual(title_sort("Der Prozess", lang="German"), "Prozess, Der")
        self.assertEqual(title_sort("El Quijote", lang="spa"), "Quijote, El")

    def test_title_sort_with_no_articles_handles_empty_titles(self):
        self.assertEqual(title_sort("   ", lang="pol"), "")
        self.assertEqual(title_sort('""', lang="pol"), "")
        self.assertIsNone(get_title_sort_pat("pol").search(""))

    def test_polish_explicit_empty_does_not_fall_back_to_english(self):
        self.assertEqual(title_sort("A Polish Title", lang="pol"), "A Polish Title")
        self.assertEqual(title_sort("The Polish Book", lang="pol"), "The Polish Book")

    def test_strictly_alphabetic_skips_article_move(self):
        self.assertEqual(
            title_sort("The Hobbit", order="strictly_alphabetic"), "The Hobbit"
        )

    def test_custom_articles_override_and_invalid_regex_fallback(self):
        self.assertEqual(
            title_sort("Ye Olde Book", lang="eng", articles={"eng": (r"Ye\s+",)}),
            "Olde Book, Ye",
        )
        # Explicit empty override disables stripping for English too.
        self.assertEqual(
            title_sort("The Book", lang="eng", articles={"eng": ()}), "The Book"
        )
        # Invalid regex falls back safely to English defaults.
        self.assertEqual(
            title_sort("The Book", lang="eng", articles={"eng": ("[unclosed",)}),
            "Book, The",
        )


class TestTitleSortPattern(unittest.TestCase):
    def test_language_aliases_and_fallback(self):
        for lang in ("fr", "French", "fra"):
            with self.subTest(lang=lang):
                self.assertIsNotNone(get_title_sort_pat(lang).match("Le livre"))
        self.assertIsNotNone(get_title_sort_pat("unknown").match("The Book"))
        self.assertIsNone(get_title_sort_pat("pol").match("The Book"))

    def test_article_override_and_invalid_pattern(self):
        self.assertIsNotNone(
            get_title_sort_pat("en", {"eng": [r"Some\s+"]}).match("Some Book")
        )
        self.assertIsNone(get_title_sort_pat("en", {"eng": []}).match("The Book"))
        self.assertIsNotNone(get_title_sort_pat("en", {"eng": ["("]}).match("The Book"))


class TestSafeDataRelpath(unittest.TestCase):
    def test_normalizes_components(self):
        self.assertEqual(
            safe_data_relpath(r"images\cover.jpg"), ["images", "cover.jpg"]
        )

    def test_refuses_unsafe_components(self):
        for value in ("", "/file", "./file", "../file", "a//b", "a/", None, 1):
            with self.subTest(value=value):
                self.assertIsNone(safe_data_relpath(value))


class TestSeriesGapCap(unittest.TestCase):
    """Issue #322: the cap applies before a run is expanded."""

    def test_huge_index_allocates_only_the_cap(self):
        import tracemalloc

        from cquarry.helpers import detect_series_gaps

        for top in (3_000_000.0, 10_000_000.0):
            tracemalloc.start()
            try:
                gaps = detect_series_gaps("1.0", top)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(gaps, list(range(2, 1002)))
            self.assertLess(peak, 1_000_000)

    def test_cap_spans_runs_and_refuses_nothing_below_one(self):
        from cquarry.helpers import detect_series_gaps

        self.assertEqual(detect_series_gaps("3,6", 9.0, cap=4), [1, 2, 4, 5])
        self.assertEqual(detect_series_gaps("3,6", 9.0, cap=3), [1, 2, 4])
        for cap in (0, -1):
            self.assertEqual(detect_series_gaps("1.0", 3_000_000.0, cap=cap), [])


if __name__ == "__main__":
    unittest.main()
