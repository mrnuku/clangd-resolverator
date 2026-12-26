"""Derived, replaceable semantic facts scoped to explicit compilation contexts."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import threading

from .. import blocks
from ..discovery import find_clangd
from ..engine import AnalysisEngine
from ..fragments import Fragment, INCLUDE, expand
from ..lsp import LspClient, LspError
from ..paths import display_path, path_to_uri, resolve_source
from ..text import read_source
from ..workspace import TransactionManager
from .contexts import Contexts, arguments, content, current, encode, key
from .jobs import profile


VERSION = 2
READ_ONLY = {"symbol-info", "definition", "references", "implementation", "calls",
             "symbols", "types", "hover", "block-at", "block-list", "block-dependencies"}


def _environment():
    names = ("INCLUDE", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "CPATH", "SDKROOT", "CL",
             "_CL_", "MACOSX_DEPLOYMENT_TARGET", "CLANGD_PATH")
    return key({name: os.getenv(name) for name in names})


@profile("dependencies")
def _inputs(database, context, clangd):
    scanner = clangd.with_name("clang-scan-deps" + clangd.suffix)
    proc = subprocess.run([str(scanner), f"-compilation-database={database}",
                           "-format=experimental-full", "-j", "1"],
                          capture_output=True, timeout=120)
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors="replace")[:4000])
    report = json.loads(proc.stdout)
    commands = [c for tu in report["translation-units"] for c in tu["commands"]]
    inputs = {Path(context["root"]) / context["file"], clangd, scanner}
    row = context["command"]
    for raw in arguments(row):
        arg = raw.strip('"')
        if arg.startswith("@"):
            inputs.add(Path(row["directory"]) / arg[1:].strip('"'))
    if os.name == "nt":
        inputs.update(clangd.parent.glob("LLVM*.dll"))
        inputs.update(clangd.parent.glob("clang*.dll"))
    for cmd in commands + report.get("modules", []):
        inputs.update(Path(p) for p in cmd["file-deps"])
        if cmd.get("executable"):
            inputs.add(Path(cmd["executable"]))
    if not commands:
        raise ValueError("No scanned compilation command")
    compiler = Path(context["compiler"])
    if compiler.is_file():
        inputs.add(compiler)
    return {str(p.resolve()): content(p) for p in sorted(inputs)}


def _verify(context, metadata, databases, hashes):
    if metadata.get("version") != VERSION or not current(context, databases):
        return False
    if metadata["environment"] != _environment():
        return False
    for path, digest in metadata["inputs"].items():
        if path not in hashes:
            hashes[path] = content(path)
        if hashes[path] != digest:
            return False
    return True


@contextmanager
def _parse(directory, context):
    """One exact build command per clangd process, no inherited background index."""
    if not current(context, {}):
        raise ValueError("Stale compile command. Re-ingest this profile")
    root = Path(context["root"])
    clangd = find_clangd()
    with TemporaryDirectory(dir=directory) as tmp:
        database = Path(tmp) / "compile_commands.json"
        database.write_text(encode([context["command"]]), encoding="utf-8")
        inputs = _inputs(database, context, clangd)
        client = LspClient(clangd, root, database, extra_args=(
            "--background-index=false", "--enable-config=false"))
        try:
            client.initialize()
            engine = AnalysisEngine(client, TransactionManager(root, Path(tmp), client.position_encoding))
            diagnostics = engine.query(dict(operation="diagnostics", file=context["file"]))
            errors = sum(d.get("severity") == 1 for d in diagnostics["diagnostics"])
            metadata = dict(version=VERSION, inputs=inputs, clangd=client.server_info,
                            environment=_environment(),
                            errors=errors, diagnostics=diagnostics,
                            confirmed=not errors and not context.get("unsupported"))
            yield engine, metadata
            if (not current(context, {}) or metadata["environment"] != _environment() or
                    inputs != _inputs(database, context, clangd)):
                raise ValueError("Compilation inputs changed during scan")
        finally:
            client.close()


def _probe(engine, context, items):
    results = []
    for item in items:
        if item["operation"] not in READ_ONLY or item.get("file", context["file"]) != context["file"]:
            raise ValueError("Only read-only probes of the selected unit are supported")
        results.append(engine.query(dict(item, file=context["file"])))
    return results


def _walk(symbols, owner=""):
    for symbol in symbols:
        yield owner, symbol
        yield from _walk(symbol.get("children", []), owner + symbol["name"] + "::")


class _Document(Fragment):
    """Reuse ASTs and symbol info while a single document version is active."""
    def __init__(self, *args):
        super().__init__(*args)
        self.responses = {}

    def query(self, request):
        operation = request["operation"]
        parts = ("line", "column") if operation == "symbol-info" else (
            "startLine", "startColumn", "endLine", "endColumn")
        selector = (operation, *(request[k] for k in parts))
        if selector not in self.responses:
            with profile(operation):
                self.responses[selector] = super().query(request)
        return self.responses[selector]


def _entities(engine, document, file, context):
    """Reuse the block collector's USRs, source coordinates and guard fingerprints."""
    client = engine.client
    symbols = client.request("textDocument/documentSymbol", {"textDocument": {"uri": document.uri}})
    selected = defaultdict(list)
    for block in blocks.collect(document, dict(operation="block-list", file=file), document,
                                engine.root / file, document.text, document.uri, engine):
        selected[block["usr"]].append(block)
    for container, symbol in _walk(symbols or []):
        if "selectionRange" not in symbol:
            continue
        pos = document.position(document.uri, symbol["selectionRange"]["start"])
        line, column = pos["line"], pos["column"]
        if not 1 <= line <= len(document.lines):
            continue
        info = document.query(dict(operation="symbol-info", **pos)) or []
        if len(info) != 1 or not info[0].get("usr"):
            continue
        usr = info[0]["usr"]
        name = symbol["name"]
        identity = key([context["context"], file, usr, name, line, column])
        body = [b for b in selected[usr] if not b["context"] and
                (b["line"], b["column"]) <= (line, column) < (b["endLine"], b["endColumn"])]
        if body:
            start = (body[0]["line"], body[0]["column"])
            end = (body[0]["endLine"], body[0]["endColumn"])
            body = [b for b in selected[usr] if start <= (b["line"], b["column"]) and
                    (b["endLine"], b["endColumn"]) <= end]
        refs = body[0]["dependencies"] if body else []
        deps = [r["usr"] for r in refs if r["usr"]]
        values = dict(id=identity, usr=usr, name=name, file=file, kind=symbol["kind"],
                      project=context["project"], revision=context["revision"], context=context["context"],
                      ownership=container.rstrip(":"), types=[symbol["detail"]] if symbol.get("detail") else [],
                      definition=info[0].get("definitionRange") == {
                          "uri": document.uri, "range": symbol["selectionRange"]},
                      blocks=body, structure=[] if not body else [body[0]["kind"]],
                      guards=list(dict.fromkeys(g for b in body for g in b["guards"])),
                      dependencies=deps, state=[u for u in deps if "@FI@" in u],
                      constants=[], callees=[], callers=[], overrides=[], **pos)
        if body:
            tree = document.query(dict(operation="ast", startLine=start[0], startColumn=start[1],
                                       endLine=end[0], endColumn=end[1]))
            cache = {}
            for node in blocks.nodes(tree, start, end):
                if node.get("role") == "statement":
                    values["structure"].append(node["kind"])
                if node["kind"] in {"If", "While", "For", "Switch", "CXXForRange"}:
                    children = [c for c in node.get("children", []) if "range" in c]
                    if children:
                        span = blocks.bounds(children[-1])
                        for guard in blocks.guards(node, *span, document.lines):
                            if guard not in values["guards"]:
                                values["guards"].append(guard)
                if node["kind"].endswith("Literal"):
                    values["constants"].append(blocks.fragment(document.lines, *blocks.bounds(node)))
                if node["kind"].endswith("Call") and node.get("children"):
                    callee = node["children"][0]
                    refs = blocks.dependencies(document, file, callee, document.lines, start, end, cache)
                    if refs and refs[0]["usr"]:
                        values["callees"].append(refs[0]["usr"])
        if symbol["kind"] == 6:
            raw = client.request("textDocument/implementation", {
                "textDocument": {"uri": document.uri}, "position": symbol["selectionRange"]["start"]})
            for location in raw or []:
                if location.get("uri") == document.uri:
                    target = document.position(document.uri, location["range"]["start"])
                    if 1 <= target["line"] <= len(document.lines):
                        values["overrides"].append(dict(file=file, **target))
        yield values


