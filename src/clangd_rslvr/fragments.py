from contextlib import contextmanager
import re

from .normalize import Normalizer
from .paths import path_to_uri
from .text import from_lsp_character, lsp_range, to_lsp_position


INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"([^"\r\n]+)"', re.M)


def inclusion(sources, root, path, cache):
    """Only expand a unique, direct local include. Never guess a TU or flags."""
    found = None
    for parent in sources:
        if not parent.is_relative_to(root) or not parent.is_file():
            continue
        stamp = parent.stat().st_mtime_ns
        if parent not in cache or cache[parent][0] != stamp:
            source = parent.read_bytes().decode("utf-8-sig", errors="replace")
            cache[parent] = stamp, [(m[1], source.count("\n", 0, m.start()))
                                    for m in INCLUDE.finditer(source)
                                    if m[1].lower().endswith((".inl", ".inc"))]
        for name, line in cache[parent][1]:
            if (parent.parent / name).resolve() != path:
                continue
            if found:
                return None
            found = parent, line
    return found


def expand(parent, source, offset, path, text):
    lines = source.splitlines(keepends=True)
    match = INCLUDE.match(lines[offset])
    if not match or (parent.parent / match[1]).resolve() != path:
        raise ValueError("Include changed during block lookup")

    def absolute(m):
        local = path.parent / m[1]
        if not local.is_file():
            return m[0]
        return m[0][:m.start(1) - m.start()] + local.resolve().as_posix() + '"'

    lines[offset] = INCLUDE.sub(absolute, text).rstrip("\r\n") + "\n"
    return "".join(lines)


@contextmanager
def overlay(client, parent, text):
    """The service serializes queries. Restore the real buffer even after an LSP error."""
    version, original = client.opened[parent]
    uri = path_to_uri(parent)

    def send(number, content):
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": number},
            "contentChanges": [{"text": content}], "wantDiagnostics": False})
        client.opened[parent] = (number, content)

    send(version + 1, text)
    try:
        yield
    finally:
        send(version + 2, original)


class Fragment(Normalizer):
    """Project clangd's parent TU ranges back to the original fragment."""
    def __init__(self, engine, parent, offset, text):
        super().__init__(engine.root, engine.client.position_encoding)
        self.client = engine.client
        self.offset = offset
        self.text = text
        self.lines = text.splitlines()
        self.uri = path_to_uri(parent)

    def position(self, uri, value):
        if uri != self.uri:
            return super().position(uri, value)
        line = value["line"] - self.offset
        column = value["character"] + 1
        if 0 <= line < len(self.lines) and not self.lines[line].isascii():
            column = from_lsp_character(self.lines[line], 0, value["character"], self.encoding)
        return dict(line=line + 1, column=column)

    def query(self, request):
        params = {"textDocument": {"uri": self.uri}}
        if request["operation"] == "ast":
            span = lsp_range(self.text, request["startLine"], request["startColumn"],
                             request["endLine"], request["endColumn"], self.encoding)
            for position in span.values():
                position["line"] += self.offset
            params["range"] = span
            return self.generic(self.client.request("textDocument/ast", params), self.uri)
        line = request["line"] - 1
        if not 0 <= line < len(self.lines):
            raise ValueError("Block reference outside document")
        pos = to_lsp_position(self.lines[line], 1, request["column"], self.encoding)
        pos["line"] = line + self.offset
        params["position"] = pos
        return self.client.request("textDocument/symbolInfo", params)
