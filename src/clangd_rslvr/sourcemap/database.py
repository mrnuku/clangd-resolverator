"""Schema 6 relational register. Only the workspace service owns a connection."""
import hashlib
import json
import sqlite3
import zlib

from . import store


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def connect():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE payload(hash TEXT PRIMARY KEY, body BLOB NOT NULL) WITHOUT ROWID;
        CREATE TABLE meta(name TEXT PRIMARY KEY, hash TEXT REFERENCES payload) WITHOUT ROWID;
        CREATE TABLE responsibility(id TEXT PRIMARY KEY, ordinal INTEGER UNIQUE, area TEXT,
            hash TEXT REFERENCES payload) WITHOUT ROWID;
        CREATE TABLE mapping(id TEXT PRIMARY KEY, owner TEXT REFERENCES responsibility ON DELETE CASCADE,
            ordinal INTEGER, hash TEXT REFERENCES payload, UNIQUE(owner,ordinal)) WITHOUT ROWID;
        CREATE TABLE review(block TEXT REFERENCES mapping ON DELETE CASCADE, ordinal INTEGER,
            hash TEXT REFERENCES payload, PRIMARY KEY(block,ordinal)) WITHOUT ROWID;
        CREATE TABLE link(block TEXT REFERENCES mapping ON DELETE CASCADE, side TEXT,
            ordinal INTEGER, symbol TEXT, hash TEXT REFERENCES payload, PRIMARY KEY(block,side,ordinal)) WITHOUT ROWID;
        CREATE INDEX reverse_symbol ON link(symbol,side);
        CREATE TABLE outcome(owner TEXT REFERENCES responsibility ON DELETE CASCADE, name TEXT,
            hash TEXT REFERENCES payload, PRIMARY KEY(owner,name)) WITHOUT ROWID;
        CREATE TABLE variant(owner TEXT REFERENCES responsibility ON DELETE CASCADE, name TEXT,
            hash TEXT REFERENCES payload, PRIMARY KEY(owner,name)) WITHOUT ROWID;
    """)
    return db


def put(db, value):
    data = encode(value)
    key = sha(data)
    if not db.execute("SELECT 1 FROM payload WHERE hash=?", (key,)).fetchone():
        db.execute("INSERT INTO payload VALUES (?,?)", (key, zlib.compress(data, 2)))
    return key


def fetch(db, key):
    body, = db.execute("SELECT body FROM payload WHERE hash=?", (key,)).fetchone()
    return json.loads(zlib.decompress(body))


def insert(db, row, ordinal):
    head = dict(row)
    owner = head["id"]
    if not owner or head["area"] != owner.partition(".")[0]:
        raise ValueError(f"Bad responsibility {owner}")
    for field in ("blockMap", "variants", "outcomes"):
        if field in head:
            head[field] = [] if field == "blockMap" else list(row[field])
    db.execute("INSERT INTO responsibility VALUES (?,?,?,?)", (owner, ordinal, head["area"], put(db, head)))
    for field, table in (("variants", "variant"), ("outcomes", "outcome")):
        for name, value in row.get(field, {}).items():
            db.execute(f"INSERT INTO {table} VALUES (?,?,?)", (owner, name, put(db, value)))
    for pos, block in enumerate(row.get("blockMap", [])):
        bid = block["id"]
        header = dict(block)
        sides = [k for k in ("jkx", "jk2", "jk3") if isinstance(block.get(k), list)]
        for field in sides + (["history"] if "history" in block else []):
            header[field] = []
        db.execute("INSERT INTO mapping VALUES (?,?,?,?)", (bid, owner, pos, put(db, header)))
        for side in sides:
            for i, target in enumerate(block[side]):
                symbol = target.get("symbol") if isinstance(target, dict) else None
                db.execute("INSERT INTO link VALUES (?,?,?,?,?)", (bid, side, i, symbol, put(db, target)))
        for i, prior in enumerate(block.get("history", [])):
            db.execute("INSERT INTO review VALUES (?,?,?)", (bid, i, put(db, prior)))


def read(db, owner, history=True):
    match = db.execute("SELECT hash FROM responsibility WHERE id=?", (owner,)).fetchone()
    if not match:
        raise KeyError(owner)
    row = fetch(db, match[0])
    for field, table in (("variants", "variant"), ("outcomes", "outcome")):
        if field in row:
            keys = dict(db.execute(f"SELECT name,hash FROM {table} WHERE owner=?", (owner,)))
            row[field] = {k: fetch(db, keys[k]) for k in row[field]}
    for bid, key in db.execute("SELECT id,hash FROM mapping WHERE owner=? ORDER BY ordinal", (owner,)):
        block = fetch(db, key)
        for side, target in db.execute("SELECT side,hash FROM link WHERE block=? ORDER BY side,ordinal", (bid,)):
            block[side].append(fetch(db, target))
        if history and "history" in block:
            block["history"] = [fetch(db, k) for k, in db.execute(
                "SELECT hash FROM review WHERE block=? ORDER BY ordinal", (bid,))]
        elif not history:
            block.pop("history", None)
        row["blockMap"].append(block)
    return row


def verify(db):
    if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Invalid sourcemap database")


def inventory(root):
    return {f.name: (f.stat().st_size, f.stat().st_mtime_ns) for f in root.glob("*.json")}


def migrate(root, split=(), progress=None):
    before = inventory(root)
    index = store._read(root / "index.json", True)
    if index["schema"] != 5:
        raise ValueError("Expected schema 5")
    positions = {key: i for i, key in enumerate(index["order"])}
    db = connect()
    with db:
        head = {k: v for k, v in index.items() if k not in ("order", "storage")}
        db.execute("INSERT INTO meta VALUES ('original',?)", (put(db, head),))
        if encode(fetch(db, put(db, head))) != encode(head):
            raise ValueError("Metadata mismatch")
        for i, row in enumerate(store._records(root, index, split), 1):
            owner = row["id"]
            insert(db, row, positions[owner])
            if sha(encode(row)) != sha(encode(read(db, owner))):
                raise ValueError(f"Round trip failed for {owner}")
            if progress:
                progress(i, len(positions))
        if before != inventory(root):
            raise ValueError("Source changed during migration")
    verify(db)
    return db
