import json
from pathlib import Path
import tempfile
import unittest

from clangd_rslvr.sourcemap import database as db, store


def source(folder):
    folder.mkdir()
    target = {"symbol": "lib/a.c:foo", "descriptor": {"line": 4}}
    entry = {"id": "lib.f.a", "jkx": [target], "jk2": [target],
             "history": [{"previous": {"value": "á'\nβ"}}]}
    rows = [{"id": "lib.f", "area": "lib", "blockMap": [entry], "variants": {"a": {}},
             "outcomes": {"rule": "one"}}, {"id": "app.run", "area": "app", "blockMap": []}]
    data = {"schema": 5, "baseline": {"pin": "a"}, "responsibilities": rows}
    store.write(folder, data)
    return data


class Migration(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "old"
            original = source(directory)
            conn = db.migrate(directory)
            self.addCleanup(conn.close)
            for i, row in enumerate(original["responsibilities"]):
                self.assertEqual(db.encode(row), db.encode(db.read(conn, row["id"])))
                self.assertEqual(conn.execute("select ordinal from responsibility where id=?",
                                              (row["id"],)).fetchone()[0], i)
            hashes = conn.execute("select count(distinct hash),count(*) from link").fetchone()
            self.assertEqual(hashes, (1, 2))
            self.assertNotIn("history", db.read(conn, "lib.f", False)["blockMap"][0])

    def test_bad_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "old"
            source(directory)
            path = directory / "lib.json"
            row = json.loads(path.read_bytes())
            row["responsibilities"][0]["area"] = "app"
            path.write_text(json.dumps(row))
            with self.assertRaises(ValueError):
                db.migrate(directory)