@contextmanager
def _expanded(client, unit, text):
    # Reopen to rebuild the preamble. A didChange can reuse the old includes,
    # causing declarations inside the replacement to disappear.
    version, original = client.opened[unit]
    uri = path_to_uri(unit)

    def send(number, source):
        client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        client.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": "c" if unit.suffix == ".c" else "cpp",
            "version": number, "text": source}})
        client.opened[unit] = (number, source)
        return client.wait_for_diagnostics(uri, client.timeout, number)

    try:
        result = send(version + 1, text)
        if result is None:
            raise TimeoutError("No current diagnostics for include expansion")
        if any(d.get("severity") == 1 for d in result["diagnostics"]):
            raise ValueError(f"Invalid include expansion: {result['diagnostics']}")
        yield
    finally:
        send(version + 2, original)


def _scan(engine, context, files, inputs):
    root = engine.root
    unit = root / context["file"]
    original = engine.client.open_document(unit)
    entities = []
    for path in dict.fromkeys([unit, *(resolve_source(root, f) for f in files)]):
        if str(path) not in inputs:
            raise ValueError(f"Not an active include of this unit: {path}")
        file = display_path(root, path)
        text, offset, change = original, 0, nullcontext()
        if path != unit:
            text, _ = read_source(path)
            # Unlike standalone header parsing, this preserves macros defined in the includer.
            lines = original.splitlines()
            sites = [i for i, line in enumerate(lines) if (m := INCLUDE.match(line))
                     and (unit.parent / m[1]).resolve() == path]
            if len(sites) != 1:
                raise ValueError(f"Expected one direct quoted include of {file}")
            offset = sites[0]
            m = INCLUDE.match(lines[offset])
            links = engine.query(dict(operation="definition", file=context["file"],
                                      line=offset + 1, column=m.start(1) + 1))
            if len(links) != 1 or links[0]["path"] != file:
                raise ValueError(f"Unverified include site: {file}")
            change = _expanded(engine.client, unit, expand(unit, original, offset, path, text))
        with profile("overlay" if path != unit else "symbols"), change:
            document = _Document(engine, unit, offset, text)
            entities.extend(_entities(engine, document, file, context))
    callers = defaultdict(set)
    for item in entities:
        for callee in item["callees"]:
            callers[callee].add(item["usr"])
    for item in entities:
        item["callers"] = sorted(callers[item["usr"]])
    return entities


