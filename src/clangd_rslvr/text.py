from __future__ import annotations

from pathlib import Path
from typing import Any


def decode_source(data: bytes) -> tuple[str, bool]:
    bom = data.startswith(b"\xef\xbb\xbf")
    return data.decode("utf-8-sig"), bom


def read_source(path: Path) -> tuple[str, bool]:
    return decode_source(path.read_bytes())


def to_lsp_position(text: str, line: int, column: int, encoding: str) -> dict[str, int]:
    lines = text.splitlines()
    if line < 1 or line > len(lines):
        raise ValueError(f"line {line} is outside 1..{len(lines)}")
    selected = lines[line - 1]
    if column < 1 or column > len(selected) + 1:
        raise ValueError(f"column {column} is outside 1..{len(selected) + 1}")
    prefix = selected[:column - 1]
    if encoding == "utf-8":
        character = len(prefix.encode("utf-8"))
    elif encoding == "utf-32":
        character = len(prefix)
    else:
        character = len(prefix.encode("utf-16-le")) // 2
    return {"line": line - 1, "character": character}


def from_lsp_character(text: str, line: int, character: int, encoding: str) -> int:
    lines = text.splitlines()
    if line < 0 or line >= len(lines):
        return character + 1
    selected = lines[line]
    if encoding == "utf-32":
        return min(character, len(selected)) + 1
    codec = "utf-8" if encoding == "utf-8" else "utf-16-le"
    width = 1 if encoding == "utf-8" else 2
    used = 0
    for index, value in enumerate(selected):
        next_used = used + len(value.encode(codec)) // width
        if next_used > character:
            return index + 1
        used = next_used
    return len(selected) + 1


def lsp_range(text: str, start_line: int, start_column: int,
              end_line: int, end_column: int, encoding: str) -> dict[str, Any]:
    return {"start": to_lsp_position(text, start_line, start_column, encoding),
            "end": to_lsp_position(text, end_line, end_column, encoding)}
