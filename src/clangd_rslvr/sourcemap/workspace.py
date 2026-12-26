"""The symbol server's single-writer, revision-checked source map workspace."""
import json
from pathlib import Path
import sqlite3
import threading
import zlib

from . import checkpoints as cp
from .database import encode, fetch, insert, put, read, sha, verify

REFERENCED = " UNION ".join(f"SELECT hash FROM {t}" for t in cp.TABLES if t != "payload")


class Workspace:
    def __init__(self, path, state, progress=None):
        self.path = Path(path).resolve(strict=True)
        self.lock = threading.RLock()
        state = Path(state)
        state.mkdir(parents=True, exist_ok=True)
        self.log = sqlite3.connect(state / "journal.sqlite", check_same_thread=False, timeout=1)
        self.log.execute("PRAGMA locking_mode=EXCLUSIVE")
        self.log.execute("PRAGMA synchronous=FULL")
        try:
            self.log.executescript("""
            BEGIN EXCLUSIVE;
            CREATE TABLE IF NOT EXISTS journal(rev INTEGER PRIMARY KEY, base TEXT, data BLOB);
            CREATE TABLE IF NOT EXISTS publication(id INTEGER PRIMARY KEY, base TEXT, next TEXT);
            COMMIT;
        """)
            cp.recover(self.path)
            self.base = cp.manifest(self.path)
            self.db = cp.restore(self.path, progress, self.base)
            self._reset()
            self.revision = self.base["revision"]
            self._resume()
        except BaseException:
            self.close()
            raise

    def close(self):
        with self.lock:
            if hasattr(self, "db"):
                self.db.close()
            self.log.close()

    def _resume(self):
        identity = sha(encode(self.base))
        pending = self.log.execute("SELECT base,next FROM publication").fetchone()
        if pending:
            if identity not in pending:
                raise ValueError("Checkpoint changed during publication")
            with self.log:
                if identity == pending[1]:
                    self.log.execute("DELETE FROM journal WHERE rev<=?", (self.revision,))
                self.log.execute("DELETE FROM publication")
        with self.db:
            for rev, base, data in self.log.execute("SELECT * FROM journal ORDER BY rev"):
                if base != identity or rev != self.revision + 1:
                    raise ValueError("Journal belongs to a different checkpoint")
                self._apply(json.loads(zlib.decompress(data)), rev)
                self.revision = rev
        verify(self.db)

    def _reset(self):
        self.owners = {}
        self.audits = set()
        self.compacted = False
        self.last_id = self.db.execute("SELECT max(id) FROM payload").fetchone()[0]

    def _metadata(self, revision):
        if type(revision) is not int or not 0 <= revision <= self.revision:
            raise ValueError("Invalid metadata revision")
        original, = self.db.execute("SELECT hash FROM meta WHERE name='original'").fetchone()
        header = fetch(self.db, original)
        # Immutable versions are checkpointed alongside receipts. Only expand
        # the latest applicable value of each key, even after many edits.
        found = set()
        for name, payload in self.db.execute(
                "SELECT name,hash FROM meta WHERE name GLOB 'metadata/*' ORDER BY name DESC"):
            _, stamp, key = name.split("/", 2)
            if int(stamp) <= revision and key not in found:
                header[key] = fetch(self.db, payload)[key]
                found.add(key)
        return header

    def _apply(self, body, revision):
        event = {"revision": revision, "digest": body["digest"], "reason": body["reason"]}
        audit = "edit/" + body["requestId"]
        added = {audit}
        if body["operation"] == "edit-metadata":
            key, value = body["key"], body["value"]
            if not isinstance(key, str) or key in {"schema", "order", "storage", "responsibilities"}:
                raise ValueError("Invalid metadata field")
            current = self._metadata(self.revision).get(key)
            if isinstance(current, dict):
                if not isinstance(value, dict) or current.keys() != value.keys():
                    raise ValueError("Preserve metadata dictionary keys")
            elif not isinstance(current, list) or not isinstance(value, list):
                raise ValueError("Expected an existing list or dictionary metadata field")
            # Use the same field name when packing the replacement so that
            # unchanged members share interned facts with the original header.
            name = f"metadata/{revision:020d}/{key}"
            payload = put(self.db, {key: value}, "metadata")
            if encode(fetch(self.db, payload)[key]) != encode(value):
                raise ValueError("Edited metadata did not round-trip")
            self.db.execute("INSERT INTO meta VALUES (?,?)", (name, payload))
            added.add(name)
            event.update(metadata=key, previousRevision=revision - 1)
        else:
            event.update(self._apply_rows(body))
        self.db.execute("INSERT INTO meta VALUES (?,?)", (audit, put(self.db, event, "edit")))
        for statement in cp.append_batch(self.db, self.last_id, self.owners, added):
            if len(statement) > cp.LIMIT:
                raise ValueError("Unserializable edit")
        self.audits.update(added)

    def _apply_rows(self, body):
        changes = body["changes"]
        if not changes or len({c["id"] for c in changes}) != len(changes):
            raise ValueError("Expected distinct edits")
        prior = []
        for change in changes:
            name = change["id"]
            original = read(self.db, name)
            if name not in self.owners:
                self.owners[name] = cp.snapshot(self.db, name)
            if "patch" in change:
                # Address the record by stable identity. No array offsets or
                # previous review payloads need to cross the wire.
                patch = change["patch"]
                if set(patch) != {"block", "label"} or not isinstance(patch["label"], str) or not patch["label"].strip():
                    raise ValueError("Expected a block identity and label")
                row = dict(original)
                by_id = {b["id"]: b for b in original["blockMap"]}
                by_id[patch["block"]] = dict(by_id[patch["block"]], label=patch["label"])
                row["blockMap"] = list(by_id.values())
            else:
                row = change["row"]
            if row["id"] != name or row["area"] != original["area"]:
                raise ValueError("Cannot change responsibility identity")
            # Dashboard clients can omit historical records. They can never rewrite them.
            blocks = {b["id"]: b for b in row.get("blockMap", [])}
            for old in original.get("blockMap", []):
                new = blocks[old["id"]]
                if old.get("history"):
                    previous = old["history"]
                    if "history" not in new:
                        new["history"] = previous
                    if new["history"][:len(previous)] != previous:
                        raise ValueError("Cannot overwrite review history")
                before = {k: v for k, v in old.items() if k != "history"}
                after = {k: v for k, v in new.items() if k != "history"}
                if before != after:
                    prior.append({"id":old["id"], "fields":{k:v for k,v in before.items()
                                                           if k not in after or after[k] != v}})
            ordinal, = self.db.execute("SELECT ordinal FROM responsibility WHERE id=?", (name,)).fetchone()
            self.db.execute("DELETE FROM responsibility WHERE id=?", (name,))
            insert(self.db, row, ordinal)
            if encode(read(self.db, name)) != encode(row):
                raise ValueError("Edited responsibility did not round-trip")
        return {"ids": [c["id"] for c in changes], "previous": prior}

    def _edit(self, request):
        if request["operation"] == "edit-metadata" and (
                set(request) != {"operation", "expected", "requestId", "reason", "key", "value"}
                or type(request["expected"]) is not int
                or not all(isinstance(request[k], str) for k in ("reason", "requestId"))):
            raise ValueError("Invalid metadata edit request")
        if not request["requestId"].strip() or not request["reason"].strip():
            raise ValueError("Request ID and evidence required")
        body = dict(request, digest=sha(encode(request)))
        existing = self.db.execute("SELECT hash FROM meta WHERE name=?", ("edit/" + body["requestId"],)).fetchone()
        if existing:
            event = fetch(self.db, existing[0])
            if event["digest"] != body["digest"]:
                raise ValueError("Request ID already used")
            return event["revision"]
        if body["expected"] != self.revision:
            raise ValueError("Stale revision")
        revision = self.revision + 1
        data = zlib.compress(encode(body))
        old_owners, old_audits = self.owners.copy(), self.audits.copy()
        try:
            with self.db:
                self._apply(json.loads(zlib.decompress(data)), revision)
                with self.log:
                    self.log.execute("INSERT INTO journal VALUES (?,?,?)", (revision, sha(encode(self.base)), data))
        except BaseException:
            self.owners, self.audits = old_owners, old_audits
            raise
        self.revision = revision
        return revision

    def _checkpoint(self):
        if self.base["revision"] == self.revision and not self.compacted:
            return 0

        def prepare(target):
            with self.log:
                self.log.execute("INSERT OR REPLACE INTO publication VALUES (1,?,?)",
                                 (sha(encode(self.base)), sha(encode(target))))

        changes = None if self.compacted else cp.verified_changes(self.db, self.last_id, self.owners, self.audits)
        count = cp.export(self.db, self.path, self.revision, self.base, changes=changes, prepare=prepare)
        self.base = cp.manifest(self.path)
        with self.log:
            self.log.execute("DELETE FROM journal WHERE rev<=?", (self.revision,))
            self.log.execute("DELETE FROM publication")
        self._reset()
        return count

    def _compact(self, execute, budget):
        size = lambda: self.db.execute("PRAGMA page_count").fetchone()[0] * self.db.execute(
            "PRAGMA page_size").fetchone()[0]
        before = size()
        from .database import references
        # Children always precede their parents. One reverse pass avoids
        # materializing millions of derived edges in every live workspace.
        maximum = self.db.execute("SELECT max(id) FROM payload").fetchone()[0]
        live = bytearray(maximum + 1)
        for key, in self.db.execute(REFERENCED):
            live[key] = 1
        data = count = 0
        for key, kind, body in self.db.execute("SELECT * FROM payload ORDER BY id DESC"):
            if live[key]:
                for child in references(body.encode(), kind):
                    live[child] = 1
            else:
                count += 1
                data += len(body.encode())
        orphan = "retained(id)=0"
        if execute:
            if before * 3 > budget:
                raise ValueError("Insufficient compaction budget")
            from .database import connect
            copy = connect()
            try:
                self.db.backup(copy)
                for connection in (self.db, copy):
                    connection.create_function("retained", 1, live.__getitem__)
                with copy:
                    copy.execute("PRAGMA defer_foreign_keys=ON")
                    copy.execute(f"DELETE FROM payload WHERE {orphan}")
                copy.execute("VACUUM")
                verify(copy)
                for table in cp.TABLES:
                    where = f" WHERE NOT ({orphan})" if table == "payload" else ""
                    order = "1" if table == "payload" else "1,2,3" if table == "link" else "1,2"
                    query = f"SELECT * FROM {table}{where} ORDER BY {order}"
                    if any(a != b for a,b in zip(self.db.execute(query), copy.execute(query), strict=True)):
                        raise ValueError("Compaction changed live data")
                copy, self.db = self.db, copy
                self.compacted = True
            finally:
                self.db.create_function("retained", 1, None)
                copy.close()
        return {"unusedRows": count, "unusedBytes": data, "reclaimedBytes": before-size()}

    def request(self, body):
        with self.lock:
            op = body["operation"]
            if op in ("edit", "edit-metadata"):
                result = self._edit(body)
            elif body.get("expected") != self.revision and ("expected" in body or op in {"checkpoint","compact"}):
                raise ValueError("Stale revision")
            elif op == "get":
                result = read(self.db, body["id"], body.get("history", False))
            elif op == "rows":
                if len(body["ids"]) > (1 if body.get("history") else 64):
                    raise ValueError("Page too large")
                result = [read(self.db, name, body.get("history", False)) for name in body["ids"]]
            elif op == "list":
                result = [k for k, in self.db.execute("SELECT id FROM responsibility ORDER BY ordinal")]
            elif op == "metadata":
                result = self._metadata(body.get("atRevision", self.revision))
            elif op == "lookup":
                result = [list(row) for row in self.db.execute(
                    "SELECT owner,block,side,link.ordinal FROM link JOIN mapping ON mapping.id=link.block "
                    "WHERE symbol=? ORDER BY owner,block,side,link.ordinal", (body["symbol"],))]
            elif op == "checkpoint":
                result = self._checkpoint()
            elif op in ("compact-preview", "compact"):
                result = self._compact(op == "compact", body.get("budget", 1024**3))
            elif op == "status":
                result = {"path": str(self.path), "schema": 6, "checkpoint": self.base["revision"],
                          "metadataHistory": True, "metadataDictionary": True}
            else:
                raise ValueError(f"Unknown operation {op}")
            return {"revision": self.revision, "result": result}
