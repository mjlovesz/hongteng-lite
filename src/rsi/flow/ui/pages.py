"""呈现层：视图模型 → HTML 片段。服务端渲染，首屏不依赖 JS（JS 只负责"变了就换一块"）。

职责范围（只管"怎么摆"）：
- 管：页面骨架（左导航 + 标题徽标 + 分节）、表格、卡片、折叠、SVG 挂载、`frag-*` 容器（给 SSE 局部刷新）。
- 不管：算任何数（`view.py`）、判断任何结论（`verdict`/`decision`/`severity` 一律照抄）、读写磁盘。

视觉沿用 littlesix 那套（奶油底 + 红藤红 + `.panel/.badge/.callout/.kpi/.phases/.flowmap/.tbl`），
样式在 `static/style.css` 里，页面只用类名——不在这里写第二套样式。
"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Iterable

from . import charts
from . import graph as graph_mod
from . import view

# 页面 id -> 左侧导航里的名字（顺序即导航顺序）。
NAV_GROUPS = (
    ("观测", (("overview", "总览"), ("contract", "立项契约"), ("chain", "交互链"), ("state", "状态机"))),
    ("调优", (("waits", "等待簿"), ("experiments", "实验"), ("reports", "分析报告"))),
    ("沉淀", (("experience", "经验"), ("incidents", "事故"), ("bus", "总线"), ("steps", "定义"))),
    # 元层两页：L7 决策证据（`flow/evidence.py` 写的账）与自进化（`rsi.evolve` 出的优化点/提案）。
    ("元层", (("evidence", "决策证据"), ("evolve", "自进化"), ("about", "说明"))),
)
NAV_ITEMS = tuple((key, label) for _group, items in NAV_GROUPS for key, label in items)

SEVERITY_LABEL = {"fatal": "致命", "retryable": "可重试", "bypass": "可绕开"}
SEVERITY_CLASS = {"fatal": "bad", "retryable": "warn", "bypass": "dim"}
# 修复账本的三组词（照抄 `flow/repair.py` 的取值，观察台只负责翻译成中文，不改写）。
REPAIR_BLAME_LABEL = {"hongteng": "hongteng 代码", "env": "环境"}
REPAIR_LEVEL_LABEL = {"L1": "运维", "L2": "代码", "L3": "状态"}
REPAIR_STATUS_LABEL = {"open": "进行中", "fixed": "已修", "verified": "已验证", "skipped": "不修", "escalated": "需人决定"}
REPAIR_STATUS_CLASS = {"open": "warn", "fixed": "info", "verified": "ok", "skipped": "dim", "escalated": "bad"}
KIND_LABEL = {
    "ACTION": "任务",
    "COMPLETION": "完成",
    "COMMAND": "命令",
    "EVENT": "事件",
    "TASK_MESSAGE": "问答",
    "DIRECT": "直连",
}


# ----------------------------------------------------------------------
# 小组件
# ----------------------------------------------------------------------


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def badge(text: Any, kind: str = "dim") -> str:
    return f'<span class="badge b-{esc(kind)}">{esc(text)}</span>'


def table(headers: Iterable[Any], rows: Iterable[Iterable[Any]], cls: str = "", num_cols: Iterable[int] = ()) -> str:
    numeric = set(num_cols)
    head = "".join(
        f'<th class="num">{esc(item)}</th>' if index in numeric else f"<th>{esc(item)}</th>"
        for index, item in enumerate(headers)
    )
    body = []
    for row in rows:
        cells = []
        for index, cell in enumerate(row):
            klass = ' class="num"' if index in numeric else ""
            cells.append(f"<td{klass}>{cell}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    if not body:
        body.append(f'<tr><td colspan="{len(list(headers))}" class="muted">没有记录</td></tr>')
    return f'<div class="tbl"><table class="{esc(cls)}"><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'


def kv(pairs: Iterable[tuple[Any, Any]]) -> str:
    body = "".join(f"<dt>{esc(key)}</dt><dd>{value}</dd>" for key, value in pairs)
    return f'<dl class="kv">{body}</dl>'


def callout(lead: str, body: str, kind: str = "") -> str:
    klass = f"callout {kind}".strip()
    lead_html = f'<div class="k">{esc(lead)}</div>' if lead else ""
    return f'<div class="{klass}">{lead_html}{body}</div>'


def panel(body: str, *, title: str = "", anchor: str = "", plain: bool = False) -> str:
    head = ""
    if title:
        head = f'<h2 class="plain">{esc(title)}</h2>' if plain else f"<h2>{esc(title)}</h2>"
    ident = f' id="{esc(anchor)}"' if anchor else ""
    return f'<section class="panel"{ident}>{head}{body}</section>'


def details(summary: str, body: str, *, open_: bool = False, key: str | None = None) -> str:
    """可折叠块。`key` 是"这条折叠是哪一条记录"的稳定标识——SSE 局部刷新时前端靠它把
    展开状态还原回去，否则每次推送都会把用户刚展开的详情收起来。"""
    ident = f' data-key="{esc(key)}"' if key else ""
    return f"<details{ident}{' open' if open_ else ''}><summary>{esc(summary)}</summary><div>{body}</div></details>"


def mono(value: Any) -> str:
    return f"<code>{esc(value)}</code>" if value not in (None, "") else '<span class="muted">—</span>'


def path_cell(value: Any) -> str:
    if not value:
        return '<span class="muted">—</span>'
    return f'<code class="path">{esc(value)}</code>'


def pre(value: Any, *, limit: int = 4000) -> str:
    text = value if isinstance(value, str) else _json_text(value)
    if len(text) > limit:
        text = text[:limit] + f"\n…（共 {len(text)} 字符，已截断）"
    return f"<pre><code>{esc(text)}</code></pre>"


def _json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(value)


# ----------------------------------------------------------------------
# 页面骨架
# ----------------------------------------------------------------------


def _nav(ctx: Any, active: str) -> str:
    """左侧驾驶舱导航：品牌 + 分组的页面入口 + 阶段点 + 现场卡（SERVICE）。

    每个入口带一个小徽标（在途等待、未处理事故、经验条数），让人不用点进去就知道有没有事。
    """
    waiting = getattr(ctx, "waiting", {}) or {}
    badges = {
        "waits": str(waiting.get("pending") or "") or None,
        "incidents": str(getattr(ctx, "unacked_incidents", 0) or "") or None,
        "experience": str((getattr(ctx, "experience_summary", {}) or {}).get("total") or "") or None,
        "experiments": str(len(getattr(ctx, "experiments", []) or [])) or None,
    }
    links = [
        '<div class="brand"><div class="logo"><div class="mark">红</div>'
        '<div><div class="name">红藤 RSI</div>'
        f'<div class="sub">{esc(ctx.run_id or "只读观察台")}</div></div></div></div>',
        '<div class="nav">',
    ]
    for group, items in NAV_GROUPS:
        links.append(f'<div class="nav-label">{esc(group)}</div>')
        for key, label in items:
            klass = ' class="here"' if key == active else ""
            # 徽标靠右、不换行（`.nav a` 是 row 布局 + `.nav a .badge{margin-left:auto}`）
            badge_html = f'<span class="badge">{esc(badges[key])}</span>' if badges.get(key) else ""
            links.append(f'<a{klass} href="{esc(ctx.url(key))}">{esc(label)}{badge_html}</a>')
    if ctx.track:
        links.append('<div class="nav-label">阶段</div>')
        for item in ctx.track:
            if item["terminal"] or item.get("skipped") or item.get("branch"):
                continue
            dot = {"done": "done", "doing": "doing", "pause": "pause"}.get(item["klass"], "")
            klass = ' class="here"' if item["current"] else ""
            links.append(
                f'<a{klass} href="{esc(ctx.url("state"))}#stage-{esc(item["name"])}">'
                f'<span class="dot {dot}"></span>{esc(item["label"])}</a>'
            )
    others = [] if getattr(ctx, "static_mode", False) else [
        run for run in getattr(ctx, "runs", []) if run != ctx.run_id
    ]
    if others:
        links.append('<div class="nav-label">其他 run</div>')
        for run in others:
            links.append(f'<a href="/r/{esc(run)}/">{esc(run)}</a>')
    links.append('<div class="nav-note">只读：不写账本、不推进游标、不取锁。<br>' f'{esc(ctx.workspace.root)}</div>')
    links.append("</div>")
    # 现场卡：一眼看到服务/流程现在什么状态
    if ctx.head:
        links.append(
            '<div class="agent-card"><div class="at"><span class="pulse"></span> WORKFLOW</div>'
            f'<div class="astate">{esc(ctx.head.get("stage_label") or "—")} · {esc(ctx.head.get("status") or "—")}</div>'
            f'<div class="ameta">轮次 {esc(ctx.head.get("round"))}　|　在途等待 {esc(waiting.get("pending", 0))}<br>'
            f'实验 {len(getattr(ctx, "experiments", []) or [])}　|　未处理事故 {esc(getattr(ctx, "unacked_incidents", 0))}<br>'
            f'更新 {esc(ctx.head.get("age_text") or "—")} 前</div></div>'
        )
    return "".join(links)


def _head(ctx: Any, title: str, subtitle: str = "") -> str:
    bits = []
    if ctx.head:
        bits.append(badge(str(ctx.head.get("stage") or "—"), view.status_kind(ctx.head.get("status"))))
        bits.append(badge(str(ctx.head.get("status") or "—"), view.status_kind(ctx.head.get("status"))))
        bits.append(badge(f"spec {ctx.head.get('spec_version') or '—'}", "dim"))
        if ctx.head.get("contract_version"):
            bits.append(badge(f"契约 v{ctx.head['contract_version']}", "dim"))
        if ctx.head.get("workspace_mode"):
            bits.append(badge(f"workspace {ctx.head['workspace_mode']}", "dim"))
    if ctx.unacked_incidents:
        bits.append(badge(f"事故 {ctx.unacked_incidents} 未处理", "bad"))
    sub = f'<div class="psub">{esc(subtitle)}</div>' if subtitle else ""
    return f"<h1>{esc(title)}</h1><div class=\"meta\">{''.join(bits)}</div>{sub}"


def _page(ctx: Any, *, title: str, active: str, body: str, subtitle: str = "") -> str:
    run_attr = f' data-run="{esc(ctx.run_id)}"' if ctx.run_id else ""
    crumb = (
        f'<div class="crumb"><b>红藤</b><span class="sep">/</span>'
        f'<b>{esc(ctx.run_id or "workspace")}</b><span class="sep">/</span>{esc(title)}</div>'
        '<div class="spacer"></div>'
    )
    pills = ""
    if ctx.head:
        pills += f'<div class="tb-btn">{esc(ctx.head.get("stage") or "—")}</div>'
        pills += f'<div class="tb-btn">轮次 {esc(ctx.head.get("round"))}</div>'
    if getattr(ctx, "unacked_incidents", 0):
        pills += f'<div class="tb-btn bad">事故 {esc(ctx.unacked_incidents)}</div>'
    if (getattr(ctx, "waiting", {}) or {}).get("pending"):
        pills += f'<div class="tb-btn warn">在途 {esc(ctx.waiting.get("pending"))}</div>'
    static = bool(getattr(ctx, "static_mode", False))
    if static:
        pills += badge(f'快照 {esc(ctx.head.get("updated_at") if ctx.head else "")}', "dim")
    else:
        pills += '<span class="badge b-dim" id="live">○ 未连接</span>'
    script = "" if static else '<script src="/static/app.js"></script>'
    # 静态快照里 css 和页面同目录（file:// 直接可用）；服务模式下必须走 /static/，
    # 否则浏览器会去请求 /r/<run>/style.css 而 404——整页就没样式了。
    css_href = "style.css" if static else "/static/style.css"
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{esc(title)} · 红藤观察台</title>"
        f'<link rel="stylesheet" href="{css_href}"></head>'
        f'<body{run_attr}><aside class="sidebar">{_nav(ctx, active)}</aside>'
        f'<div class="main"><div class="topbar">{crumb}{pills}</div><div class="content">'
        f"{_head(ctx, title, subtitle)}{body}"
        f'<div class="foot">{"静态快照 · 生成时" if static else "只读观察台"} · 数据来自 <code>{esc(ctx.workspace.root)}\\.rsi</code>'
        + (" · 重新生成：<code>python -m rsi.flow.ui --workdir … --snapshot</code>" if static
           else " · 起服务：<code>python -m rsi.flow.ui --workdir … [--enable-control]</code>")
        + " · 图表为手写 SVG（不联外网）</div>"
        f"</div></div>{script}</body></html>"
    )


def _empty(ctx: Any, *, active: str, title: str) -> str:
    body = callout(
        "还没有可看的 run",
        f"<p>这个 workspace 里没有账本文件。</p>"
        f"<pre><code>python -m rsi.flow start --workdir {esc(ctx.workspace.root)}</code></pre>"
        "<p class=\"small muted\">run 的全部状态会写到 <code>&lt;workdir&gt;/.rsi/</code> 下，本页只读它。</p>",
        "warn",
    )
    return _page(ctx, title=title, active=active, body=body, subtitle=str(ctx.workspace.root))


def _state_error_page(ctx: Any) -> str:
    body = callout(
        "账本读不出来",
        f"<p>{esc(ctx.state_error)}</p>"
        "<p class=\"small muted\">观察台不修状态、也不猜内容。这条路通常意味着 run 正在写、"
        "或者文件坏了——先看 <code>incidents.jsonl</code> 与本页的「总线」。</p>",
        "bad",
    )
    return _page(ctx, title=f"run {ctx.run_id} · 账本不可读", active="overview", body=body)


# ----------------------------------------------------------------------
# 总览
# ----------------------------------------------------------------------


def overview(ctx: Any) -> str:
    if ctx.state is None:
        return _state_error_page(ctx)
    series = ctx.series
    subtitle = (
        f"{esc(ctx.head.get('contract_id') or '')} · 目标界面是单卡 QPS，约束是 TTFT/TPOT 的分位数；"
        "下面每个数字都来自账本里的最终测试记录（<code>final_record</code>），差值只是相减。"
        f" 更新于 {esc(ctx.head['updated_at'])}（{esc(ctx.head['age_text'])} 前）"
    )
    body = [
        f'<div id="frag-summary" data-frag="summary">{frag_summary(ctx)}</div>',
        '<div class="grid">',
        '<div class="card col-12"><div class="card-head">'
        '<div class="card-title"><span class="dot"></span>迭代寻优 · 每台实验最好的并发点</div>'
        f'<div class="card-sub">柱=该实验单卡 QPS（颜色只表示判定）　线=历史最优包络（只算采纳的实验）　'
        f'有数据 {esc(series["with_data"])} / {esc(len(series["labels"]))} 台</div>'
        f'</div><div class="card-body">{_iter_chart(ctx)}'
        '<p class="small muted" style="margin-top:8px">'
        + tag("采纳", "best") + tag("否决", "worse") + tag("基线", "base") + tag("失败", "fail") + tag("无裁定/进行中", "ctrl")
        + '　灰底短柱 = 这台没有最终测试记录（画成断点，不补值）</p></div></div>',
        "</div>",
        '<div class="grid">',
        '<div class="card col-6"><div class="card-head">'
        '<div class="card-title"><span class="dot" style="background:var(--info)"></span>TTFT 趋势</div>'
        '<div class="card-sub">每台实验最好并发点的 TTFT P50（毫秒）　没测过留断点</div>'
        f'</div><div class="card-body">{_latency_chart(ctx, "ttft")}</div></div>',
        '<div class="card col-6"><div class="card-head">'
        '<div class="card-title"><span class="dot" style="background:var(--warn)"></span>TPOT 趋势</div>'
        '<div class="card-sub">每台实验最好并发点的 TPOT P50（毫秒）　越低越好</div>'
        f'</div><div class="card-body">{_latency_chart(ctx, "tpot")}</div></div>',
        "</div>",
        '<div class="grid">',
        '<div class="card col-12"><div class="card-head">'
        '<div class="card-title"><span class="dot" style="background:var(--good)"></span>走到哪一步</div>'
        f'<div class="card-sub">{esc(ctx.head.get("stage_label"))} · 轮次 {esc(ctx.head.get("round"))}</div>'
        f'</div><div class="card-body">{_phase_card(ctx)}</div></div>',
        "</div>",
        '<div class="grid">',
        '<div class="card col-12"><div class="card-head">'
        '<div class="card-title"><span class="dot"></span>实验明细</div>'
        f'<div class="card-sub">{esc(_experiment_summary_line(ctx))}</div>'
        f'</div><div class="card-body" style="padding:0"><div id="frag-experiments" data-frag="experiments">'
        f"{frag_experiments(ctx)}</div></div></div>",
        "</div>",
        '<div class="grid">',
        '<div class="card col-7"><div class="card-head">'
        '<div class="card-title"><span class="dot" style="background:var(--bad)"></span>事故</div>'
        '<div class="card-sub">级别按「还能不能继续」分</div>'
        f'</div><div class="card-body"><div id="frag-incidents" data-frag="incidents">'
        f"{frag_incidents(ctx, compact=True)}</div></div></div>",
        '<div class="card col-5"><div class="card-head">'
        '<div class="card-title"><span class="dot" style="background:var(--txt-2)"></span>产物与账本</div>'
        "</div><div class=\"card-body\">" + _artifacts_block(ctx) + "</div></div>",
        "</div>",
    ]
    return _page(ctx, title="调优驾驶舱", active="overview", body="".join(body), subtitle=subtitle)


def _experiment_summary_line(ctx: Any) -> str:
    rows = ctx.experiments
    if not rows:
        return "还没有实验"
    adopt = sum(1 for row in rows if row["decision"] == "ADOPT")
    reject = sum(1 for row in rows if row["decision"] == "REJECT")
    running = sum(1 for row in rows if row["status"] not in ("succeeded", "failed", "cancelled"))
    return f"共 {len(rows)} 台 · 采纳 {adopt} · 否决 {reject} · 在跑 {running}"


def tag(text: str, kind: str) -> str:
    return f'<span class="tag {esc(kind)}">{esc(text)}</span>'


def _tag_for(item: dict[str, Any]) -> str:
    """判定列只说判定（compare 给的），不掺"谁是账本指针"。"""
    decision = str(item.get("decision") or "")
    if decision == "ADOPT":
        return '<span class="tag best">采纳</span>'
    if decision == "REJECT":
        return '<span class="tag worse">否决</span>'
    if item.get("status") == "failed":
        return '<span class="tag fail">失败</span>'
    if item.get("kind") == "baseline":
        return '<span class="tag base">基线</span>'
    if item.get("verdict"):
        return '<span class="tag ctrl">无裁定</span>'
    return '<span class="tag ctrl">进行中</span>'


def _exp_flags(item: dict[str, Any]) -> str:
    """实验编号旁的标记：`main_exp`（账本指针）与「采纳最优」（KPI 用的那台）分开写。

    两者政策上可能不是同一台（合并前 `main_exp` 还停在基线），界面上必须一眼看出差别，
    否则就会出现"表格说 exp0 最优、KPI 说 exp12 最优"这种自相矛盾。
    """
    champion = bool(item.get("champion"))
    best_adopted = bool(item.get("best_adopted"))
    if champion and best_adopted:
        return badge("最优（main_exp）", "acc")
    if champion:
        return badge("main_exp", "dim")
    if best_adopted:
        return badge("采纳最优", "acc")
    return ""


def _iter_chart(ctx: Any) -> str:
    series = ctx.series
    if not series["labels"]:
        return '<p class="muted small">还没有实验的最终测试记录，等第一台实验跑完就有曲线了。</p>'
    colors = {
        "best": "#1a8a64",
        "worse": "#d6453d",
        "ctrl": "#a99a97",
        "fail": "#d8cfcb",
        "same": "#276f9f",
        "base": "#a8740f",
    }
    notes = []
    for item in ctx.experiments:
        notes.append(f'判定 {item["decision"] or item["verdict"] or "—"}')
    return '<div class="chartbox">' + charts.bar_line(
        series["qps"],
        labels=series["labels"],
        colors=[colors.get(kind, "#7c8da6") for kind in series["kinds"]],
        line=series["envelope"],
        unit="qps/卡",
        notes=notes,
        line_label="历史最优包络",
    ) + "</div>"


def _latency_chart(ctx: Any, key: str) -> str:
    """一条指标的折线。TTFT 一张、TPOT 一张——双轴图两个量纲要脑内换算，看着累。"""
    series = ctx.series
    if not series["labels"]:
        return '<p class="muted small">还没有指标数据。</p>'
    spec = {
        "ttft": ("TTFT P50", "#276f9f"),
        "tpot": ("TPOT P50", "#a8740f"),
    }
    name, color = spec.get(key, (key, "#276f9f"))
    return '<div class="chartbox">' + charts.line_chart(
        series[key],
        labels=series["labels"],
        unit="ms",
        color=color,
        name=name,
        width=560,
    ) + "</div>"


def _phase_card(ctx: Any) -> str:
    items = [item for item in ctx.track if not item["terminal"] and not item.get("skipped") and not item.get("branch")]
    phases_html = "".join(
        f'<a class="phase {esc(item["klass"])}{" here" if item["current"] else ""}" '
        f'href="{esc(ctx.url("state"))}#stage-{esc(item["name"])}" title="{esc(item["name"])}'
        f'{" · 依据 " + esc(item["evidence"]) if item["evidence"] else " · 没走过"}">'
        f'<span class="t">{esc(item["label"])}</span>'
        f'<span class="s">{"当前" if item["current"] else ("走过" if item["visited"] else "未到")}</span></a>'
        for item in items
    )
    waiting = ctx.waiting
    return (
        f'<div class="phases">{phases_html}</div>'
        f'<p class="small muted">在途等待 {esc(waiting["pending"])} 条（阻塞收场 {esc(waiting["gating"])}，'
        f'已过期 {esc(waiting["overdue"])}）· 实验 {len(ctx.experiments)} 台 · '
        f'账本 {ctx.state_size["bytes"] // 1024} KiB</p>'
    )


def frag_summary(ctx: Any) -> str:
    if ctx.state is None:
        return ""
    cards = []
    for card in ctx.metric_cards:
        if card["key"] == "target":
            delta_html = '<span class="delta up">契约</span>' if card["value"] != "—" else ""
            foot = f'<span>{esc(card["baseline"])}</span>{delta_html}'
            source_html = ""
        else:
            delta = card["delta"]
            if delta is None:
                delta_html = '<span class="delta up">—</span>'
            else:
                delta_html = f'<span class="delta {"up" if card["delta_good"] else "dn"}">{esc(delta)}</span>'
            foot = (
                f'<span>基线 {esc(card["baseline"])}'
                f'{"（c=" + esc(card["baseline_concurrency"]) + "）" if card["baseline_concurrency"] is not None else ""}'
                f'</span>{delta_html}'
            )
            conc = f' · c={esc(card["concurrency"])}' if card["concurrency"] is not None else ""
            source_html = (
                f'<div class="note">当前 {esc(card["current_exp"] or "—")}{conc}'
                f' · {esc(card["source"])}</div>'
            )
        cards.append(
            f'<div class="kpi"><div class="k">{esc(card["label"])}</div>'
            f'<div class="v">{esc(card["value"])}<span class="u">{esc(card["unit"])}</span></div>'
            f'<div class="s">{foot}</div>{source_html}</div>'
        )
    waiting = ctx.waiting
    cards.append(
        f'<div class="kpi"><div class="k">实验 / 轮次</div><div class="v">{len(ctx.experiments)}'
        f'<span class="u">台</span></div><div class="s"><span>轮次 {esc(ctx.head.get("round"))}</span>'
        f'<span class="delta up">{esc(sum(1 for item in ctx.experiments if item["decision"] == "ADOPT"))} 采纳</span></div></div>'
    )
    cards.append(
        f'<div class="kpi"><div class="k">在途等待 / 事故</div>'
        f'<div class="v">{esc(waiting["pending"])}<span class="u">条</span></div>'
        f'<div class="s"><span>未处理事故 {esc(ctx.unacked_incidents)}</span>'
        f'<span class="delta {"dn" if ctx.unacked_incidents else "up"}">'
        f'{"要看" if ctx.unacked_incidents else "干净"}</span></div></div>'
    )
    return f'<div class="kpis">{"".join(cards)}</div>'


def _shown_waits(ctx: Any) -> list[dict[str, Any]]:
    """要画出来的等待：在途的全部画，已结束的只画最近这些（`?all=1` 看全量）。

    真实 run 的等待簿会攒到上千条（每发一条请求就一条登记），一页全画会把浏览器拖死。
    """
    rows = ctx.waits
    pending = [item for item in rows if item["pending"]]
    finished = [item for item in rows if not item["pending"]]
    if getattr(ctx, "show_all_waits", False):
        return pending + finished
    return pending + finished[-FINISHED_WAITS_SHOWN:]


def frag_waits(ctx: Any, *, compact: bool = False) -> str:
    """等待簿片段：SSE 推送时替换「现在在等 + 登记簿」这一整块（和页面上的那块同源）。

    `compact` 只为兼容老调用方保留——两种情况都画同一块。
    """
    if ctx.state is None:
        return ""
    waiting = ctx.waiting
    finished_total = waiting["total"] - waiting["pending"]
    return _pending_block(ctx) + "<h2>登记簿</h2>" + _register_table(ctx, _shown_waits(ctx), finished_total)


def frag_incidents(ctx: Any, *, compact: bool = False) -> str:
    if ctx.state is None:
        return ""
    groups = ctx.groups
    unacked_total = sum(group["unacked"] for group in groups)
    repairs = view.repair_rows(getattr(ctx, "repairs", []) or [])
    head = (
        f'<div class="muted small" style="margin-bottom:8px">未确认 {unacked_total} 条 · '
        f'全量 {sum(group["total"] for group in groups)} 条'
        "（磁盘上的 `incidents.jsonl` 是全量，账本只留最近 200 条）"
        + (f' · 已记 {len(repairs)} 条修复（见下方「本 run 的修复记录」）' if repairs else "")
        + "</div>"
    )
    if not compact:
        head += _streaks_block(ctx)
    blocks = []
    for group in groups:
        rows = group["rows"] if not compact else [row for row in group["rows"] if not row["acked"]][:3]
        if not rows:
            continue
        rendered = []
        for row in rows:
            where = " / ".join(str(item) for item in (row["exp_id"], row["stage"], row["step"]) if item)
            rendered.append(
                [
                    badge(SEVERITY_LABEL.get(row["severity"], row["severity"]), SEVERITY_CLASS.get(row["severity"], "dim")),
                    f'<span class="who">{esc(row["source"])}</span><div class="note">{esc(row["action"])}</div>',
                    f'{esc(row["error"])}<div class="note">{esc(row["error_type"])}</div>',
                    f'<span class="small">{esc(row["impact"])}</span>',
                    f'<span class="small">{esc(row["next"])}</span>',
                    f'<span class="small muted">{esc(where or "—")}</span>',
                    f'<span class="small muted">{esc(row["at_text"])}</span>',
                    badge("已确认", "ok") if row["acked"] else badge("未处理", "bad"),
                ]
            )
        blocks.append(
            f'<h2 class="plain">{esc(SEVERITY_LABEL.get(group["severity"], group["severity"]))}（{group["unacked"]} 未处理 / {group["total"]}）</h2>'
            + table(["级别", "来源", "什么事", "影响", "下一步", "关联", "时间", "状态"], rendered, cls="incident")
        )
    if not blocks:
        return head + callout("没有事故", '<p class="small">账本与 worker 都没有记下任何异常。</p>', "good")
    if compact:
        blocks.append(f'<p class="small muted"><a href="{esc(ctx.url("incidents"))}">事故全表</a>（三档分组 + 连续失败计数）</p>')
    return head + "".join(blocks)


def _streaks_block(ctx: Any) -> str:
    streaks = ctx.streaks
    if not streaks:
        return ""
    rows = [[esc(source), f'<span class="num small">{count}</span>'] for source, count in streaks.items()]
    return details(
        "连续失败计数（同一来源连续失败到阈值会升级）",
        table(["来源", "连续失败"], rows, num_cols=(1,)),
        key="streaks",
    )


def frag_experiments(ctx: Any) -> str:
    """一行一台实验的表格。**点一行，详情在下方的单块详情里展开**（`?exp=<id>`），
    不再给每台实验各挂一个折叠卡——那样一页 16 个折叠块，找东西比看表还慢。"""
    if ctx.state is None:
        return ""
    rows = ctx.experiments
    if not rows:
        return '<p class="muted">还没有实验（基线实验在 BASELINE 阶段由 workflow 分配 exp0）。</p>'
    selected = ctx.exp_selected
    selected_id = selected["exp_id"] if selected else ""
    rendered = []
    for item in rows:
        href = esc(ctx.exp_link(item["exp_id"]))
        title = esc(item["title"] or "—")
        rendered.append(
            [
                f'<a href="{href}" class="purpose">{esc(item["exp_id"])}</a>{_exp_flags(item)}',
                f'<span class="num">{esc(item["round"])}</span>',
                badge(item["kind"] or "—", "dim"),
                f'<a href="{href}">{title}</a>',
                f'<span class="num">{esc(item["card_count"] if item["card_count"] is not None else "—")}</span>',
                f'<span class="num">{_fmt_num(item["best_qps"], 4)}</span>',
                f'<span class="num">{_fmt_num(item["best_ttft"], 0)}</span>',
                f'<span class="num">{_fmt_num(item["best_tpot"], 1)}</span>',
                f'<span class="num">{esc(item["best_concurrency"] if item["best_concurrency"] is not None else "—")}</span>',
                _tag_for(item),
                esc(item["baseline_exp_id"] or "—"),
            ]
        )
    head = "".join(f"<th>{esc(item)}</th>" for item in ("实验", "轮", "类型", "标题", "卡", "QPS/卡"))
    mark = {"qps": 5, "ttft": 6, "tpot": 7, "c": 8}

    numeric = set(mark.values())
    headers = ["实验", "轮", "类型", "标题", "卡", "QPS/卡", "TTFT ms", "TPOT ms", "c", "判定", "对比基线"]
    th = "".join(
        f'<th class="num">{esc(item)}</th>' if index in numeric else f"<th>{esc(item)}</th>"
        for index, item in enumerate(headers)
    )
    body_html = []
    for item, cells in zip(rows, rendered):
        klass = ' class="selected"' if item["exp_id"] == selected_id else ""
        data = f' data-href="{esc(ctx.exp_link(item["exp_id"]))}"'
        body_html.append(f"<tr{klass}{data}>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
    return (
        f'<div class="tbl"><table class="experiments"><thead><tr>{th}</tr></thead>'
        f'<tbody>{"".join(body_html)}</tbody></table></div>'
        '<p class="small muted">点任意一行，详情在下面展开（也可以直接点实验号或标题）。</p>'
    )


def _fmt_num(value: Any, digits: int) -> str:
    return f"{float(value):.{digits}f}" if isinstance(value, (int, float)) else "—"


def _concurrencies_text(value: Any) -> str:
    if isinstance(value, list) and value:
        return " / ".join(str(item) for item in value)
    return str(value) if value not in (None, "") else "—"


def _experiment_detail(ctx: Any) -> str:
    """选中实验的详情（一页只有这一块）：账本字段 + 实验卡 + 目录清单 + 相关文档链接。"""
    row = ctx.exp_selected
    if row is None:
        return ""
    card = ctx.exp_card(row)
    flags = _exp_flags(row)
    left = kv(
        [
            ("标题", esc(row["title"] or "—")),
            ("状态", f'{esc(row["step_label"])} · {esc(row["status"] or "—")}'),
            ("轮次 / 类型", f'{esc(row["round"])} · {esc(row["kind"] or "—")}'),
            ("实验目录", path_cell(row["exp_dir"])),
            ("endpoint", mono(row["endpoint"])),
            ("分卡", f'{esc(row["alloc_id"] or "—")} · {esc(row["card_count"] if row["card_count"] is not None else "—")} 张'),
            ("并发点", esc(_concurrencies_text(row["concurrencies"]))),
            ("prof", esc(" / ".join(row["profiles"]) or "—")),
            ("对比基线", esc(row["baseline_exp_id"] or "—")),
            ("阈值 qps/卡", esc(row["threshold_qps_per_card"] if row["threshold_qps_per_card"] is not None else "—")),
            ("compare 理由", esc("；".join(str(reason) for reason in row["compare_reasons"]) or "—")),
            ("引用经验", esc(" / ".join(row["cited"]) or "—")),
            ("踩坑 tag", esc(" / ".join(row["failure_tags"]) or "—")),
            ("final_status", esc(row["final_status"] or "—")),
            ("error", esc(row["error"] or "—")),
            ("abort_reason", esc(row["abort_reason"] or "—")),
        ]
    )
    metric = (
        '<div class="kpis" style="margin:0 0 12px">'
        f'<div class="kpi"><div class="k">QPS/卡（最好并发点）</div><div class="v">{_fmt_num(row["best_qps"], 4)}'
        f'<span class="u">c={esc(row["best_concurrency"] if row["best_concurrency"] is not None else "—")}</span></div></div>'
        f'<div class="kpi"><div class="k">TTFT P50</div><div class="v">{_fmt_num(row["best_ttft"], 1)}<span class="u">ms</span></div></div>'
        f'<div class="kpi"><div class="k">TPOT P50</div><div class="v">{_fmt_num(row["best_tpot"], 2)}<span class="u">ms</span></div></div>'
        f'<div class="kpi"><div class="k">判定</div><div class="v" style="font-size:15px">'
        f'{_tag_for(row)}</div><div class="s"><span>verdict {esc(row["verdict"] or "—")} · decision {esc(row["decision"] or "—")}</span></div></div>'
        "</div>"
    )
    return (
        '<div class="card" id="exp-detail"><div class="card-head">'
        f'<div class="card-title"><span class="dot"></span>详情 · {esc(row["exp_id"])} {flags}</div>'
        '<div class="card-sub">账本字段原样转述；指标归 eval / compare</div></div>'
        f'<div class="card-body">{metric}<div class="two"><div>{left}</div><div>{_experiment_card_block(ctx, card)}</div></div>'
        f"{_experiment_docs_block(ctx, row)}</div></div>"
    )


def _prediction_text(prediction: dict[str, Any]) -> str:
    """把 prediction（metric / direction / low..high）拼成一句人读的话。"""
    metric = prediction.get("metric") or ""
    if not metric:
        return "—"
    low, high = prediction.get("low"), prediction.get("high")
    span = f"{low}~{high}%" if low is not None and high is not None else "—"
    arrow = "↑" if prediction.get("direction") == "up" else ("↓" if prediction.get("direction") == "down" else "")
    return f"{metric} {arrow} {span}".strip()


def _experiment_card_block(ctx: Any, card: dict[str, Any]) -> str:
    """实验卡：结构化字段（账本里 SE 出的卡）+ 卡原文（md 渲染，可折叠）。"""
    if not card.get("title") and not card.get("original"):
        return '<p class="muted small">这台实验没有实验卡（基线或 SE 未给卡）。</p>'
    accuracy = card.get("may_affect_accuracy")
    prediction = card.get("prediction") if isinstance(card.get("prediction"), dict) else {}
    equivalence = card.get("equivalence") if isinstance(card.get("equivalence"), dict) else {}
    pairs = [
        ("卡标题", esc(card.get("title") or "—")),
        ("诊断", esc(card.get("diagnosis_id") or "—")),
        ("改动面", esc(f'{card.get("surface") or "—"} · {card.get("scope") or "—"}')),
        ("预测", esc(_prediction_text(prediction))),
        ("等价性", esc(f'{equivalence.get("level") or "—"} · {equivalence.get("evidence") or "—"}')),
        ("预期收益", esc(card.get("expected_gain") or "—")),
        ("影响精度", "是" if accuracy else ("否" if accuracy is not None else "—")),
        ("卡数", esc(card.get("cards") if card.get("cards") is not None else "—")),
        ("基线 / 分支", esc(f'{card.get("baseline_exp_id") or "—"} · 从 {card.get("branch_from") or "—"} 拉分支')),
        ("先做判别", "是" if card.get("probe_first") else "否"),
    ]
    body = [kv(pairs)]
    if card.get("mechanism"):
        body.append(f'<p class="small muted">机制：{esc(card["mechanism"])}</p>')
    if card.get("fallback"):
        body.append(f'<p class="small muted">回滚：{esc(card["fallback"])}</p>')
    if card.get("rationale"):
        body.append(f'<p class="small muted">依据（原样）：</p><blockquote><p class="small">{esc(card["rationale"])}</p></blockquote>')
    original = card.get("original")
    if original:
        body.append(
            details(
                "实验卡原文（markdown 渲染）",
                f'<p class="small muted">{esc(original["rel"])} · <a href="{esc(original["url"])}" target="_blank" rel="noopener">原文</a></p>'
                f'<div class="doc">{original["html"]}</div>',
                key=f"card:{original['rel']}",
                open_=True,
            )
        )
    elif card.get("card_file"):
        body.append(f'<p class="small muted">卡原文：<code>{esc(card["card_file"])}</code>（不在文档白名单里，只给路径）</p>')
    return f'<h2 class="plain">实验卡</h2>{"".join(body)}'


def _experiment_docs_block(ctx: Any, row: dict[str, Any]) -> str:
    """这台实验的产物目录（一层）+ 相关文档（ANALYSIS.md / RCA.md / RESULT.md，只要在文档白名单里）。"""
    entries = ctx.exp_entries(row)
    names = "、".join(
        f'{esc(item["name"])}{"/" if item["dir"] else ""}' for item in entries
    ) or "（目录不存在或为空）"
    links = []
    exp_dir_name = str(row.get("exp_dir") or "").replace("\\", "/").rstrip("/").split("/")[-1]
    for doc in ctx.reports:
        if doc["kind"] in ("theory", "rca", "result") and exp_dir_name and doc["rel"].startswith(f"{exp_dir_name}/"):
            links.append(f'<a href="{esc(ctx.doc_link(doc))}">{esc(doc["kind_label"])}</a>')
    link_html = " · ".join(links) if links else '<span class="muted">还没有 ANALYSIS.md / RCA.md / RESULT.md</span>'
    return (
        '<h2 class="plain" style="margin-top:14px">产物与文档</h2>'
        f'<p class="small">目录：<code>{esc(row["exp_dir"] or "—")}</code></p>'
        f'<p class="small muted">里面有什么：{names}</p>'
        f'<p class="small">文档：{link_html}</p>'
    )


def frag_experiment_detail(ctx: Any) -> str:
    """实验页下方的详情块（SSE 里跟着 `experiments` 一起刷）。"""
    return _experiment_detail(ctx)


def _artifacts_block(ctx: Any) -> str:
    rows = [[esc(item["label"]), path_cell(item["path"]), badge("存在", "ok") if item["exists"] else badge("不存在", "dim"),
             esc("、".join(entry["name"] for entry in item["entries"]) or "—")] for item in ctx.artifacts]
    heavy = ctx.state_size["entries"]
    heavy_text = "；".join(f'{entry["key"]} {entry["count"]} 条 / {entry["bytes"] // 1024} KiB' for entry in heavy) or "没有"
    return (
        table(["对象", "路径", "状态", "目录里有什么（前 12 项）"], rows)
        + f'<p class="small muted">账本大块：{esc(heavy_text)}。它们会随每次唤醒增长，'
        f'所以页面只报数不展开；要看原文走 <a href="{esc(ctx.url("raw"))}">/raw/state</a>。</p>'
    )


# ----------------------------------------------------------------------
# 实验页
# ----------------------------------------------------------------------


def experiments_page(ctx: Any) -> str:
    if ctx.state is None:
        return _state_error_page(ctx)
    body = [
        f'<div id="frag-experiments" data-frag="experiments">{frag_experiments(ctx)}</div>',
        f'<div id="frag-experiment-detail" data-frag="experiment-detail">{_experiment_detail(ctx)}</div>',
        callout(
            "这些数字从哪来",
            "<p class=\"small\">`verdict` / `decision` 是 <code>compare</code> 模块给的，"
            "`final_record` 是 <code>eval</code> 的最终测试记录，观察台一律照抄、不重算。"
            "指标本身在 <code>&lt;exp_dir&gt;/aiperf/</code> 与最终测试记录里，本页只给路径。</p>"
            "<p class=\"small muted\">一台实验的工作目录、分支、worktree 由 <code>exp.prepare_experiment</code> 交回；"
            "prof 的三个目录由 <code>eval.prof</code> 交回。缺就是缺，不补默认值。</p>",
            "why",
        ),
    ]
    return _page(
        ctx,
        title="实验",
        active="experiments",
        body="".join(body),
        subtitle=f"{len(ctx.experiments)} 台实验 · 在跑 {len([item for item in ctx.experiments if item['status'] not in ('succeeded', 'failed', 'cancelled')])} 台",
    )


# ----------------------------------------------------------------------
# 经验与人评
# ----------------------------------------------------------------------


def experiences_page(ctx: Any) -> str:
    summary = ctx.experience_summary
    body = [
        callout(
            "这些经验是谁的数据",
            "<p class=\"small\">条目本身是 <code>experience</code> 模块写的"
            f"（<code>{esc(ctx.workspace.experiences_root())}\\&lt;kind&gt;\\&lt;id&gt;.md</code> 的 front matter + 正文），"
            "评审包是 <code>experiences/.reviews/&lt;review_id&gt;.json</code>，引用与检索是 "
            "<code>experiences/.events/*.jsonl</code>。<b>当初只读渲染</b>：状态、提升资格、约定口径一律以 "
            "<code>experience</code> 模块为准。</p>"
            "<p class=\"small\">开了 <code>--enable-control</code> 之后，这一页多了三个裁决按钮——"
            "它们只做一件事：把 <code>COMMAND experience.review</code> 投到 <code>workflow</code> 邮箱，"
            "然后由 workflow 与 experience 模块去改状态。页面自己仍然不写任何文件。</p>",
            "why",
        ),
        _decision_banner(ctx),
        f'<div class="kpis">'
        f'<div class="kpi"><div class="k">条目总数</div><div class="v">{summary["total"]}</div>'
        f'<div class="s">执行 {summary["by_kind"].get("execution", 0)} · 调优 {summary["by_kind"].get("optimization", 0)}'
        f' · 流程 {summary["process"]}</div></div>'
        f'<div class="kpi"><div class="k">未评 / 超时</div><div class="v">{summary["unreviewed"]}</div>'
        f'<div class="s">超时 = 项目内可用、永不再提升（写死）</div></div>'
        f'<div class="kpi"><div class="k">已提升共享库</div><div class="v">{summary["promoted"]}</div>'
        f'<div class="s">只收 accepted · 共享库 {esc(ctx.shared_library_root or "未配置")}</div></div>'
        f'<div class="kpi"><div class="k">引用 / 检索</div><div class="v">{summary["citations"]} / {summary["retrievals"]}</div>'
        f'<div class="s">检索命中 {summary["retrieval_hits"]} 条 · 有引用的条目 {summary["with_citations"]} 个</div></div>'
        f'<div class="kpi"><div class="k">字段不全</div><div class="v">{summary["incomplete"]}</div>'
        f'<div class="s">标了 incomplete 的条目（缺字段不编造）</div></div>'
        "</div>",
        _status_line(summary),
        "<h2>人评窗口</h2>",
        _reviews_block(ctx),
        "<h2>经验条目</h2>",
        f'<div id="frag-experience" data-frag="experience">{frag_experience(ctx)}</div>',
        "<h2>引用与检索</h2>",
        _events_block(ctx),
    ]
    return _page(
        ctx,
        title="经验与人评",
        active="experience",
        body="".join(body),
        subtitle=f"{summary['total']} 条项目经验 · 人评窗口 {len(ctx.reviews)} 个（账本 {len(ctx.review_windows)} 个）",
    )


def _status_line(summary: dict[str, Any]) -> str:
    """条目状态分布：一个状态一枚徽标 + 条数（状态定义在 DESIGN §20.5，这里只点票数）。"""
    parts = []
    for status, count in sorted(summary["by_status"].items(), key=lambda item: -item[1]):
        label = view.EXPERIENCE_STATUS_LABEL.get(status, status or "—")
        kind = view.EXPERIENCE_STATUS_KIND.get(status, "dim")
        parts.append(f'{badge(label, kind)}<span class="small muted">×{count}</span>')
    if not parts:
        return ""
    return f'<p class="small">状态分布：{" ".join(parts)}</p>'


def _decision_controls(ctx: Any, entry_ids: list[str], review_id: str = "") -> str:
    """三个裁决按钮（通过 / 跳过 / 不通过）。控制面没开就只显示一条说明，不渲染按钮。"""
    if not getattr(ctx, "control_enabled", False):
        return '<span class="muted small">只读（--enable-control 才能裁决）</span>'
    if not entry_ids:
        return '<span class="muted small">没有可裁决的条目</span>'
    ids = ",".join(str(item) for item in entry_ids)
    return (
        f'<span class="decide" data-ids="{esc(ids)}" data-review="{esc(review_id)}">'
        '<button type="button" class="btn ok" data-decision="accept">通过</button>'
        '<button type="button" class="btn dim" data-decision="skip">跳过</button>'
        '<button type="button" class="btn bad" data-decision="reject">不通过</button>'
        "</span>"
    )


def _decision_banner(ctx: Any) -> str:
    """把三种裁决的实际后果说清楚——这是整页唯一会"改东西"的地方，得让人一眼看懂。"""
    if not getattr(ctx, "control_enabled", False):
        return callout(
            "只读模式",
            "<p class=\"small\">现在只能看。要在这里裁决，用 "
            "<code>python -m rsi.flow.ui --workdir … --enable-control</code> 起服务；"
            "裁决会以 <code>COMMAND experience.review</code> 投到 <code>workflow</code> 邮箱，"
            "和主 Agent / CLI 走完全同一条路径。</p>",
            "warn",
        )
    return callout(
        "裁决的三种后果（点下去就发命令，撤不回来）",
        "<table class=\"small\"><thead><tr><th>按钮</th><th>决定了什么</th><th>项目内检索</th><th>hongteng 共享库</th></tr></thead><tbody>"
        "<tr><td><b>通过</b>（<code>accept</code>）</td><td>内容被接受</td>"
        "<td class=\"ok-text\">生效（accepted）</td><td class=\"ok-text\">生效：写一份副本进共享库</td></tr>"
        "<tr><td><b>跳过</b>（<code>skip</code>）</td><td>不表态，按超时那条路走</td>"
        "<td class=\"ok-text\">生效（project_accepted）</td><td class=\"bad-text\">不生效（写死，永不提升）</td></tr>"
        "<tr><td><b>不通过</b>（<code>reject</code>）</td><td>结论被否</td>"
        "<td class=\"bad-text\">不生效（rejected，不再进检索）</td><td class=\"bad-text\">不生效，已提升的会撤回</td></tr>"
        "</tbody></table>"
        "<p class=\"small muted\">命令只投给 <code>workflow</code> 邮箱，状态由它和 <code>experience</code> 模块改；"
        "页面本身不写任何文件。共享库没配置时 <code>accept</code> 只做到项目内生效，并回一条 "
        "<code>library_root_not_configured</code> 的提示（会在事故里看到）。</p>",
    )


def _reviews_block(ctx: Any) -> str:
    rows = ctx.reviews
    if not rows:
        return '<p class="muted">账本里还没有人评窗口，也没有评审包。</p>'
    rendered = []
    for item in rows:
        rendered.append(
            [
                mono(item["review_id"]),
                badge(item["status_label"], item["status_kind"]),
                f'<span class="{"bad-text" if item["overdue"] else "small"}">{esc(item["deadline_text"])}</span>',
                esc(item["trigger_text"]),
                f'<span class="num">{esc(item["entry_count"] if item["entry_count"] is not None else "—")}</span>',
                f'<span class="num">{esc(item["conflicts"] if item["conflicts"] is not None else "—")}</span>',
                f'<span class="num">{esc(item["duplicates"] if item["duplicates"] is not None else "—")}</span>',
                f'<span class="num">{esc(item["retire"] if item["retire"] is not None else "—")}</span>',
                badge("有评审包", "info") if item["has_package"] else badge("只有窗口", "dim"),
                _decision_controls(ctx, item["entry_ids"], item["review_id"]),
            ]
        )
    table_html = table(
        ["review_id", "状态", "期限", "触发", "条目", "冲突", "重复", "待退休", "包", "裁决"],
        rendered,
        cls="reviews",
        num_cols=(4, 5, 6, 7),
    )
    details_html = "".join(
        details(
            f'{item["review_id"]} · {item["status_label"]} · 指标与库',
            kv(
                [
                    ("scope", esc(item["scope"])),
                    ("生成时间", esc(item["generated_at"] or "—")),
                    ("指标", esc(item["metrics_text"] or "—")),
                    ("共享库", esc((item["library"] or {}).get("root") or "—")
                     + (f'（{esc((item["library"] or {}).get("shared_entries"))} 条）' if item["library"] else "")),
                    ("评审包原文", f'<a href="{esc(ctx.review_url(item["review_id"]))}">JSON</a>' if item["has_package"] else "—"),
                ]
            ),
            key=f'review:{item["review_id"]}',
        )
        for item in rows
    )
    note = (
        '<p class="small muted">窗口状态与期限来自账本 <code>state["experience_reviews"]</code>；'
        "条目数/冲突/重复/待退休/指标来自评审包。<b>超时只代表允许进入下一轮，不代表人评通过</b>；"
        "超时后的条目在项目内可检索可复用，但写死永不提升到共享库。</p>"
    )
    return table_html + note + details_html


def frag_experience(ctx: Any) -> str:
    rows = ctx.experiences
    if not rows:
        return (
            '<p class="muted">这个 workspace 还没有经验条目（<code>experiences/&lt;kind&gt;/*.md</code> 为空）。</p>'
            '<p class="small muted">经验由各角色在收尾时 <code>msg</code> 发给 <code>experience</code> 模块落盘；'
            "观察台只读，不会替你创建。</p>"
        )
    blocks = []
    for kind in ("execution", "optimization", "process"):
        items = [item for item in rows if item["kind"] == kind]
        if not items:
            continue
        rendered = []
        for item in items:
            rendered.append(
                [
                    mono(item["id"]),
                    badge(item["status_label"], item["status_kind"]),
                    esc(item["conclusion_short"]),
                    f'<span class="small">{esc(_clip_text(item["applies_when"], 60))}</span>',
                    esc(item["exp_id"] or "—"),
                    f'<span class="num">{item["citations"]}</span>',
                    f'<span class="small muted">{esc(item["created_text"])}</span>',
                    _decision_controls(ctx, [item["id"]], item["review_id"]),
                    _copy_controls(ctx, item),
                ]
            )
        blocks.append(
            f'<h2 class="plain">{esc(view.KIND_LABEL_CN.get(kind, kind))}（{len(items)}）</h2>'
            + table(["experience_id", "状态", "结论（首句）", "适用条件", "来源实验", "引用", "创建", "裁决", "拷贝"],
                    rendered, cls="experience", num_cols=(5,))
        )
        blocks.append("".join(_experience_detail(ctx, item) for item in items))
    return "".join(blocks)


def _clip_text(text: Any, limit: int) -> str:
    raw = " ".join(str(text or "").split())
    return raw if len(raw) <= limit else raw[: limit - 1] + "…"


def _copy_controls(ctx: Any, item: dict[str, Any]) -> str:
    """拷贝：一键把这条经验的可读文本放进剪贴板；旁边留一个纯文本链接（剪贴板被禁也能用）。"""
    return (
        '<span class="decide">'
        f'<button type="button" class="btn" data-copy="copy-{esc(item["id"])}">拷贝</button>'
        f'<a class="btn" href="{esc(ctx.experience_text_url(item["id"]))}" target="_blank" rel="noopener">纯文本</a>'
        "</span>"
    )


def _experience_detail(ctx: Any, item: dict[str, Any]) -> str:
    promotion = f'{item["promotion_status"] or "—"}（{item["promotion_reason"] or "无原因"}）'
    review = item["review_id"] or ("已超时" if item["review_expired"] else "—")
    body = [
        _copy_controls(ctx, item),
        f'<pre class="copytext" id="copy-{esc(item["id"])}" hidden>{esc(view.experience_text(item))}</pre>',
        kv(
            [
                ("结论", esc(item["conclusion"] or "—")),
                ("原因", esc(item["reason"] or "—")),
                ("证据", esc(item["evidence"] or "—")),
                ("适用", esc(item["applies_when"] or "—")),
                ("不适用", esc(item["not_applies_when"] or "—")),
                ("标签", esc(" / ".join(item["tags"]) or "—")),
                ("来源", esc(item["source"] or "—")),
                ("责任人", esc(item["owner"] or "—")),
                ("项目内可见", "是" if item["project_visible"] else "否"),
                ("共享状态", esc(item["shared_status"] or "—")),
                ("提升", esc(promotion)),
                ("人评", esc(review)),
                ("引用", esc(f'{item["citations"]} 次' + (f'（{", ".join(item["cited_by_exps"])}）' if item["cited_by_exps"] else ""))),
                ("缺字段", esc("、".join(item["incomplete"]) or "—")),
                ("文件", path_cell(item["path"])),
            ]
        )
    ]
    if item["body"].strip():
        body.append(details("正文（原样，不渲染 HTML）", pre(item["body"], limit=8000), key=f"body:{item['id']}"))
    return details(f'{item["id"]} · {item["conclusion_short"]}', "".join(body), key=f"expdoc:{item['id']}")


def _events_block(ctx: Any) -> str:
    citations = ctx.citation_rows
    retrievals = ctx.retrieval_rows
    if not citations and not retrievals:
        return '<p class="muted">还没有引用或检索记录（<code>experiences/.events/</code> 为空）。</p>'
    cite_rows = [
        [
            f'<span class="small muted">{esc(item["at_text"])}</span>',
            esc(item["exp_id"] or item["run_id"] or "—"),
            esc(item["role"] or item["actor"] or "—"),
            badge("已声明", "ok") if item["declared"] else badge("未声明", "dim"),
            esc(item["decision"] or "—"),
            esc(" / ".join(item["ids"]) or "—"),
        ]
        for item in citations
    ]
    retrieval_rows = [
        [
            f'<span class="small muted">{esc(item["at_text"])}</span>',
            esc(item["actor"] or "—"),
            esc(item["kind"] or "—"),
            esc(str(len(item["hit_ids"])) if item["hit_ids"] else "0"),
            esc(" / ".join(item["hit_ids"]) or "—"),
        ]
        for item in retrievals
    ]
    return (
        '<div class="two">'
        f'<section class="panel"><h2 class="plain">引用（citations，最近 {len(citations)} 条）</h2>'
        + (table(["时间", "实验", "角色", "声明", "判定", "经验"], cite_rows, cls="citations") if cite_rows else '<p class="muted">没有</p>')
        + '<p class="small muted">「声明」= 回执里带了 <code>cited_experiences</code>；未声明的实验不计入任何指标（不猜、不按时间邻近归因）。</p>'
        "</section>"
        f'<section class="panel"><h2 class="plain">检索（retrievals，最近 {len(retrievals)} 条）</h2>'
        + (table(["时间", "谁", "kind", "命中数", "命中条目"], retrieval_rows, cls="retrievals", num_cols=(3,)) if retrieval_rows else '<p class="muted">没有</p>')
        + '<p class="small muted">检索命中 ≠ 引用：命中率是「命中条目的检索次数 ÷ 检索总次数」，对被用上与否不作推断。</p>'
        "</section>"
        "</div>"
    )


# ----------------------------------------------------------------------
# 立项契约（把约定全部摊开）
# ----------------------------------------------------------------------

CONTRACT_SECTIONS = (
    ("project", "项目"),
    ("scenario", "场景与口径"),
    ("constraints", "延迟约束"),
    ("target", "目标"),
    ("optimization", "优化边界"),
    ("accuracy", "精度"),
    ("environment", "环境与机器"),
    ("engine", "引擎"),
    ("evaluation", "评估口径"),
    ("execution", "运行控制"),
    ("review", "人评窗口"),
    ("extra", "其他约定"),
)
CONTRACT_LABELS = dict(CONTRACT_SECTIONS)
# notes 里这些方括号标记是"这条约定是怎么来的"，单独摊成一张表
NOTE_TAGS = ("人确认", "探测·前序已校验", "探测", "沿用")
_NOTE_PATTERN = re.compile(
    r"\[(" + "|".join(re.escape(tag) for tag in NOTE_TAGS) + r")\](.*?)(?=\[(?:"
    + "|".join(re.escape(tag) for tag in NOTE_TAGS)
    + r")\]|$)",
    re.S,
)


def contract_page(ctx: Any) -> str:
    contract = ctx.contract
    if not contract:
        body = callout(
            "账本里没有冻结的契约",
            "<p class=\"small\">这个 run 的 <code>state[\"contract\"]</code> 还是空的——契约要在 "
            "<code>ALIGN_CONTRACT</code> 阶段由 SE 对齐、workflow 固化成 <code>contract.yaml</code> 之后才有。</p>",
            "warn",
        )
        return _page(ctx, title="立项契约", active="contract", body=body, subtitle="契约还没冻结")

    raw = ctx.contract_text
    notes = str(contract.get("notes") or "")
    path = (ctx.state or {}).get("contract_path")
    body = [
        callout(
            "这份契约是什么",
            "<p class=\"small\">立项时与人确认过的全部约定都冻结在这里（<code>contract.yaml</code>），"
            "run 全程按它走：场景口径、约束与目标、有效判定、优化与精度边界都从这里读。"
            "<b>观察台只显示、不改</b>——要改契约就得重开 run（可比性指纹会变）。</p>"
            f'<p class="small muted">文件：<code>{esc(path or "—")}</code>'
            f' · schema v{esc(contract.get("schema_version") or "?")}'
            + (f' · <a href="{esc(ctx.contract_url())}" target="_blank" rel="noopener">原文</a>' if raw else "")
            + "</p>",
            "why",
        ),
        '<div class="grid">',
        _contract_notes_block(notes),
    ]
    for key, label in CONTRACT_SECTIONS:
        if key not in contract:
            continue
        wide = _contract_is_wide(contract[key])
        body.append(
            f'<div class="card {"col-12" if wide else "col-6"}" id="sec-{esc(key)}">'
            f'<div class="card-head"><div class="card-title"><span class="dot"></span>{esc(label)}</div>'
            f'<div class="card-sub">{esc(key)}</div></div>'
            f'<div class="card-body" style="padding:0">{_contract_value_table(contract[key])}</div></div>'
        )
    unknown = [key for key in contract if key not in CONTRACT_LABELS and key != "notes"]
    if unknown:
        body.append(
            '<div class="card col-12"><div class="card-head"><div class="card-title"><span class="dot"></span>'
            f'未分类字段</div><div class="card-sub">{esc("、".join(unknown))}</div></div>'
            f'<div class="card-body" style="padding:0">{_contract_value_table({k: contract[k] for k in unknown})}</div></div>'
        )
    body.append("</div>")
    if raw:
        body.append(panel(details("contract.yaml 原文", pre(raw, limit=20000), key="contract:raw"), title=""))
    return _page(
        ctx,
        title="立项契约",
        active="contract",
        body="".join(body),
        subtitle="冻结的约定：场景口径、约束、目标、优化与精度边界、环境与引擎、评估与运行控制——一条不漏列出来",
    )


def _contract_is_wide(value: Any) -> bool:
    """长字符串（启动命令）或"一组机器"这种结构占整行；其余两列排。"""
    if isinstance(value, str):
        return len(value) > 160
    if isinstance(value, list):
        return bool(value) and isinstance(value[0], dict)
    if isinstance(value, dict):
        return any(isinstance(item, (list, dict)) and item for item in value.values())
    return False


def _contract_value_table(value: Any) -> str:
    return table(["约定项", "值"], _contract_rows(value))


def _contract_rows(value: Any, prefix: str = "") -> list[list[str]]:
    """把一段契约摊成 (键, 值) 行：字典递归成 `a.b`；列表用顿号或"每台一行"。"""
    rows: list[list[str]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            rows.extend(_contract_rows(item, f"{prefix}{key}."))
        if not value:
            rows.append([mono(prefix.rstrip(".") or "值"), esc("（空）")])
        return rows
    if isinstance(value, list):
        if value and all(isinstance(entry, dict) for entry in value):
            for index, entry in enumerate(value, 1):
                pairs = "、".join(f"{key}={_contract_scalar(val)}" for key, val in entry.items())
                rows.append([mono(f"{prefix.rstrip('.')}[{index}]"), esc(pairs)])
            return rows
        text = "、".join(_contract_scalar(item) for item in value)
        rows.append([mono(prefix.rstrip(".") or "值"), esc(text or "（空）")])
        return rows
    text = _contract_scalar(value)
    long = len(text) > 90 or "\n" in text
    rows.append([mono(prefix.rstrip(".") or "值"), pre(text) if long else esc(text)])
    return rows


def _contract_scalar(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        return "{" + "、".join(f"{key}={_contract_scalar(val)}" for key, val in value.items()) + "}" if value else "（空）"
    return str(value) if str(value) else "（空）"


def _contract_notes_block(notes: str) -> str:
    """`notes` 是立项说明，里面用 `[人确认]` / `[探测]` / `[沿用]` 标了每条约定的来历。"""
    if not notes.strip():
        return ""
    items = [
        {"tag": match.group(1), "text": " ".join(match.group(2).split())}
        for match in _NOTE_PATTERN.finditer(notes)
    ]
    rendered = []
    for item in items:
        kind = {"人确认": "warn", "探测": "info", "探测·前序已校验": "info", "沿用": "dim"}.get(item["tag"], "dim")
        rendered.append([badge(item["tag"], kind), esc(item["text"])])
    table_html = table(["来历", "约定 / 说明"], rendered) if rendered else ""
    rest = _NOTE_PATTERN.sub("", notes).strip()
    extra = f'<blockquote><p class="small">{esc(rest)}</p></blockquote>' if len(rest) > 40 else ""
    return (
        '<div class="card col-12"><div class="card-head"><div class="card-title">'
        '<span class="dot" style="background:var(--warn)"></span>立项备注（每条约定是怎么来的）</div>'
        f'<div class="card-sub">{len(items)} 条带标记 · {len(notes)} 字</div></div>'
        f'<div class="card-body" style="padding:0">{table_html}{extra}</div></div>'
    )


# ----------------------------------------------------------------------
# 分析报告（SE 复盘 / 实验卡 / RESULT.md）
# ----------------------------------------------------------------------


def reports_page(ctx: Any) -> str:
    if ctx.state is None:
        return _state_error_page(ctx)
    docs = ctx.reports
    if not docs:
        body = callout(
            "还没有文档",
            "<p class=\"small\">这个 workspace 里没找到 <code>cycles/round_*/analysis_report.md</code>、"
            "<code>cycles/round_*/cards/*.md</code> 或 <code>exp*/RESULT.md</code>。</p>"
            "<p class=\"small muted\">SE 每轮的复盘报告由 <code>se.review_round</code> 写到 <code>cycles/round_N/</code>；"
            "观察台只读渲染，不生成文档。</p>",
            "warn",
        )
        return _page(ctx, title="分析报告", active="reports", body=body, subtitle="SE 的分析与卡片，原样呈现")

    selected = ctx.report_doc
    body = [
        _baseline_docs_note(ctx, docs),
        '<div class="grid">',
        f'<div class="card col-4"><div class="card-head"><div class="card-title"><span class="dot"></span>文档清单</div>'
        f'<div class="card-sub">{len(docs)} 份</div></div><div class="card-body" style="padding:8px">'
        f"{_doc_list(ctx, docs, selected)}</div></div>",
        f'<div class="card col-8">{_doc_view(ctx, selected)}</div>',
        "</div>",
    ]
    return _page(
        ctx,
        title="分析报告",
        active="reports",
        body="".join(body),
        subtitle="SE 每轮的分析/复盘报告、prof 摘要、它出的实验卡、实验收尾的 RESULT.md——都原样渲染，不改一个字",
    )


def _baseline_docs_note(ctx: Any, docs: list[dict[str, Any]]) -> str:
    """基线那本的入口单列一条：它没有独立的分析报告文件，别让人以为漏了一轮。"""
    baseline_doc = next((item for item in docs if item["baseline"]), None)
    first_report = next(
        (item for item in docs if item["kind"] == "report" and item["round"] == 1), None
    )
    if baseline_doc is None and first_report is None:
        return ""
    links = []
    if baseline_doc is not None:
        links.append(
            f'<a href="{esc(ctx.doc_link(baseline_doc))}">基线的实验记录：'
            f'{esc(baseline_doc["name"])}</a>（账本 <code>baseline.result_md</code>）'
        )
    if first_report is not None:
        links.append(
            f'<a href="{esc(ctx.doc_link(first_report))}">第 1 轮分析报告</a>'
            "（SE 对基线的分析在它的 §1「基准快照与差距」）"
        )
    return callout(
        "基线有没有单独的分析报告？",
        "<p class=\"small\">这台 workspace 里<b>没有</b>独立的基线分析报告文件（<code>cycles/</code> 只有 "
        "round_1 起）：SE 对基线的分析写在第 1 轮报告里，基线的实验结果写在 exp0 的 RESULT.md 里。</p>"
        f'<p class="small">{" · ".join(links)}</p>',
        "why",
    )


def _doc_list(ctx: Any, docs: list[dict[str, Any]], selected: dict[str, Any] | None) -> str:
    blocks: list[str] = []
    for kind in ("report", "prof", "card", "theory", "rca", "result"):
        items = [item for item in docs if item["kind"] == kind]
        if not items:
            continue
        blocks.append(f'<div class="nav-label">{esc(items[0]["kind_label"])}（{len(items)}）</div>')
        for item in items:
            here = ' here' if selected is not None and item["id"] == selected["id"] else ""
            flags = ""
            if item["current"]:
                flags += badge("当前", "acc")
            if item["baseline"]:
                flags += badge("基线", "warn")
            blocks.append(
                f'<a class="doclist-item{here}" href="{esc(ctx.doc_link(item))}" title="{esc(item["rel"])}">'
                f'<span style="display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'
                f'{esc(item["title"])}</span>'
                f'<span class="note">{esc(item["mtime_text"])} · {esc(item["bytes_text"])}</span>{flags}</a>'
            )
    return "".join(blocks)


def _doc_view(ctx: Any, selected: dict[str, Any] | None) -> str:
    if selected is None:
        return (
            '<div class="card-head"><div class="card-title">选一份文档</div></div>'
            '<div class="card-body"><p class="muted small">左边点一份。</p></div>'
        )
    head = (
        '<div class="card-head">'
        f'<div class="card-title"><span class="dot" style="background:var(--harness)"></span>{esc(selected["title"])}</div>'
        f'<div class="card-sub">{esc(selected["kind_label"])} · {esc(selected["mtime_text"])} · '
        f'{esc(selected["bytes_text"])} · <a href="{esc(ctx.report_url(selected["id"]))}" '
        'target="_blank" rel="noopener">原文</a></div>'
        "</div>"
    )
    path_line = f'<p class="small muted" style="margin-bottom:10px"><code>{esc(selected["rel"])}</code></p>'
    return head + f'<div class="card-body">{path_line}<div class="doc">{selected["html"]}</div></div>'


# ----------------------------------------------------------------------
# 交互链
# ----------------------------------------------------------------------


def chain(ctx: Any) -> str:
    if ctx.state is None:
        return _state_error_page(ctx)
    items = ctx.chain(limit=300)
    auto = len(items)
    body = [
        callout(
            f"{auto} 条交互（最近 300 条以内）",
            "<p class=\"small\">每一条都是邮箱里的一个信封：<b>从 → 到</b> 是 <code>actor → recipient</code>，"
            "<b>载体</b>是信封 <code>kind</code>，<b>目的</b>是 <code>message_type</code>（agent 任务带 operation、"
            "模块调用带 call_id），<b>结果</b>按回执配对得出（五种说法：已回 / 失败回执 / 仍在等 / 不等了 / 迟到），"
            "<b>落在哪</b>是这个信封所在的 <code>inbox.jsonl</code>。</p>"
            "<p class=\"small muted\">时间与步骤取自账本里保存的等待记录；拿不到精确步骤的会在前面加 <code>~</code> 表示推断。</p>"
            "<p class=\"small muted\"><b>和「等待簿」的区别</b>：这一页是<b>全部消息的流水</b>——workflow 派出去的请求、"
            "各模块的回执、事件、driver 的唤醒、人直接发的消息，一条不落（只看最近 300 条）。"
            "「等待簿」只记 <b>workflow 发出去、正在等回执</b>的那些，并带期限、剩余时间、重试次数与是否卡流程；"
            f'想看「现在卡在等谁」去 <a href="{esc(ctx.url("waits"))}">等待簿</a>。</p>',
        ),
        f'<div id="frag-chain" data-frag="chain">{frag_chain(ctx, items)}</div>',
    ]
    return _page(ctx, title="交互链", active="chain", body="".join(body), subtitle="每一次传输：从谁到谁、传了什么、结果、落在哪")


def frag_chain(ctx: Any, items: list[dict[str, Any]] | None = None) -> str:
    rows_data = items if items is not None else ctx.chain(limit=300)
    rows = []
    for item in rows_data:
        rows.append(
            [
                f'<span class="muted">{item["n"]}</span>',
                f'<div class="who">{esc(item["at_text"])}</div><div class="note">距上条 {esc(item["gap_text"])}</div>',
                badge(esc(item["stage"]), "dim"),
                esc(item["subject"]),
                f'<span class="who">{esc(item["actor"])} → {esc(item["recipient"])}</span>',
                f'<span class="chan">{esc(KIND_LABEL.get(item["kind"], item["kind"]))}</span>',
                f'<span class="purpose">{esc(item["purpose"])}</span>'
                + (f'<div class="note">{esc(item["duration_text"] or "")}</div>' if item["duration_text"] else ""),
                f'<span class="small">{esc(item["payload_summary"])}</span>',
                _result_cell(item),
                f'<code>{esc(item["artifact"])}</code>',
            ]
        )
    return table(["#", "时间", "环节", "对象", "从 → 到", "载体", "目的", "传了什么", "结果", "落在哪"], rows, cls="chain")


def _result_cell(item: dict[str, Any]) -> str:
    kind = {"ok": "ok", "bad": "bad", "wait": "info", "late": "warn", "muted": "dim"}.get(item["result_kind"], "dim")
    return badge(item["result"], kind)


# ----------------------------------------------------------------------
# 状态机
# ----------------------------------------------------------------------


def state_page(ctx: Any) -> str:
    if ctx.state is None:
        return _state_error_page(ctx)
    run_graph = ctx.graph(graph_mod.RUN)
    exp_current = ctx.selected_exp or (ctx.experiments[0]["exp_id"] if ctx.experiments else None)
    exp_graph = ctx.graph(graph_mod.EXPERIMENT, current=ctx.exp_step(exp_current))
    run_info = graph_mod.summary(run_graph)
    exp_info = graph_mod.summary(exp_graph)
    alt = run_graph.show_alt
    static = bool(getattr(ctx, "static_mode", False))
    toggle = (
        "（快照里固定画主链路）"
        if static
        else (
            f'<a href="{esc(ctx.url("state"))}{"?" if not ctx.selected_exp else "?exp=" + esc(ctx.selected_exp) + "&"}edges=main">只看主链路</a>'
            if alt
            else f'<a href="{esc(ctx.url("state"))}{"?" if not ctx.selected_exp else "?exp=" + esc(ctx.selected_exp) + "&"}edges=all">显示全部兜底边</a>'
        )
    )
    legend = (
        '<p class="small muted" style="margin:6px 0 0">'
        "红框=当前状态 · 绿边=这台机器走过（依据：等待簿/事故里留下的 step）· "
        "实线=主链路 · 虚线=兜底/跳步边（默认收起，避免连成一团）· " + toggle + "</p>"
    )
    body = [
        panel(
            f'<p class="small muted">状态 {run_info["states"]} 个 · 终点 {run_info["terminals"]} 个 · '
            f'边 {run_info["edges"]} 条（主链 {run_graph.edge_counts()["main"]}）'
            f' · 当前 <b>{esc(ctx.head["stage_label"])}</b>（{esc(ctx.head["stage"] or "—")}）</p>'
            '<div class="flowmap">' + graph_mod.svg(run_graph) + "</div>" + legend,
            title="run 阶段机",
            anchor="run-graph",
        ),
        panel(
            _exp_graph_block(ctx, exp_graph, exp_info),
            title="实验步骤机",
            anchor="exp-graph",
        ),
        panel(_semantics_block(ctx), title="这张图的语义", anchor="semantics"),
        panel(_track_table(ctx), title="阶段轨（走过的证据）", anchor="track"),
    ]
    return _page(ctx, title="状态机", active="state", body="".join(body), subtitle="两张图都从状态类声明派生，不另存一份")


def _exp_graph_block(ctx: Any, exp_graph: graph_mod.Graph, info: dict[str, Any]) -> str:
    if not ctx.experiments:
        return (
            '<p class="muted">还没有实验，所以没有"当前步骤"可高亮。图的形状仍然是这台机器的全部声明。</p>'
            '<div class="flowmap">' + graph_mod.svg(exp_graph) + "</div>"
        )
    options = "".join(
        f'<option value="{esc(item["exp_id"])}"{" selected" if item["exp_id"] == ctx.selected_exp else ""}>'
        f'{esc(item["exp_id"])} · {esc(item["step_label"])}</option>'
        for item in ctx.experiments
    )
    select = (
        '<form class="inline" method="get" action="' + esc(ctx.url("state")) + '">'
        f'<label class="small muted">看哪台实验：<select name="exp" onchange="this.form.submit()">{options}</select></label>'
        "</form>"
    )
    current = exp_graph.current or "—"
    picked = ctx.selected_exp or (ctx.experiments[0]["exp_id"] if ctx.experiments else "")
    walked = ctx.exp_steps(picked)
    note = (
        f'<p class="small muted">状态 {info["states"]} 个 · 终点 {info["terminals"]} 个 · '
        f'边 {info["edges"]} 条（主链 {exp_graph.edge_counts()["main"]}）'
        f' · 当前步骤 <b>{esc(view.step_label(current))}</b>（{esc(current)}）'
        f' · {esc(picked)} 走过的步骤 {len(walked)} 个：{esc(" → ".join(view.step_label(s) for s in walked) or "—")}</p>'
    )
    toggle = (
        "（快照里固定画主链路）"
        if getattr(ctx, "static_mode", False)
        else (
            f'<a href="{esc(ctx.url("state"))}?exp={esc(picked)}&edges=main">只看主链路</a>'
            if exp_graph.show_alt
            else f'<a href="{esc(ctx.url("state"))}?exp={esc(picked)}&edges=all">显示全部兜底边</a>'
        )
    )
    legend = (
        '<p class="small muted" style="margin:6px 0 0">'
        "绿边=这台实验走过（依据：它名下等待记录里的 step + 事故里的 step）· 实线=主链路 · "
        f"虚线=兜底/跳步边（默认收起）· {toggle}</p>"
    )
    return select + note + '<div class="flowmap">' + graph_mod.svg(exp_graph) + "</div>" + legend + (
        '<p class="small muted">基线走 <code>probe</code>（探并发），其余走 <code>develop</code>；基线不经过 <code>compare</code>。'
        "失败/取消/中止/到期四种动作每个步骤都接受：服务已起来的先 <code>wrap_up</code> 再还卡，没起来的直接 <code>release</code>"
        "——这些就是被收起的虚线边。</p>"
    )


def _semantics_block(ctx: Any) -> str:
    run_graph = ctx.graph(graph_mod.RUN)
    current = run_graph.node(run_graph.current)
    accepted = ""
    if current is not None:
        accepted = (
            f'<p>当前状态 <b>{esc(current.label)}</b>（{esc(current.name)}）接受 '
            + ("、".join(badge(graph_mod.ACTION_LABELS[kind], "dim") for kind in current.actions) or "（无）")
            + "。</p>"
        )
    rows = []
    for kind in graph_mod.ACTION_KINDS:
        rows.append([mono(kind), esc(graph_mod.ACTION_LABELS[kind]), esc(_action_meaning(kind))])
    return (
        "<p>一个状态就是「正在等的那条消息」：进入时发出它要等的那条请求，回执来了才决定去哪。</p>"
        + accepted
        + table(["动作", "说法", "什么时候投给状态"], rows, cls="semantics")
        + '<p class="small muted">没有为某种动作写 <code>on_*</code> 的状态，收到它就是 bug（<code>IllegalMessage</code>）；'
        "走到没声明的出边是 <code>IllegalTransition</code>。两者都是代码问题，不吞、不绕过、不记一条事故继续跑。</p>"
    )


def _action_meaning(kind: str) -> str:
    return {
        "reply": "等的那条消息回来了（payload 已按定义校验）",
        "failed": "这一步失败了：模块失败回执、回执不合规、任务失败、重试用尽",
        "cancelled": "任务被协调方取消",
        "aborted": "被中止：人中止了实验、run 停止、分到的卡被回收",
        "timed_out": "等到期限也没有回音，重试已经用完",
        "woken": "driver 的定时唤醒（排队中的实验靠它决定要不要查）",
        "experiment_finished": "某个实验走到了头（成功、失败、被中止都算）",
    }[kind]


def _track_table(ctx: Any) -> str:
    rows = []
    for item in ctx.track:
        if item.get("branch"):
            state_badge = badge("公共出边", "warn")
        elif item.get("skipped"):
            state_badge = badge("兜底未用", "dim")
        elif item["current"]:
            state_badge = badge("当前", "acc")
        elif item["visited"]:
            state_badge = badge("走过", "ok")
        else:
            state_badge = badge("未到", "dim")
        rows.append(
            [
                mono(item["name"]),
                esc(item["label"]),
                state_badge,
                esc(item["evidence"] or "—"),
                "终点" if item["terminal"] else ("公共出边" if item.get("branch") else "阶段"),
            ]
        )
    return table(["状态名", "中文名", "状态", "依据", "类型"], rows, cls="track")


# ----------------------------------------------------------------------
# 等待簿
# ----------------------------------------------------------------------


# 真实 run 的等待簿会攒到上千条（每发一条请求就一条登记），一页全画会把浏览器拖死：
# 在途的全部画，已结束的只画最近这些，其余给一条"还有多少"的说明 + `?all=1` 看全量。
FINISHED_WAITS_SHOWN = 40


def waits(ctx: Any) -> str:
    if ctx.state is None:
        return _state_error_page(ctx)
    waiting = ctx.waiting
    shown = _shown_waits(ctx)
    finished_total = waiting["total"] - waiting["pending"]
    body = [
        callout(
            "这一页看什么：workflow 现在在等谁回话",
            "<p class=\"small\">workflow 每发出一份请求——派给 subAgent 的任务、调模块的命令、问人的问题——"
            "就登记<b>一条等待</b>：谁在等、等到什么时候、回执由谁来接。回执到了这条就结束；"
            "过了期限还没回音，会被判超时、重发或失败。</p>"
            "<p class=\"small\">所以这一页只回答一件事：<b>流程此刻卡在等谁</b>。"
            "例如 <code>exp20 在等 mainAgent 把「按实验目录规范准备好实验目录和分支」做完"
            "（等 subAgent · 第 1/3 次 · 还剩 12m）</code>——它没回来，这台实验就不会往下走。</p>"
            "<p class=\"small muted\">「回执」= 对方发回来的那条消息；「在途」= 还在等；"
            "「过期」= 过了期限但还没人处理（那种情况一般是 workflow 没被唤醒，去看驱动进程）。</p>"
            "<p class=\"small muted\"><b>和「交互链」的区别</b>：这一页记的是 <b>workflow 发出去、在等回执</b> 的请求，"
            "带期限、重试、是否卡流程；「交互链」是<b>全部消息</b>的流水（含各模块回执、事件、driver 唤醒、人直接发的），"
            "并把请求和回执配起来看结果与耗时。看「谁在等、等多久」在这里，"
            f'看「消息怎么流转」去 <a href="{esc(ctx.url("chain"))}">交互链</a>。</p>',
            "why",
        ),
        f'<div id="frag-waits" data-frag="waits">{_pending_block(ctx)}<h2>登记簿</h2>'
        f"{_register_table(ctx, shown, finished_total)}</div>",
        _glossary_block(),
    ]
    if not getattr(ctx, "show_all_waits", False) and finished_total > FINISHED_WAITS_SHOWN:
        body.append(
            f'<p class="small muted">登记簿里还有 {finished_total - FINISHED_WAITS_SHOWN} 条已结束的等待没画出来'
            f'（这里画在途的 {waiting["pending"]} 条 + 最近 {FINISHED_WAITS_SHOWN} 条）。'
            f'<a href="{esc(ctx.url("waits"))}?all=1">看全部 {waiting["total"]} 条</a></p>'
        )
    body.append("<h2>逐条细节</h2>")
    for item in shown:
        body.append(_wait_detail(ctx, item))
    return _page(
        ctx,
        title="等待簿",
        active="waits",
        body="".join(body),
        subtitle=(
            f"共登记 {waiting['total']} 条 · 在等 {waiting['pending']} 条"
            f"（卡住流程的 {waiting['gating']} 条、已过期 {waiting['overdue']} 条）"
            " —— 每发一份请求就有一条，回执到了就结束"
        ),
    )


def _pending_block(ctx: Any) -> str:
    """现在在等的那几条，用人话说（谁在等谁、等它做什么、还剩多久、卡不卡流程）。"""
    pending = [item for item in ctx.waits if item["pending"]]
    if not pending:
        return callout(
            "现在没有在途等待",
            '<p class="small">workflow 没有在等任何回音——要么它正在算，要么它已经停下（看总览的阶段与状态）。</p>',
            "good",
        )
    cards = []
    for item in pending:
        flag = badge("已过期", "bad") if item["overdue"] else badge(item["remaining_text"], "info")
        gating = badge("卡住后续步骤", "warn") if item["gating"] else badge("不阻塞", "dim")
        color = "var(--bad)" if item["overdue"] else "var(--info)"
        cards.append(
            '<div class="card col-12"><div class="card-head">'
            f'<div class="card-title"><span class="dot" style="background:{color}"></span>{esc(item["summary"])}</div>'
            f'<div class="card-sub">{flag} {gating}</div></div><div class="card-body">'
            + kv(
                [
                    ("等的是什么消息", f'{mono(item["message"])} · {esc(item["kind_label"])}'),
                    ("对方要做什么", esc(item["objective"] or "—")),
                    ("发给谁", mono(item["to"])),
                    ("发出时间", f'{esc(item["sent_text"])}（已等 {esc(item["waited_text"])}）'),
                    ("还要等多久", esc(item["remaining_text"]) + ("（已过期限）" if item["overdue"] else "")),
                    ("重试", f'第 {esc(item["attempts"])}/{esc(item["max_attempts"])} 次'),
                    ("谁在等", esc(item["owner"] or "run") + (f'（步骤 {esc(item["step"])}）' if item["step"] else "")),
                ]
            )
            + "</div></div>"
        )
    return f'<h2>现在在等 {len(pending)} 条</h2><div class="grid">' + "".join(cards) + "</div>"


def _register_table(ctx: Any, shown: list[dict[str, Any]], finished_total: int) -> str:
    """登记簿：在途的全部 + 最近若干条已结束的。表头写人话，不用账本里的字段名。"""
    rows = []
    for item in shown:
        if item["overdue"]:
            left = badge("已过期", "bad")
        elif item["pending"]:
            left = badge(item["remaining_text"], "info")
        else:
            left = badge(item["remaining_text"], "dim")
        rows.append(
            [
                f'<span class="who">{esc(item["owner"] or "run")}</span>',
                f'{esc(item["objective"] or "—")}<div class="note">{esc(item["message"] or "")} · {esc(item["kind_label"])}</div>',
                mono(item["to"]),
                f'<span class="small">{esc(item["sent_text"])}</span>',
                left,
                f'<span class="small">{esc(item["attempts"])}/{esc(item["max_attempts"])}</span>',
                badge("卡流程" if item["gating"] else "不阻塞", "warn" if item["gating"] else "dim"),
                badge(str(item["state"]), "info" if item["pending"] else "dim"),
            ]
        )
    head = (
        f'<p class="small muted">共 {len(ctx.waits)} 条登记：在等 {sum(1 for item in ctx.waits if item["pending"])} 条，'
        f'已结束 {finished_total} 条（下面列最近 {min(len(shown), FINISHED_WAITS_SHOWN)} 条）。</p>'
    )
    return head + table(
        ["谁在等", "等的是什么（对方要做什么）", "发给", "发出", "还要等多久", "第几次", "卡不卡流程", "状态"],
        rows,
        cls="waits",
        num_cols=(5,),
    )


def _glossary_block() -> str:
    rows = [
        ["在途 / pending", "还在等回音；回执一到这条就结束。"],
        ["answered", "收到回执了。"],
        ["cancelled", "这个状态已经离开，不等了；迟到的回执只记一笔。"],
        ["expired", "到期限判了超时（重试也用完了）。"],
        ["卡流程 / gating", "它不回音，run 就不能收场；外环调用（经验、评审包）不卡流程。"],
        ["迟到回执", "等待结束之后才回来的回执：不影响流程，但会被认出来不是“没人等过的消息”。"],
        ["等的是什么", "取消息定义里的中文目的：等 subAgent 干活 / 等模块回执 / 等人回答。"],
    ]
    return callout(
        "这些词是什么意思",
        table(["词", "含义"], [[mono(row[0]), esc(row[1])] for row in rows]),
        "why",
    )


def _wait_detail(ctx: Any, item: dict[str, Any]) -> str:
    pairs = [
        ("等待 id", mono(item["id"])),
        ("种类", esc(item["kind"])),
        ("谁在等", esc(item["owner"] or "run")),
        ("消息", f'{esc(item["message"] or "—")} · {esc(item["message_type"] or "—")}'),
        ("发出时所在步骤", esc(item["step"] or "—")),
        ("发给", mono(item["to"])),
        ("发出时间", esc(item["sent_text"])),
        ("期限", esc(item["remaining_text"]) + ("（已过）" if item["overdue"] else "")),
        ("尝试", esc(f'{item["attempts"]}/{item["max_attempts"]}')),
        ("状态", badge(str(item["state"]), "info" if item["pending"] else "dim")),
        ("阻塞收场", "是" if item["gating"] else "否"),
        ("外环", "是（不阻塞内环）" if item["outer"] else "否"),
        ("随状态取消", "是" if item["bound"] else f'否（回执由 {esc(item["on_reply"] or "—")} 接）'),
        ("迟到回执", esc(item["late_replies"])),
    ]
    body = [kv(pairs)]
    if item.get("sent"):
        body.append(details("发出的信封（快照）", pre(item["sent"]), key=f"sent:{item['id']}"))
    if item.get("state_version") is not None:
        body.append(f'<p class="small muted">发出时的 <code>state_version</code>：{esc(item["state_version"])}</p>')
    label = f'{item["owner"] or "run"} · {item["purpose"]} · {item["state"]}'
    return details(label, "".join(body), key=f"wait:{item['id']}")


# ----------------------------------------------------------------------
# 事故
# ----------------------------------------------------------------------


def incidents(ctx: Any) -> str:
    if ctx.state is None:
        return _state_error_page(ctx)
    body = [
        f'<div id="frag-incidents" data-frag="incidents">{frag_incidents(ctx)}</div>',
        callout(
            "怎么读这一页",
            "<p class=\"small\">级别按「还能不能继续」分：<b>致命</b>=后续步骤依赖它且无法替代（停等用户决定）；"
            "<b>可重试</b>=瞬时失败（超时、进程崩、锁争用），自动重试、耗尽后按影响升级；"
            "<b>可绕开</b>=产物可缺失或有替代，流程继续但仍要告知。</p>"
            "<p class=\"small muted\">确认（ack）要由人发 <code>COMMAND incident.ack</code>——一期观察台不发命令。</p>",
            "why",
        ),
        _repairs_block(ctx),
    ]
    return _page(ctx, title="事故", active="incidents", body="".join(body), subtitle="出了什么事、影响什么、下一步谁做什么、修过什么")


def _repairs_block(ctx: Any) -> str:
    """本 run 的修复记录：修了什么、归谁的责、在哪个分支、怎么验的（数据来自 `repairs.jsonl`）。"""
    rows = view.repair_rows(getattr(ctx, "repairs", []) or [])
    summary = view.repair_summary(rows)
    head = '<h2 class="plain">本 run 的修复记录</h2>'
    if not rows:
        return head + callout(
            "还没有修复记录",
            '<p class="small">流程卡住、重试也耗完之后，修复动作要记一笔：'
            "<code>python -m rsi.flow repair add --workdir … --run-id … --symptom 现象 --blame hongteng|env …</code>；"
            "代码类修复先 <code>python -m rsi.flow repair begin</code> 拿这个 run 的修复分支。"
            "记完之后这一页就会出现记录、分支和提交。</p>",
            "why",
        )
    branches = "".join(badge(branch, "info") for branch in summary["branches"]) or badge("未记录分支", "dim")
    head += (
        f'<p class="small">共 {summary["total"]} 条：代码修复 {summary["by_code"]} 条 · '
        f'状态接口改 {summary["by_state"]} 条 · 判为环境问题不修 {summary["by_env"]} 条 · '
        f'未收口 {summary["unfinished"]} 条。分支：{branches}</p>'
    )
    rendered = []
    for row in rows:
        rendered.append(
            [
                mono(row["repair_id"]),
                f'<span class="small muted">{esc(row["at_text"])}</span>',
                badge(
                    REPAIR_BLAME_LABEL.get(row["blame"], row["blame"] or "—"),
                    "bad" if row["blame"] == "hongteng" else "dim",
                ),
                badge(REPAIR_LEVEL_LABEL.get(row["level"], row["level"] or "—"), "dim"),
                badge(
                    REPAIR_STATUS_LABEL.get(row["status"], row["status"] or "—"),
                    REPAIR_STATUS_CLASS.get(row["status"], "dim"),
                ),
                esc(row["symptom"]),
                f'<span class="small muted">{esc(row["where_text"])}</span>',
                mono(row["branch_text"]),
            ]
        )
    blocks = [
        table(["编号", "时间", "归责", "手段", "状态", "现象", "关联", "分支 / 提交"], rendered, cls="repairs"),
        '<p class="small muted">归责只区分「hongteng 代码」与「环境」：只有前者才改代码；后者记一笔、不修。'
        "手段 L1=重启/重发这类运维动作，L2=分支上改代码，L3=通过 <code>repair state set</code> 改状态。</p>",
    ]
    for row in rows:
        inner = [
            kv(
                [
                    ("现象", esc(row["symptom"] or "—")),
                    ("根因", esc(row["cause"] or "—")),
                    ("处置", esc(row["action"] or "—")),
                    ("验证", esc(row["verification"] or "—")),
                    ("流程怎么续上的", esc(row["resumed"] or "—")),
                    ("分支 / 提交", mono(row["branch_text"])),
                    ("关联", esc(row["where_text"])),
                    ("相关事故", esc("、".join(row["incident_ids"]) or "—")),
                    ("改动文件", mono("、".join(row["files"]) or "—")),
                    ("谁做的", esc(row["operator"] or "—")),
                ]
            )
        ]
        if row["state_changes"]:
            inner.append(
                details(
                    "状态改动（改前 → 改后）",
                    pre(json.dumps(row["state_changes"], ensure_ascii=False, indent=2)),
                    key=f"state:{row['repair_id']}",
                )
            )
        if row["warnings"]:
            inner.append(
                "".join(f'<p class="small">{badge("注意", "warn")} {esc(item)}</p>' for item in row["warnings"])
            )
        blocks.append(
            details(
                f'{row["repair_id"]} · {REPAIR_STATUS_LABEL.get(row["status"], row["status"] or "")} · {row["symptom"][:48]}',
                "".join(inner),
                key=f"repair:{row['repair_id']}",
            )
        )
    return head + "".join(blocks)



# ----------------------------------------------------------------------
# 总线
# ----------------------------------------------------------------------


def bus(ctx: Any) -> str:
    if ctx.state is None:
        return _state_error_page(ctx)
    rows = []
    for item in ctx.bus:
        rows.append(
            [
                f'<span class="mono">{esc(item["role"])}</span>'
                + (f'<div class="note">{esc(item["purpose"])}</div>' if item["purpose"] else ""),
                f'<span class="num">{item["total"]}</span>',
                badge(str(item["unread"]), "bad" if item["unread"] else "ok"),
                f'<span class="small">{esc(item["last_text"])}<div class="note">{esc(item["last_age"])} 前 · {esc(item["last_type"] or "—")}</div></span>',
                f'<span class="num">{item["attempts"]}</span>',
                badge(str(item["dead_letters"]), "bad" if item["dead_letters"] else "dim"),
                badge("已注册" if item["registered"] else "未注册", "ok" if item["registered"] else "dim")
                + (f'<div class="note">{esc(item["mode"])} · timeout {esc(item["timeout"])}s · max {esc(item["max_attempts"])}</div>' if item["registered"] else ""),
            ]
        )
    body = [
        panel(
            table(["角色邮箱", "条数", "未读", "最后一条", "重试中", "死信", "谁在处理"], rows, cls="bus", num_cols=(1, 4, 5)),
            title="角色矩阵",
            anchor="roles",
        ),
        callout(
            "未读是怎么算的",
            "<p class=\"small\">未读 = <code>read_cursor.json</code> 的 <code>position</code> 之后、且不在"
            "「乱序已确认」名单（<code>acked</code>）里的行数。观察台<b>不调用</b> <code>unread_count</code>，"
            "因为那个会取 <code>.mailbox.lock</code>——看热闹不该跟 worker 抢锁。</p>",
            "why",
        ),
    ]
    for item in ctx.bus:
        body.append(_role_detail(ctx, item))
    worker = ctx.worker_incidents
    if worker:
        body.append(
            panel(
                table(["时间", "来源", "动作", "错误"], [[esc(row.get("occurred_at")), esc(row.get("source")),
                                                     esc(row.get("action")), esc(row.get("error"))] for row in worker[-10:]]),
                title="worker 顶层事故（mailbox/incidents.jsonl）",
                anchor="worker-incidents",
            )
        )
    return _page(ctx, title="总线", active="bus", body="".join(body), subtitle="每个角色邮箱的未读、重试、死信、谁在处理")


def _role_detail(ctx: Any, item: dict[str, Any]) -> str:
    parts = [
        kv(
            [
                ("游标", esc(f'position {item["cursor_position"]} · offset {item["cursor_offset"]}')),
                ("乱序已确认", esc(f'{item["acked_out_of_order"]} 条')),
                ("未读 id（末几条）", esc(" / ".join(str(x) for x in item["unread_ids"][-5:]) or "—")),
                ("处理进程", esc(item["entrypoint"] or "未注册（只投递，由外部消费者读）")),
            ]
        )
    ]
    if item["attempt_rows"]:
        parts.append(
            details(
                f'重试记录（{item["attempts"]} 条）',
                table(
                    ["message_id", "尝试次数", "最后错误", "时间"],
                    [[mono(row["message_id"]), esc(row["attempts"]), esc(row["error"] or "—"), esc(row["at"] or "—")] for row in item["attempt_rows"]],
                    num_cols=(1,),
                ),
                key=f"attempts:{item['role']}",
            )
        )
    if item["dead_rows"]:
        parts.append(
            details(
                f'死信（最近 {len(item["dead_rows"])} 条，共 {item["dead_letters"]}）',
                table(
                    ["时间", "原因", "消息类型"],
                    [[esc(row.get("rejected_at")), esc(row.get("reason")), esc((row.get("message") or {}).get("message_type"))] for row in item["dead_rows"]],
                ),
                key=f"dead:{item['role']}",
            )
        )
    if item["log_tail"]:
        parts.append(
            details(
                "handler.log 尾部（这是 detached 模块唯一的执行痕迹）",
                pre("\n".join(item["log_tail"]), limit=6000),
                key=f"log:{item['role']}",
            )
        )
    return details(f'{item["role"]} · {item["total"]} 条 · 未读 {item["unread"]}', "".join(parts), key=f"role:{item['role']}")


# ----------------------------------------------------------------------
# 定义（与 run 无关）
# ----------------------------------------------------------------------


def steps_page(ctx: Any) -> str:
    export = ctx.steps_export
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in export.get("steps") or []:
        groups.setdefault(str(item.get("kind") or "?"), []).append(item)
    order = ["agent_task", "module_call", "outer_call", "command", "human_input"]
    kinds = [kind for kind in order if kind in groups] + [kind for kind in groups if kind not in order]
    intro = callout(
        f'spec_version {export.get("spec_version")} · {len(export.get("steps") or [])} 步',
        "<p class=\"small\">每一步的输入输出定义归 engine 所有（<code>src/rsi/flow/steps.py</code> + "
        "<code>schemas/messages/*.json</code>）：运行时没有任何写入路径，页面这里也是只读导出。</p>"
        "<p class=\"small muted\">使用点的三条获取路径：任务 payload 的 <code>io_spec</code>（subAgent）、"
        "<code>REGISTRY</code>（模块 handler）、<code>python -m rsi.flow steps</code>（人）。</p>",
    )
    blocks = [intro]
    for kind in kinds:
        rows = []
        for item in groups[kind]:
            rows.append(
                [
                    mono(item.get("step_id")),
                    esc(item.get("message_type") or "—"),
                    esc(item.get("operation") or "—"),
                    esc(item.get("role_key") or "—"),
                    esc(item.get("to") or "—"),
                    f'<span class="num">{len(item.get("inputs") or [])}</span>',
                    f'<span class="num">{len(item.get("outputs") or [])}</span>',
                    esc(item.get("deadline_seconds") if item.get("deadline_seconds") is not None else "—"),
                    esc(item.get("max_attempts") if item.get("max_attempts") is not None else "—"),
                    esc(item.get("objective") or ""),
                ]
            )
        blocks.append(
            panel(table(["step_id", "message_type", "operation", "role", "to", "入参", "出参", "期限 s", "重试", "要做什么"],
                        rows, cls="steps", num_cols=(5, 6, 7, 8)),
                  title=f"{kind}（{len(groups[kind])}）", anchor=f"steps-{kind}")
        )
        for item in groups[kind]:
            blocks.append(_step_detail(item))
    return _page(ctx, title="步骤定义", active="steps", body="".join(blocks), subtitle="28 步的输入输出，全部来自只读导出")


def _step_detail(item: dict[str, Any]) -> str:
    body = []
    if item.get("inputs"):
        body.append(table(["字段", "类型", "必填", "约束", "说明"], _field_rows(item["inputs"]), num_cols=()))
    if item.get("outputs"):
        body.append('<h3>回报</h3>')
        body.append(table(["字段", "类型", "必填", "约束", "说明"], _field_rows(item["outputs"])))
    if item.get("writes"):
        body.append(f'<p class="small muted">落键：{esc(_json_text(item["writes"]))}</p>')
    rules = item.get("rules") or {}
    if any(rules.get(key) for key in ("request", "reply", "output")):
        body.append(f'<p class="small muted">条件规则：{esc(_json_text({k: v for k, v in rules.items() if v}))}</p>')
    return details(str(item.get("step_id")), "".join(body), key=f"step:{item.get('step_id')}")


def _field_rows(fields: Any) -> list[list[str]]:
    rows = []
    for field in fields or []:
        if not isinstance(field, dict):
            continue
        constraints = []
        if field.get("enum"):
            constraints.append("枚举 " + "/".join(str(x) for x in field["enum"]))
        if field.get("allow_empty") is False:
            constraints.append("不许为空")
        if field.get("nullable"):
            constraints.append("可为 null")
        rows.append(
            [
                mono(field.get("name")),
                esc(field.get("type")),
                badge("必填", "warn") if field.get("required") else badge("可选", "dim"),
                esc("；".join(constraints) or "—"),
                esc(field.get("description") or ""),
            ]
        )
    return rows


# ----------------------------------------------------------------------
# 说明
# ----------------------------------------------------------------------


def about(ctx: Any) -> str:
    run_graph = graph_mod.build(graph_mod.RUN, current=ctx.head.get("stage"))
    exp_graph = graph_mod.build(graph_mod.EXPERIMENT)
    body = [
        callout(
            "这是什么",
            "<p class=\"small\">红藤（RSI）的推理调优流程由 <b>Python workflow</b> 独占流程控制权，"
            "各角色通过 <b>msg 文件邮箱</b>交换结构化消息。这个观察台只做一件事："
            "把 <code>&lt;workdir&gt;/.rsi/</code> 下已经存在的事实投影出来——"
            "不写账本、不推进游标、不取锁、不发命令。</p>",
            "why",
        ),
        panel('<div class="flowmap">' + graph_mod.svg(run_graph) + "</div>", title="run 阶段机", anchor="about-run"),
        panel('<div class="flowmap">' + graph_mod.svg(exp_graph) + "</div>", title="实验步骤机", anchor="about-exp"),
        panel(_rules_block(), title="三条铁律与两条通信路径", anchor="about-rules"),
        panel(_layout_block(ctx), title="所有状态都在 workspace 里", anchor="about-layout"),
    ]
    return _page(ctx, title="系统怎么运转", active="about", body="".join(body), subtitle="图与表都从代码派生，不是手写的第二份说明")


def _rules_block() -> str:
    return (
        "<ol class=\"small\">"
        "<li><b>流程控制权独占于 Python <code>workflow</code></b>：阶段流转、契约固化、有效判定、"
        "基线/最优更新、停止条件，全归它。Agent 不能靠一段“成功”文本绕过评估或门控。</li>"
        "<li><b>调用任何非驻留 Python 模块</b>（<code>workflow</code> / <code>eval</code> / <code>experience</code>…）"
        "统一走 <code>msg</code> 邮箱 + <code>handlers.json</code> v2 注册：短耗时用 <code>sync</code>，"
        "长耗时（压测、精度、prof）用 <code>detached</code>。</li>"
        "<li><b>主 Agent ↔ subAgent 直接交互，不走 msg 系统</b>——所以本观察台里没有 agent 对话，"
        "账本和邮箱里本来就没有。</li>"
        "</ol>"
        "<p class=\"small muted\">异常一律三级分级（<code>fatal</code> / <code>retryable</code> / <code>bypass</code>），"
        "落盘即推送；消息进死信前必须先给请求方发失败回执，否则请求方会永久等待。</p>"
    )


def _layout_block(ctx: Any) -> str:
    rows = [
        ["<code>flow_runs/&lt;run&gt;/state.json</code>", "run 账本：阶段、实验、等待簿、卡池、契约、事故摘要", "本页总览/状态机/等待簿/实验都读它"],
        ["<code>flow_runs/&lt;run&gt;/incidents.jsonl</code>", "事故全量（账本只留最近 200 条）", "事故页"],
        ["<code>mailbox/&lt;role&gt;/inbox.jsonl</code>", "只追加的消息信封", "交互链、总线"],
        ["<code>mailbox/&lt;role&gt;/read_cursor.json</code>", "未读游标（position + offset + 乱序已确认）", "总线的未读数"],
        ["<code>mailbox/&lt;role&gt;/attempts.json</code>", "还没处理成功的消息与最后错误", "总线的重试记录"],
        ["<code>mailbox/&lt;role&gt;/dead_letter.jsonl</code>", "永久失败的消息与原因", "总线的死信"],
        ["<code>mailbox/&lt;role&gt;/handler.log</code>", "detached worker 的输出", "总线里的 tail"],
        ["<code>mailbox/incidents.jsonl</code>", "worker 顶层崩溃记录（driver 会把它们转发给协调者）", "总线页末尾"],
    ]
    return (
        table(["文件", "是什么", "用在哪些页"], [[row[0], esc(row[1]), esc(row[2])] for row in rows])
        + f'<p class="small muted">工作目录 <code>{esc(ctx.workspace.root)}</code>；'
        "代码仓库里不存任何 run 状态。</p>"
    )


__all__ = [
    "about",
    "bus",
    "chain",
    "contract_page",
    "experiences_page",
    "frag_chain",
    "frag_experience",
    "frag_experiments",
    "frag_incidents",
    "frag_summary",
    "frag_waits",
    "incidents",
    "overview",
    "reports_page",
    "state_page",
    "steps_page",
    "waits",
    "NAV_ITEMS",
]
