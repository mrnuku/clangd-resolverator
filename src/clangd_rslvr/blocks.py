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
        if kind == "Compound" and request.get("endLine"):
            inside = [c for c in children if request["line"] <= bounds(c)[0][0]
                      and bounds(c)[1][0] <= request["endLine"]]
            if inside:
                yield "Statements", context, bounds(inside[0])[0], bounds(inside[-1])[1], node
        for i, child in enumerate(children):
            parent = "Else" if arms and i == len(children) - 1 else kind
            yield from walk(child, context + [parent])

    yield from walk(tree, [])


def discover(engine, request, normalizer):
    path, text, uri = engine._document(request)
    symbols = engine.client.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})
    line = request.get("line")
    lines = text.split("\n")
    result = []
    for name, symbol in functions(symbols or []):
        span = normalizer.generic({"range": symbol["range"]}, uri)
        first, last = bounds(span)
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
            if request["operation"] == "block-at" and not start <= (line, request["column"]) < end:
                continue
            desc = dict(file=display_path(engine.root, path), function=name, usr=usr,
                        kind=kind, context=context, line=start[0], column=start[1],
                        endLine=end[0], endColumn=end[1], provisional=not usr or not engine.client.database)
            desc.update(fingerprints(lines, tree, node, start, end))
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
        choices.extend(discover(engine, dict(operation="block-list", file=file), normalizer))
    return resolve(old, choices)
