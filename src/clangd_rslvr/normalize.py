from __future__ import annotations

from pathlib import Path
from typing import Any

from .paths import display_path, uri_to_path
from .text import from_lsp_character, read_source


class Normalizer:
    def __init__(self, root: Path, encoding: str) -> None:
        self.root = root
        self.encoding = encoding

    def position(self, uri: str, value: dict[str, int]) -> dict[str, Any]:
        path = uri_to_path(uri)
        line = int(value.get("line", 0))
        character = int(value.get("character", 0))
        result: dict[str, Any] = {"line": line + 1, "column": character + 1}
        try:
            text, _ = read_source(path)
            result["column"] = from_lsp_character(text, line, character, self.encoding)
        except (OSError, UnicodeError):
            result["columnEncoding"] = self.encoding
        return result

    def location(self, value: dict[str, Any]) -> dict[str, Any]:
        if "targetUri" in value:
            uri = value["targetUri"]
            span = value.get("targetSelectionRange", value.get("targetRange", {}))
        else:
            nested = value.get("location", {})
            uri = value.get("uri", nested.get("uri", ""))
            span = value.get("range", nested.get("range", {}))
        path = uri_to_path(uri)
        result = {"path": display_path(self.root, path),
                  **self.position(uri, span.get("start", {}))}
        end = self.position(uri, span.get("end", {}))
        result.update({"endLine": end["line"], "endColumn": end["column"]})
        if value.get("containerName") is not None:
            result["container"] = value["containerName"]
        return result

    def locations(self, result: Any) -> list[dict[str, Any]]:
        if result is None:
            return []
        values = result if isinstance(result, list) else [result]
        return [self.location(value) for value in values]

    def symbols(self, result: Any, uri: str | None = None) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []
        def visit(symbol: dict[str, Any], container: str = "") -> None:
            item = {"name": symbol.get("name"), "kind": symbol.get("kind")}
            if symbol.get("containerName"):
                item["container"] = symbol["containerName"]
            elif container:
                item["container"] = container
            if "location" in symbol:
                item.update(self.location(symbol["location"]))
            elif uri:
                span = symbol.get("selectionRange", symbol.get("range", {}))
                item.update(self.position(uri, span.get("start", {})))
            if symbol.get("detail"):
                item["detail"] = symbol["detail"]
            output.append(item)
            parent = f"{container}::{symbol.get('name')}" if container else str(symbol.get("name"))
            for child in symbol.get("children", []):
                visit(child, parent)
        for symbol in result or []:
            visit(symbol)
        return output

    def generic(self, value: Any, uri_hint: str | None = None) -> Any:
        if isinstance(value, list):
            return [self.generic(item, uri_hint) for item in value]
        if not isinstance(value, dict):
            return value
        if ("uri" in value or "targetUri" in value) and ("range" in value or "targetRange" in value):
            return self.location(value)
        result = {}
        for key, item in value.items():
            if uri_hint and key == "range" and isinstance(item, dict) and "start" in item:
                result[key] = {"start": self.position(uri_hint, item["start"]),
                               "end": self.position(uri_hint, item.get("end", item["start"]))}
            elif uri_hint and key == "position" and isinstance(item, dict) and "line" in item:
                result[key] = self.position(uri_hint, item)
            else:
                result[key] = self.generic(item, uri_hint)
        return result
