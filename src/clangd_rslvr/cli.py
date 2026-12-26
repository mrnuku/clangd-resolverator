from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .discovery import database_file, find_clangd, clangd_version, inspect_database
from .cmake import CMakeError, configure_cmake
from .paths import instance_directory
from .service import api_request, read_json, registry, serve, ServiceError, start_service


POSITION_COMMANDS = (
    "block-at", "block-dependencies",
    "definition", "declaration", "type-definition", "implementation", "references",
    "hover", "symbol-info", "highlights", "completion", "signature-help",
    "selection-range", "calls", "types",
)
RANGE_COMMANDS = ("ast", "inlay-hints", "semantic-tokens", "code-actions")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="clangd-rslvr")
    parser.add_argument("--root", default=".", help="workspace source root")
    parser.add_argument("--instance", default="default", help="service instance name")
    parser.add_argument("--compact", action="store_true", help="emit compact JSON")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start")
    start.add_argument("--database", help="compile_commands.json or its directory")
    start.add_argument("--clangd")
    start.add_argument("--sourcemap", help="load a complete schema 6 register before serving map operations")
    register = commands.add_parser("sourcemap", help="send a JSON object or - for stdin")
    register.add_argument("request")
    convert = commands.add_parser("import-sourcemap", help="convert schema 5 into an empty local directory")
    convert.add_argument("source", type=Path)
    convert.add_argument("destination", type=Path)
    convert.add_argument("--split", action="append", default=[])
    start.add_argument("--timeout", type=float, default=60.0)
    start.add_argument("--clangd-arg", action="append", default=[])
    commands.add_parser("status")
    commands.add_parser("capabilities")
    commands.add_parser("api-info")
    commands.add_parser("stop")
    restart = commands.add_parser("restart")
    restart.add_argument("--timeout", type=float, default=60.0)
    doctor = commands.add_parser("doctor")
    doctor.add_argument("--database")
    doctor.add_argument("--clangd")
    configure = commands.add_parser("configure-cmake")
    configure.add_argument("--build", default="build/clangd",
                           help="build directory that will contain compile_commands.json")
    configure.add_argument("--preset", help="CMake configure preset")
    configure.add_argument("--generator", default="Ninja")
    configure.add_argument("--build-type", default="Debug")
    configure.add_argument("--cmake")
    configure.add_argument("--ninja")
    configure.add_argument("--cmake-arg", action="append", default=[])
    for op in ("block-resolve", "block-diff"):
        value = commands.add_parser(op)
        value.add_argument("descriptor", type=Path)
        value.add_argument("files", nargs="*")
    commands.add_parser("block-batch").add_argument("items", type=Path)
    blocks = commands.add_parser("block-list")
    blocks.add_argument("file")
    blocks.add_argument("line", type=int, nargs="?")
    blocks.add_argument("--through", type=int)
    for name in POSITION_COMMANDS:
        value = commands.add_parser(name)
        value.add_argument("file")
        value.add_argument("line", type=int)
        value.add_argument("column", type=int)
        if name == "references":
            value.add_argument("--exclude-declaration", action="store_true")
        if name == "calls":
            value.add_argument("--direction", choices=("incoming", "outgoing", "both"), default="both")
            value.add_argument("--depth", type=int, default=1)
            value.add_argument("--limit", type=int, default=200)
        if name == "types":
            value.add_argument("--direction", choices=("supertypes", "subtypes", "both"), default="both")
    symbols = commands.add_parser("symbols")
    symbols.add_argument("file")
    workspace = commands.add_parser("workspace-symbols")
    workspace.add_argument("query")
    for name in ("diagnostics", "folding-ranges", "switch-source-header"):
        value = commands.add_parser(name)
        value.add_argument("file")
    commands.add_parser("memory")
    for name in RANGE_COMMANDS:
        value = commands.add_parser(name)
        value.add_argument("file")
        value.add_argument("start_line", type=int)
        value.add_argument("start_column", type=int)
        value.add_argument("end_line", type=int)
        value.add_argument("end_column", type=int)
    rename = commands.add_parser("rename")
    rename.add_argument("file")
    rename.add_argument("line", type=int)
    rename.add_argument("column", type=int)
    rename.add_argument("new_name")
    rename.add_argument("--apply", action="store_true")
    formatting = commands.add_parser("format")
    formatting.add_argument("file")
    formatting.add_argument("--range", nargs=4, type=int,
                            metavar=("START_LINE", "START_COLUMN", "END_LINE", "END_COLUMN"))
    formatting.add_argument("--apply", action="store_true")
    raw = commands.add_parser("raw")
    raw.add_argument("method")
    raw.add_argument("--params", default="{}", help="JSON parameters")
    transaction = commands.add_parser("transaction")
    transaction.add_argument("action", choices=("show", "apply", "undo", "prune"))
    transaction.add_argument("id", nargs="?")
    transaction.add_argument("--older-than-days", type=int, default=30)
    internal = commands.add_parser("_serve")
    internal.add_argument("--state", required=True)
    return parser


