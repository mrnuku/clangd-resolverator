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

    def test_meson_builddir_is_discovered(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "builddir/compile_commands.json"
            database.parent.mkdir()
            database.write_text("[]", encoding="utf-8")
            self.assertEqual(database_file(None, root), database.resolve())

    def test_quoted_compiler_and_missing_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            compiler = root / "tool chain/clang-cl"
            compiler.parent.mkdir()
            compiler.touch()
            database = root / "compile_commands.json"
            database.write_text(json.dumps([{
                "directory": str(root), "file": "removed.cpp",
                "command": f'"{compiler}" -c removed.cpp',
            }]), encoding="utf-8")
            report = inspect_database(database, root)
            self.assertEqual(report["missingCompilers"], [])
            self.assertEqual(report["missingSources"], [str(root / "removed.cpp")])

    def test_relative_compiler_resolves_against_command_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            build = root / "builddir"
            build.mkdir()
            (root / "compiler").touch()
            (root / "main.cpp").touch()
            database = build / "compile_commands.json"
            database.write_text(json.dumps([{
                "directory": str(build), "file": "../main.cpp",
                "arguments": ["../compiler", "-c", "../main.cpp"],
            }]), encoding="utf-8")
            report = inspect_database(database, root)
            self.assertEqual(report["missingCompilers"], [])
            self.assertEqual(report["missingSources"], [])

    def test_non_array_database_has_actionable_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "compile_commands.json"
            database.write_text('{"not": "commands"}', encoding="utf-8")
            self.assertIn("error", inspect_database(database, root))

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
