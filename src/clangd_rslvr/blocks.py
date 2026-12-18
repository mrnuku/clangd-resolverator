"""Read-only semantic selections. All positions are one-based, ends exclusive."""
from __future__ import annotations

import hashlib
import json
import re

from .paths import display_path


def point(pos):
    return pos["line"], pos["column"]


def bounds(node):
    span = node["range"]
    return point(span["start"]), point(span["end"])


def functions(symbols, prefix=""):
    for symbol in symbols:
        name = prefix + symbol["name"]
        if symbol["kind"] in (6, 9, 12) and "range" in symbol:
            yield name, symbol
        yield from functions(symbol.get("children", []), name + "::")


def selections(tree, request):
    """Emit disjoint arms, including the condition for the first arm."""
    def walk(node, context):
        children = [c for c in node.get("children", []) if "range" in c]
        kind = node["kind"]
        start, end = bounds(node)
        arms = kind == "If" and "has_else" in node.get("arcana", "") and len(children) >= 3
        if kind in {"If", "Compound", "Switch", "For", "CXXForRange", "While", "Do",
                    "Case", "Default", "CXXTry", "CXXCatch"} or node is tree:
            yield kind, context, start, bounds(children[-2])[1] if arms else end, node
        if arms and children[-1]["kind"] != "If":
            yield "Else", context, *bounds(children[-1]), children[-1]
        if kind == "Compound" and request.get("width"):
            width = request["width"]
            if not isinstance(width, int) or width < 1:
                raise ValueError("Invalid statement width")
            for i in range(len(children) + 1 - width):
                yield "Statements", context, bounds(children[i])[0], bounds(children[i+width-1])[1], node
        if kind == "Compound" and request.get("endLine"):
            inside = [c for c in children if request["line"] <= bounds(c)[0][0]
                      and bounds(c)[1][0] <= request["endLine"]]
            if inside:
                yield "Statements", context, bounds(inside[0])[0], bounds(inside[-1])[1], node
        for i, child in enumerate(children):
            parent = "Else" if arms and i == len(children) - 1 else kind
            if kind == "Compound" and child["kind"] in {"Case", "Default"}:
                last = child
                for item in children[i+1:]:
                    if item["kind"] in {"Case", "Default"}:
                        break
                    last = item
                yield child["kind"], context + [parent], bounds(child)[0], bounds(last)[1], node
                for nested in child.get("children", []):
                    if "range" in nested:
                        yield from walk(nested, context + [parent, child["kind"]])
                continue
            yield from walk(child, context + [parent])

    yield from walk(tree, [])


def discover(engine, request, normalizer):
    path, text, uri = engine._document(request)
    # Normalize positions against one immutable document snapshot. Reading and
    # splitting the source for every AST node is quadratic on large importers.
    from .fragments import Fragment, expand, inclusion, overlay, INCLUDE
    document = Fragment(engine, path, 0, text)
    result = collect(document, request, document, path, text, uri, engine)
    if path.suffix.lower() not in {".inl", ".inc"} or (result and request.get("line")):
        return result
    if not compiled(engine, path) or path in engine._block_sources:
        return result

    # A standalone implementation fragment can lack its class declarations.
    source = inclusion(engine._block_sources, engine.root, path, engine._fragment_includes)
    if not source:
        return result
    parent, offset = source
    original = engine.client.open_document(parent)
    match = INCLUDE.match(original.splitlines()[offset])
    if not match:
        return result
    links = engine.query(dict(operation="definition", file=display_path(engine.root, parent),
                              line=offset + 1, column=match.start(1) + 1))
    if len(links) != 1 or links[0]["path"] != display_path(engine.root, path):
        return result
    context = Fragment(engine, parent, offset, text)
    expanded = expand(parent, original, offset, path, text)
    with overlay(engine.client, parent, expanded):
        extra = collect(context, request, context, path, text, context.uri, engine)
    # A full-file listing can contain both standalone and context-only functions.
    # Preserve previously published standalone fingerprints for the former.
    existing = {bounds_coordinates(x) for x in result}
    result.extend(x for x in extra if bounds_coordinates(x) not in existing)
    return sorted(result, key=lambda x: (x["line"], x["column"]))


def selected(anchors, kind, lines, start, end):
    """Retain the old coordinates and every possible relocation, including ties."""
    if not anchors:
        return True
    candidates = [a for a in anchors if a["kind"] == kind]
    if any(a["line"] == start[0] for a in candidates):
        return True
    wanted = {a["fingerprint"] for a in candidates if a.get("fingerprint")}
    return bool(wanted) and digest(tokens(fragment(lines, start, end))) in wanted


