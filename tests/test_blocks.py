import unittest

from clangd_rslvr.blocks import digest, resolve, selected, tokens


class BlockTests(unittest.TestCase):
    def test_anchors_keep_changed_lines_and_all_relocations(self):
        lines = ["changed", "moved", "moved", "unrelated"]
        anchors = [dict(kind="If", line=1, fingerprint=digest(["moved"]))]
        def hits(kind):
            return [i for i, line in enumerate(lines, 1)
                    if selected(anchors, kind, lines, (i, 1), (i, len(line) + 1))]
        self.assertEqual(hits("If"), [1, 2, 3])
        self.assertEqual(hits("Else"), [])
        self.assertTrue(selected([], "If", lines, (4, 1), (4, 10)))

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
