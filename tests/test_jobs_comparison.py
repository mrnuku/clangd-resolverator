"""Synthetic file scans and cross-project recognition holdouts."""
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import tempfile
from threading import Barrier
import unittest

from clangd_rslvr.sourcemap import comparison, jobs


class JobTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "workflows.sqlite"
        self.files = {"b.cc": 2, "a.cc": 1}

    def scan(self, job, *workers, **options):
        return jobs.run_job(self.path, job, "snapshot", self.files,
                            [jobs.Worker(str(n), "snapshot", 10, w) for n, w in enumerate(workers)],
                            memory_budget=options.pop("memory_budget", 20), **options)

    def test_resume_retry_profile_and_memory(self):
        def scan(file, data):
            with jobs.profile("ast"):
                return data + 1

        def interrupt(status):
            self.assertEqual(status["completed"], 1)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.scan("one", scan, scan, progress=interrupt, memory_budget=10)
        self.assertEqual(jobs.status(self.path, "one")["queued"], 1)
        attempts = []

        def flaky(file, data):
            attempts.append(file)
            if len(attempts) == 1:
                raise TimeoutError("busy")
            return scan(file, data)

        report = self.scan("one", flaky)
        self.assertEqual(attempts, ["b.cc", "b.cc"])
        self.assertEqual(report["status"]["cached"], 1)
        self.assertEqual(report["status"]["retried"], 1)
        self.assertGreater(report["status"]["peakBytes"], 0)
        self.assertGreater(report["status"]["elapsed"], 0)
        self.assertEqual(report["timings"][0][1], "ast")
        barrier = Barrier(2, timeout=5)

        def parallel(file, data):
            barrier.wait()
            return scan(file, data)

        self.assertEqual(self.scan("two", parallel, parallel)["results"], report["results"])
        self.assertEqual(self.scan("one", scan)["status"]["cached"], 2)
        self.files["b.cc"] = 3
        with self.assertRaisesRegex(ValueError, "changed"):
            self.scan("one", scan)

    def test_reclaim_expired_and_retry_exhausted(self):
        def error(file, data):
            raise OSError("offline")

        report = self.scan("one", error, retries=0)
        self.assertEqual(report["status"]["failed"], 2)
        self.assertIn("offline", report["errors"]["a.cc"])
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        with db:
            db.execute("UPDATE jobs SET owner='expired', expiry=1")
            db.execute("UPDATE tasks SET state='active'")
        self.assertEqual(self.scan("one", lambda f, x: x)["status"]["completed"], 2)
        self.assertEqual(db.execute("SELECT count(*) FROM events WHERE error IS NOT NULL").fetchone()[0], 2)
        with self.assertRaisesRegex(ValueError, "memory budget"):
            self.scan("one", error, memory_budget=1)

    def test_process_exit_and_reclaim(self):
        # _exit skips Python cleanup, leaving the second task active on disk.
        script = """
import os, sys
sys.path.insert(0, sys.argv[2])
from clangd_rslvr.sourcemap.jobs import run_job, Worker
def scan(file, data):
    if file == 'b.cc':
        os._exit(37)
    return data
run_job(sys.argv[1], 'restart', 'snapshot', {'a.cc': 1, 'b.cc': 2},
        [Worker('0', 'snapshot', 10, scan)], memory_budget=10, lease_seconds=.2)
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.path),
                                 str(Path(jobs.__file__).resolve().parents[2])], timeout=10)
        self.assertEqual(result.returncode, 37)
        before = jobs.status(self.path, "restart")
        self.assertEqual(before["completed"], 1)
        self.assertEqual(before["active"], ["b.cc"])
        time.sleep(max(0, before["leaseExpires"] - time.time() + .03))
        seen = []

        def recover(file, data):
            seen.append(file)
            return data
        report = self.scan("restart", recover)
        self.assertEqual(report["results"], self.files)
        self.assertEqual(seen, ["b.cc"])
        self.assertEqual(jobs.status(self.path, "restart")["cached"], 1)

    def test_live_lease_and_worker_identity(self):
        def scan(file, data):
            with self.assertRaisesRegex(RuntimeError, "leased"):
                self.scan("one", scan)
            with self.assertRaisesRegex(RuntimeError, "service already leased"):
                self.scan("other", scan)
            self.assertEqual(jobs.status(self.path, "one")["active"], [file])
            return data
        self.assertEqual(self.scan("one", scan)["results"], self.files)
        with self.assertRaises(ValueError):
            jobs.run_job(self.path, "one", "snapshot", self.files,
                         [jobs.Worker("bad", "other", 1, scan)], memory_budget=1)


def block(project, name, **updates):
    row = dict(id=name, usr=name, name=name, project=project, revision="v1", context="server",
               structure=["If", "Call", "Return"], guards=["enabled"], constants=["10"],
               callees=["play", "stop"], callers=["tick"], state=["health"],
               dependencies=["play"], types=["int"], ownership="Actor", fresh=True, confirmed=True)
    return dict(row, **updates)


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.old = block("release", "old")
        self.new = block("port", "new")
        self.seeds = [(block("release", name), block("port", name))
                      for name in ("play", "stop", "tick", "health")]

    def test_held_out_groups(self):
        left = dict(self.new, id="first", structure=["If"], callees=["play"])
        right = dict(self.new, id="second", structure=["Call", "Return"], callees=["stop"],
                     callers=[], state=[], constants=[], types=[], guards=[], dependencies=[])
        wrong = dict(self.new, id="wrong", structure=["While"], callees=["stop"])
        examples = [
            dict(source=[self.old], candidates=[[wrong], [self.new]], expected=["new"]),
            dict(source=[self.old], candidates=[[left], [right], [left, right]], expected=["first", "second"]),
            dict(source=[left, right], candidates=[[self.old]], expected=["old"]),
            dict(source=[self.old], candidates=[[self.new], [dict(self.new, id="tie")]], expected=None),
        ]
        report = comparison.evaluate(examples, reviewed=self.seeds)
        self.assertEqual(report["correct"], 4, report)
        self.assertEqual(report["abstained"], 1)
        self.assertEqual(report["rows"][-1]["reason"], "tie")
        self.assertEqual(comparison.evaluate(examples, reviewed=self.seeds, threshold=100)["correct"], 1)

    def test_require_reviewed_context(self):
        for seeds in ([], [(a, dict(b, context="client")) for a, b in self.seeds]):
            row = comparison.rank([self.old], [[self.new]], reviewed=seeds)
            self.assertEqual(row["reason"], "weak")
            self.assertEqual(row["candidates"][0]["evidence"]["callees"]["points"], 0)
        stale = dict(self.new, fresh=False)
        self.assertEqual(comparison.rank([self.old], [[stale]], reviewed=self.seeds)["reason"], "unverified")
        self.assertIn("context", comparison.compare([self.old], [stale])["uncertainty"])
        self.assertIn("callees", comparison.compare([self.old], [self.new])["uncertainty"])

    def test_no_self_reinforcement(self):
        source = dict(self.old, callees=["old"], callers=["old"], state=[])
        target = dict(self.new, callees=["new"], callers=["new"], state=[])
        report = comparison.evaluate(
            [dict(source=[source], candidates=[[target]], expected=None)], reviewed=[(source, target)])
        self.assertEqual(report["rows"][0]["reason"], "weak")

    def test_reviewed_history_holdouts(self):
        # jkx-sourcemap ced1f7a2c0f39caa621674a9a8826173b23078f5
        # bots.duel.mp.2 history[4].previous[1] -> jkx[1] (B4 position and roles).
        # network.academy-owner.mp.2 history[-1].previous[0] -> jkx[0] (H0 client state).
        # These schema 5 projections have structure digests but no DB0 profiles.
        # Measure retrieval independently. Neither may earn a semantic proposal.
        cycle = "89e009ecffa1c117b9f8cdcf14b93eeca83e8d8e66fb953691f61d865387abc1"
        def descriptor(name, shape):
            owner, _, function = name.rpartition("::")
            return dict(id=name, name=function, ownership=owner, structure=[shape])

        old = descriptor("jkx::BotCycleSaberJK3", cycle)
        new = descriptor("jkx::BotCycleSaberMP", cycle)
        combat = descriptor("SaberCombatHandling",
                            "cd533707e0e3c789f00308d10b8228f5d7880df959c191d59a7f6f6012ce8633")
        think = "jkxMultiplayerPlayer::ClientPredictionThink"
        previous = descriptor(think, "08e7dd6d167c26a9fb1e6734354b6c71d67a3e2229fcdecedc017312d80658a1")
        current = descriptor(think, "e3b7f302039be45a3dcc1bd1540f1ab00fe6d04cf1660eb3dcb419324775950b")
        for source, expected, score in [(old, new, 30), (previous, current, 10)]:
            candidates = [[combat], [new], [current]]
            report = comparison.rank([source], candidates)
            self.assertEqual(report["candidates"][0]["ids"], [expected["id"]])
            self.assertEqual(report["candidates"][0]["score"], score)
            self.assertIsNone(report["proposal"])
            self.assertEqual(comparison.rank([source], candidates, threshold=5)["reason"], "unverified")
            self.assertFalse(comparison.compare([source], [expected])["sharedLogicCandidate"])

    def test_upstream_and_deltas(self):
        def compare(**updates):
            return comparison.compare([self.old], [dict(self.new, **updates)], reviewed=self.seeds)
        self.assertTrue(compare()["sharedLogicCandidate"])
        self.assertIn("missing-branch", compare(guards=[])["changes"])
        self.assertIn("missing-branch", compare(structure=["Return"])["changes"])
        self.assertIn("body", compare(blocks=[dict(fingerprint="changed")])["uncertainty"])
        self.assertIn("changed-callees", compare(callees=["stop", "play"])["changes"])
        self.assertIn("parameter-change", compare(constants=["11"])["changes"])
        upstream = block("release", "fix", revision="v2", constants=["11"])
        seeds = list(self.seeds)
        for a, b in self.seeds:
            fix = dict(a, revision="v2")
            seeds.extend([(a, fix), (fix, b)])
        report = comparison.compare([self.old], [dict(self.new, constants=["11"])],
                                    upstream=[upstream], reviewed=seeds)
        self.assertTrue(report["upstream"]["correctionCandidate"])


class IndexedComparisonTests(unittest.TestCase):
    def test_scanned_projects(self):
        import json
        from clangd_rslvr.discovery import DiscoveryError, find_clangd
        from clangd_rslvr.sourcemap.symbols import SymbolIndex

        try:
            clangd = find_clangd()
        except DiscoveryError as exc:
            self.skipTest(str(exc))
        if not clangd.with_name("clang-scan-deps" + clangd.suffix).is_file():
            self.skipTest("requires clang-scan-deps")

        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name).resolve()
        index = SymbolIndex(root / "state")
        self.addCleanup(index.close)
        files = {}
        for project, name, value in (("original", "rule", 2), ("fork", "renamed", 3)):
            directory = root / project
            directory.mkdir()
            (directory / "a.cpp").write_text(
                "struct Data { int value; };\nint increment(){ return 1; }\n"
                f"int {name}(Data d){{ if (d.value) return increment(); return {value}; }}\n"
                f"int dispatch(Data d){{ return {name}(d); }}\n")
            commands = [dict(directory=str(directory), file="a.cpp", arguments=["clang++", "-c", "a.cpp"])]
            (directory / "compile_commands.json").write_text(json.dumps(commands))
            index.request(dict(operation="context-ingest", root=str(directory),
                               project=project, profile="server", revision="123"))
            files[f"{project}/a.cpp"] = dict(project=project, profile="server", file="a.cpp")

        def scan(file, selection):
            with jobs.profile("symbol-scan"):
                report = index.request(dict(operation="symbol-scan", **selection))
            if not report["confirmed"]:
                raise RuntimeError(report["diagnostics"])
            result = index.request(dict(operation="symbol-query", **selection))
            return {symbol["name"]: symbol for symbol in result["symbols"]}

        worker = jobs.Worker("local", "fixture", 1, scan)
        report = jobs.run_job(root / "workflows.sqlite", "scan", "fixture", files, [worker], memory_budget=1)
        self.assertFalse(report["errors"], report["errors"])
        a, b = [report["results"][key] for key in files]
        seeds = [(a[k], b[k]) for k in ("value", "increment", "dispatch")]
        source, target = [a["rule"]], [b["renamed"]]
        result = comparison.rank(source, [target, [b["dispatch"]]], reviewed=seeds)
        self.assertEqual(result["proposal"], [b["renamed"]["id"]], result["candidates"][0])
        delta = comparison.compare(source, target, reviewed=seeds)
        self.assertIn("parameter-change", delta["changes"])