def collect(engine, request, normalizer, path, text, uri, owner):
    symbols = engine.client.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})
    cache = {}
    line = request.get("line")
    if request.get("endLine") and (not line or line > request["endLine"]):
        raise ValueError("Select ordered statement lines")
    lines = text.split("\n")
    result = []
    last_line = len(text.splitlines())
    for name, symbol in functions(symbols or []):
        span = normalizer.generic({"range": symbol["range"]}, uri)
        first, last = bounds(span)
        if first[0] < 1 or last[0] > last_line:
            continue
        if line and not first[0] <= line <= last[0]:
            continue
        tree = engine.query(dict(operation="ast", file=request["file"], startLine=first[0],
                                 startColumn=first[1], endLine=last[0], endColumn=last[1]))
        if not tree or not any(c.get("kind") == "Compound" for c in tree.get("children", [])):
            continue
        pos = normalizer.position(uri, symbol["selectionRange"]["start"])
        info = engine.query(dict(operation="symbol-info", file=request["file"], **pos)) or []
        usr = info[0].get("usr", "") if len(info) == 1 else ""
        for kind, context, start, end, node in selections(tree, request):
            if request["operation"] in ("block-at", "block-dependencies") and not start <= (line, request["column"]) < end:
                continue
            if not selected(request.get("anchors"), kind, lines, start, end):
                continue
            desc = dict(file=display_path(engine.root, path), function=name, usr=usr,
                        kind=kind, context=context, line=start[0], column=start[1],
                        endLine=end[0], endColumn=end[1], provisional=not usr or not compiled(owner, path))
            if kind == "Statements":
                desc["width"] = sum(1 for c in node["children"] if "range" in c
                                    and start <= bounds(c)[0] and bounds(c)[1] <= end)
            desc.update(fingerprints(lines, tree, node, start, end))
            desc["guards"] = guards(tree, start, end, lines)
            desc["dependencies"] = dependencies(engine, request["file"], node, lines, start, end, cache)
            result.append(desc)
    return result


def digest(values):
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


TOKEN = re.compile(
    r'//[^\n]*|/\*.*?\*/|(?:u8|[LuU])?R"(?P<tag>[^\s()\\]{0,16})\(.*?\)(?P=tag)"\w*|'
    r'''(?:u8|[LuU])?(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')\w*|'''
    r"\d(?:[\w.']|(?<=[eEpP])[+-])*|\w+|>>=|<<=|<=>|->\*|\.\.\.|::|\+\+|--|->|"
    r"\.\*|&&|\|\||<<|>>|##|[-+*/%&|^!=<>]=|\S", re.S)


def tokens(source):
    return [m[0] for m in TOKEN.finditer(source) if not m[0].startswith(("//", "/*"))]


def fragment(lines, start, end):
    a, b = start
    c, d = end
    selected = lines[a-1:c]
    selected[-1] = selected[-1][:d-1]
    selected[0] = selected[0][b-1:]
    return "\n".join(selected)


def nodes(node, start, end):
    if "range" not in node:
        return
    a, b = bounds(node)
    if a >= end or b <= start:
        return
    if start <= a and b <= end:
        yield node
    for child in node.get("children", []):
        yield from nodes(child, start, end)


def fingerprints(lines, tree, node, start, end):
    body = tokens(fragment(lines, start, end))
    shape = [n["kind"] for n in nodes(node, start, end) if n.get("role") == "statement"]
    before = tokens(fragment(lines, bounds(tree)[0], start))
    after = tokens(fragment(lines, end, bounds(tree)[1]))
    return dict(fingerprint=digest(body), structure=digest(shape),
                before=digest(before[-12:]), after=digest(after[:12]))


def resolve(old, choices):
    same = [c for c in choices if c["kind"] == old["kind"]]
    local = [c for c in same if old["usr"] and c["usr"] == old["usr"]]
    exact = [c for c in same if c["fingerprint"] == old["fingerprint"]]
    pool = [c for c in exact if c in local] or exact or local
    if not pool:
        return {"status": "missing"}
    if len(pool) > 1:
        contextual = [c for c in pool if all(c[k] == old[k] for k in ("before", "after", "context"))]
        if len(contextual) != 1:
            return dict(status="ambiguous", candidates=pool)
        pool = contextual
    new = pool[0]
    changed = [key for key in ("file", "function", "usr", "context", "structure", "fingerprint",
                                "dependencies", "guards") if new.get(key) != old.get(key)]
    if new["provisional"] or old["provisional"]:
        status = "unavailable"
    elif new not in local:
        status = "extracted"
    elif set(changed) - {"file"}:
        status = "modified"
    elif changed or bounds_coordinates(new) != bounds_coordinates(old):
        status = "relocated"
    else:
        status = "unchanged"
    return dict(status=status, current=new, changed=changed)


