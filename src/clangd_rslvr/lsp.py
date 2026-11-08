from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Any

from .paths import path_to_uri
from .text import read_source


class LspError(RuntimeError):
    pass


class LspClient:
    def __init__(self, clangd: Path, root: Path, database: Path | None,
                 timeout: float = 60.0, extra_args: tuple[str, ...] = (),
                 stderr: Any = None) -> None:
        self.clangd = clangd
        self.root = root.resolve()
        self.database = database.resolve() if database else None
        self.timeout = timeout
        self.next_id = 1
        self.messages: queue.Queue[dict[str, Any] | BaseException] = queue.Queue()
        self.pending: dict[int, dict[str, Any]] = {}
        self.write_lock = threading.Lock()
        self.state_lock = threading.RLock()
        self.diagnostics_changed = threading.Condition(self.state_lock)
        self.opened: dict[Path, tuple[int, str]] = {}
        self.diagnostics: dict[str, dict[str, Any]] = {}
        self.file_status: dict[str, str] = {}
        self.progress: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.server_info: dict[str, Any] = {}
        self.position_encoding = "utf-16"
        self.started_at = time.time()
        command = [str(clangd), "--background-index", "--log=error"]
        if self.database:
            command.append(f"--compile-commands-dir={self.database.parent}")
        command.extend(extra_args)
        process_options: dict[str, Any] = {}
        if os.name == "nt":
            process_options["creationflags"] = subprocess.CREATE_NO_WINDOW
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=stderr if stderr is not None else sys.stderr, bufsize=0,
            **process_options,
        )
        if self.process.stdin is None or self.process.stdout is None:
            raise LspError("clangd pipes could not be created")
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    def _read_loop(self) -> None:
        assert self.process.stdout is not None
        try:
            while True:
                headers: dict[str, str] = {}
                while True:
                    line = self.process.stdout.readline()
                    if not line:
                        raise LspError("clangd closed its LSP stream")
                    if line in (b"\r\n", b"\n"):
                        break
                    name, separator, value = line.decode("ascii").partition(":")
                    if not separator:
                        raise LspError(f"malformed LSP header: {line!r}")
                    headers[name.strip().lower()] = value.strip()
                length = int(headers["content-length"])
                payload = bytearray()
                while len(payload) < length:
                    chunk = self.process.stdout.read(length - len(payload))
                    if not chunk:
                        raise LspError("clangd closed a partial LSP message")
                    payload.extend(chunk)
                message = json.loads(bytes(payload).decode("utf-8"))
                if not self._handle_server_message(message):
                    self.messages.put(message)
        except BaseException as error:
            self.messages.put(error)

    def _write(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
        try:
            with self.write_lock:
                self.process.stdin.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii"))
                self.process.stdin.write(payload)
                self.process.stdin.flush()
        except OSError as error:
            raise LspError(f"failed to write to clangd: {error}") from error

    def notify(self, method: str, params: Any) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _handle_server_message(self, message: dict[str, Any]) -> bool:
        method = message.get("method")
        if not method:
            return False
        if "id" in message:
            result: Any = None
            if method == "workspace/applyEdit":
                result = {"applied": False, "failureReason": "client is preview-only"}
            elif method == "window/workDoneProgress/create":
                result = None
            elif method == "workspace/configuration":
                result = [{} for _ in message.get("params", {}).get("items", [])]
            self._write({"jsonrpc": "2.0", "id": message["id"], "result": result})
            return True
        params = message.get("params", {})
        if method == "textDocument/publishDiagnostics":
            with self.diagnostics_changed:
                self.diagnostics[params.get("uri", "")] = params
                self.diagnostics_changed.notify_all()
        elif method == "textDocument/clangd.fileStatus":
            with self.state_lock:
                self.file_status[params.get("uri", "")] = params.get("state", "")
        elif method == "$/progress":
            with self.state_lock:
                self.progress[str(params.get("token"))] = params.get("value")
        return True

    def request(self, method: str, params: Any = None) -> Any:
        request_id = self.next_id
        self.next_id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._write(message)
        deadline = time.monotonic() + self.timeout
        while request_id not in self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LspError(f"clangd request timed out: {method}")
            try:
                received = self.messages.get(timeout=remaining)
            except queue.Empty as error:
                raise LspError(f"clangd request timed out: {method}") from error
            if isinstance(received, BaseException):
                raise LspError(str(received)) from received
            response_id = received.get("id")
            if isinstance(response_id, int):
                self.pending[response_id] = received
        response = self.pending.pop(request_id)
        if "error" in response:
            raise LspError(f"clangd {method} failed: {response['error']}")
        return response.get("result")

    def drain(self, seconds: float = 0.1) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                received = self.messages.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return
            if isinstance(received, BaseException):
                raise LspError(str(received)) from received
            response_id = received.get("id")
            if isinstance(response_id, int):
                self.pending[response_id] = received

    def wait_for_diagnostics(self, uri: str, seconds: float, version: int | None = None) -> dict[str, Any] | None:
        deadline = time.monotonic() + seconds
        with self.diagnostics_changed:
            while (uri not in self.diagnostics or
                   (version is not None and self.diagnostics[uri].get("version") != version)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.diagnostics_changed.wait(remaining)
            return self.diagnostics[uri]

    def state_snapshot(self) -> dict[str, Any]:
        with self.state_lock:
            return {"diagnosticDocuments": len(self.diagnostics),
                    "fileStatus": dict(self.file_status), "progress": dict(self.progress)}

    def initialize(self) -> None:
        result = self.request("initialize", {
            "processId": os.getpid(), "rootUri": path_to_uri(self.root),
            "workspaceFolders": [{"uri": path_to_uri(self.root), "name": self.root.name}],
            "capabilities": {
                "general": {"positionEncodings": ["utf-8", "utf-16", "utf-32"]},
                "window": {"workDoneProgress": True},
                "textDocument": {
                    "callHierarchy": {}, "typeHierarchy": {},
                    "declaration": {"linkSupport": True}, "definition": {"linkSupport": True},
                    "typeDefinition": {"linkSupport": True}, "implementation": {"linkSupport": True},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    "hover": {"contentFormat": ["plaintext", "markdown"]},
                    "references": {"container": True}, "documentHighlight": {},
                    "publishDiagnostics": {"categorySupport": True, "codeActionsInline": True, "versionSupport": True},
                    "semanticTokens": {"requests": {"full": True, "range": True},
                                       "tokenTypes": ["namespace", "type", "class", "enum",
                                           "interface", "struct", "typeParameter", "parameter",
                                           "variable", "property", "enumMember", "event", "function",
                                           "method", "macro", "keyword", "modifier", "comment", "string",
                                           "number", "regexp", "operator", "decorator", "bracket", "label",
                                           "concept", "unknown"],
                                       "tokenModifiers": ["declaration", "definition", "readonly", "static",
                                           "deprecated", "abstract", "async", "modification", "documentation",
                                           "defaultLibrary", "deduced", "virtual", "dependentName",
                                           "usedAsMutableReference", "usedAsMutablePointer",
                                           "constructorOrDestructor", "userDefined", "functionScope",
                                           "classScope", "fileScope", "globalScope"],
                                       "formats": ["relative"]},
                    "inlayHint": {}, "foldingRange": {}, "selectionRange": {},
                    "completion": {"completionItem": {"snippetSupport": False}},
                    "signatureHelp": {}, "rename": {"prepareSupport": True},
                    "codeAction": {"codeActionLiteralSupport": {"codeActionKind": {"valueSet": [""]}}},
                    "formatting": {}, "rangeFormatting": {},
                },
                "workspace": {"symbol": {"symbolKind": {"valueSet": list(range(1, 27))},
                                           "resolveSupport": {"properties": ["location.range"]}},
                              "workspaceEdit": {"documentChanges": True,
                                                "resourceOperations": ["create", "rename", "delete"]}},
                "experimental": {"astProvider": True, "memoryUsageProvider": True},
            },
            "initializationOptions": {"clangdFileStatus": True,
                                      **({"compilationDatabasePath": str(self.database.parent)}
                                         if self.database else {})},
        }) or {}
        self.capabilities = result.get("capabilities", {})
        self.server_info = result.get("serverInfo", {})
        self.position_encoding = (self.capabilities.get("positionEncoding") or
                                  result.get("offsetEncoding") or "utf-16")
        self.notify("initialized", {})

    def open_document(self, path: Path, *, force_reparse: bool = False) -> str:
        path = path.resolve()
        text, _ = read_source(path)
        previous = self.opened.get(path)
        language = "c" if path.suffix.lower() == ".c" else "cpp"
        if force_reparse and previous is not None:
            # clangd may suppress unchanged diagnostic publications after didChange.
            # Reopen to request a fresh publication, also invalidating header preambles.
            self.notify("textDocument/didClose", {"textDocument": {"uri": path_to_uri(path)}})
        if previous is None or force_reparse:
            version = previous[0] + 1 if previous else 1
            self.notify("textDocument/didOpen", {"textDocument": {
                "uri": path_to_uri(path), "languageId": language,
                "version": version, "text": text,
            }})
        elif previous[1] != text:
            version = previous[0] + 1
            self.notify("textDocument/didChange", {
                "textDocument": {"uri": path_to_uri(path), "version": version},
                "contentChanges": [{"text": text}], "wantDiagnostics": True,
            })
        else:
            return text
        self.opened[path] = (version, text)
        return text

    def close(self) -> None:
        if self.process.poll() is None:
            try:
                self.request("shutdown", {})
                self.notify("exit", {})
                self.process.wait(timeout=5)
            except Exception:
                self.process.kill()
                self.process.wait(timeout=5)
        if self.process.stdin is not None:
            self.process.stdin.close()
        if self.process.stdout is not None:
            self.process.stdout.close()
