"""状态图：从状态类的声明里长出来——不维护第二份图，也不手写 SVG 布局表。

职责范围（只管"这台机器有哪些状态、谁能走到谁、现在在哪"）：
- 管：把 `phases.RunMachine` / `experiment.ExperimentMachine` 的 `states`、`label`、`targets`、
  `common_targets`、`terminals`，以及每个状态**接受哪几种消息**（覆写了哪个 `on_*`）读出来，
  排成层、画成 SVG。
- 不管：判断该不该走到哪（那是状态机自己的事）；图有洞时也不掩饰——`machine.self_check()`
  已经在引擎启动时把洞挡住了，这里只是把声明照实画出来。

排层用状态类的**声明顺序**（就是文件里那个流水线的顺序），不按"最短路径"算：`exp` 图里
`applying` 与 `release` 有直接边，按最短路算会把它俩画成相邻，图就骗人了。声明顺序不会。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .. import experiment as experiment_machine
from .. import phases
from ..machine import State, self_check

# 投给状态的七种动作（`machine.py`），以及它们的中文说法。
ACTION_KINDS = (
    "reply",
    "failed",
    "cancelled",
    "aborted",
    "timed_out",
    "woken",
    "experiment_finished",
)
ACTION_LABELS = {
    "reply": "回执",
    "failed": "失败",
    "cancelled": "被取消",
    "aborted": "被中止",
    "timed_out": "到期",
    "woken": "被唤醒",
    "experiment_finished": "实验结终",
}

RUN = "run"
EXPERIMENT = "experiment"


@dataclass(slots=True)
class Node:
    name: str
    label: str
    terminal: bool
    col: int
    row: int
    actions: list[str] = field(default_factory=list)
    current: bool = False
    visited: bool = False
    common: bool = False


@dataclass(slots=True)
class Edge:
    src: str
    dst: str
    kind: str  # declared / common
    back: bool = False
    main: bool = False  # 主链路（相邻两列）：默认画实线，其余的"兜底/跳步"边默认收起来


@dataclass(slots=True)
class Graph:
    kind: str
    title: str
    machine: type
    nodes: list[Node]
    edges: list[Edge]
    width: int
    height: int
    terminals: list[str]
    show_alt: bool = False

    def node(self, name: str) -> Node | None:
        return next((item for item in self.nodes if item.name == name), None)

    @property
    def current(self) -> str:
        return next((item.name for item in self.nodes if item.current), "")

    def edge_counts(self) -> dict[str, int]:
        main = sum(1 for edge in self.edges if edge.main)
        return {"main": main, "alt": len(self.edges) - main, "all": len(self.edges)}


def machine_for(kind: str) -> type:
    return phases.RunMachine if kind == RUN else experiment_machine.ExperimentMachine


def title_for(kind: str) -> str:
    return "run 阶段机（state[\"stage\"]）" if kind == RUN else "实验步骤机（experiments[exp_id][\"step\"]）"


def accepts(state_cls: type) -> list[str]:
    """这个状态接受哪几种动作：覆写了 `on_*` 才算接受（基类一律拒收）。"""
    return [
        kind
        for kind in ACTION_KINDS
        if getattr(state_cls, f"on_{kind}", None) is not getattr(State, f"on_{kind}")
    ]


def build(
    kind: str,
    *,
    current: str | None = None,
    visited: Iterable[str] | None = None,
    show_alt: bool = False,
) -> Graph:
    """把一台机器摊成 `Graph`。`current` / `visited` 只影响高亮，不影响拓扑。

    排层：状态类的**声明顺序**是一列一列往下走的流水线；`targets` 完全相同的两个状态是
    "二选一"（如 `probe | develop`），放在同一列、上下两行。这样主链路是一条直线，
    不会像单行平铺那样被 29 条边连成一团。
    """
    machine = machine_for(kind)
    marks = {str(item) for item in (visited or [])}
    states = machine.states
    terminals = list(machine.terminals)
    common = set(machine.common_targets)

    # 列号：按声明顺序，但"targets 相同"的相邻状态合并成一列（二选一分支）
    columns: list[list[str]] = []
    for name in states:
        targets = frozenset(machine.exits(states[name]))
        if columns:
            last = columns[-1][0]
            if frozenset(machine.exits(states[last])) == targets:
                columns[-1].append(name)
                continue
        columns.append([name])

    nodes: list[Node] = []
    col_of: dict[str, int] = {}
    for col, names in enumerate(columns):
        for row, name in enumerate(names):
            cls = states[name]
            col_of[name] = col
            nodes.append(
                Node(
                    name=name,
                    label=str(getattr(cls, "label", "") or name),
                    terminal=False,
                    col=col,
                    row=row,
                    actions=accepts(cls),
                    current=name == current,
                    visited=name in marks,
                    common=name in common,
                )
            )
    terminal_col = len(columns)
    for offset, name in enumerate(terminals):
        nodes.append(
            Node(
                name=name,
                label=name,
                terminal=True,
                col=terminal_col + offset,
                row=0,
                current=name == current,
                visited=name in marks,
            )
        )

    by_name = {item.name: item for item in nodes}
    edges: list[Edge] = []
    for name, cls in states.items():
        src = by_name[name]
        for target in sorted(machine.exits(cls)):
            dst = by_name.get(target)
            if dst is None:
                continue
            back = dst.col <= src.col
            # 主链路：往右走一列（含 probe|develop 这种同列二选一之后汇到下一列）。
            # 其余都是"跳步/兜底"边（直接去 release、wrap_up、done），默认收起来，一页只留主链。
            main = dst.col == src.col + 1
            edges.append(
                Edge(
                    src=name,
                    dst=target,
                    kind="common" if target in common and target not in cls.targets else "declared",
                    back=bool(back),
                    main=bool(main),
                )
            )
    width, height = _size(nodes)
    return Graph(
        kind=kind,
        title=title_for(kind),
        machine=machine,
        nodes=nodes,
        edges=edges,
        width=width,
        height=height,
        terminals=terminals,
        show_alt=show_alt,
    )


# ----------------------------------------------------------------------
# 布局与 SVG
# ----------------------------------------------------------------------

NODE_W = 132
NODE_H = 56
COL_GAP = 30
ROW_GAP = 62
PAD = 18


def _size(nodes: list[Node]) -> tuple[int, int]:
    cols = max((item.col for item in nodes), default=0) + 1
    rows = max((item.row for item in nodes), default=0) + 1
    width = PAD * 2 + cols * NODE_W + (cols - 1) * COL_GAP
    height = PAD * 2 + rows * NODE_H + (rows - 1) * ROW_GAP
    return max(width, 720), max(height, 140)


def node_box(node: Node) -> tuple[int, int, int, int]:
    """节点在画布上的 (x, y, w, h)。"""
    x = PAD + node.col * (NODE_W + COL_GAP)
    y = PAD + node.row * (NODE_H + ROW_GAP)
    return x, y, NODE_W, NODE_H


def _esc(text: Any) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _clip(text: str, limit: int = 11) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def svg(graph: Graph) -> str:
    """画一张图。主链路实线直箭头；回边向上小弧；"跳步/兜底"边只在 `show_alt` 时用浅虚线补上。

    默认不画兜底边不是因为它们不存在，而是因为它们会把 12 个状态连成一团（每个状态都能
    直接去 release），反而看不清主线。要全看就 `?edges=all`。
    """
    by_name = {item.name: item for item in graph.nodes}
    parts: list[str] = [
        f'<svg viewBox="0 0 {graph.width} {graph.height}" role="img" '
        f'aria-label="{_esc(graph.title)}" xmlns="http://www.w3.org/2000/svg">',
        "<defs><marker id=\"ah\" markerWidth=\"8\" markerHeight=\"6\" refX=\"7\" refY=\"3\" orient=\"auto\">"
        '<path d="M0,0 L8,3 L0,6" fill="#8c7b7e"/></marker>'
        '<marker id="ahr" markerWidth="8" markerHeight="6" refX="7" refY="3" orient="auto">'
        '<path d="M0,0 L8,3 L0,6" fill="#b02a44"/></marker></defs>',
    ]
    # 先画边，再画节点（节点盖住线头）
    for index, edge in enumerate(graph.edges):
        if not edge.main and not graph.show_alt:
            continue
        src, dst = by_name.get(edge.src), by_name.get(edge.dst)
        if src is None or dst is None:
            continue
        x1, y1, w1, h1 = node_box(src)
        x2, y2, w2, h2 = node_box(dst)
        if edge.back:
            # 回边（queued ⇄ polling）：从顶上绕一小段
            start = (x1 + w1 / 2, y1)
            end = (x2 + w2 / 2, y2)
            lift = 18
            path = (
                f"M{start[0]:.0f},{start[1]:.0f} C{start[0]:.0f},{start[1] - lift:.0f} "
                f"{end[0]:.0f},{end[1] - lift:.0f} {end[0]:.0f},{end[1]:.0f}"
            )
        elif edge.main:
            # 主链路：从右边中点直着连到下一列左边中点（同行就是一条横线）
            start = (x1 + w1, y1 + h1 / 2)
            end = (x2, y2 + h2 / 2)
            path = f"M{start[0]:.0f},{start[1]:.0f} L{end[0]:.0f},{end[1]:.0f}"
        else:
            # 跳步/兜底：浅虚线，走在图下方，避免和主线交叉成一团
            start = (x1 + w1 / 2, y1 + h1)
            end = (x2 + w2 / 2, y2 + h2)
            drop = 22 + 8 * (index % 4)
            path = (
                f"M{start[0]:.0f},{start[1]:.0f} C{start[0]:.0f},{start[1] + drop:.0f} "
                f"{end[0]:.0f},{end[1] + drop:.0f} {end[0]:.0f},{end[1]:.0f}"
            )
        touched = src.current or dst.current
        if edge.main:
            stroke, width, dash = ("#b02a44" if touched else "#9c8f8c"), 1.6, ""
        else:
            stroke, width, dash = "#c9bdb9", 1.1, ' stroke-dasharray="3 3"'
        marker = "ahr" if touched and edge.main else "ah"
        parts.append(
            f'<path d="{path}" fill="none" stroke="{stroke}" stroke-width="{width}"{dash} '
            f'opacity="{1 if edge.main else 0.7}" marker-end="url(#{marker})">'
            f"<title>{_esc(edge.src)} → {_esc(edge.dst)}"
            f'{"（兜底/跳步）" if not edge.main else ""}</title></path>'
        )
    for node in graph.nodes:
        x, y, w, h = node_box(node)
        if node.terminal:
            fill, stroke, color = "#fdf3f2", "#8f1f35", "#8f1f35"
        elif node.current:
            fill, stroke, color = "#fdeceb", "#b02a44", "#b02a44"
        elif node.visited:
            fill, stroke, color = "#f3faf7", "#1a8a64", "#2b2426"
        else:
            fill, stroke, color = "#ffffff", "#e8dfdb", "#2b2426"
        dash = ' stroke-dasharray="5 3"' if node.common else ""
        title = f"{node.name} · {node.label}"
        if node.actions:
            title += "\n接受：" + "、".join(ACTION_LABELS[kind] for kind in node.actions)
        parts.append(
            f'<g><rect x="{x}" y="{y}" width="{w}" height="{h}" rx="9" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{2 if node.current else 1.2}"{dash}></rect>'
            f'<text x="{x + w / 2:.0f}" y="{y + 22:.0f}" text-anchor="middle" font-size="13" '
            f'font-weight="{700 if node.current else 600}" fill="{color}">{_esc(_clip(node.label))}</text>'
            f'<text x="{x + w / 2:.0f}" y="{y + 40:.0f}" text-anchor="middle" font-size="10.5" '
            f'fill="#8c7b7e" font-family="ui-monospace,Consolas,monospace">{_esc(node.name)}</text>'
            f"<title>{_esc(title)}</title></g>"
        )
    parts.append("</svg>")
    return "".join(parts)


def summary(graph: Graph) -> dict[str, Any]:
    """给页面顶部的一句话统计（图有没有洞照实报，不掩饰）。"""
    return {
        "kind": graph.kind,
        "title": graph.title,
        "states": len([item for item in graph.nodes if not item.terminal]),
        "terminals": len([item for item in graph.nodes if item.terminal]),
        "edges": len(graph.edges),
        "current": graph.current,
        "problems": list(self_check(graph.machine)),
    }


__all__ = ["ACTION_KINDS", "ACTION_LABELS", "Edge", "Graph", "Node", "build", "svg", "summary", "accepts"]
