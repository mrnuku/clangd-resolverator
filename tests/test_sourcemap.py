"""Exercise the reusable analysis API without project files or a running server."""
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from clangd_rslvr.sourcemap import ownership, reconcile, sharing, store


class SourceMapTests(unittest.TestCase):
    def test_moved_edited_definition_with_nested_target(self):
        from clangd_rslvr.blocks import selected
        symbol = "a.cpp:run"
        index = {symbol: [("a.cpp", 3, "run")]}
        old = dict(file="a.cpp", function="run", line=1, column=1, endLine=2, endColumn=2,
                   kind="Function", context=[], fingerprint="old", usr="run", provisional=False)
        branch = dict(old, kind="If", line=2, context=["Function"], fingerprint="branch")
        targets = [(key, dict(symbol=symbol, descriptor=d)) for key, d in (("body", old), ("if", branch))]

        def worker(batch):
            task, = batch
            self.assertEqual(task["operation"], "block-list")
            lines = ["", "", "edited"]
            self.assertTrue(selected(task["anchors"], "Function", lines, (3, 1), (3, 7)))
            self.assertFalse(selected(task["anchors"], "If", lines, (3, 1), (3, 7)))
            return [[dict(old, line=3, endLine=4, usr=identity, fingerprint="edited"), branch]]

        for identity, status in (("run", "modified"), ("other", "missing")):
            for order in (targets, targets[::-1]):
                result = reconcile.inspect_targets(order, index, worker)
                self.assertEqual(result["body"][0]["status"], status)
                self.assertEqual(result["if"][0]["status"], "unchanged")

    def test_fragment_roundtrip(self):
        row = dict(id="ui.alpha", area="ui", history=[{"note": "é" * 100}] * 40)
        register = dict(schema=5, responsibilities=[row])
        with tempfile.TemporaryDirectory() as work, patch.object(store, "MAX_BYTES", 1024):
            path = Path(work)
            store.write(path, register, split=("ui",))
            self.assertTrue((path / "ui-a-f.json").exists())
            self.assertEqual(store.load(path, split=("ui",)), register)
            self.assertEqual(store.load(path, split=("ui",), project=lambda r: r["id"])["responsibilities"],
                             ["ui.alpha"])

    def test_isolated_workers(self):
        barrier = Barrier(2, timeout=5)
        seen = []

        def worker(batch):
            seen.append({task["file"] for task in batch})
            barrier.wait()
            return [dict(status="unavailable", line=task["line"]) for task in batch]

        targets = []
        index = {}
        for n, file in enumerate(["b.cpp", "a.cpp", "b.cpp"], 1):
            symbol = f"{file}:f{n}"
            index[symbol] = [(file, n, "")]
            descriptor = dict(file=file, line=n, column=1, kind="Function", context=[], fingerprint=str(n))
            targets.append((str(n), dict(symbol=symbol, descriptor=descriptor)))
        with patch.object(Path, "is_file", return_value=True):
            result = reconcile.inspect_targets(targets, index, worker, additional_workers=[worker])
        self.assertCountEqual(seen, [{"a.cpp"}, {"b.cpp"}])
        self.assertEqual([entries[0]["line"] for entries in result.values()], [1, 2, 3])

    def test_dispatch_edge(self):
        old = dict(usr="x", dependencies=[dict(name="platform", usr="y")])
        groups = [("a", [{"descriptor": old}]), ("b", [{"descriptor": dict(usr="y")}])]
        results = {"a": [dict(status="modified", current=old, changed=["fingerprint"])]}
        self.assertEqual(reconcile.sharing_impacts(groups, results, set()), set())
        self.assertEqual(reconcile.sharing_impacts(groups, results, {"platform"}), {("a", 1), ("b", 1)})

    def test_range_membership(self):
        descriptor = dict(file="lib/ui.cpp", usr="f", line=1, column=1, endLine=3, endColumn=1,
                          kind="Function", fingerprint="abc", provisional=False)
        groups = [(key, "ui", "render", [key],
                   [dict(symbol="lib/ui.cpp:f", descriptor=descriptor, sharing=dict(variants=[key]))])
                  for key in ("desktop", "mobile")]
        results = {key: [dict(status="unchanged")] for key, *_ in groups}
        rows = sharing.inventory(groups, results, lambda v: v[0])
        report = ownership.inventory(rows, "lib", ["common", "desktop", "mobile"])
        self.assertEqual(report["resolvedRanges"], 1)
        self.assertEqual(report["fileCounts"], {"mixed": 1})
        self.assertEqual(report["targets"], 2)

    def test_variant_boundaries_and_cycle(self):
        def target(usr, dep):
            return [dict(descriptor=dict(file="a.cpp", line=1, endLine=3, usr=usr, dependencies=[dict(usr=dep)]))]

        groups = [("a", "ui.draw", ["one", "two"], target("draw", "menu")),
                  ("b", "ui.menu", ["one"], target("menu", "draw"))]
        rows = reconcile.impacts(groups, {"a": [dict(status="missing")]})
        self.assertEqual([(r["variant"], r["chain"]) for r in rows],
                         [("one", ["a"]), ("one", ["a", "b"]), ("two", ["a"])])
        self.assertNotIn("structure", rows[1]["axes"])
