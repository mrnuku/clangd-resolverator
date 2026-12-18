from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from clangd_rslvr.fragments import Fragment, expand, inclusion, overlay


class FragmentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.parent = self.root / "main.cpp"
        self.path = self.root / "detail" / "method.inl"
        self.path.parent.mkdir()
        self.path.write_text("void A::f() {}\n")
        self.source = 'struct A { void f(); };\n#include "detail/method.inl"\nint tail;\n'
        self.parent.write_text(self.source)

    def test_exact_unique_include_and_invalidation(self):
        cache = {}
        sources = {self.parent}
        self.assertEqual(inclusion(sources, self.root, self.path, cache), (self.parent, 1))
        other = self.root / "other.cpp"
        other.write_text(self.source)
        sources.add(other)
        self.assertIsNone(inclusion(sources, self.root, self.path, cache))
        other.write_text('#include "elsewhere/method.inl"\n')
        cache[other] = (-1, cache[other][1])
        self.assertEqual(inclusion(sources, self.root, self.path, cache), (self.parent, 1))

    def test_local_include_and_trailing_newline(self):
        header = self.path.parent / "dep.h"
        header.touch()
        text = '#include "dep.h"\nvoid A::f() {}'
        result = expand(self.parent, self.source, 1, self.path, text)
        self.assertIn(f'#include "{header.as_posix()}"\nvoid A::f() {{}}\nint tail;', result)
        with self.assertRaises(ValueError):
            expand(self.parent, self.source, 0, self.path, text)

    def test_restore_even_when_request_fails(self):
        client = Mock(opened={self.parent: (3, self.source)})
        with self.assertRaises(RuntimeError):
            with overlay(client, self.parent, "temporary"):
                self.assertEqual(client.opened[self.parent], (4, "temporary"))
                raise RuntimeError()
        self.assertEqual(client.opened[self.parent], (5, self.source))
        self.assertEqual(client.notify.call_args.args[1]["contentChanges"], [{"text": self.source}])
        self.assertEqual(self.parent.read_text(), self.source)

    def test_utf8_projection(self):
        client = Mock(position_encoding="utf-8")
        view = Fragment(SimpleNamespace(root=self.root, client=client), self.parent, 11, "π();\n")
        client.request.return_value = []
        view.query(dict(operation="symbol-info", line=1, column=2))
        pos = client.request.call_args.args[1]["position"]
        self.assertEqual(pos, dict(line=11, character=2))
        self.assertEqual(view.position(view.uri, pos), dict(line=1, column=2))
        client.request.return_value = {"range": {"start": pos, "end": dict(line=11, character=5)}}
        tree = view.query(dict(operation="ast", startLine=1, startColumn=2, endLine=1, endColumn=5))
        self.assertEqual(tree["range"]["end"], dict(line=1, column=5))
        self.assertEqual(client.request.call_args.args[1]["range"]["start"], pos)