def bounds_coordinates(block):
    return tuple(block[key] for key in ("line", "column", "endLine", "endColumn"))


def compare(engine, request, normalizer):
    old = request["descriptor"]
    choices = []
    for file in request.get("files") or [old["file"]]:
        try:
            choices.extend(discover(engine, dict(operation="block-list", file=file, width=old.get("width")), normalizer))
        except FileNotFoundError:
            continue
    return resolve(old, choices)


def dependencies(engine, file, node, lines, start, end, cache):
    refs = []
    for child in nodes(node, start, end):
        kind = child["kind"]
        if kind not in {"DeclRef", "Member", "MemberExpr", "Overload", "CXXConstruct"}:
            continue
        a, b = bounds(child)
        name = child.get("detail", "")
        pos = (b[0], b[1] - len(name)) if kind.startswith("Member") and name else a
        if pos not in cache:
            info = engine.query(dict(operation="symbol-info", file=file, line=pos[0],
                                     column=max(1, pos[1]))) or []
            usr = info[0].get("usr", "") if len(info) == 1 else ""
            # Local USRs contain offsets. Use the lexical identity inside the function.
            if re.search(r"@\d+@", usr) or re.search(r"[/\\]", usr):
                usr = ""
            cache[pos] = usr
        refs.append(dict(kind=kind, name=name or fragment(lines, a, b), usr=cache[pos]))
    return refs


def guards(tree, start, end, lines):
    result = []
    for item in nodes_containing(tree, start, end):
        if item["kind"] in {"If", "While", "For", "Switch", "CXXForRange"}:
            children = [c for c in item.get("children", []) if "range" in c]
            if len(children) > 1:
                idx = -2 if "has_else" in item.get("arcana", "") else -1
                result.append(digest(tokens(fragment(lines, bounds(item)[0], bounds(children[idx])[0]))))
    return result


def nodes_containing(node, start, end):
    if "range" in node:
        a, b = bounds(node)
        if a <= start and b >= end and (a, b) != (start, end):
            yield node
            for c in node.get("children", []):
                yield from nodes_containing(c, start, end)


def batch(engine, request):
    from .lsp import LspError
    results = []
    for item in request["items"]:
        if item.get("operation") not in {"block-at", "block-list", "block-diff",
                                          "block-resolve", "block-dependencies"}:
            raise ValueError("Only block queries are permitted")
        try:
            results.append(engine.query(item))
        except (OSError, ValueError, LspError, KeyError) as error:
            results.append(dict(status="unavailable", error=str(error)))
    return results


HEADER_SUFFIXES = {".h", ".hpp", ".hh", ".inl", ".inc", ".hxx"}


def compiled(engine, path):
    """Require a build entry or a discoverable include from a compiled source."""
    from pathlib import Path
    db = engine.client.database
    if not db:
        return False
    stamp = db.stat().st_mtime_ns
    if getattr(engine, "_block_stamp", None) != stamp:
        engine._block_sources = {(Path(r["directory"]) / r["file"]).resolve()
                                 for r in json.loads(db.read_text(encoding="utf-8-sig"))}
        engine._block_stamp = stamp
        engine._block_includes = {}
        engine._fragment_includes = {}
    if path in engine._block_sources:
        return True
    if path.suffix.lower() not in HEADER_SUFFIXES:
        return False
    if path in engine._block_includes:
        chain = engine._block_includes[path]
        if all(p.is_file() and p.stat().st_mtime_ns == stamp for p, stamp in chain):
            return True
        del engine._block_includes[path]
    pattern = re.compile(rb'^\s*#\s*include\s*"([^"]+)"', re.M)
    queue = [(src, ()) for src in engine._block_sources if src.is_relative_to(engine.root)]
    visited = {src for src, _ in queue}
    for src, parents in queue:
        if not src.is_file():
            continue
        chain = parents + ((src, src.stat().st_mtime_ns),)
        for name in pattern.findall(src.read_bytes()):
            # Follow quoted headers and fragments relative to each includer.
            # Do not infer search roots from similarly named files.
            raw = Path(name.decode(errors="replace"))
            if raw.suffix.lower() not in HEADER_SUFFIXES:
                continue
            included = (src.parent / raw).resolve()
            if included in visited or not included.is_relative_to(engine.root):
                continue
            visited.add(included)
            # Amortize the walk across a block batch. Each header retains its
            # own chain so editing any intermediate include invalidates it.
            engine._block_includes[included] = chain
            if included == path:
                return True
            queue.append((included, chain))
    return False
