"""极简 Markdown 渲染：够读 SE 的分析报告、实验卡和 RESULT.md，不引第三方库。

职责范围（只管"把一段 markdown 变成安全的 HTML 片段"）：
- 管：标题、段落、无序/有序列表、表格、代码块、引用、水平线、行内代码、粗体/斜体、http(s) 链接。
- 不管：完整 CommonMark（嵌套列表、脚注、HTML 内嵌一概不支持——**故意不渲染裸 HTML**）。

安全第一条：先把整段文本 `html.escape`，再在转义后的文本上贴标签。所以报告里写 `<script>` 只会
显示成文字；链接只放行 `http/https`，`javascript:` 之类的协议直接丢成纯文本。
"""

from __future__ import annotations

import html
import re
from typing import Iterable

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_HR = re.compile(r"^\s*([-*_])\1{2,}\s*$")
_UL = re.compile(r"^\s*[-*+]\s+(.*)$")
_OL = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
_CODE_FENCE = re.compile(r"^\s*```(.*)$")
_INLINE_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")


def _inline(text: str) -> str:
    """行内标记。`text` 已经过 `html.escape`。"""
    out = _INLINE_CODE.sub(r"<code>\1</code>", text)
    out = _BOLD.sub(r"<strong>\1</strong>", out)
    out = _ITALIC.sub(r"<em>\1</em>", out)
    out = _LINK.sub(
        lambda match: f'<a href="{match.group(2)}" target="_blank" rel="noopener noreferrer">{match.group(1)}</a>',
        out,
    )
    return out


def _split_row(line: str) -> list[str]:
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    return [cell.strip() for cell in row.split("|")]


def render(markdown_text: str) -> str:
    """markdown -> HTML 片段（块级元素，可直接塞进页面）。"""
    escaped = html.escape(markdown_text.replace("\r\n", "\n").replace("\r", "\n"), quote=False)
    lines = escaped.split("\n")
    blocks: list[str] = []
    paragraph: list[str] = []
    list_hint: list[tuple[str, str]] = []  # ("ul"|"ol", 行)
    index = 0

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(f"<p>{_inline(' '.join(paragraph))}</p>")
            paragraph.clear()

    def flush_list() -> None:
        if not list_hint:
            return
        tag = list_hint[0][0]
        items = "".join(f"<li>{_inline(text)}</li>" for _tag, text in list_hint)
        blocks.append(f"<{tag}>{items}</{tag}>")
        list_hint.clear()

    while index < len(lines):
        line = lines[index]
        stripped = line.strip()

        fence = _CODE_FENCE.match(line)
        if fence:
            flush_paragraph()
            flush_list()
            language = fence.group(1).strip()
            code: list[str] = []
            index += 1
            while index < len(lines) and not _CODE_FENCE.match(lines[index]):
                code.append(lines[index])
                index += 1
            index += 1  # 跳过收尾的 ```
            label = f'<div class="note">{html.escape(language)}</div>' if language else ""
            blocks.append(f'{label}<pre><code>{"\n".join(code)}</code></pre>')
            continue

        if not stripped:
            flush_paragraph()
            flush_list()
            index += 1
            continue

        if _HR.match(stripped):
            flush_paragraph()
            flush_list()
            blocks.append("<hr/>")
            index += 1
            continue

        heading = _HEADING.match(stripped)
        if heading:
            flush_paragraph()
            flush_list()
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{_inline(heading.group(2).strip())}</h{level}>")
            index += 1
            continue

        # 表格：表头 + 分隔行 + 若干数据行
        if "|" in stripped and index + 1 < len(lines) and _TABLE_SEP.match(lines[index + 1]):
            flush_paragraph()
            flush_list()
            header = _split_row(stripped)
            index += 2
            rows: list[list[str]] = []
            while index < len(lines) and lines[index].strip() and "|" in lines[index]:
                rows.append(_split_row(lines[index]))
                index += 1
            head_html = "".join(f"<th>{_inline(cell)}</th>" for cell in header)
            body_html = "".join(
                "<tr>" + "".join(f"<td>{_inline(cell)}</td>" for cell in row) + "</tr>" for row in rows
            )
            blocks.append(
                f'<div class="tbl"><table><thead><tr>{head_html}</tr></thead><tbody>{body_html}</tbody></table></div>'
            )
            continue

        if stripped.startswith("&gt;"):  # 引用（`>` 已被 escape 成 &gt;）
            flush_paragraph()
            flush_list()
            quoted = []
            while index < len(lines) and lines[index].strip().startswith("&gt;"):
                quoted.append(lines[index].strip()[4:].strip())
                index += 1
            blocks.append(f"<blockquote><p>{_inline(' '.join(quoted))}</p></blockquote>")
            continue

        unordered = _UL.match(line)
        if unordered:
            flush_paragraph()
            if list_hint and list_hint[0][0] != "ul":
                flush_list()
            list_hint.append(("ul", unordered.group(1)))
            index += 1
            continue

        ordered = _OL.match(line)
        if ordered:
            flush_paragraph()
            if list_hint and list_hint[0][0] != "ol":
                flush_list()
            list_hint.append(("ol", ordered.group(1)))
            index += 1
            continue

        paragraph.append(stripped)
        index += 1

    flush_paragraph()
    flush_list()
    return "".join(blocks)


def plain_text(markdown_text: str, *, limit: int = 240) -> str:
    """取开头一段纯文本（列表页做预览用）。"""
    text = []
    for line in markdown_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "|", "```", ">", "-", "*", "1.")):
            continue
        text.append(stripped)
        if sum(len(item) for item in text) >= limit:
            break
    joined = " ".join(text)
    return joined if len(joined) <= limit else joined[: limit - 1] + "…"


__all__ = ["plain_text", "render"]


def strip_tables(rows: Iterable[str]) -> list[str]:
    """（保留给将来：把只有表格的报告压成纯文本列表。）"""
    return [row for row in rows if not _TABLE_SEP.match(row)]
