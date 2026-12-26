import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from clangd_rslvr.discovery import DiscoveryError, find_clangd
from clangd_rslvr.sourcemap.symbols import SymbolIndex

try:
    CLANGD = find_clangd()
    SCANNER = CLANGD.with_name("clang-scan-deps" + CLANGD.suffix).is_file()
except DiscoveryError:
    SCANNER = False


class ProfileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.index = SymbolIndex(self.root / "state")
        self.addCleanup(lambda: self.index.close())
        self.db = self.root / "compile_commands.json"
        self.rows = [dict(directory=str(self.root), file="a.cpp",
                          arguments=["clang++", "-D" + mode, "-c", "a.cpp"])
                     for mode in ("SERVER", "CLIENT")]
        self.db.write_text(json.dumps(self.rows))
        self.base = dict(root=self.root, project="demo", revision="123")
        for target in ("SERVER", "CLIENT"):
            self.request("context-ingest", **self.base, match="-D" + target, profile=target)

    def request(self, operation, **options):
        return self.index.request(dict(operation=operation, **options))

    def test_select(self):
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.request("context-select", file="a.cpp")
        both = self.request("context-ingest", **self.base, profile="both", expectedUnits=3)
        self.assertEqual((both["files"], both["contexts"]), (1, 2))
        profile, = self.request("context-coverage", profile="both")["profiles"]
        self.assertEqual((profile["missing"], profile["ambiguous"]), (1, 1))
        first = self.request("context-select", context=profile["units"][0]["context"])
        self.assertTrue(first["current"])
        self.db.write_text("[]")
        self.assertFalse(self.request("context-select", context=first["context"])["current"])
        self.db.unlink()
        profile, = self.request("context-coverage", profile="both")["profiles"]
        self.assertEqual(profile["stale"], 2)

    @unittest.skipUnless(SCANNER, "requires matching clang-scan-deps and clangd")
    def test_profiles(self):
        (self.root / "leaf.h").write_text("constexpr int value = 2;\n")
        (self.root / "header.h").write_text(
            '#include "leaf.h"\nstruct Pair { int size; };\n'
            'inline int fromHeader(){ return value; }\n')
        (self.root / "extra.inl").write_text("int extra(){ return 3; }\n")
        (self.root / "a.cpp").write_text(
            '#include "header.h"\n#include "extra.inl"\n'
            "struct A { virtual int run()=0; };\n"
            "struct B : A { int run() override { return 1; } };\n"
            "#ifdef SERVER\nint event(){ return 1; }\n#endif\n"
            "int move(Pair p){\n#ifdef SERVER\n if(p.size) return event();\n#endif\n"
            " return fromHeader() + extra();\n}\n")
        for target in ("SERVER", "CLIENT"):
            scan = self.request("symbol-scan", profile=target, files=["header.h", "extra.inl"])
            self.assertTrue(scan["confirmed"], scan["diagnostics"])
        self.index.close()
        self.index = SymbolIndex(self.root / "state")
        with patch("clangd_rslvr.sourcemap.symbols.find_clangd", side_effect=AssertionError):
            for target in ("SERVER", "CLIENT", "CLIENT", "SERVER"):
                answer = self.request("symbol-query", profile=target)
                data = {s["name"]: s for s in answer["symbols"]}
                self.assertTrue(answer["fresh"])
                self.assertIn("size", list(data))
                self.assertTrue(data["extra"]["blocks"])
                self.assertTrue(data["fromHeader"]["blocks"])
                self.assertIn(data["move"]["usr"], data["extra"]["callers"])
                self.assertTrue(any(s["overrides"] for s in answer["symbols"]))
                self.assertEqual(target == "SERVER", "event" in data)
                if target == "SERVER":
                    self.assertIn(data["event"]["usr"], data["move"]["callees"])
                    self.assertIn(data["size"]["usr"], data["move"]["state"])
                    self.assertTrue(data["move"]["guards"])
                    refs = self.request("symbol-query", profile=target, refersTo=data["size"]["usr"])
                    self.assertEqual([s["name"] for s in refs["symbols"]], ["move"])
                    by_id = self.request("symbol-query", id=data["event"]["id"])
                    self.assertEqual(by_id["symbols"], [data["event"]])
        self.rows[0]["arguments"][1] = "-DOTHER"
        self.db.write_text(json.dumps(self.rows))
        self.assertFalse(self.request("symbol-query", profile="SERVER")["fresh"])
        self.assertTrue(self.request("symbol-query", profile="CLIENT")["fresh"])
        self.assertEqual(len(self.request("symbol-invalidate")["contexts"]), 1)
        (self.root / "leaf.h").write_text("constexpr int value = 4;\n")
        stale = self.request("symbol-query", profile="CLIENT")
        self.assertFalse(stale["fresh"])
        self.assertEqual(stale["symbols"], [])

    @unittest.skipUnless(SCANNER, "requires matching clang-scan-deps and clangd")
    def test_incremental_matches_clean(self):
        src = self.root / "a.cpp"
        header = self.root / "policy.h"
        header.write_text("constexpr int cutoff = 2;\n")
        src.write_text(
            '#include "policy.h"\nint first(){return 1;}\nint second(){return 2;}\n'
            'int choose(int x){if(x < cutoff) return first(); return second();}\n')
        args = dict(profile="SERVER")
        self.request("symbol-scan", **args)

        def compare_against_clean():
            self.assertFalse(self.request("symbol-query", **args)["fresh"])
            profile = dict(operation="context-ingest", **self.base, **args, match="-DSERVER")
            self.index.request(profile)
            self.request("symbol-scan", **args)
            incremental = self.request("symbol-query", **args)
            with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                clean = SymbolIndex(tmp)
                try:
                    clean.request(profile)
                    clean.request(dict(operation="symbol-scan", **args))
                    baseline = clean.request(dict(operation="symbol-query", **args))
                    self.assertTrue(baseline["confirmed"])
                    self.assertEqual(incremental["symbols"], baseline["symbols"])
                finally:
                    clean.close()

        for previous, replacement in (("return 1", "return 3"),
                                      ("x < cutoff", "x > cutoff"),
                                      ("return first()", "return second()")):
            src.write_text(src.read_text().replace(previous, replacement))
            compare_against_clean()
        header.write_text("constexpr int cutoff = 4;\n")
        compare_against_clean()
        self.rows[0]["arguments"][1] = "-DSERVER=2"
        self.db.write_text(json.dumps(self.rows))
        compare_against_clean()
        self.rows[0]["arguments"][0] = "clang"
        self.db.write_text(json.dumps(self.rows))
        compare_against_clean()

    @unittest.skipUnless(SCANNER, "requires matching clang-scan-deps and clangd")
    def test_mid_scan_rejection(self):
        src = self.root / "a.cpp"
        src.write_text("int foo;\n")

        def mutate(*args):
            src.write_text("int bar;\n")
            return []

        with patch("clangd_rslvr.sourcemap.symbols._scan", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "changed during scan"):
                self.request("symbol-scan", profile="SERVER")
        self.assertEqual(self.request("symbol-query", profile="SERVER")["status"], "unscanned")
        probe = self.request("context-probe", profile="SERVER",
                             items=[dict(operation="symbol-info", line=1, column=5)])
        self.assertEqual(probe["results"][0][0]["name"], "bar")
        report, = self.request("context-coverage", profile="SERVER")["profiles"]
        self.assertEqual(report["confirmed"], 1)