class SymbolIndex:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(exist_ok=True, parents=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.directory / "analysis.sqlite", check_same_thread=False)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.contexts = Contexts(self.db)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS assessments(
                context TEXT PRIMARY KEY REFERENCES contexts ON DELETE CASCADE, data TEXT);
            CREATE TABLE IF NOT EXISTS scans(
                context TEXT PRIMARY KEY REFERENCES contexts ON DELETE CASCADE, data TEXT);
            CREATE TABLE IF NOT EXISTS symbols(
                id TEXT PRIMARY KEY, context TEXT REFERENCES scans ON DELETE CASCADE,
                name TEXT, usr TEXT, file TEXT, data TEXT);
            CREATE INDEX IF NOT EXISTS names ON symbols(context,name);
            CREATE INDEX IF NOT EXISTS identities ON symbols(context,usr);
            CREATE INDEX IF NOT EXISTS documents ON symbols(context,file);
            CREATE TABLE IF NOT EXISTS edges(
                source TEXT REFERENCES symbols ON DELETE CASCADE, context TEXT, target TEXT);
            CREATE INDEX IF NOT EXISTS incoming ON edges(context,target);
            CREATE INDEX IF NOT EXISTS outgoing ON edges(source);
        """)

    def close(self):
        with self.lock:
            self.db.close()

    def _save(self, context, meta, entities):
        with self.db:
            self.db.execute("DELETE FROM assessments WHERE context=?", (context,))
            self.db.execute("INSERT OR REPLACE INTO scans VALUES(?,?)", (context, encode(meta)))
            self.db.executemany("INSERT INTO symbols VALUES(?,?,?,?,?,?)", (
                (s["id"], context, s["name"], s["usr"], s["file"], encode(s)) for s in entities))
            self.db.executemany("INSERT INTO edges VALUES(?,?,?)", (
                (s["id"], context, u) for s in entities for u in s["dependencies"]))

    def _status(self, context, databases, hashes, *, coverage=False):
        identity = context["context"]
        probe = None
        if coverage:
            probe = self.db.execute("SELECT data FROM assessments WHERE context=?", (identity,)).fetchone()
            if probe:
                metadata = json.loads(probe[0])
                if "status" in metadata:
                    return metadata
        row = probe or self.db.execute("SELECT data FROM scans WHERE context=?", (identity,)).fetchone()
        if not row:
            status = "unscanned" if current(context, databases) else "stale"
            return dict(fresh=False, confirmed=False, status=status)
        metadata = json.loads(row[0])
        try:
            fresh = _verify(context, metadata, databases, hashes)
        except (OSError, ValueError):
            fresh = False
        return metadata | dict(fresh=fresh, confirmed=fresh and metadata["confirmed"],
                               status="current" if fresh else "stale")

    def _coverage(self, request):
        result, databases, hashes = [], {}, {}
        for (row,) in self.db.execute("SELECT metadata FROM profiles ORDER BY project,profile"):
            profile = json.loads(row)
            if any(k in request and request[k] != profile[k] for k in ("project", "profile")):
                continue
            units, files = [], defaultdict(int)
            for identity, data in self.db.execute(
                    "SELECT id,data FROM contexts WHERE project=? AND profile=? ORDER BY file,id",
                    (profile["project"], profile["profile"])):
                context = dict(context=identity, **json.loads(data))
                status = self._status(context, databases, hashes, coverage=True)
                files[context["file"]] += 1
                source = Path(context["root"]) / context["file"]
                units.append(dict(context=identity, file=context["file"], status=status["status"],
                                  missingSource=not source.is_file(), confirmed=status["confirmed"],
                                  errors=status.get("errors", 0)))
            result.append(profile | dict(
                units=units, contexts=len(units), files=len(files),
                ambiguous=sum(n > 1 for n in files.values()), inferred=0,
                missing=max(0, profile["expected"] - len(units)),
                missingSources=sum(u["missingSource"] for u in units),
                stale=sum(u["status"] == "stale" for u in units),
                confirmed=sum(u["confirmed"] for u in units),
                diagnosticFailures=sum(bool(u["errors"]) for u in units),
                timeouts=sum(u["status"] == "timeout" for u in units),
                failed=sum(u["status"] == "failed" for u in units)))
        return {"profiles": result}

    def _invalidate(self):
        stale = []
        hashes, databases = {}, {}
        for ctx, data in self.db.execute(
                "SELECT id,contexts.data FROM contexts JOIN scans ON contexts.id=scans.context ORDER BY id"):
            context = dict(context=ctx, **json.loads(data))
            if not self._status(context, databases, hashes)["fresh"]:
                stale.append(ctx)
        affected = [row[0] for ctx in stale for row in self.db.execute(
            "SELECT id FROM symbols WHERE context=? ORDER BY id", (ctx,))]
        with self.db:
            self.db.executemany("DELETE FROM scans WHERE context=?", ((ctx,) for ctx in stale))
        return dict(contexts=stale, symbols=affected)

    def request(self, request):
        with self.lock:
            op = request["operation"]
            if op == "context-ingest":
                return self.contexts.ingest(request)
            if op == "context-coverage":
                return self._coverage(request)
            if op == "symbol-invalidate":
                return self._invalidate()
            if op == "symbol-query" and "id" in request and "context" not in request:
                row = self.db.execute("SELECT context FROM symbols WHERE id=?", (request["id"],)).fetchone()
                if row:
                    request = request | dict(context=row[0])
            context = self.contexts.select(request)
            identity = context["context"]
            if op == "context-select":
                return context | dict(current=current(context, {}))
            if op in ("symbol-scan", "context-probe"):
                try:
                    with _parse(self.directory, context) as (engine, metadata):
                        if op == "context-probe":
                            results = _probe(engine, context, request.get("items", []))
                        else:
                            metadata["files"] = request.get("files", [])
                            entities = _scan(engine, context, metadata["files"], metadata["inputs"])
                except (OSError, ValueError, LspError, subprocess.TimeoutExpired) as error:
                    timeout = isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) or (
                        "timed out" in str(error).lower())
                    failure = dict(confirmed=False, fresh=False, status="timeout" if timeout else "failed",
                                   error=str(error))
                    with self.db:
                        self.db.execute("INSERT OR REPLACE INTO assessments VALUES(?,?)",
                                        (identity, encode(failure)))
                    raise
                if op == "context-probe":
                    with self.db:
                        self.db.execute("INSERT OR REPLACE INTO assessments VALUES(?,?)",
                                        (identity, encode(metadata)))
                    return context | metadata | dict(results=results, fresh=True)
                self._save(identity, metadata, entities)
                return context | metadata | dict(symbols=len(entities), fresh=True)
            if op != "symbol-query":
                raise ValueError(f"Unknown symbol operation: {op}")
            status = self._status(context, {}, {})
            where, params = ["context=?"], [identity]
            for field in ("name", "usr", "id"):
                if field in request:
                    where.append(field + "=?")
                    params.append(request[field])
            if "refersTo" in request:
                where.append("id IN (SELECT source FROM edges WHERE context=? AND target=?)")
                params.extend((identity, request["refersTo"]))
            sql = "SELECT data FROM symbols WHERE " + " AND ".join(where) + " ORDER BY file,id"
            rows = []
            if status["fresh"]:
                for (value,) in self.db.execute(sql, params):
                    rows.append(dict(json.loads(value), fresh=True, confirmed=status["confirmed"]))
            return context | status | dict(symbols=rows, requiresLiveVerification=True)
