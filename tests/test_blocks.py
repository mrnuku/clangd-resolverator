import unittest

from clangd_rslvr.blocks import resolve, tokens


class BlockTests(unittest.TestCase):
    def test_tokens(self):
        self.assertEqual(tokens('π++/* x */; // a\r\n "a b"'), tokens('π ++ ;"a b"'))
        self.assertNotEqual(tokens("a ++ b"), tokens("a + + b"))
        self.assertNotEqual(tokens("a >= 1"), tokens("a > 1"))
        self.assertNotEqual(tokens('R"(/*x*/)"'), tokens('R"(/*y*/)"'))

    def test_resolution(self):
        old = dict(file="f", usr="x", function="f", context=[], line=2, column=1, endLine=3,
                   endColumn=3, kind="If", fingerprint="x", before="1", after="2", provisional=False)
        for changes, status in [({}, "unchanged"), (dict(line=1), "relocated"),
                                (dict(file="b"), "relocated"), (dict(usr="y"), "extracted"),
                                (dict(context=["Else"]), "modified"), (dict(fingerprint="z"), "modified"),
                                (dict(provisional=True), "unavailable")]:
            self.assertEqual(resolve(old, [dict(old, **changes)])["status"], status)
        self.assertEqual(resolve(old, [old, old])["status"], "ambiguous")
        self.assertEqual(resolve(old, [])["status"], "missing")
