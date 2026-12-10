"""首页图表：手写 SVG（不引 Chart.js、不联外网，断网/内网也能看）。

职责范围（只管"一串数字画成图"）：
- 管：柱 + 线 + 坐标轴 + 网格 + 悬停提示（`<title>`），返回一段 `<svg>`。
- 不管：画什么、颜色代表什么（`pages.py` 决定）、数字从哪来（`view.py`）。

为什么不引图表库：观察台要能在内网/无外网的机器上打开（参考稿用的是 jsdelivr 上的 Chart.js，
一旦没有网络整页图表就是空白）。这里几十行 SVG 足够画"每轮收益 + 包络"和"延迟趋势"。
"""

from __future__ import annotations

import math
from typing import Any, Sequence

PAD_LEFT = 52
PAD_RIGHT = 16
PAD_TOP = 16
PAD_BOTTOM = 34


def _esc(text: Any) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _finite(values: Sequence[Any]) -> list[float]:
    return [float(v) for v in values if isinstance(v, (int, float))]


def _nice_max(value: float) -> float:
    """把"轴上限"取成一个好读的数（1/2/2.5/5 × 10^n）。小到 0.08 也要按 0.1 画，不能一律取 1。"""
    if value <= 0:
        return 1.0
    magnitude = 10 ** math.floor(math.log10(value))
    for step in (1, 2, 2.5, 5, 10):
        candidate = step * magnitude
        if candidate >= value:
            return float(candidate)
    return float(value)


def bar_line(
    values: Sequence[Any],
    *,
    labels: Sequence[str],
    colors: Sequence[str],
    line: Sequence[Any] | None = None,
    unit: str = "",
    height: int = 300,
    width: int = 1100,
    notes: Sequence[str] | None = None,
    line_label: str = "包络",
) -> str:
    """柱（每轮收益）+ 可选折线（包络）。`None` 表示该点没测，直接画断点。"""
    plot_w = width - PAD_LEFT - PAD_RIGHT
    plot_h = height - PAD_TOP - PAD_BOTTOM
    numbers = _finite(values) + (_finite(line) if line else [])
    top = _nice_max(max(numbers) * 1.08 if numbers else 1.0)
    slot = plot_w / max(1, len(values))
    bar_w = max(4.0, slot * 0.62)

    def x_of(index: int) -> float:
        return PAD_LEFT + slot * index + slot / 2

    def y_of(value: float) -> float:
        return PAD_TOP + plot_h - (value / top) * plot_h

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" xmlns="http://www.w3.org/2000/svg">'
    ]
    # 网格与 y 轴刻度
    for step in range(5):
        value = top * step / 4
        y = y_of(value)
        parts.append(
            f'<line x1="{PAD_LEFT}" y1="{y:.1f}" x2="{width - PAD_RIGHT}" y2="{y:.1f}" class="grid"/>'
            f'<text x="{PAD_LEFT - 8}" y="{y + 4:.1f}" text-anchor="end" class="axis">{value:.4g}</text>'
        )
    parts.append(
        f'<text x="{PAD_LEFT - 8}" y="{PAD_TOP - 4}" text-anchor="end" class="axis">{_esc(unit)}</text>'
    )
    # 柱
    for index, value in enumerate(values):
        label = labels[index] if index < len(labels) else ""
        color = colors[index] if index < len(colors) else "#7c8da6"
        note = notes[index] if notes and index < len(notes) else ""
        center = x_of(index)
        if not isinstance(value, (int, float)):
            parts.append(
                f'<g><rect x="{center - bar_w / 2:.1f}" y="{PAD_TOP + plot_h - 3}" width="{bar_w:.1f}" '
                f'height="3" fill="#3a3f50" rx="1"/>'
                f"<title>{_esc(label)}：未测{' · ' + _esc(note) if note else ''}</title></g>"
            )
        else:
            y = y_of(float(value))
            parts.append(
                f'<g><rect x="{center - bar_w / 2:.1f}" y="{y:.1f}" width="{bar_w:.1f}" '
                f'height="{PAD_TOP + plot_h - y:.1f}" fill="{color}" rx="2"/>'
                f"<title>{_esc(label)}：{float(value):.4g}{_esc(unit)}{' · ' + _esc(note) if note else ''}</title></g>"
            )
        # x 轴标签（点多时隔一个画一次，避免糊成一片）
        stride = 1 if len(values) <= 26 else 2
        if index % stride == 0:
            parts.append(
                f'<text x="{center:.1f}" y="{height - PAD_BOTTOM + 14}" text-anchor="middle" class="axis mono">'
                f"{_esc(label)}</text>"
            )
    # 包络线
    if line:
        segments: list[list[tuple[float, float]]] = [[]]
        for index, value in enumerate(line):
            if isinstance(value, (int, float)):
                segments[-1].append((x_of(index), y_of(float(value))))
            else:
                if segments[-1]:
                    segments.append([])
        for segment in segments:
            if len(segment) < 2:
                continue
            path = " ".join(("M" if pos == 0 else "L") + f"{x:.1f},{y:.1f}" for pos, (x, y) in enumerate(segment))
            parts.append(f'<path d="{path}" class="envelope"><title>{_esc(line_label)}</title></path>')
    parts.append("</svg>")
    return "".join(parts)


