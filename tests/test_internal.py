"""The private helpers every evidence module shares (issue #596)."""

import hashlib
import unittest

from cquarry._internal import annotation_cfis, require_int, text_sha256


class TestInternalHelpers(unittest.TestCase):
    def test_text_sha256_names_the_field_it_cannot_encode(self):
        self.assertEqual(
            text_sha256("caf\u00e9"), hashlib.sha256(b"caf\xc3\xa9").hexdigest()
        )
        with self.assertRaisesRegex(ValueError, "^note is not encodable") as caught:
            text_sha256("a\ud800", field="note")
        self.assertNotIsInstance(caught.exception, UnicodeError)

    def test_require_int(self):
        self.assertEqual(require_int(0, "n", min_value=0), 0)
        self.assertEqual(require_int(-3, "n"), -3)
        for bad in (True, 1.0, "1", None):
            with self.subTest(bad=bad), self.assertRaisesRegex(TypeError, "^n must be"):
                require_int(bad, "n")
        with self.assertRaisesRegex(ValueError, "n must be >= 1"):
            require_int(0, "n", min_value=1)

    def test_annotation_cfis(self):
        data = {"start_cfi": "s", "end_cfi": "", "pos": "p", "cfi": 4}
        for kind, expected in (
            ("highlight", ("s",)),
            ("bookmark", ("p",)),
            ("last-read", ("s", "p")),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(annotation_cfis(kind, data), expected)
        self.assertEqual(annotation_cfis("highlight", "not a dict"), ())


if __name__ == "__main__":
    unittest.main()
