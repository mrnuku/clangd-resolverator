"""Compilation profiles. A runtime variant is never a build selector."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil

from ..discovery import database_file
from ..paths import display_path


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def key(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def content(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def commands(database):
    rows = json.loads(database.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list):
        raise ValueError("Expected compilation database array")
    for row in rows:
        if not isinstance(row, dict) or not row.get("file") or not row.get("directory"):
            raise ValueError("Invalid compile command")
        if not Path(row["directory"]).is_absolute():
            raise ValueError("Absolute compile directory required")
        if row.get("arguments"):
            if not isinstance(row["arguments"], list) or not all(
                    isinstance(a, str) for a in row["arguments"]):
                raise ValueError("Invalid compiler arguments")
        elif not isinstance(row.get("command"), str) or not row["command"].strip():
            raise ValueError("Missing compiler command")
        yield row


def arguments(row):
    # Only for input discovery. LLVM receives the original row, including its quoting.
    return row.get("arguments") or shlex.split(row["command"], posix=os.name != "nt")


def compiler(row):
    name = arguments(row)[0].strip('"')
    local = Path(row["directory"]) / name
    if local.is_file():
        return str(local.resolve())
    return shutil.which(name) or name


class Contexts:
    def __init__(self, db):
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS profiles(
                project TEXT, profile TEXT, metadata TEXT, PRIMARY KEY(project,profile));
            CREATE TABLE IF NOT EXISTS contexts(
                id TEXT PRIMARY KEY, project TEXT, profile TEXT, file TEXT,
                data TEXT, FOREIGN KEY(project,profile) REFERENCES profiles ON DELETE CASCADE);
            CREATE INDEX IF NOT EXISTS units ON contexts(project,profile,file);
            CREATE INDEX IF NOT EXISTS source ON contexts(file);
        """)

    def ingest(self, request):
        root = Path(request["root"]).resolve(strict=True)
        project, revision, profile = (request[k] for k in ("project", "revision", "profile"))
        if not all(isinstance(s, str) and s.strip() for s in (project, revision, profile)):
            raise ValueError("Project, revision and profile must be explicit")
        database = database_file(request.get("database"), root)
        if not database:
            raise ValueError("No compilation database")
        match = request.get("match", "")
        unsupported = request.get("unsupported", [])
        if not isinstance(match, str) or not isinstance(unsupported, list):
            raise ValueError("Expected a text selector and an array of unsupported options")
        found = {}
        generated = 0
        for row in commands(database):
            args = row.get("command") or " ".join(row["arguments"])
            if match not in row.get("output", "") and match not in args:
                continue
            generated += 1
            path = (Path(row["directory"]) / row["file"]).resolve()
            data = dict(root=str(root), project=project, profile=profile, revision=revision,
                        changes=request.get("changes", ""), database=str(database),
                        file=display_path(root, path), compiler=compiler(row), command=row)
            if unsupported:
                data["unsupported"] = unsupported
            found[key(data)] = data
        expected = request.get("expectedUnits", len(found))
        if not isinstance(expected, int) or expected < 0:
            raise ValueError("Expected a non-negative unit count")
        metadata = dict(project=project, profile=profile, revision=revision,
                        expected=expected, generated=generated, database=str(database),
                        expectedProvided="expectedUnits" in request,
                        match=match, unsupported=unsupported)
        with self.db:
            self.db.execute("INSERT INTO profiles VALUES(?,?,?) ON CONFLICT(project,profile) "
                            "DO UPDATE SET metadata=excluded.metadata", (project, profile, encode(metadata)))
            old = {r[0] for r in self.db.execute(
                "SELECT id FROM contexts WHERE project=? AND profile=?", (project, profile))}
            self.db.executemany("DELETE FROM contexts WHERE id=?", [(i,) for i in old - found.keys()])
            self.db.executemany("INSERT INTO contexts VALUES(?,?,?,?,?)", (
                (i, project, profile, data["file"], encode(data)) for i, data in found.items() if i not in old))
        return metadata | dict(contexts=len(found), files=len({d["file"] for d in found.values()}))

    def select(self, request):
        fields = {"context": "id", "project": "project", "profile": "profile", "file": "file"}
        where = []
        values = []
        for field, column in fields.items():
            if field in request:
                where.append(column + "=?")
                value = request[field]
                values.append(Path(value).as_posix() if field == "file" else value)
        sql = "SELECT id,data FROM contexts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self.db.execute(sql + " ORDER BY id LIMIT 10", values).fetchall()
        if not rows:
            raise ValueError("No matching compilation context")
        if len(rows) != 1:
            raise ValueError("Ambiguous compilation context, specify context ID from " +
                             ", ".join(r[0] for r in rows))
        return dict(context=rows[0][0], **json.loads(rows[0][1]))


def current(context, databases):
    """Changing an unrelated command does not invalidate this translation unit."""
    path = Path(context["database"])
    if path not in databases:
        try:
            databases[path] = {key(row) for row in commands(path)}
        except (OSError, ValueError):
            databases[path] = set()
    row = context["command"]
    return key(row) in databases[path] and compiler(row) == context["compiler"]
