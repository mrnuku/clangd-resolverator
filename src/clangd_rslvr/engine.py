from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from .lsp import LspClient, LspError
from .normalize import Normalizer
from .paths import path_to_uri, resolve_source, uri_to_path, display_path
from .text import lsp_range, to_lsp_position
from .workspace import TransactionManager, WorkspaceEditError


POSITION_METHODS = {
    "definition": "textDocument/definition",
    "declaration": "textDocument/declaration",
    "type-definition": "textDocument/typeDefinition",
    "implementation": "textDocument/implementation",
    "references": "textDocument/references",
    "hover": "textDocument/hover",
    "symbol-info": "textDocument/symbolInfo",
    "highlights": "textDocument/documentHighlight",
    "completion": "textDocument/completion",
    "signature-help": "textDocument/signatureHelp",
    "selection-range": "textDocument/selectionRange",
}


class AnalysisEngine:
    def __init__(self, client: LspClient, transactions: TransactionManager) -> None:
        self.client = client
        self.root = client.root
        self.transactions = transactions
        self.locked_capabilities = client.capabilities

    def _document(self, request: dict[str, Any]) -> tuple[Path, str, str]:
        path = resolve_source(self.root, request["file"])
        text = self.client.open_document(path, force_reparse=request.get("operation") == "diagnostics")
        return path, text, path_to_uri(path)

    def _position(self, request: dict[str, Any], text: str) -> dict[str, int]:
        return to_lsp_position(text, int(request["line"]), int(request["column"]),
                               self.client.position_encoding)

    def _range(self, request: dict[str, Any], text: str) -> dict[str, Any]:
        return lsp_range(text, int(request.get("startLine", request.get("line", 1))),
                         int(request.get("startColumn", request.get("column", 1))),
                         int(request.get("endLine", request.get("line", 1))),
                         int(request.get("endColumn", request.get("column", 1))),
                         self.client.position_encoding)

    def _hierarchy_item(self, item: dict[str, Any], normalizer: Normalizer) -> dict[str, Any]:
        value = {"name": item.get("name"), "detail": item.get("detail"), "kind": item.get("kind")}
        value.update(normalizer.location({"uri": item.get("uri"),
                                          "range": item.get("selectionRange", item.get("range", {}))}))
        return value

    def _calls(self, request: dict[str, Any], params: dict[str, Any],
               normalizer: Normalizer) -> Any:
        roots = self.client.request("textDocument/prepareCallHierarchy", params) or []
        direction = request.get("direction", "both")
        depth = max(1, min(int(request.get("depth", 1)), 8))
        limit = max(1, min(int(request.get("limit", 200)), 2000))
        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        seen: dict[tuple[str, str, int, int], int] = {}

        def add(item: dict[str, Any]) -> int:
            span = item.get("selectionRange", {}).get("start", {})
            key = (item.get("uri", ""), item.get("name", ""), span.get("line", 0), span.get("character", 0))
            if key not in seen:
                seen[key] = len(nodes)
                nodes.append({"id": len(nodes), **self._hierarchy_item(item, normalizer)})
            return seen[key]

        frontier = [(item, 0) for item in roots]
        for item in roots:
            add(item)
        while frontier and len(nodes) < limit:
            item, level = frontier.pop(0)
            if level >= depth:
                continue
            source_id = add(item)
            if direction in ("incoming", "both"):
                for call in self.client.request("callHierarchy/incomingCalls", {"item": item}) or []:
                    other = call["from"]
                    other_id = add(other)
                    edges.append({"from": other_id, "to": source_id, "direction": "incoming"})
                    frontier.append((other, level + 1))
            if direction in ("outgoing", "both"):
                for call in self.client.request("callHierarchy/outgoingCalls", {"item": item}) or []:
                    other = call["to"]
                    other_id = add(other)
                    edges.append({"from": source_id, "to": other_id, "direction": "outgoing"})
                    frontier.append((other, level + 1))
        return {"nodes": nodes, "edges": edges, "truncated": len(nodes) >= limit}

    def _types(self, request: dict[str, Any], params: dict[str, Any],
               normalizer: Normalizer) -> Any:
        roots = self.client.request("textDocument/prepareTypeHierarchy", params) or []
        direction = request.get("direction", "both")
        values = []
        for item in roots:
            root = self._hierarchy_item(item, normalizer)
            root["supertypes"] = []
            root["subtypes"] = []
            if direction in ("supertypes", "both"):
                root["supertypes"] = [self._hierarchy_item(value, normalizer) for value in
                                      self.client.request("typeHierarchy/supertypes", {"item": item}) or []]
            if direction in ("subtypes", "both"):
                root["subtypes"] = [self._hierarchy_item(value, normalizer) for value in
                                    self.client.request("typeHierarchy/subtypes", {"item": item}) or []]
            values.append(root)
        return values

    def query(self, request: dict[str, Any]) -> Any:
        operation = request.get("operation")
        normalizer = Normalizer(self.root, self.client.position_encoding)
        if operation == "block-batch":
            from .blocks import batch
            return batch(self, request)
        if operation in ("block-at", "block-list", "block-dependencies"):
            from .blocks import discover
            return discover(self, request, normalizer)
        if operation in ("block-resolve", "block-diff"):
            from .blocks import compare
            return compare(self, request, normalizer)
        if operation == "raw":
            method = request.get("method", "")
            if method in {"workspace/applyEdit", "workspace/executeCommand"}:
                raise LspError(f"unsafe raw method is not allowed: {method}")
            return self.client.request(method, request.get("params"))
        if operation == "workspace-symbols":
            result = self.client.request("workspace/symbol", {"query": request.get("query", "")})
            return normalizer.symbols(result)
        if operation == "memory":
            return self.client.request("$/memoryUsage")
        path, text, uri = self._document(request)
        document = {"uri": uri}
        if operation == "symbols":
            return normalizer.symbols(
                self.client.request("textDocument/documentSymbol", {"textDocument": document}), uri)
        if operation == "switch-source-header":
            value = self.client.request("textDocument/switchSourceHeader", document)
            return {"path": display_path(self.root, uri_to_path(value))} if value else None
        if operation == "diagnostics":
            version = self.client.opened[path.resolve()][0]
            value = self.client.wait_for_diagnostics(uri, self.client.timeout, version)
            if value is None:
                raise LspError(f"timed out waiting for current diagnostics for {path.name} (version {version})")
            return normalizer.generic(value, uri)
        if operation == "folding-ranges":
            ranges = self.client.request("textDocument/foldingRange", {"textDocument": document}) or []
            output = []
            for value in ranges:
                item = dict(value)
                item["startLine"] = int(value.get("startLine", 0)) + 1
                item["endLine"] = int(value.get("endLine", 0)) + 1
                if "startCharacter" in value:
                    item["startColumn"] = int(value["startCharacter"]) + 1
                    item.pop("startCharacter", None)
                if "endCharacter" in value:
                    item["endColumn"] = int(value["endCharacter"]) + 1
                    item.pop("endCharacter", None)
                output.append(item)
            return output
        if operation in ("inlay-hints", "semantic-tokens", "ast", "format", "code-actions"):
            span = self._range(request, text)
            if operation == "inlay-hints":
                return normalizer.generic(self.client.request(
                    "textDocument/inlayHint", {"textDocument": document, "range": span}), uri)
            if operation == "semantic-tokens":
                provider = self.client.capabilities.get("semanticTokensProvider", {})
                use_range = bool(request.get("range") and provider.get("range"))
                method = "textDocument/semanticTokens/range" if use_range else "textDocument/semanticTokens/full"
                params: dict[str, Any] = {"textDocument": document}
                if use_range:
                    params["range"] = span
                encoded = self.client.request(method, params) or {"data": []}
                legend = provider.get("legend", {})
                types = legend.get("tokenTypes", [])
                modifiers = legend.get("tokenModifiers", [])
                line = 0
                character = 0
                tokens = []
                data = encoded.get("data", [])
                for index in range(0, len(data), 5):
                    delta_line, delta_start, length, type_index, modifier_bits = data[index:index + 5]
                    line += delta_line
                    character = delta_start if delta_line else character + delta_start
                    position = normalizer.position(uri, {"line": line, "character": character})
                    tokens.append({**position, "length": length,
                                   "type": types[type_index] if type_index < len(types) else type_index,
                                   "modifiers": [name for bit, name in enumerate(modifiers)
                                                 if modifier_bits & (1 << bit)]})
                if request.get("range") and not use_range:
                    tokens = [value for value in tokens
                              if request["startLine"] <= value["line"] <= request["endLine"]]
                return {"resultId": encoded.get("resultId"), "tokens": tokens}
            if operation == "ast":
                return normalizer.generic(self.client.request(
                    "textDocument/ast", {"textDocument": document, "range": span}), uri)
            if operation == "format":
                if request.get("range"):
                    method = "textDocument/rangeFormatting"
                    params = {"textDocument": document, "range": span,
                              "options": request.get("options", {"tabSize": 4, "insertSpaces": True})}
                else:
                    method = "textDocument/formatting"
                    params = {"textDocument": document,
                              "options": request.get("options", {"tabSize": 4, "insertSpaces": True})}
                edits = self.client.request(method, params) or []
                return self.transactions.preview({"changes": {uri: edits}}, "Format source", operation)
            context = {"diagnostics": request.get("diagnostics", []),
                       "only": request.get("only"), "triggerKind": 1}
            if context["only"] is None:
                context.pop("only")
            actions = self.client.request("textDocument/codeAction", {
                "textDocument": document, "range": span, "context": context}) or []
            output = []
            for index, action in enumerate(actions):
                item = {"index": index, "title": action.get("title"), "kind": action.get("kind"),
                        "preferred": action.get("isPreferred", False),
                        "disabled": action.get("disabled")}
                if action.get("edit"):
                    item["transaction"] = self.transactions.preview(
                        action["edit"], action.get("title", "Code action"), operation)
                elif action.get("command"):
                    item["unsupportedCommand"] = action["command"].get("command")
                output.append(item)
            return output
        position = self._position(request, text)
        params: dict[str, Any] = {"textDocument": document, "position": position}
        if operation == "calls":
            return self._calls(request, params, normalizer)
        if operation == "types":
            return self._types(request, params, normalizer)
        if operation == "rename":
            edit = self.client.request("textDocument/rename", {
                **params, "newName": request["newName"]}) or {}
            return self.transactions.preview(edit, f"Rename to {request['newName']}", operation)
        if operation not in POSITION_METHODS:
            raise LspError(f"unknown analysis operation: {operation}")
        if operation == "references":
            params["context"] = {"includeDeclaration": request.get("includeDeclaration", True)}
        elif operation == "selection-range":
            params = {"textDocument": document, "positions": [position]}
        result = self.client.request(POSITION_METHODS[operation], params)
        if operation in {"definition", "declaration", "type-definition", "implementation", "references"}:
            return normalizer.locations(result)
        return normalizer.generic(result, uri)
