import json
from pathlib import Path
import tempfile
import unittest

from clangd_rslvr.discovery import DiscoveryError, find_clangd
from clangd_rslvr.engine import AnalysisEngine
from clangd_rslvr.lsp import LspClient
from clangd_rslvr.workspace import TransactionManager


try:
    CLANGD = find_clangd()
except DiscoveryError:
    CLANGD = None


@unittest.skipUnless(CLANGD, "clangd is not installed")
class RealClangdTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "fixture"
        self.root.mkdir()
        (self.root / "widget.hpp").write_text(
            "#pragma once\n"
            "struct Base { virtual int compute(int value) const = 0; };\n"
            "struct Derived final : Base { int compute(int value) const override; };\n",
            encoding="utf-8")
        (self.root / "widget.cpp").write_text(
            '#include "widget.hpp"\nint Derived::compute(int value) const { return value + 1; }\n',
            encoding="utf-8")
        (self.root / "main.cpp").write_text(
            '#include "widget.hpp"\nint main() {\n  Derived item;\n  return item.compute(4);\n}\n',
            encoding="utf-8")
        database = self.root / "compile_commands.json"
        entries = []
        for name in ("main.cpp", "widget.cpp"):
            entries.append({"directory": str(self.root), "file": str(self.root / name),
                            "arguments": ["clang++", "-std=c++20", f"-I{self.root}",
                                          "-c", str(self.root / name)]})
        database.write_text(json.dumps(entries), encoding="utf-8")
        self.client = LspClient(CLANGD, self.root, database, timeout=30)
        self.client.initialize()
        self.transactions = TransactionManager(
            self.root, Path(self.temporary.name) / "transactions", self.client.position_encoding)
        self.engine = AnalysisEngine(self.client, self.transactions)

    def test_blocks(self):
        (self.root / "main.cpp").write_text(
            "int f(int x) {\n if(x){ return 1; } else if(!x){ return 2; }\n return 0;\n}\n",
            encoding="utf-8")
        blocks = self.engine.query(dict(operation="block-at", file="main.cpp", line=2, column=37))
        self.assertEqual([b["kind"] for b in blocks].count("If"), 1)
        self.assertIn("Else", next(b for b in blocks if b["kind"] == "If")["context"])
        self.assertTrue(blocks[0]["usr"])
        self.assertEqual(blocks[0]["function"], "f")

    def test_block_batch(self):
        items = [dict(operation="block-dependencies", file="main.cpp", line=4, column=15)]
        blocks = self.engine.query(dict(operation="block-batch", items=items))[0]
        self.assertTrue(any("compute" in r["usr"] for r in blocks[0]["dependencies"]))
        self.assertEqual(self.engine.query(dict(operation="block-diff", descriptor=blocks[0]))["status"],
                         "unchanged")
        with self.assertRaises(ValueError):
            self.engine.query(dict(operation="block-batch", items=[dict(operation="raw")]))

    def test_transitive_header_provenance(self):
        (self.root / "main.cpp").write_text('#include "actor.hpp"\n', encoding="utf-8")
        actor = self.root / "actor.hpp"
        actor.write_text('#include "rules/weapon.h"\n', encoding="utf-8")
        rules = self.root / "rules"
        rules.mkdir()
        (rules / "weapon.h").write_text('#include "../actor.hpp"\n#include "damage.h"\n', encoding="utf-8")
        for file in (rules / "damage.h", self.root / "damage.h"):
            file.write_text("inline int damage(){return 5;}\n", encoding="utf-8")
        query = dict(operation="block-at", file="rules/damage.h", line=1, column=1)
        block = self.engine.query(query)[0]
        self.assertFalse(block["provisional"])
        self.assertTrue(self.engine.query(dict(query, file="damage.h"))[0]["provisional"])
        actor.write_text("// weapon removed\n", encoding="utf-8")
        self.assertTrue(self.engine.query(query)[0]["provisional"])
        self.assertEqual(self.engine.query(dict(operation="block-diff", descriptor=block))["status"],
                         "unavailable")

    def test_header_included_by_fragment(self):
        src = self.root / "main.cpp"
        src.write_text('#include "part.inl"\n', encoding="utf-8")
        part = self.root / "part.inl"
        part.write_text('#include "part.inl"\n#include "rules.h"\n', encoding="utf-8")
        (self.root / "rules.h").write_text("inline int rule(){return 1;}\n", encoding="utf-8")
        query = dict(operation="block-list", file="rules.h")
        self.assertFalse(self.engine.query(query)[0]["provisional"])
        part.unlink()
        self.assertTrue(self.engine.query(query)[0]["provisional"])

    def test_edit_and_relocate(self):
        path = self.root / "main.cpp"
        initial = ("int f(int x) {\n if(x){ return 1; } else if(!x){ return 2; }\n"
                   " ++x;\n x += 2;\n return x;\n}\n")
        path.write_bytes(initial.encode())
        blocks = self.engine.query(dict(operation="block-list", file="main.cpp", line=3, endLine=4))
        arms = [b for b in blocks if b["kind"] == "If"]
        span = next(b for b in blocks if b["kind"] == "Statements")
        self.assertEqual(span["width"], 2)

        def status(block):
            return self.engine.query(dict(operation="block-diff", descriptor=block))["status"]

        path.write_bytes(("// π\r\n" + initial.replace("return 2", "return 3").replace("\n", "\r\n")).encode())
        self.assertEqual(status(arms[0]), "relocated")
        self.assertEqual(status(arms[1]), "modified")
        self.assertEqual(status(span), "relocated")
        path.write_bytes(initial.replace("int f(", "int g(").encode())
        self.assertEqual(status(arms[0]), "extracted")
        path.write_bytes(b"int g() { return 1; }\n")
        self.assertEqual(status(arms[0]), "missing")

    def test_switch_and_inactive_branch(self):
        path = self.root / "main.cpp"
        path.write_bytes(b"#define PICK 4\n#if 0\nint skipped() {return 1;}\n#endif\n"
                         b"int f(int x){ switch(x){ case PICK: ++x;\n break;\n default: return 1; }return x; }\n")
        blocks = self.engine.query(dict(operation="block-list", file="main.cpp"))
        self.assertEqual({b["function"] for b in blocks}, {"f"})
        self.assertEqual(next(b["endLine"] for b in blocks if b["kind"] == "Case"), 6)

    def tearDown(self):
        self.client.close()
        self.temporary.cleanup()

    def _column(self, file, line, token):
        text = (self.root / file).read_text(encoding="utf-8").splitlines()[line - 1]
        return text.index(token) + 1

    def test_navigation_ast_hierarchy_and_refactor_transaction(self):
        # Populate the implementation index explicitly; background indexing is asynchronous.
        self.engine.query({"operation": "diagnostics", "file": "widget.cpp"})
        column = self._column("main.cpp", 4, "compute")
        position = {"file": "main.cpp", "line": 4, "column": column}
        definitions = self.engine.query({"operation": "definition", **position})
        self.assertTrue(any(value["path"] == "widget.cpp" for value in definitions))
        references = self.engine.query({"operation": "references", **position})
        self.assertGreaterEqual(len(references), 2)
        calls = self.engine.query({"operation": "calls", **position, "direction": "both"})
        self.assertTrue(calls["nodes"])
        derived_column = self._column("widget.hpp", 3, "Derived")
        hierarchy = self.engine.query({"operation": "types", "file": "widget.hpp",
                                       "line": 3, "column": derived_column,
                                       "direction": "both"})
        self.assertTrue(hierarchy)
        ast = self.engine.query({"operation": "ast", "file": "main.cpp",
                                 "startLine": 4, "startColumn": 3,
                                 "endLine": 4, "endColumn": 26})
        self.assertIsInstance(ast, dict)
        switched = self.engine.query({"operation": "switch-source-header", "file": "widget.cpp"})
        self.assertEqual(switched["path"], "widget.hpp")
        transaction = self.engine.query({"operation": "rename", **position,
                                         "newName": "evaluate"})
        self.assertEqual(transaction["status"], "preview")
        self.transactions.apply(transaction["id"])
        self.assertIn("evaluate", (self.root / "main.cpp").read_text(encoding="utf-8"))
        self.transactions.undo(transaction["id"])
        self.assertIn("compute", (self.root / "main.cpp").read_text(encoding="utf-8"))

    def test_diagnostics_follow_source_edits_without_cached_success(self):
        file = self.root / "main.cpp"
        original = file.read_text(encoding="utf-8")
        query = {"operation": "diagnostics", "file": "main.cpp"}
        first = self.engine.query(query)
        self.assertFalse(any(d.get("severity") == 1 for d in first["diagnostics"]))
        file.write_text(original.replace("item.compute(4)", "item.missing(4)"), encoding="utf-8")
        broken = self.engine.query(query)
        self.assertTrue(any(d.get("severity") == 1 for d in broken["diagnostics"]))
        self.assertGreater(broken["version"], first["version"])
        file.write_text(original, encoding="utf-8")
        restored = self.engine.query(query)
        self.assertFalse(any(d.get("severity") == 1 for d in restored["diagnostics"]))
        self.assertGreater(restored["version"], broken["version"])

    def test_diagnostics_refresh_an_unchanged_source_after_header_edit(self):
        import os
        header = self.root / "widget.hpp"
        original = header.read_text(encoding="utf-8")
        modified = header.stat().st_mtime
        query = {"operation": "diagnostics", "file": "main.cpp"}
        first = self.engine.query(query)
        self.assertFalse(any(d.get("severity") == 1 for d in first["diagnostics"]))
        header.write_text(original.replace("compute", "different"), encoding="utf-8")
        os.utime(header, (modified + 2, modified + 2))
        broken = self.engine.query(query)
        self.assertTrue(any(d.get("severity") == 1 for d in broken["diagnostics"]))
        header.write_text(original, encoding="utf-8")
        os.utime(header, (modified + 4, modified + 4))
        restored = self.engine.query(query)
        self.assertFalse(any(d.get("severity") == 1 for d in restored["diagnostics"]))

    def test_semantic_tokens_diagnostics_and_format_preview(self):
        tokens = self.engine.query({"operation": "semantic-tokens", "file": "main.cpp",
                                    "startLine": 1, "startColumn": 1,
                                    "endLine": 5, "endColumn": 2})
        self.assertTrue(tokens["tokens"])
        diagnostics = self.engine.query({"operation": "diagnostics", "file": "main.cpp"})
        self.assertIn("diagnostics", diagnostics)
        transaction = self.engine.query({"operation": "format", "file": "main.cpp"})
        self.assertEqual(transaction["status"], "preview")


if __name__ == "__main__":
    unittest.main()
