"""Deterministic INSERT partitions. Decode only the canonical grammar, never execute repository SQL."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from .database import connect, encode, sha, verify, references
from .store import unique

TABLES = ("payload", "meta", "responsibility", "mapping", "link", "review", "variant", "outcome")
# Repeated historical fan-outs dominate large registers. Use dedicated columns
# for the common shape and retain all other layouts in the generic fact table.
SPECIAL = {"impact": "id,owner,variant,chain,axes,runtime", "sequence": "id,members"}
LIMIT = 20 * 1024 * 1024
NAME = "schema6.json"
TOKEN = re.compile(rb"(NULL|[0-9]+|'[^']*+(?:''[^']*+)*+')(,|\))")


def literal(value):
    if isinstance(value, str):
        if any(c in value for c in "\n\r\0"):
            raise ValueError("Unexpected control character in record key")
        return b"'" + value.replace("'", "''").encode() + b"'"
    return b"NULL" if value is None else str(int(value)).encode()


def header(db, table):
    cols = SPECIAL.get(table) or ",".join(row[1] for row in db.execute(f"PRAGMA table_info({table})"))
    return f"INSERT INTO {table}({cols}) VALUES\n".encode()


def line(row):
    return b"(" + b",".join(map(literal, row)) + b")"


def parse(table, data):
    if not data.startswith(b"("):
        raise ValueError("Unexpected SQL statement")
    pos = 1
    row = []
    while True:
        match = TOKEN.match(data, pos)
        if not match:
            raise ValueError("Malformed SQL record")
        token, end = match.groups()
        pos = match.end()
        if token.startswith(b"'"):
            value = token[1:-1].replace(b"''", b"'").decode()
        else:
            value = None if token == b"NULL" else int(token)
        row.append(value)
        if end != b",":
            break
    if pos != len(data):
        raise ValueError("Trailing SQL")
    return row


def decode(db, table, content):
    prefix = header(db, table)
    if not content.startswith(prefix) or not content.endswith(b";\n"):
        raise ValueError("Invalid SQL partition")
    for record in content[len(prefix):-2].split(b",\n"):
        yield parse(table, record)


def project(row):
    key, kind, body = row
    if kind == "sequence":
        return "sequence", (key, body[1:-1])
    if kind == "impacts" and body.startswith('{"id":'):
        data = json.loads(body)
        if (list(data) == ["id","variant","chain","axes","runtime"]
                and isinstance(data["chain"], dict) and list(data["chain"]) == ["$r"]
                and type(data["runtime"]) is bool):
            return "impact", (key, data["id"], data["variant"], data["chain"]["$r"],
                              encode(data["axes"]).decode(), int(data["runtime"]))
    return "payload", row


def unproject(table, row):
    if table == "sequence":
        return row[0], "sequence", "["+row[1]+"]"
    if table == "impact":
        key, owner, variant, chain, axes, runtime = row
        return key, "impacts", encode(dict(id=owner, variant=variant, chain={"$r":chain},
                                           axes=json.loads(axes), runtime=bool(runtime))).decode()
    return row


def fact_parts(db):
    buffers = {}
    counts = {}
    for value in db.execute("SELECT id,kind,body FROM payload ORDER BY id"):
        table, row = project(value)
        if table not in buffers:
            buffers[table] = bytearray(header(db,table))
            counts[table] = 0
        record = line(row)
        if len(record)+256 > LIMIT:
            raise ValueError("Oversized fact")
        if len(buffers[table])+len(record)+4 > LIMIT or len(buffers[table]) >= 8*1024*1024:
            yield f"{table}-{counts[table]:06d}-0000.sql",bytes(buffers[table])+b";\n"
            counts[table] += 1
            buffers[table] = bytearray(header(db,table))
        if buffers[table].endswith(b")"):
            buffers[table].extend(b",\n")
        buffers[table].extend(record)
    for table, buf in sorted(buffers.items()):
        yield f"{table}-{counts[table]:06d}-0000.sql",bytes(buf)+b";\n"


def parts(db):
    yield from fact_parts(db)
    for table in TABLES[1:]:
        info = db.execute(f"PRAGMA table_info({table})").fetchall()
        order = ",".join(c[1] for c in sorted(info, key=lambda x:x[5]) if c[5])
        prefix = header(db, table)
        buf = bytearray(prefix)
        prev = None
        index = 0
        for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
            shard = sha(row[0][:1].encode())[:4]
            record = line(row)
            if len(prefix)+len(record)+2 > LIMIT:
                raise ValueError(f"Oversized SQL record in {table}")
            if prev is not None and (prev != shard or len(buf)+len(record)+4 > LIMIT):
                yield f"{table}-{prev}-{index:04}.sql", bytes(buf)+b";\n"
                buf = bytearray(prefix)
                index = index + 1 if prev == shard else 0
            if len(buf) > len(prefix):
                buf.extend(b",\n")
            prev = shard
            buf.extend(record)
        if prev is not None:
            yield f"{table}-{prev}-{index:04}.sql", bytes(buf)+b";\n"


def manifest(root):
    path = root / NAME
    if path.is_symlink() or path.stat().st_size > LIMIT:
        raise ValueError("Refusing linked manifest")
    data = json.loads(path.read_bytes(), object_pairs_hook=unique)
    if data["schema"] != 6 or type(data["revision"]) is not int or data["revision"] < 0:
        raise ValueError("Unsupported register format")
    for name in data["files"]:
        if not re.fullmatch(r"[a-z]+-[0-9a-f]{4,8}-[0-9]{4}\.sql", name) or name.split("-")[0] not in (*TABLES, *SPECIAL, "changes"):
            raise ValueError(f"Bad partition name {name}")
    return data


def check_files(root, files):
    if {p.name for p in root.glob("*.sql")} != set(files):
        raise ValueError("Partition inventory mismatch")
    for name, digest in files.items():
        p = root / name
        if p.is_symlink() or p.stat().st_size > LIMIT or sha(p.read_bytes()) != digest:
            raise ValueError(f"Partition mismatch {name}")


def restore(root, progress=None, expected=None, *, roundtrip=False):
    info = manifest(root)
    if expected is not None and info != expected:
        raise ValueError("Checkpoint changed while opening")
    db = connect()
    files = info["files"]
    try:
        if info.get("logical") != sha(encode(files)):
            raise ValueError("Invalid manifest digest")
        with db:
            db.execute("BEGIN")
            db.execute("PRAGMA defer_foreign_keys=ON")
            for i, (name, digest) in enumerate(files.items(), 1):
                path = root / name
                if path.is_symlink() or path.stat().st_size > LIMIT:
                    raise ValueError(name)
                content = path.read_bytes()
                if sha(content) != digest:
                    raise ValueError(f"Partition mismatch {name}")
                table = name.split("-")[0]
                if table == "changes":
                    apply_tail(db, content)
                    continue
                target = "payload" if table in SPECIAL else table
                count = len(db.execute(f"PRAGMA table_info({target})").fetchall())
                db.executemany(f"INSERT INTO {target} VALUES ({','.join('?'*count)})",
                               (unproject(table, row) for row in decode(db,table,content)))
                if progress:
                    progress(i, len(files))
            maximum = db.execute("SELECT coalesce(max(id),0) FROM payload").fetchone()[0]
            if maximum > db.execute("SELECT count(*) FROM payload").fetchone()[0] * 100 + 100000:
                raise ValueError("Invalid sparse fact IDs")
            seen = bytearray(maximum+1)
            for key, kind, body in db.execute("SELECT id,kind,body FROM payload ORDER BY id"):
                if key <= 0:
                    raise ValueError("Invalid fact ID")
                children = references(body.encode(), kind)
                if children:
                    if min(children) < 1 or max(children) >= key or not all(seen[n] for n in children):
                        raise ValueError("Invalid fact order")
                seen[key] = 1
        verify(db)
        if (roundtrip and info["logical"] != logical(db)) or info != manifest(root):
            raise ValueError("Noncanonical or changed checkpoint")
        check_files(root, files)
        return db
    except Exception:
        db.close()
        raise


def sync(directory):
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def recover(root):
    backup = root.parent / ("." + root.name + ".rollback")
    if backup.is_symlink():
        raise ValueError("Unsafe rollback directory")
    if not backup.exists():
        return
    marker = backup / "publish.json"
    if not marker.is_file() or marker.is_symlink():
        raise ValueError("Unrecognized backup directory")
    state = json.loads(marker.read_bytes(), object_pairs_hook=unique)
    for name, old in state.items():
        if name != NAME and not re.fullmatch(r"[a-z]+-[0-9a-f]{4,8}-[0-9]{4}\.sql", name):
            raise ValueError("Invalid recovery path")
        if (root/name).is_symlink() or (backup/name).is_symlink():
            raise ValueError("Unsafe recovery path")
        if old is not None and sha((backup / name).read_bytes()) != old:
            raise ValueError("Missing or corrupt recovery data")
    for name, old in state.items():
        if old is None:
            (root/name).unlink(missing_ok=True)
        else:
            with (root/name).open("wb") as stream:
                stream.write((backup/name).read_bytes())
                stream.flush()
                os.fsync(stream.fileno())
    sync(root)
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        backup.rename(Path(temp)/"restored")
        sync(root.parent)


def batched(db, table, rows):
    prefix = header(db, table)
    buf = bytearray(prefix)
    for row in rows:
        rec = line(row)
        if len(rec) + len(prefix) + 2 > LIMIT:
            raise ValueError("Oversized register change")
        if len(buf) + len(rec) + 4 > LIMIT:
            yield bytes(buf) + b";\n"
            buf = bytearray(prefix)
        if len(buf) > len(prefix):
            buf.extend(b",\n")
        buf.extend(rec)
    if len(buf) > len(prefix):
        yield bytes(buf) + b";\n"


def keys(db, table):
    cols = db.execute(f"PRAGMA table_info({table})").fetchall()
    return [c[1] for c in sorted(cols, key=lambda x:x[5]) if c[5]]


def snapshot(db, owner):
    entries = {}
    for table, field in (("responsibility","id"), ("mapping","owner"), ("link","block"),
                         ("review","block"), ("variant","owner"), ("outcome","owner")):
        cond = field+"=?" if field != "block" else "block IN (SELECT id FROM mapping WHERE owner=?)"
        n = len(keys(db, table))
        for row in db.execute(f"SELECT * FROM {table} WHERE {cond} ORDER BY 1,2,3", (owner,)):
            entries[(table, row[:n])] = row
    return entries


def upsert(db, table):
    fields = [c[1] for c in db.execute(f"PRAGMA table_info({table})") if not c[5]]
    return b" ON CONFLICT DO UPDATE SET " + ",".join(f"{k}=excluded.{k}" for k in fields).encode()


def deletion(db, table):
    return f"DELETE FROM {table} WHERE ({','.join(keys(db, table))})=".encode()


def append_batch(db, previous_id, owners, audits):
    yield from batched(db, "payload", db.execute("SELECT * FROM payload WHERE id>? ORDER BY id", (previous_id,)))
    yield from batched(db, "meta", (db.execute("SELECT * FROM meta WHERE name=?", (a,)).fetchone()
                                    for a in sorted(audits)))
    for owner in sorted(owners):
        after = snapshot(db, owner)
        before = owners[owner]
        for table, key in sorted(before.keys()-after.keys()):
            if table not in ("link", "variant", "outcome"):
                raise ValueError(f"Cannot delete {table}")
            yield deletion(db, table)+line(key)+b";\n"
        for table in TABLES[2:]:
            delta = [v for k,v in after.items() if k[0] == table and before.get(k) != v]
            for statement in batched(db, table, delta):
                statement = statement[:-2] + upsert(db, table) + b";\n"
                if len(statement) > LIMIT:
                    raise ValueError("Oversized change")
                yield statement


def apply_tail(db, content):
    for raw in content.removesuffix(b";\n").split(b";\n"):
        if raw.startswith(b"DELETE FROM "):
            table = raw.split(b" ",3)[2].decode()
            if table not in ("link", "variant", "outcome") or not raw.startswith(deletion(db, table)):
                raise ValueError("Invalid deletion")
            values = parse(table, raw[len(deletion(db, table)):])
            db.execute(f"DELETE FROM {table} WHERE "+" AND ".join(k+"=?" for k in keys(db,table)),values)
            continue
        table = raw.split(b"(",1)[0].split()[-1].decode()
        if table not in TABLES:
            raise ValueError("Unexpected change table")
        suffix = upsert(db, table) if table in TABLES[2:] else b""
        if not raw.endswith(suffix):
            raise ValueError("Malformed change")
        count = len(db.execute(f"PRAGMA table_info({table})").fetchall())
        db.executemany(f"INSERT INTO {table} VALUES ({','.join('?'*count)})"+suffix.decode(),
                       decode(db,table,raw.removesuffix(suffix)+b";\n"))


def verified_changes(db, previous_id, owners, audits):
    """Replay the delta against just its original rows before installing it."""
    with closing(connect()) as test:
        test.execute("PRAGMA foreign_keys=OFF")
        for records in owners.values():
            for (table, _), row in records.items():
                test.execute(f"INSERT INTO {table} VALUES ({','.join('?'*len(row))})", row)
        for statement in append_batch(db, previous_id, owners, audits):
            apply_tail(test, statement)
            yield statement
        for name in owners:
            if snapshot(db, name) != snapshot(test, name):
                raise ValueError(f"Change replay mismatch for {name}")
        for audit in audits:
            query = "SELECT hash FROM meta WHERE name=?"
            if db.execute(query, (audit,)).fetchone() != test.execute(query, (audit,)).fetchone():
                raise ValueError("Audit replay mismatch")
        query = "SELECT * FROM payload WHERE id>? ORDER BY id"
        if any(a != b for a,b in zip(db.execute(query, (previous_id,)),
                                    test.execute(query, (previous_id,)), strict=True)):
            raise ValueError("Fact replay mismatch")


def appended(root, old, statements):
    existing = [k for k in old["files"] if k.startswith("changes-")]
    index = len(existing)
    current = existing[-1] if existing else None
    content = bytearray((root/current).read_bytes() if current else b"")
    dirty = False
    for statement in statements:
        if len(content)+len(statement) > LIMIT:
            if dirty:
                yield current, bytes(content)
            current = None
            content.clear()
        if not current:
            current = f"changes-{index:08d}-0000.sql"
            index += 1
        content.extend(statement)
        dirty = True
    if dirty:
        yield current, bytes(content)


def durable(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def logical(db):
    return sha(encode({name:sha(content) for name, content in parts(db)}))


def export(db, root, revision=0, expected=None, *, changes=None, prepare=None):
    root = Path(root)
    root.mkdir(exist_ok=True, parents=True)
    old = manifest(root) if (root / NAME).exists() else None
    if old != expected:
        raise ValueError("Checkpoint base changed")
    prior = old["files"] if old else {}
    check_files(root, prior)
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        stage = Path(temp)
        files = {} if changes is None else dict(prior)
        content = parts(db) if changes is None else appended(root, old, changes)
        for name, payload in content:
            files[name] = sha(payload)
            if prior.get(name) != files[name]:
                durable(stage / name, payload)
        info = {"schema":6, "revision":revision, "files":files, "logical":sha(encode(files))}
        if info == old:
            return 0
        for name in files:
            if not (stage/name).exists():
                try:
                    os.link(root/name, stage/name)
                except OSError:
                    durable(stage/name,(root/name).read_bytes())
        serialized = json.dumps(info, indent=2).encode()+b"\n"
        if len(serialized) > LIMIT:
            raise ValueError("Oversized manifest")
        durable(stage / NAME, serialized)
        if changes is None:
            with closing(restore(stage, roundtrip=True)):
                pass
        else:
            check_files(stage, files)
            if manifest(stage) != info:
                raise ValueError("Invalid staged manifest")
        check_files(root, prior)
        if old and manifest(root) != old:
            raise ValueError("Concurrent checkpoint")
        changed = sorted(k for k in set(prior) | set(files) if prior.get(k) != files.get(k))
        if prepare:
            prepare(info)
        backup = root.parent / ("." + root.name + ".rollback")
        draft = stage/"rollback"
        draft.mkdir()
        state = {}
        for name in changed+[NAME]:
            state[name] = None
            if (root/name).exists():
                data = (root/name).read_bytes()
                durable(draft/name, data)
                state[name] = sha(data)
        durable(draft/"publish.json",encode(state))
        sync(draft)
        draft.rename(backup)
        sync(root.parent)
        try:
            for name in changed+[NAME]:
                if (stage/name).exists():
                    (stage/name).replace(root/name)
                else:
                    (root/name).unlink()
            sync(root)
            backup.rename(draft)
            sync(root.parent)
        except BaseException:
            recover(root)
            raise
        return len(changed)
