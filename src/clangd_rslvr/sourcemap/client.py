"""Versioned source map API shared by CLI and project clients."""
from pathlib import Path
from typing import Any

from ..service import api_request


class Client:
    def __init__(self, root: Path, instance: str = "default", timeout: float = 720):
        self.root = Path(root).resolve()
        self.instance = instance
        self.timeout = timeout

    def request(self, body: dict[str, Any]) -> dict[str, Any]:
        return api_request(self.root, self.instance, "POST", "/v1/sourcemap", body, self.timeout)["result"]

    def get(self, name: str, *, history: bool = False) -> dict:
        return self.request(dict(operation="get", id=name, history=history))

    def edit(self, changes: list[dict], *, expected: int, request_id: str, reason: str) -> dict:
        return self.request(dict(operation="edit", changes=changes, expected=expected,
                                 requestId=request_id, reason=reason))

    def checkpoint(self, expected: int) -> dict:
        return self.request(dict(operation="checkpoint", expected=expected))

    def edit_metadata(self, key: str, value: list | dict, *, expected: int, request_id: str, reason: str) -> dict:
        return self.request(dict(operation="edit-metadata", key=key, value=value, expected=expected,
                                 requestId=request_id, reason=reason))
