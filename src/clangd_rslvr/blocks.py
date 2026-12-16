"""Read-only semantic selections. All positions are one-based, ends exclusive."""
from __future__ import annotations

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
            result.append(desc)
    return result
