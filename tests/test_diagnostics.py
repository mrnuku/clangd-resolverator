import threading
import unittest
from clangd_rslvr.lsp import LspClient


class DiagnosticVersionTests(unittest.TestCase):
    def test_old_version_cannot_satisfy_a_current_check(self):
        client = LspClient.__new__(LspClient)
        client.diagnostics_changed = threading.Condition()
        client.diagnostics = {"file:///test.cpp": {"version": 1, "diagnostics": []}}
        self.assertIsNone(client.wait_for_diagnostics("file:///test.cpp", 0, 2))
        client.diagnostics["file:///test.cpp"]["version"] = 2
        self.assertEqual(client.wait_for_diagnostics("file:///test.cpp", 0, 2)["version"], 2)

    def test_missing_diagnostics_are_not_a_clean_result(self):
        client = LspClient.__new__(LspClient)
        client.diagnostics_changed = threading.Condition()
        client.diagnostics = {}
        self.assertIsNone(client.wait_for_diagnostics("file:///test.cpp", 0, 1))
