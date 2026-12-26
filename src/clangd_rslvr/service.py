from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from .discovery import find_clangd, clangd_version
from .engine import AnalysisEngine
from .lsp import LspClient
from .paths import instance_directory
from .workspace import TransactionManager


SCHEMA = "clangd-rslvr/result/1"


class ServiceError(RuntimeError):
    pass


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def registry(root: Path, instance: str) -> tuple[Path, dict[str, Any]]:
    directory = instance_directory(root, instance)
    path = directory / "service.json"
    if not path.is_file():
        raise ServiceError(f"clangd service is not running for {root} ({instance}); run start")
    return directory, read_json(path)


def api_request(root: Path, instance: str, method: str, endpoint: str,
                payload: Any = None, timeout: float = 60.0) -> Any:
    _, value = registry(root, instance)
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        value["baseUrl"] + endpoint, data=data, method=method,
        headers={"Authorization": f"Bearer {value['token']}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        try:
            body = json.loads(error.read().decode("utf-8"))
            message = body.get("error", {}).get("message", str(error))
        except (OSError, ValueError):
            message = str(error)
        raise ServiceError(message) from error
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise ServiceError(f"service request failed: {error}") from error
    if not body.get("ok", False):
        raise ServiceError(body.get("error", {}).get("message", "service request failed"))
    return body


def start_service(root: Path, instance: str, database: Path | None, clangd: Path,
                  timeout: float, extra_args: list[str], sourcemap: str | None = None) -> dict[str, Any]:
    root = root.resolve()
    directory = instance_directory(root, instance)
    directory.mkdir(parents=True, exist_ok=True)
    service_path = directory / "service.json"
    if service_path.is_file():
        try:
            status = api_request(root, instance, "GET", "/v1/status", timeout=2.0)
            if sourcemap and (status.get("result", {}).get("sourcemap") or {}).get("path") != str(Path(sourcemap).resolve()):
                raise ValueError("Existing instance has a different register")
            return status
        except ServiceError:
            service_path.unlink(missing_ok=True)
    launch = {
        "root": str(root), "instance": instance,
        "database": str(database.resolve()) if database else None,
        "clangd": str(clangd.resolve()), "timeout": timeout,
        "extraArgs": extra_args, "token": secrets.token_urlsafe(32),
        "sourcemap": str(Path(sourcemap).resolve(strict=True)) if sourcemap else None,
    }
    write_json(directory / "launch.json", launch)
    log = (directory / "service.log").open("ab", buffering=0)
    command = [sys.executable, "-m", "clangd_rslvr", "_serve", "--state", str(directory)]
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log,
                              "cwd": str(root), "close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **kwargs)
    log.close()
    deadline = time.monotonic() + min(max(timeout, 5.0), 60.0)
    while time.monotonic() < deadline:
        if process.poll() is not None:
            tail = (directory / "service.log").read_text(encoding="utf-8", errors="replace")[-4000:]
            raise ServiceError(f"service exited during startup ({process.returncode}):\n{tail}")
        if service_path.is_file():
            try:
                return api_request(root, instance, "GET", "/v1/status", timeout=2.0)
            except ServiceError:
                pass
        time.sleep(0.1)
    process.terminate()
    raise ServiceError("service did not become ready before the startup timeout")


class AnalysisServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, address: tuple[str, int], launch: dict[str, Any], directory: Path,
                 engine: AnalysisEngine, client: LspClient, version: str | None = None) -> None:
        super().__init__(address, RequestHandler)
        self.launch = launch
        self.directory = directory
        self.engine = engine
        self.client = client
        self.query_lock = threading.Lock()
        self.version = version or clangd_version(client.clangd)
        self.symbols = None
        if launch.get("sourcemap"):
            from .sourcemap.server import SymbolServer
            self.symbols = SymbolServer(launch["sourcemap"])

    def server_close(self):
        super().server_close()
        if getattr(self, "symbols", None):
            self.symbols.close()

    def envelope(self, operation: str, result: Any) -> dict[str, Any]:
        return {"ok": True, "schema": SCHEMA, "workspace": str(self.client.root),
                "instance": self.launch["instance"], "operation": operation,
                "clangd": self.version, "positionEncoding": self.client.position_encoding,
                "result": result}

    def status(self) -> dict[str, Any]:
        state = self.client.state_snapshot()
        return {"pid": os.getpid(), "clangdPid": self.client.process.pid,
                "root": str(self.client.root), "instance": self.launch["instance"],
                "database": str(self.client.database) if self.client.database else None,
                "clangd": self.version, "positionEncoding": self.client.position_encoding,
                "uptimeSeconds": time.time() - self.client.started_at,
                "openedDocuments": len(self.client.opened),
                "sourcemap": self.symbols.status if self.symbols else None, **state}


