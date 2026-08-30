import unittest

from clangd_rslvr.text import from_lsp_character, to_lsp_position


class PositionTests(unittest.TestCase):
    def test_utf_encodings_round_trip_unicode_columns(self):
        text = "a😀b\n"
        for encoding, expected in (("utf-8", 5), ("utf-16", 3), ("utf-32", 2)):
            position = to_lsp_position(text, 1, 3, encoding)
            self.assertEqual(position, {"line": 0, "character": expected})
            self.assertEqual(from_lsp_character(text, 0, expected, encoding), 3)

    def test_invalid_line_and_column_are_rejected(self):
        with self.assertRaises(ValueError):
            to_lsp_position("x", 2, 1, "utf-16")
        with self.assertRaises(ValueError):
            to_lsp_position("x", 1, 3, "utf-16")


if __name__ == "__main__":
    unittest.main()
