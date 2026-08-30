import json
from pathlib import Path
import tempfile
import unittest

from clangd_rslvr.discovery import database_file, inspect_database


class DatabaseTests(unittest.TestCase):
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