def _request(arguments: argparse.Namespace) -> dict[str, Any]:
    operation = arguments.command
    request: dict[str, Any] = {"operation": operation}
    for name in ("file", "line", "column", "query", "direction", "depth", "limit"):
        if hasattr(arguments, name):
            request[name] = getattr(arguments, name)
    if operation == "block-batch":
        request["items"] = json.loads(arguments.items.read_text(encoding="utf-8"))
    if hasattr(arguments, "descriptor"):
        request.update(descriptor=json.loads(arguments.descriptor.read_text(encoding="utf-8")), files=arguments.files)
    if operation == "block-list" and arguments.through:
        request["endLine"] = arguments.through
    if operation == "references":
        request["includeDeclaration"] = not arguments.exclude_declaration
    if operation in RANGE_COMMANDS:
        request.update({"startLine": arguments.start_line, "startColumn": arguments.start_column,
                        "endLine": arguments.end_line, "endColumn": arguments.end_column,
                        "range": True})
    if operation == "rename":
        request["newName"] = arguments.new_name
        request["apply"] = arguments.apply
    if operation == "format":
        if arguments.range:
            request.update(dict(zip(("startLine", "startColumn", "endLine", "endColumn"),
                                    arguments.range)))
            request["range"] = True
        request["apply"] = arguments.apply
    if operation == "raw":
        request.update({"method": arguments.method, "params": json.loads(arguments.params)})
    return request


def _doctor(root: Path, arguments: argparse.Namespace) -> dict[str, Any]:
    clangd = find_clangd(arguments.clangd)
    database = database_file(arguments.database, root)
    report = {"root": str(root), "clangd": str(clangd), "clangdVersion": clangd_version(clangd),
              "database": inspect_database(database, root),
              "clangdConfig": str(root / ".clangd") if (root / ".clangd").is_file() else None,
              "serviceRunning": False, "warnings": []}
    if not report["database"].get("exists"):
        report["warnings"].append("no compile_commands.json was found; semantic results may use fallback flags")
    if report["database"].get("missingCompilers"):
        report["warnings"].append("some compilation database compiler paths do not exist")
    if report["database"].get("missingSources"):
        report["warnings"].append("the compilation database references missing sources; regenerate after branch/source changes or build generated inputs")
    try:
        report["service"] = api_request(root, arguments.instance, "GET", "/v1/status", timeout=2)["result"]
        report["serviceRunning"] = True
    except ServiceError:
        pass
    return report


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    arguments = build_parser().parse_args(argv)
    if arguments.command == "_serve":
        return serve(Path(arguments.state).resolve())
    root = Path(arguments.root).expanduser().resolve()
    try:
        if arguments.command == "doctor":
            output: Any = _doctor(root, arguments)
        elif arguments.command == "configure-cmake":
            output = configure_cmake(
                root, Path(arguments.build), preset=arguments.preset,
                generator=arguments.generator, build_type=arguments.build_type,
                cmake=arguments.cmake, ninja=arguments.ninja,
                extra_args=arguments.cmake_arg,
            )
        elif arguments.command == "start":
            database = database_file(arguments.database, root)
            output = start_service(root, arguments.instance, database,
                                   find_clangd(arguments.clangd), arguments.timeout,
                                   arguments.clangd_arg, arguments.sourcemap)
        elif arguments.command == "sourcemap":
            from .sourcemap.client import Client
            body = json.load(sys.stdin) if arguments.request == "-" else json.loads(arguments.request)
            output = Client(root, arguments.instance).request(body)
        elif arguments.command == "import-sourcemap":
            from .sourcemap.migration import convert
            def progress(i, total):
                if i % 50 == 0 or i == total:
                    print(f"{i}/{total} verified", file=sys.stderr, flush=True)
            output = convert(arguments.source, arguments.destination, split=arguments.split, progress=progress)
        elif arguments.command == "stop":
            output = api_request(root, arguments.instance, "POST", "/v1/shutdown")
        elif arguments.command == "restart":
            directory = instance_directory(root, arguments.instance)
            launch_path = directory / "launch.json"
            if not launch_path.is_file():
                raise ServiceError(f"no previous launch configuration for {root} ({arguments.instance})")
            launch = read_json(launch_path)
            try:
                api_request(root, arguments.instance, "POST", "/v1/shutdown", timeout=5)
            except ServiceError:
                pass
            service_path = directory / "service.json"
            for _ in range(100):
                if not service_path.exists():
                    break
                import time
                time.sleep(0.05)
            output = start_service(root, arguments.instance,
                                   Path(launch["database"]) if launch.get("database") else None,
                                   Path(launch["clangd"]), arguments.timeout,
                                   launch.get("extraArgs", []), launch.get("sourcemap"))
        elif arguments.command in ("status", "capabilities"):
            output = api_request(root, arguments.instance, "GET", f"/v1/{arguments.command}")
        elif arguments.command == "api-info":
            _, value = registry(root, arguments.instance)
            output = {"baseUrl": value["baseUrl"], "token": value["token"],
                      "authorization": f"Bearer {value['token']}"}
        elif arguments.command == "transaction":
            if arguments.action == "prune":
                output = api_request(root, arguments.instance, "POST", "/v1/transactions/prune",
                                     {"olderThanDays": arguments.older_than_days})
            else:
                if not arguments.id:
                    raise ServiceError("transaction ID is required")
                method = "GET" if arguments.action == "show" else "POST"
                output = api_request(root, arguments.instance, method,
                                     f"/v1/transactions/{arguments.id}/{arguments.action}")
        else:
            request = _request(arguments)
            output = api_request(root, arguments.instance, "POST", "/v1/query", request)
        print(json.dumps(output, indent=None if arguments.compact else 2, ensure_ascii=False))
        return 0
    except (ServiceError, CMakeError, OSError, ValueError, json.JSONDecodeError) as error:
        print(json.dumps({"ok": False, "error": {"type": type(error).__name__,
                                                  "message": str(error)}}, ensure_ascii=False),
              file=sys.stderr)
        return 1
