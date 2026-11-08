from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
from typing import Any


class DiscoveryError(RuntimeError):
    pass


def find_clangd(explicit: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    elif os.environ.get("CLANGD_PATH"):
        candidates.append(Path(os.environ["CLANGD_PATH"]).expanduser())
    else:
        discovered = shutil.which("clangd")
        if discovered:
            candidates.append(Path(discovered))
        if os.name == "nt" and os.environ.get("ProgramFiles(x86)"):
            vswhere = (Path(os.environ["ProgramFiles(x86)"]) /
                       "Microsoft Visual Studio/Installer/vswhere.exe")
            if vswhere.is_file():
                result = subprocess.run(
                    [str(vswhere), "-latest", "-products", "*", "-find",
                     r"VC\Tools\Llvm\x64\bin\clangd.exe"],
                    capture_output=True, text=True, encoding="utf-8", check=False,
                )
                candidates.extend(Path(line.strip()) for line in result.stdout.splitlines())
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_file():
            return resolved
    requested = explicit or os.environ.get("CLANGD_PATH")
    if requested:
        raise DiscoveryError(f"clangd executable does not exist: {requested}")
    raise DiscoveryError("clangd was not found; pass --clangd or set CLANGD_PATH")


def clangd_version(executable: Path) -> str:
    result = subprocess.run([str(executable), "--version"], capture_output=True,
                            text=True, encoding="utf-8", check=False)
    if result.returncode:
        raise DiscoveryError(result.stderr.strip() or "clangd --version failed")
    return result.stdout.splitlines()[0].strip()


def _database_path(database: str | Path, root: Path) -> Path:
    value = Path(database).expanduser()
    if not value.is_absolute():
        value = root / value
    value = value.resolve()
    return value if value.name == "compile_commands.json" else value / "compile_commands.json"


def _config_scalar(value: str) -> str:
    value = value.strip()
    quote: str | None = None
    index = 0
    while index < len(value):
        character = value[index]
        if quote:
            if character == quote:
                if quote == "'" and index + 1 < len(value) and value[index + 1] == "'":
                    index += 2
                    continue
                quote = None
        elif character in {'"', "'"}:
            quote = character
        elif character == "#" and (index == 0 or value[index - 1].isspace()):
            value = value[:index].rstrip()
            break
        index += 1
    if value.startswith('"') and value.endswith('"'):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, str) else value
        except json.JSONDecodeError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def clangd_config_database(root: Path) -> Path | None:
    """Return an unconditional database selected by the workspace .clangd.

    clangd configuration is YAML, but the standard-library-only client only
    needs this scalar from the common block form. Conditional fragments cannot
    select one database for the complete workspace and are deliberately
    ignored here; clangd still evaluates those fragments itself.
    """
    config = root / ".clangd"
    if not config.is_file():
        return None
    try:
        contents = config.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    documents: list[list[str]] = [[]]
    for line in contents.splitlines():
        if line.strip() == "---":
            documents.append([])
        else:
            documents[-1].append(line)
    for document in documents:
        conditional = False
        compile_flags_indent: int | None = None
        configured: str | None = None
        for line in document:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0:
                key = stripped.split(":", 1)[0].strip()
                conditional = conditional or key == "If"
                compile_flags_indent = indent if key == "CompileFlags" else None
                continue
            if compile_flags_indent is None or indent <= compile_flags_indent:
                continue
            key, separator, value = stripped.partition(":")
            if separator and key.strip() == "CompilationDatabase":
                configured = _config_scalar(value)
        if conditional or not configured or configured in {"Ancestors", "None"}:
            continue
        return _database_path(configured, config.parent)
    return None


def database_file(database: str | Path | None, root: Path) -> Path | None:
    if database:
        return _database_path(database, root)
    configured = clangd_config_database(root)
    if configured:
        return configured
    for candidate in (root / "compile_commands.json", root / "build/compile_commands.json",
                      root / "builddir/compile_commands.json"):
        if candidate.is_file():
            return candidate.resolve()
    return None


def inspect_database(path: Path | None, root: Path) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {"path": str(path) if path else None, "exists": False, "entries": 0,
                "rootSources": 0, "missingCompilers": []}
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return {"path": str(path), "exists": True, "error": str(error), "entries": 0}
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        return {"path": str(path), "exists": True, "error": "expected an array of command objects", "entries": 0}
    root_sources = 0
    missing: set[str] = set()
    missing_sources: set[str] = set()
    for entry in entries:
        source = Path(entry.get("file", ""))
        if not source.is_absolute():
            source = Path(entry.get("directory", path.parent)) / source
        try:
            source.resolve().relative_to(root)
            root_sources += 1
            if not source.is_file():
                missing_sources.add(str(source.resolve()))
        except (OSError, ValueError):
            pass
        arguments = entry.get("arguments") or []
        if arguments:
            compiler = str(arguments[0])
        else:
            try:
                tokens = shlex.split(str(entry.get("command", "")), posix=os.name != "nt")
            except ValueError:
                tokens = []
            compiler = tokens[0] if tokens else ""
            if len(compiler) >= 2 and compiler[0] == compiler[-1] and compiler[0] in "\"'":
                compiler = compiler[1:-1]
        if compiler and ("/" in compiler or "\\" in compiler):
            executable = Path(compiler)
            if not executable.is_absolute():
                executable = Path(entry.get("directory", path.parent)) / executable
            if not executable.is_file():
                missing.add(compiler)
    return {"path": str(path), "exists": True, "entries": len(entries),
            "rootSources": root_sources, "missingCompilers": sorted(missing),
            "missingSources": sorted(missing_sources)}
