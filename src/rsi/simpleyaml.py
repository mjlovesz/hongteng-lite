"""Small safe YAML subset for contracts; JSON is also accepted.

Supported: indented mappings/lists, inline JSON collections and YAML scalars.
No anchors, tags, object construction, block strings or implicit timestamps.
"""

from __future__ import annotations

import json
import re
from typing import Any


def safe_load(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    if stripped[0] in "[{":
        return json.loads(stripped)
    lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#") or raw.strip() == "---":
            continue
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise ValueError("tabs are not allowed for YAML indentation")
        content = _strip_comment(raw).rstrip()
        if content.strip():
            lines.append((len(content) - len(content.lstrip(" ")), content.lstrip(" ")))
    if not lines:
        return None
    value, index = _parse_block(lines, 0, lines[0][0])
    if index != len(lines):
        raise ValueError(f"unexpected YAML content near: {lines[index][1]}")
    return value


def safe_dump(value: Any, *, allow_unicode: bool = True, sort_keys: bool = False) -> str:
    del allow_unicode
    return _dump(value, 0, sort_keys).rstrip() + "\n"


def _parse_block(lines: list[tuple[int, str]], index: int, indent: int) -> tuple[Any, int]:
    if lines[index][0] != indent:
        raise ValueError("invalid YAML indentation")
    if lines[index][1] == "-" or lines[index][1].startswith("- "):
        result: list[Any] = []
        while index < len(lines) and lines[index][0] == indent and lines[index][1].startswith("-"):
            content = lines[index][1]
            if content == "-":
                index += 1
                if index >= len(lines) or lines[index][0] <= indent:
                    result.append(None)
                else:
                    item, index = _parse_block(lines, index, lines[index][0])
                    result.append(item)
                continue
            rest = content[2:].strip()
            if _mapping_separator(rest) is not None:
                item_lines = [(indent + 2, rest)]
                index += 1
                while index < len(lines) and lines[index][0] > indent:
                    item_lines.append(lines[index])
                    index += 1
                item, consumed = _parse_block(item_lines, 0, indent + 2)
                if consumed != len(item_lines):
                    raise ValueError("invalid YAML list mapping")
                result.append(item)
            else:
                result.append(_scalar(rest))
                index += 1
        return result, index

    result_dict: dict[str, Any] = {}
    while index < len(lines) and lines[index][0] == indent and not lines[index][1].startswith("-"):
        content = lines[index][1]
        separator = _mapping_separator(content)
        if separator is None:
            raise ValueError(f"expected mapping entry: {content}")
        key = _scalar(content[:separator].strip())
        if not isinstance(key, str):
            key = str(key)
        rest = content[separator + 1 :].strip()
        index += 1
        if rest:
            result_dict[key] = _scalar(rest)
        elif index < len(lines) and lines[index][0] > indent:
            value, index = _parse_block(lines, index, lines[index][0])
            result_dict[key] = value
        else:
            result_dict[key] = None
    return result_dict, index


def _mapping_separator(text: str) -> int | None:
    quote = None
    depth = 0
    for index, char in enumerate(text):
        if quote:
            if char == quote and (index == 0 or text[index - 1] != "\\"):
                quote = None
            continue
        if char in "'\"":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == ":" and depth == 0 and (index + 1 == len(text) or text[index + 1].isspace()):
            return index
    return None


def _strip_comment(text: str) -> str:
    quote = None
    for index, char in enumerate(text):
        if quote:
            if char == quote and (index == 0 or text[index - 1] != "\\"):
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or text[index - 1].isspace()):
            return text[:index]
    return text


def _scalar(text: str) -> Any:
    text = text.strip()
    if text in {"null", "Null", "NULL", "~"}:
        return None
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    if text[0:1] in {"[", "{"}:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return _inline_yaml_collection(text)
    if text[0:1] == '"' and text[-1:] == '"':
        return json.loads(text)
    if text[0:1] == "'" and text[-1:] == "'":
        return text[1:-1].replace("''", "'")
    if re.fullmatch(r"[-+]?\d+", text):
        return int(text)
    if re.fullmatch(r"[-+]?(?:\d+\.\d*|\d*\.\d+)(?:[eE][-+]?\d+)?", text):
        return float(text)
    return text


def _inline_yaml_collection(text: str) -> Any:
    if text.startswith("[") and text.endswith("]"):
        body = text[1:-1].strip()
        return [] if not body else [_scalar(item) for item in _split_inline(body)]
    if text.startswith("{") and text.endswith("}"):
        body = text[1:-1].strip()
        result: dict[str, Any] = {}
        for item in _split_inline(body):
            separator = _mapping_separator(item)
            if separator is None:
                raise ValueError("invalid inline YAML mapping")
            key = _scalar(item[:separator].strip())
            result[str(key)] = _scalar(item[separator + 1 :].strip())
        return result
    raise ValueError("invalid inline YAML collection")


def _split_inline(text: str) -> list[str]:
    result: list[str] = []
    quote = None
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if quote:
            if char == quote and (index == 0 or text[index - 1] != "\\"):
                quote = None
        elif char in "'\"":
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "," and depth == 0:
            result.append(text[start:index].strip())
            start = index + 1
    result.append(text[start:].strip())
    return result


def _dump(value: Any, indent: int, sort_keys: bool) -> str:
    prefix = " " * indent
    if isinstance(value, dict):
        items = sorted(value.items()) if sort_keys else value.items()
        output = []
        for key, item in items:
            if isinstance(item, (dict, list)) and item:
                output.append(f"{prefix}{key}:\n{_dump(item, indent + 2, sort_keys)}")
            elif item == {}:
                output.append(f"{prefix}{key}: {{}}")
            elif item == []:
                output.append(f"{prefix}{key}: []")
            else:
                output.append(f"{prefix}{key}: {_dump_scalar(item)}")
        return "\n".join(output) + "\n"
    if isinstance(value, list):
        output = []
        for item in value:
            if isinstance(item, dict) and item:
                nested = _dump(item, indent + 2, sort_keys).lstrip()
                output.append(f"{prefix}- {nested}")
            elif isinstance(item, (dict, list)):
                output.append(f"{prefix}- {_dump_scalar(item)}")
            else:
                output.append(f"{prefix}- {_dump_scalar(item)}")
        return "\n".join(output) + "\n"
    return prefix + _dump_scalar(value) + "\n"


def _dump_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    text = str(value)
    if not text or re.search(r"[:#\[\]{},&*!|>'\"%@`]|^[-?]|\s$|^\s", text) or text.lower() in {"true", "false", "null"}:
        return json.dumps(text, ensure_ascii=False)
    return text
