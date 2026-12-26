"""Schema 6 relational register. Only the workspace service owns a connection."""
import hashlib
import json
import sqlite3
import re
from functools import lru_cache

from . import store


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Register(sqlite3.Connection):
    pool = None


def connect():
    db = sqlite3.connect(":memory:", check_same_thread=False, factory=Register)
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE payload(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE meta(name TEXT PRIMARY KEY, hash INTEGER REFERENCES payload) WITHOUT ROWID;
        CREATE TABLE responsibility(id TEXT PRIMARY KEY, ordinal INTEGER UNIQUE, area TEXT,
            hash INTEGER REFERENCES payload) WITHOUT ROWID;
        CREATE TABLE mapping(id TEXT PRIMARY KEY, owner TEXT REFERENCES responsibility ON DELETE CASCADE,
            ordinal INTEGER, hash INTEGER REFERENCES payload, UNIQUE(owner,ordinal)) WITHOUT ROWID;
        CREATE TABLE review(block TEXT REFERENCES mapping ON DELETE CASCADE, ordinal INTEGER,
            hash INTEGER REFERENCES payload, PRIMARY KEY(block,ordinal)) WITHOUT ROWID;
        CREATE TABLE link(block TEXT REFERENCES mapping ON DELETE CASCADE, side TEXT,
            ordinal INTEGER, symbol TEXT, hash INTEGER REFERENCES payload, PRIMARY KEY(block,side,ordinal)) WITHOUT ROWID;
        CREATE INDEX reverse_symbol ON link(symbol,side);
        CREATE TABLE outcome(owner TEXT REFERENCES responsibility ON DELETE CASCADE, name TEXT,
            hash INTEGER REFERENCES payload, PRIMARY KEY(owner,name)) WITHOUT ROWID;
        CREATE TABLE variant(owner TEXT REFERENCES responsibility ON DELETE CASCADE, name TEXT,
            hash INTEGER REFERENCES payload, PRIMARY KEY(owner,name)) WITHOUT ROWID;
    """)
    db.create_function("content_key", 2, lambda kind, body: hashlib.sha256(
        kind.encode()+b"\0"+body.encode()).digest(), deterministic=True)
    db.execute("CREATE UNIQUE INDEX intern ON payload(content_key(kind,body))")
    return db


_REF = re.compile(rb'\{"\$r":([1-9][0-9]*)\}')
_ARRAYS = {"dependencies", "previous", "impacts", "targets", "bindings", "chain", "evidence"}
_FIELDS = {"descriptor", "sharing", "reconciliation", "provenance"}


def intern(db, kind, body):
    digest = hashlib.sha256(kind.encode()+b"\0"+body).digest()
    if db.pool is not None and digest in db.pool:
        return db.pool[digest]
    row = None if db.pool is not None else db.execute("SELECT id FROM payload WHERE content_key(kind,body)=?", (digest,)).fetchone()
    if row:
        return row[0]
    key = db.execute("INSERT INTO payload(kind,body) VALUES (?,?)", (kind, body.decode())).lastrowid
    if db.pool is not None:
        db.pool[digest] = key
    return key


def references(body, kind):
    if kind == "sequence":
        return set(json.loads(body))
    return {int(key) for key in _REF.findall(body)}


def put(db, value, kind="record"):
    # Share ordered sequences separately from the facts they refer to. A changed
    # dependency or location need not copy the other calls in a historical body.
    def pack(obj, field):
        if isinstance(obj, dict):
            if "$r" in obj:
                raise ValueError("Reserved source map key")
            obj = {k: pack(v, k) for k,v in obj.items()}
            if field in _FIELDS:
                return {"$r": intern(db, field, encode(obj))}
        elif isinstance(obj, list):
            if obj and (field in _ARRAYS or len(obj) > 16):
                ids = [intern(db, field, encode(pack(v, ""))) for v in obj]
                return {"$r": intern(db, "sequence", encode(ids))}
            obj = [pack(v, "") for v in obj]
        return obj
    return intern(db, kind, encode(pack(value, "")))


def decoder(db):
    @lru_cache(maxsize=4096)
    def expand(key):
        kind, body = db.execute("SELECT kind,body FROM payload WHERE id=?", (key,)).fetchone()
        if kind == "sequence":
            return b"[" + b",".join(expand(i) for i in json.loads(body)) + b"]"
        return _REF.sub(lambda m: expand(int(m[1])), body.encode())
    return lambda key: json.loads(expand(key))


def fetch(db, key):
    return decoder(db)(key)


def insert(db, row, ordinal):
    head = dict(row)
    owner = head["id"]
    if not owner or head["area"] != owner.partition(".")[0]:
        raise ValueError(f"Bad responsibility {owner}")
    for field in ("blockMap", "variants", "outcomes"):
        if field in head:
            head[field] = [] if field == "blockMap" else list(row[field])
    db.execute("INSERT INTO responsibility VALUES (?,?,?,?)", (owner, ordinal, head["area"], put(db, head, "responsibility")))
    for field, table in (("variants", "variant"), ("outcomes", "outcome")):
        for name, value in row.get(field, {}).items():
            db.execute(f"INSERT INTO {table} VALUES (?,?,?)", (owner, name, put(db, value, table)))
    for pos, block in enumerate(row.get("blockMap", [])):
        bid = block["id"]
        header = dict(block)
        sides = [k for k in ("jkx", "jk2", "jk3") if isinstance(block.get(k), list)]
        for field in sides + (["history"] if "history" in block else []):
            header[field] = []
        db.execute("INSERT INTO mapping VALUES (?,?,?,?)", (bid, owner, pos, put(db, header, "block")))
        for side in sides:
            for i, target in enumerate(block[side]):
                symbol = target.get("symbol") if isinstance(target, dict) else None
                db.execute("INSERT INTO link VALUES (?,?,?,?,?)", (bid, side, i, symbol, put(db, target, "endpoint")))
        for i, prior in enumerate(block.get("history", [])):
            db.execute("INSERT INTO review VALUES (?,?,?)", (bid, i, put(db, prior, "history")))


def read(db, owner, history=True):
    match = db.execute("SELECT hash FROM responsibility WHERE id=?", (owner,)).fetchone()
    if not match:
        raise KeyError(owner)
    decode = decoder(db)
    row = decode(match[0])
    for field, table in (("variants", "variant"), ("outcomes", "outcome")):
        if field in row:
            keys = dict(db.execute(f"SELECT name,hash FROM {table} WHERE owner=?", (owner,)))
            row[field] = {k: decode(keys[k]) for k in row[field]}
    for bid, key in db.execute("SELECT id,hash FROM mapping WHERE owner=? ORDER BY ordinal", (owner,)):
        block = decode(key)
        for side, target in db.execute("SELECT side,hash FROM link WHERE block=? ORDER BY side,ordinal", (bid,)):
            block[side].append(decode(target))
        if history and "history" in block:
            block["history"] = [decode(k) for k, in db.execute(
                "SELECT hash FROM review WHERE block=? ORDER BY ordinal", (bid,))]
        elif not history:
            block.pop("history", None)
        row["blockMap"].append(block)
    return row


def verify(db):
    if not db.execute("SELECT 1 FROM meta WHERE name='original'").fetchone():
        raise ValueError("Missing register metadata")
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
    db.pool = {}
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
    db.pool = None
    verify(db)
    return db
