"""文件职责：实现供合同配置使用的安全 YAML 子集解析与输出，同时也接受 JSON。

Small safe YAML subset for contracts; JSON is also accepted.

Supported: indented mappings/lists, inline JSON collections and YAML scalars.
No anchors, tags, object construction, block strings or implicit timestamps.
"""

from __future__ import annotations

import json
import re
from typing import Any


def safe_load(text: str) -> Any:
    """把 YAML 或 JSON 文本解析成 Python 值。做法：空文本返回 None，以 [ 或 { 开头直接按 JSON 解析，否则剔除注释、空行、--- 与制表符缩进后按缩进块解析，并确认没有多余内容。
    """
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
    """把 Python 值序列化为该 YAML 子集的文本，并在结尾补一个换行。做法：忽略 allow_unicode（输出始终保留非 ASCII），调用内部 _dump 后去掉尾部空白再加换行。
    """
    del allow_unicode
    return _dump(value, 0, sort_keys).rstrip() + "\n"


def _parse_block(lines: list[tuple[int, str]], index: int, indent: int) -> tuple[Any, int]:
    """按缩进解析一个块（列表或映射），返回解析值与下一行的下标。做法：行首为 "-" 时按列表逐项解析（含空项与嵌套映射），否则按 key: value 逐条解析，值在更深缩进时递归解析子块。
    """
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
    """找到映射键值分隔冒号的位置，找不到返回 None。做法：扫描时跳过引号内字符、跟踪 [] {} 嵌套深度，只在深度 0 且冒号后是空白或行尾时认定分隔符。
    """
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
    """去掉引号外的注释：行首或空白之后的 # 及其后内容会被截掉。"""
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
    """把单个 YAML 标量文本转成对应的 Python 值。做法：依次识别 null/true/false、内联集合、单双引号字符串、整数与浮点，其余原样返回字符串。
    """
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
    """解析 [a, b] 或 {k: v} 形式的内联 YAML 集合，格式不合法时抛 ValueError。做法：去掉首尾括号后按顶层逗号拆分，再对每一项递归调用 _scalar。
    """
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
    """按顶层逗号拆分内联集合内容，忽略引号内与 [] {} 内的逗号。"""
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
    """把一个值递归渲染成该 YAML 子集文本，按缩进生成映射或列表行。做法：字典逐键输出 key: value（空容器写成 {} / []，非空容器递归缩进），列表逐项输出 "- " 行。
    """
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
    """把单个值渲染成标量文本，必要时加双引号保证能回读。做法：先处理 null/布尔/数字，容器转成 JSON，普通字符串在含特殊字符或是 true/false/null 关键字时用 json.dumps 加引号。
    """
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
