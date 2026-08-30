import json
from pathlib import Path
import tempfile
import unittest

from clangd_rslvr.discovery import clangd_config_database, database_file, inspect_database


class DatabaseTests(unittest.TestCase):
    def test_workspace_clangd_selects_database_before_conventional_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            configured = root / "out/navigation/compile_commands.json"
            configured.parent.mkdir(parents=True)
            configured.write_text("[]", encoding="utf-8")
            conventional = root / "build/compile_commands.json"
            conventional.parent.mkdir()
            conventional.write_text("[]", encoding="utf-8")
            (root / ".clangd").write_text(
                "CompileFlags:\n"
                "  CompilationDatabase: 'out/navigation' # workspace authority\n"
                "Index:\n"
                "  Background: Build\n"
                "---\n"
                "If:\n"
                "  PathMatch: vendor/.*\n"
                "CompileFlags:\n"
                "  CompilationDatabase: vendor/build\n",
                encoding="utf-8",
            )
            self.assertEqual(clangd_config_database(root), configured.resolve())
            self.assertEqual(database_file(None, root), configured.resolve())

    def test_missing_clangd_database_is_retained_for_doctor_diagnostics(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".clangd").write_text(
                "CompileFlags:\n  CompilationDatabase: build/windows-clangd\n",
                encoding="utf-8",
            )
            expected = (root / "build/windows-clangd/compile_commands.json").resolve()
            self.assertEqual(database_file(None, root), expected)
            self.assertFalse(inspect_database(expected, root)["exists"])

    def test_database_inspection_reports_entries_and_missing_compilers(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "main.cpp"
            source.write_text("int main() {}", encoding="utf-8")
            database = root / "build/compile_commands.json"
            database.parent.mkdir()
            database.write_text(json.dumps([{
                "directory": str(root), "file": str(source),
                "arguments": [str(root / "missing-clang++"), "-c", str(source)],
            }]), encoding="utf-8")
            self.assertEqual(database_file(None, root), database.resolve())
            report = inspect_database(database, root)
            self.assertEqual(report["entries"], 1)
            self.assertEqual(report["rootSources"], 1)
            self.assertEqual(len(report["missingCompilers"]), 1)


if __name__ == "__main__":
    unittest.main()