class RequestHandler(BaseHTTPRequestHandler):
    server: AnalysisServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, value: dict[str, Any]) -> None:
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        expected = f"Bearer {self.server.launch['token']}"
        if not secrets.compare_digest(self.headers.get("Authorization", ""), expected):
            self._send(401, {"ok": False, "schema": SCHEMA,
                             "error": {"type": "authentication", "message": "invalid bearer token"}})
            return False
        return True

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

    def _dispatch(self, method: str) -> None:
        if not self._authorized():
            return
        try:
            body = self._body() if method == "POST" else {}
            path = self.path.split("?", 1)[0]
            if method == "GET" and path == "/v1/status":
                result = self.server.status()
                operation = "status"
            elif method == "GET" and path == "/v1/capabilities":
                result = {"serverInfo": self.server.client.server_info,
                          "capabilities": self.server.client.capabilities}
                operation = "capabilities"
            elif method == "POST" and path == "/v1/sourcemap":
                if not self.server.symbols:
                    raise ServiceError("Start this workspace with --sourcemap")
                operation = body["operation"]
                result = self.server.symbols.request(body)
            elif method == "POST" and path == "/v1/query":
                with self.server.query_lock:
                    result = self.server.engine.query(body)
                    if body.get("apply") and isinstance(result, dict) and result.get("id"):
                        result = self.server.engine.transactions.apply(result["id"])
                operation = body.get("operation", "query")
            elif method == "POST" and path == "/v1/transactions/prune":
                result = self.server.engine.transactions.prune(int(body.get("olderThanDays", 30)))
                operation = "transaction-prune"
            elif path.startswith("/v1/transactions/"):
                parts = path.strip("/").split("/")
                transaction_id = parts[2]
                action = parts[3] if len(parts) > 3 else "show"
                with self.server.query_lock:
                    if method == "GET" and action == "show":
                        result = self.server.engine.transactions.show(transaction_id)
                    elif method == "POST" and action == "apply":
                        result = self.server.engine.transactions.apply(transaction_id)
                    elif method == "POST" and action == "undo":
                        result = self.server.engine.transactions.undo(transaction_id)
                    else:
                        raise ServiceError(f"unknown transaction action: {action}")
                operation = f"transaction-{action}"
            elif method == "POST" and path == "/v1/shutdown":
                result = {"status": "stopping"}
                operation = "shutdown"
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self._send(404, {"ok": False, "schema": SCHEMA,
                                 "error": {"type": "not-found", "message": path}})
                return
            self._send(200, self.server.envelope(operation, result))
        except Exception as error:
            self._send(400, {"ok": False, "schema": SCHEMA,
                             "error": {"type": type(error).__name__, "message": str(error)}})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


def serve(directory: Path) -> int:
    launch = read_json(directory / "launch.json")
    root = Path(launch["root"]).resolve()
    database = Path(launch["database"]).resolve() if launch.get("database") else None
    stderr = (directory / "clangd.log").open("ab", buffering=0)
    client = LspClient(Path(launch["clangd"]), root, database,
                       float(launch["timeout"]), tuple(launch.get("extraArgs", [])), stderr)
    try:
        client.initialize()
        transactions = TransactionManager(root, directory / "transactions", client.position_encoding)
        engine = AnalysisEngine(client, transactions)
        server = AnalysisServer(("127.0.0.1", 0), launch, directory, engine, client)
        record = {**launch, "pid": os.getpid(), "clangdPid": client.process.pid,
                  "baseUrl": f"http://127.0.0.1:{server.server_port}", "startedAt": time.time()}
        write_json(directory / "service.json", record)
        try:
            server.serve_forever(poll_interval=0.2)
        finally:
            server.server_close()
            (directory / "service.json").unlink(missing_ok=True)
    finally:
        client.close()
        stderr.close()
    return 0
