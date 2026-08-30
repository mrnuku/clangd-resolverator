import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from clangd_rslvr.paths import path_to_uri
from clangd_rslvr.workspace import TransactionManager, WorkspaceEditError


class WorkspaceTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "source"
        self.state = Path(self.temporary.name) / "state"
        self.root.mkdir()
        self.manager = TransactionManager(self.root, self.state)

    def tearDown(self):
        self.temporary.cleanup()

    def test_text_edit_preserves_bom_and_can_be_undone(self):
        source = self.root / "main.cpp"
        source.write_bytes(b"\xef\xbb\xbfint old_name = 1;\r\n")
        edit = {"changes": {path_to_uri(source): [{
            "range": {"start": {"line": 0, "character": 4},
                      "end": {"line": 0, "character": 12}},
            "newText": "new_name",
        }]}}
        preview = self.manager.preview(edit, "rename", "rename")
        self.assertEqual(source.read_bytes(), b"\xef\xbb\xbfint old_name = 1;\r\n")
        applied = self.manager.apply(preview["id"])
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(source.read_bytes(), b"\xef\xbb\xbfint new_name = 1;\r\n")
        self.manager.undo(preview["id"])
        self.assertEqual(source.read_bytes(), b"\xef\xbb\xbfint old_name = 1;\r\n")

    def test_ordered_create_rename_delete_and_undo(self):
        old = self.root / "old.hpp"
        renamed = self.root / "renamed.hpp"
        removed = self.root / "removed.hpp"
        removed.write_text("remove", encoding="utf-8")
        changes = {"documentChanges": [
            {"kind": "create", "uri": path_to_uri(old)},
            {"textDocument": {"uri": path_to_uri(old), "version": None}, "edits": [{
                "range": {"start": {"line": 0, "character": 0},
                          "end": {"line": 0, "character": 0}}, "newText": "created\n"}]},
            {"kind": "rename", "oldUri": path_to_uri(old), "newUri": path_to_uri(renamed)},
            {"kind": "delete", "uri": path_to_uri(removed)},
        ]}
        transaction = self.manager.preview(changes, "resources", "test")
        self.manager.apply(transaction["id"])
        self.assertFalse(old.exists())
        self.assertEqual(renamed.read_text(encoding="utf-8"), "created\n")
        self.assertFalse(removed.exists())
        self.manager.undo(transaction["id"])
        self.assertFalse(old.exists())
        self.assertFalse(renamed.exists())
        self.assertEqual(removed.read_text(encoding="utf-8"), "remove")

    def test_stale_hash_rejects_apply(self):
        source = self.root / "main.cpp"
        source.write_text("old", encoding="utf-8")
        transaction = self.manager.preview({"changes": {path_to_uri(source): []}}, "edit", "test")
        source.write_text("changed", encoding="utf-8")
        with self.assertRaises(WorkspaceEditError):
            self.manager.apply(transaction["id"])

    def test_partial_failure_rolls_back_every_touched_path(self):
        source = self.root / "main.cpp"
        created = self.root / "created.hpp"
        source.write_text("original", encoding="utf-8")
        changes = {"documentChanges": [
            {"kind": "create", "uri": path_to_uri(created)},
            {"kind": "delete", "uri": path_to_uri(source)},
        ]}
        transaction = self.manager.preview(changes, "failure", "test")
        original_execute = self.manager._execute

        def fail_after_execute(operations):
            original_execute(operations[:1])
            raise WorkspaceEditError("injected failure")

        with mock.patch.object(self.manager, "_execute", side_effect=fail_after_execute):
            with self.assertRaises(WorkspaceEditError):
                self.manager.apply(transaction["id"])
        self.assertEqual(source.read_text(encoding="utf-8"), "original")
        self.assertFalse(created.exists())

    def test_outside_root_is_rejected(self):
        outside = Path(self.temporary.name) / "outside.cpp"
        with self.assertRaises(WorkspaceEditError):
            self.manager.preview({"changes": {path_to_uri(outside): []}}, "escape", "test")

    def test_prune_is_explicit(self):
        source = self.root / "main.cpp"
        source.write_text("x", encoding="utf-8")
        transaction = self.manager.preview({"changes": {path_to_uri(source): []}}, "edit", "test")
        manifest = self.state / transaction["id"] / "transaction.json"
        value = json.loads(manifest.read_text(encoding="utf-8"))
        value["createdAt"] = 0
        manifest.write_text(json.dumps(value), encoding="utf-8")
        self.assertEqual(self.manager.prune(1)["removed"], [transaction["id"]])


if __name__ == "__main__":
    unittest.main()
