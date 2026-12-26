from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_database import source
from clangd_rslvr.sourcemap import checkpoints as cp
from clangd_rslvr.sourcemap import store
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
        self.original["reviews"] = [{"note": f"retained-{i}"} for i in range(20)]
        self.original["groups"] = {"one": {"targets": ["a"]}, "two": {"targets": ["b"]}}
        store.write(home / "old", self.original)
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

    def test_metadata_history_survives_replay_checkpoint_and_compaction(self):
        self.assertTrue(self.api(dict(operation="status"))["result"]["metadataHistory"])
        before = self.snapshot()
        original = self.original["reviews"]
        first = original + [{"note": "new evidence"}]
        edit = dict(operation="edit-metadata", expected=0, requestId="first",
                    reason="reviewed", key="reviews", value=first)
        self.assertEqual(self.api(edit)["revision"], 1)
        self.assertEqual(self.snapshot(), before)
        self.ws.close()
        self.open()
        self.assertEqual(self.api(edit)["result"], 1)
        self.assertEqual(self.api(dict(operation="metadata"))["result"]["reviews"], first)
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.api(dict(edit, requestId="stale"))
        with self.assertRaisesRegex(ValueError, "already used"):
            self.api(dict(edit, value=[]))
        self.api(dict(operation="checkpoint", expected=1))
        after = self.snapshot()
        tail = b"".join(v[len(before.get(k, b"")):] for k,v in after.items() if k.endswith(".sql"))
        self.assertIn(b"new evidence", tail)
        self.assertNotIn(b"retained-", tail)
        self.assertNotIn(b"INSERT INTO responsibility", tail)
        self.ws.close()
        self.open()
        self.api(dict(edit, expected=1, requestId="second", value=[]))
        self.api(dict(self.change(), expected=2))
        self.api(dict(edit, expected=3, requestId="third", value=original))
        self.ws.close()
        self.open()
        self.assertEqual(self.api(dict(operation="metadata", atRevision=3))["result"]["reviews"], [])
        self.assertEqual(self.api(dict(operation="metadata"))["result"]["reviews"], original)
        self.api(dict(operation="compact", expected=4))
        self.api(dict(operation="checkpoint", expected=4))
        self.ws.close()
        self.open()
        for revision, expected in enumerate((original, first, [], [], original)):
            reply = self.api(dict(operation="metadata", atRevision=revision, expected=4))
            self.assertEqual(reply["result"]["reviews"], expected)
            self.assertEqual(reply["result"]["baseline"], self.original["baseline"])
        self.assertEqual(self.api(edit), dict(revision=4, result=1))

    def test_dictionary_metadata_preserves_keys_and_history(self):
        self.assertTrue(self.api(dict(operation="status"))["result"]["metadataDictionary"])
        before = self.original["groups"]
        after = dict(before, one={"targets": ["moved/a"]})
        edit = dict(operation="edit-metadata", expected=0, requestId="move",
                    reason="relocated target", key="groups", value=after)
        for invalid in ([], {}, dict(after, three={}), {"two": {}}):
            with self.assertRaises(ValueError):
                self.api(dict(edit, value=invalid))
        self.api(edit)
        self.ws.close()
        self.open()
        self.assertEqual(self.api(edit)["revision"], 1)
        self.api(dict(operation="checkpoint", expected=1))
        self.ws.close()
        self.open()
        self.assertEqual(self.api(dict(operation="metadata", atRevision=0))["result"]["groups"], before)
        self.assertEqual(self.api(dict(operation="metadata"))["result"]["groups"], after)

    def test_reject_invalid_metadata(self):
        edit = dict(operation="edit-metadata", expected=0, requestId="invalid",
                    reason="reviewed", key="reviews", value=[])
        for invalid in [dict(key=k) for k in ("missing", "schema", "order", "baseline", "responsibilities")] + [
                dict(value={}), dict(value=[{"$r": 1}]), dict(reason="")]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.api(dict(edit, **invalid))
        for revision in (-1, 1, True):
            with self.assertRaises(ValueError):
                self.api(dict(operation="metadata", atRevision=revision))
        self.assertEqual(self.api(dict(operation="checkpoint", expected=0))["result"], 0)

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