def line_chart(
    values: Sequence[Any],
    *,
    labels: Sequence[str],
    unit: str = "",
    color: str = "#276f9f",
    name: str = "",
    height: int = 260,
    width: int = 560,
) -> str:
    """单指标折线（一条线、一个纵轴）。缺口留断点，不补零。"""
    plot_w = width - PAD_LEFT - PAD_RIGHT
    plot_h = height - PAD_TOP - PAD_BOTTOM
    numbers = _finite(values)
    top = _nice_max(max(numbers) * 1.08 if numbers else 1.0)
    slot = plot_w / max(1, len(values))

    def x_of(index: int) -> float:
        return PAD_LEFT + slot * index + slot / 2

    def y_of(value: float) -> float:
        return PAD_TOP + plot_h - (value / top) * plot_h

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" xmlns="http://www.w3.org/2000/svg">'
    ]
    for step in range(5):
        value = top * step / 4
        y = y_of(value)
        parts.append(
            f'<line x1="{PAD_LEFT}" y1="{y:.1f}" x2="{width - PAD_RIGHT}" y2="{y:.1f}" class="grid"/>'
            f'<text x="{PAD_LEFT - 8}" y="{y + 4:.1f}" text-anchor="end" class="axis">{value:.4g}</text>'
        )
    parts.append(f'<text x="{PAD_LEFT - 8}" y="{PAD_TOP - 4}" text-anchor="end" class="axis">{_esc(unit)}</text>')
    stride = 1 if len(labels) <= 20 else 2
    for index, label in enumerate(labels):
        if index % stride == 0:
            parts.append(
                f'<text x="{x_of(index):.1f}" y="{height - PAD_BOTTOM + 14}" text-anchor="middle" '
                f'class="axis mono">{_esc(label)}</text>'
            )
    segments: list[list[tuple[float, float, int]]] = [[]]
    for index, value in enumerate(values):
        if isinstance(value, (int, float)):
            segments[-1].append((x_of(index), y_of(float(value)), index))
        elif segments[-1]:
            segments.append([])
    for segment in segments:
        if len(segment) < 2:
            continue
        path = " ".join(
            ("M" if pos == 0 else "L") + f"{x:.1f},{y:.1f}" for pos, (x, y, _i) in enumerate(segment)
        )
        parts.append(f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2.2"/>')
    for segment in segments:
        for x, y, index in segment:
            value = values[index]
            label = labels[index] if index < len(labels) else ""
            parts.append(
                f'<g><circle cx="{x:.1f}" cy="{y:.1f}" r="2.8" fill="{color}"/>'
                f"<title>{_esc(name)} · {_esc(label)}：{float(value):.4g}{_esc(unit)}</title></g>"
            )
    parts.append("</svg>")
    return "".join(parts)


def dual_line(
    series: Sequence[dict[str, Any]],
    *,
    labels: Sequence[str],
    unit_left: str = "s",
    unit_right: str = "ms",
    height: int = 280,
    width: int = 760,
) -> str:
    """左右双轴的折线（例如 TTFT 秒 / TPOT 毫秒）。每个 series：`{name, values, axis:"left"|"right", color}`。"""
    plot_w = width - PAD_LEFT - PAD_RIGHT - 40
    plot_h = height - PAD_TOP - PAD_BOTTOM
    left = [s for s in series if s.get("axis", "left") == "left"]
    right = [s for s in series if s.get("axis") == "right"]
    left_max = _nice_max(max(_finite([v for s in left for v in s["values"]]) or [1.0]) * 1.08)
    right_max = _nice_max(max(_finite([v for s in right for v in s["values"]]) or [1.0]) * 1.08)
    slot = plot_w / max(1, len(labels))

    def x_of(index: int) -> float:
        return PAD_LEFT + slot * index + slot / 2

    parts = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" xmlns="http://www.w3.org/2000/svg">'
    ]
    for step in range(5):
        y = PAD_TOP + plot_h - plot_h * step / 4
        parts.append(
            f'<line x1="{PAD_LEFT}" y1="{y:.1f}" x2="{PAD_LEFT + plot_w}" y2="{y:.1f}" class="grid"/>'
            f'<text x="{PAD_LEFT - 8}" y="{y + 4:.1f}" text-anchor="end" class="axis">'
            f"{left_max * step / 4:.4g}</text>"
        )
        if right:  # 没有右轴序列时不画右轴刻度（否则会画出一排无意义的数）
            parts.append(
                f'<text x="{PAD_LEFT + plot_w + 8}" y="{y + 4:.1f}" text-anchor="start" class="axis right">'
                f"{right_max * step / 4:.4g}</text>"
            )
    parts.append(f'<text x="{PAD_LEFT - 8}" y="{PAD_TOP - 4}" text-anchor="end" class="axis">{_esc(unit_left)}</text>')
    if right:
        parts.append(
            f'<text x="{PAD_LEFT + plot_w + 8}" y="{PAD_TOP - 4}" text-anchor="start" class="axis right">'
            f"{_esc(unit_right)}</text>"
        )
    stride = 1 if len(labels) <= 26 else 2
    for index, label in enumerate(labels):
        if index % stride == 0:
            parts.append(
                f'<text x="{x_of(index):.1f}" y="{height - PAD_BOTTOM + 14}" text-anchor="middle" class="axis mono">'
                f"{_esc(label)}</text>"
            )
    for item in series:
        axis_max = right_max if item.get("axis") == "right" else left_max
        drawn: list[tuple[int, float, float]] = []  # (在 labels/values 里的下标, x, y)
        segments: list[list[tuple[float, float]]] = [[]]
        for index, value in enumerate(item["values"]):
            if isinstance(value, (int, float)) and axis_max:
                point = (x_of(index), PAD_TOP + plot_h - (float(value) / axis_max) * plot_h)
                drawn.append((index, point[0], point[1]))
                segments[-1].append(point)
            else:
                if segments[-1]:
                    segments.append([])
        color = item.get("color") or "#38bdf8"
        dash = ' stroke-dasharray="5 4"' if item.get("dashed") else ""
        for segment in segments:
            if len(segment) < 2:
                continue
            path = " ".join(("M" if pos == 0 else "L") + f"{x:.1f},{y:.1f}" for pos, (x, y) in enumerate(segment))
            parts.append(f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2"{dash}/>')
        for index, x, y in drawn:
            value = item["values"][index]
            label = labels[index] if index < len(labels) else ""
            parts.append(
                f'<g><circle cx="{x:.1f}" cy="{y:.1f}" r="2.8" fill="{color}"/>'
                f"<title>{_esc(item['name'])} · {_esc(label)}：{float(value):.4g}"
                f"{_esc(unit_right if item.get('axis') == 'right' else unit_left)}</title></g>"
            )
    parts.append("</svg>")
    return "".join(parts)


__all__ = ["bar_line", "dual_line", "line_chart"]
