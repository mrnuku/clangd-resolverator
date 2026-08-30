from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time
from typing import Any
import uuid

from .paths import display_path, uri_to_path
from .text import decode_source


class WorkspaceEditError(RuntimeError):
    pass


def content_hash(path: Path) -> str | None:
    if not path.exists():
        return None
    digest = hashlib.sha256()
    if path.is_dir():
        for child in sorted((item for item in path.rglob("*") if item.is_file()),
                            key=lambda value: value.as_posix()):
            digest.update(child.relative_to(path).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(child.read_bytes())
            digest.update(b"\0")
    else:
        digest.update(path.read_bytes())
    return digest.hexdigest()


class TransactionManager:
    def __init__(self, root: Path, directory: Path, encoding: str = "utf-16") -> None:
        self.root = root.resolve()
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.encoding = encoding

    def _path(self, value: str) -> Path:
        path = uri_to_path(value) if value.startswith("file:") else Path(value)
        if not path.is_absolute():
            path = self.root / path
        lexical = Path(os.path.abspath(path))
        parent = lexical if lexical.exists() else lexical.parent
        resolved_parent = parent.resolve(strict=False)
        try:
            resolved_parent.relative_to(self.root)
            lexical.relative_to(self.root)
        except ValueError as error:
            raise WorkspaceEditError(f"workspace edit escapes root: {lexical}") from error
        if lexical.exists():
            try:
                lexical.resolve().relative_to(self.root)
            except ValueError as error:
                raise WorkspaceEditError(f"workspace edit follows a symlink outside root: {lexical}") from error
        return lexical

    def _operations(self, edit: dict[str, Any]) -> list[dict[str, Any]]:
        if edit.get("documentChanges") is not None:
            return list(edit["documentChanges"])
        operations = []
        for uri in sorted(edit.get("changes", {})):
            operations.append({"textDocument": {"uri": uri}, "edits": edit["changes"][uri]})
        return operations

    def _touched(self, operations: list[dict[str, Any]]) -> list[Path]:
        values: dict[str, Path] = {}
        for operation in operations:
            kind = operation.get("kind")
            if kind == "create":
                paths = [self._path(operation["uri"])]
            elif kind == "rename":
                paths = [self._path(operation["oldUri"]), self._path(operation["newUri"])]
            elif kind == "delete":
                paths = [self._path(operation["uri"])]
            else:
                paths = [self._path(operation["textDocument"]["uri"])]
            for path in paths:
                values[str(path).casefold()] = path
        return sorted(values.values(), key=lambda value: str(value).casefold())

    def preview(self, edit: dict[str, Any], title: str, operation: str) -> dict[str, Any]:
        operations = self._operations(edit)
        touched = self._touched(operations)
        transaction_id = f"{int(time.time())}-{uuid.uuid4().hex[:12]}"
        transaction_dir = self.directory / transaction_id
        transaction_dir.mkdir()
        manifest = {
            "schema": "clangd-rslvr/workspace-edit/1", "id": transaction_id,
            "title": title, "operation": operation, "status": "preview",
            "createdAt": time.time(), "root": str(self.root), "encoding": self.encoding,
            "edit": edit,
            "preconditions": [{"path": display_path(self.root, path),
                                "absolutePath": str(path), "hash": content_hash(path),
                                "exists": path.exists(), "isDirectory": path.is_dir()}
                               for path in touched],
        }
        (transaction_dir / "transaction.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return self.public(manifest)

    def _load(self, transaction_id: str) -> tuple[Path, dict[str, Any]]:
        if not transaction_id or any(value not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for value in transaction_id):
            raise WorkspaceEditError("invalid transaction ID")
        directory = self.directory / transaction_id
        manifest_path = directory / "transaction.json"
        if not manifest_path.is_file():
            raise WorkspaceEditError(f"unknown transaction: {transaction_id}")
        return directory, json.loads(manifest_path.read_text(encoding="utf-8"))

    def public(self, manifest: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in manifest.items() if key not in {"edit"}}

    def show(self, transaction_id: str) -> dict[str, Any]:
        _, manifest = self._load(transaction_id)
        result = self.public(manifest)
        result["edit"] = manifest["edit"]
        return result

    def _check(self, conditions: list[dict[str, Any]]) -> None:
        for condition in conditions:
            path = self._path(condition["absolutePath"])
            actual = content_hash(path)
            if actual != condition.get("hash"):
                raise WorkspaceEditError(
                    f"workspace changed since transaction preview: {display_path(self.root, path)}")

    def _backup(self, directory: Path, paths: list[Path]) -> list[dict[str, Any]]:
        backup_root = directory / "backup"
        backup_root.mkdir(exist_ok=True)
        records = []
        for index, path in enumerate(paths):
            target = backup_root / f"{index:04d}"
            record = {"path": str(path), "existed": path.exists(), "isDirectory": path.is_dir(),
                      "backup": str(target)}
            if path.is_dir():
                shutil.copytree(path, target, symlinks=True)
            elif path.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            records.append(record)
        return records

    @staticmethod
    def _remove(path: Path) -> None:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)

    def _restore(self, backups: list[dict[str, Any]]) -> None:
        for record in reversed(backups):
            path = self._path(record["path"])
            self._remove(path)
            if record["existed"]:
                backup = Path(record["backup"])
                path.parent.mkdir(parents=True, exist_ok=True)
                if record["isDirectory"]:
                    shutil.copytree(backup, path, symlinks=True)
                else:
                    shutil.copy2(backup, path)

    def _offset(self, text: str, position: dict[str, int]) -> int:
        lines = text.splitlines(keepends=True)
        line = position.get("line", 0)
        if line == 0 and not lines and position.get("character", 0) == 0:
            return 0
        if line == len(lines) and text.endswith(("\n", "\r")) and position.get("character", 0) == 0:
            return len(text)
        if line < 0 or line >= len(lines):
            raise WorkspaceEditError(f"edit line is outside document: {line + 1}")
        body = lines[line].rstrip("\r\n")
        target = position.get("character", 0)
        used = 0
        index = 0
        for index, value in enumerate(body):
            if self.encoding == "utf-8":
                width = len(value.encode("utf-8"))
            elif self.encoding == "utf-32":
                width = 1
            else:
                width = len(value.encode("utf-16-le")) // 2
            if used + width > target:
                break
            used += width
        else:
            index = len(body)
        if used != target:
            raise WorkspaceEditError("edit position splits an encoded character")
        return sum(len(value) for value in lines[:line]) + index

    def _text_edits(self, path: Path, edits: list[dict[str, Any]]) -> None:
        if not path.is_file():
            raise WorkspaceEditError(f"text edit target is not a file: {path}")
        original = path.read_bytes()
        text, bom = decode_source(original)
        replacements = []
        for edit in edits:
            span = edit["range"]
            start = self._offset(text, span["start"])
            end = self._offset(text, span["end"])
            if end < start:
                raise WorkspaceEditError("edit range ends before it starts")
            replacements.append((start, end, edit.get("newText", "")))
        replacements.sort(key=lambda value: (value[0], value[1]), reverse=True)
        last_start = len(text) + 1
        for start, end, replacement in replacements:
            if end > last_start:
                raise WorkspaceEditError("overlapping text edits")
            text = text[:start] + replacement + text[end:]
            last_start = start
        data = text.encode("utf-8")
        if bom:
            data = b"\xef\xbb\xbf" + data
        mode = stat.S_IMODE(path.stat().st_mode)
        temporary = path.with_name(f".{path.name}.clangd-rslvr-{uuid.uuid4().hex}.tmp")
        temporary.write_bytes(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)

    def _execute(self, operations: list[dict[str, Any]]) -> None:
        for operation in operations:
            kind = operation.get("kind")
            options = operation.get("options", {})
            if kind == "create":
                path = self._path(operation["uri"])
                if path.exists():
                    if options.get("ignoreIfExists"):
                        continue
                    if not options.get("overwrite"):
                        raise WorkspaceEditError(f"create target exists: {path}")
                    self._remove(path)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")
            elif kind == "rename":
                old = self._path(operation["oldUri"])
                new = self._path(operation["newUri"])
                if not old.exists():
                    raise WorkspaceEditError(f"rename source is missing: {old}")
                if new.exists():
                    if options.get("ignoreIfExists"):
                        continue
                    if not options.get("overwrite"):
                        raise WorkspaceEditError(f"rename target exists: {new}")
                    self._remove(new)
                new.parent.mkdir(parents=True, exist_ok=True)
                old.rename(new)
            elif kind == "delete":
                path = self._path(operation["uri"])
                if not path.exists():
                    if options.get("ignoreIfNotExists"):
                        continue
                    raise WorkspaceEditError(f"delete target is missing: {path}")
                if path.is_dir() and not options.get("recursive") and any(path.iterdir()):
                    raise WorkspaceEditError(f"non-empty directory delete is not recursive: {path}")
                self._remove(path)
            else:
                self._text_edits(self._path(operation["textDocument"]["uri"]),
                                 operation.get("edits", []))

    def apply(self, transaction_id: str) -> dict[str, Any]:
        directory, manifest = self._load(transaction_id)
        if manifest["status"] == "applied":
            return self.public(manifest)
        if manifest["status"] != "preview":
            raise WorkspaceEditError(f"transaction cannot be applied from {manifest['status']}")
        self._check(manifest["preconditions"])
        operations = self._operations(manifest["edit"])
        touched = self._touched(operations)
        backups = self._backup(directory, touched)
        manifest["backups"] = backups
        try:
            self._execute(operations)
        except Exception:
            self._restore(backups)
            raise
        manifest["status"] = "applied"
        manifest["appliedAt"] = time.time()
        manifest["postconditions"] = [
            {"path": display_path(self.root, path), "absolutePath": str(path),
             "hash": content_hash(path), "exists": path.exists(), "isDirectory": path.is_dir()}
            for path in touched]
        (directory / "transaction.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return self.public(manifest)

    def undo(self, transaction_id: str) -> dict[str, Any]:
        directory, manifest = self._load(transaction_id)
        if manifest["status"] != "applied":
            raise WorkspaceEditError(f"transaction cannot be undone from {manifest['status']}")
        self._check(manifest["postconditions"])
        self._restore(manifest["backups"])
        manifest["status"] = "undone"
        manifest["undoneAt"] = time.time()
        (directory / "transaction.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return self.public(manifest)

    def prune(self, older_than_days: int) -> dict[str, Any]:
        cutoff = time.time() - older_than_days * 86400
        removed = []
        for child in self.directory.iterdir():
            manifest = child / "transaction.json"
            if child.is_dir() and manifest.is_file():
                value = json.loads(manifest.read_text(encoding="utf-8"))
                if value.get("createdAt", time.time()) < cutoff:
                    shutil.rmtree(child)
                    removed.append(child.name)
        return {"removed": sorted(removed), "olderThanDays": older_than_days}
