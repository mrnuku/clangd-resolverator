from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys
from urllib.parse import unquote, urlparse


def state_root() -> Path:
    override = os.environ.get("CLANGD_RSLVR_STATE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return base / "clangd-resolverator"


def workspace_id(root: Path, instance: str) -> str:
    digest = hashlib.sha256(f"{root.resolve()}\0{instance}".encode("utf-8")).hexdigest()[:16]
    safe = "".join(value if value.isalnum() or value in "-_" else "-" for value in instance)
    return f"{safe or 'default'}-{digest}"


def instance_directory(root: Path, instance: str) -> Path:
    return state_root() / "instances" / workspace_id(root, instance)


def path_to_uri(path: Path) -> str:
    return path.resolve().as_uri()


def uri_to_path(uri: str) -> Path:
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        raise ValueError(f"unsupported URI scheme: {uri}")
    value = unquote(parsed.path)
    if parsed.netloc:
        value = f"//{parsed.netloc}{value}"
    elif len(value) >= 3 and value[0] == "/" and value[2] == ":":
        value = value[1:]
    return Path(value).resolve()


def resolve_source(root: Path, value: str, must_exist: bool = True) -> Path:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve(strict=False)
    if must_exist and not candidate.is_file():
        raise FileNotFoundError(f"source file does not exist: {candidate}")
    return candidate


def display_path(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())
