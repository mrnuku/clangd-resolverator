from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_database import source
from clangd_rslvr.sourcemap import checkpoints as cp
from clangd_rslvr.sourcemap.database import migrate
from clangd_rslvr.sourcemap.workspace import Workspace


class ServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.root = home / "repo"
        self.state = home / "state"
        self.original = source(home / "old")
        db = migrate(home / "old")
        cp.export(db, self.root)
        db.close()
        self.open()

    def open(self):
        self.ws = Workspace(self.root, self.state)
        self.addCleanup(self.ws.close)
        self.api = self.ws.request

    def change(self):
        row = self.api({"operation": "get", "id": "lib.f"})["result"]
        row["blockMap"][0]["label"] = "new"
        return dict(operation="edit", expected=0, requestId="test", reason="reviewed",
                    changes=[{"id": "lib.f", "row": row}])

    def snapshot(self):
        return {f.name: f.read_bytes() for f in self.root.iterdir()}

    def test_journal_and_checkpoint(self):
        before = self.snapshot()
        edit = self.change()
        self.assertEqual(self.api(edit)["revision"], 1)
        self.ws.close()
        self.open()
        self.assertEqual(self.api(edit)["result"], 1)
        with self.assertRaises(ValueError):
            self.api(dict(edit, requestId="other"))
        with self.assertRaises(ValueError):
            self.api(dict(edit, reason="different"))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.api(dict(operation="lookup", symbol="lib/a.c:foo"))["result"]), 2)
        with self.assertRaises(ValueError):
            self.api(dict(operation="compact", expected=1, budget=1))
        self.api(dict(operation="compact", expected=1))
        self.assertEqual(self.snapshot(), before)
        checkpoint = dict(operation="checkpoint", expected=1)
        self.assertGreater(self.api(checkpoint)["result"], 0)
        after = self.snapshot()
        self.assertEqual(self.api(checkpoint)["result"], 0)
        self.assertEqual(self.snapshot(), after)
        self.assertTrue(all(after[k] == v for k,v in before.items() if k.startswith("review-")))
        self.ws.close()
        self.open()
        self.assertEqual(self.api(edit)["result"], 1)
        block = self.api(dict(operation="get", id="lib.f", history=True))["result"]["blockMap"][0]
        self.assertEqual(block["label"], "new")
        self.assertEqual(block["history"], self.original["responsibilities"][0]["blockMap"][0]["history"])

    def test_reject_partial_batch_and_corrupt_partition(self):
        edit = self.change()
        edit["changes"].append({"id": "missing"})
        with self.assertRaises(KeyError):
            self.api(edit)
        self.assertNotIn("label", self.api(dict(operation="get", id="lib.f"))["result"]["blockMap"][0])
        self.ws.close()
        next(self.root.glob("*.sql")).write_bytes(b"SELECT 1;")
        with self.assertRaises(ValueError):
            self.open()

    def test_publish_interrupted(self):
        before = self.snapshot()
        self.api(self.change())
        replace = Path.replace

        def fail(path, target):
            if target == self.root / cp.NAME:
                raise OSError("interrupted")
            return replace(path, target)
        with patch.object(Path, "replace", fail), self.assertRaises(OSError):
            self.api(dict(operation="checkpoint", expected=1))
        self.assertEqual(self.snapshot(), before)
        self.ws.close()
        self.open()
        self.assertEqual(self.api(dict(operation="status"))["revision"], 1)

    def test_untrusted_insert(self):
        with self.assertRaises(ValueError):
            cp.parse("meta", b"INSERT INTO meta VALUES('x','y');\nDROP TABLE meta;")

    def test_only_changed_rows_append_and_restart(self):
        before = self.snapshot()
        for rev in range(2):
            edit = self.change()
            edit.update(expected=rev, requestId=str(rev))
            edit["changes"][0]["row"]["blockMap"][0]["label"] = f"Label {rev}"
            self.api(edit)
            self.api(dict(operation="checkpoint", expected=rev+1))
            after = self.snapshot()
            self.assertTrue(all(after[k].startswith(v) for k,v in before.items() if k.endswith(".sql")))
            changed = [k for k in after if k.endswith(".sql") and after[k] != before.get(k)]
            self.assertEqual(len(changed), 1)
            tail = after[changed[0]][len(before.get(changed[0], b"")):]
            self.assertIn(b"INSERT INTO mapping", tail)
            for table in (b"review", b"link", b"responsibility", b"variant", b"outcome"):
                self.assertNotIn(b"INSERT INTO "+table, tail)
            self.assertNotIn(b"app.run",tail)
            before = after
            self.ws.close()
            self.open()
            block = self.api({"operation":"get", "id":"lib.f"})["result"]["blockMap"][0]
            self.assertEqual(block["label"], f"Label {rev}")

    def test_reject_unserializable_edit(self):
        with self.assertRaises(ValueError):
            self.api(dict(self.change(),requestId="bad\nkey"))
        self.assertEqual(self.api(dict(operation="status"))["revision"], 0)

    def test_corrupt_manifest(self):
        self.ws.close()
        (self.root/cp.NAME).write_text('{"schema":6,"revision":0,"files":{}}')
        with self.assertRaises(ValueError):
            self.open()
