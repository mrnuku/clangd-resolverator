from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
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


def database_file(database: str | Path | None, root: Path) -> Path | None:
    if database:
        value = Path(database).expanduser()
        if not value.is_absolute():
            value = root / value
        value = value.resolve()
        return value if value.name == "compile_commands.json" else value / "compile_commands.json"
    for candidate in (root / "compile_commands.json", root / "build/compile_commands.json"):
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
    root_sources = 0
    missing: set[str] = set()
    for entry in entries:
        source = Path(entry.get("file", ""))
        if not source.is_absolute():
            source = Path(entry.get("directory", path.parent)) / source
        try:
            source.resolve().relative_to(root)
            root_sources += 1
        except (OSError, ValueError):
            pass
        arguments = entry.get("arguments") or []
        compiler = arguments[0] if arguments else str(entry.get("command", "")).split(" ", 1)[0]
        if compiler and ("/" in compiler or "\\" in compiler) and not Path(compiler).is_file():
            missing.add(compiler)
    return {"path": str(path), "exists": True, "entries": len(entries),
            "rootSources": root_sources, "missingCompilers": sorted(missing)}
