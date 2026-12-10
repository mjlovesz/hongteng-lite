"""文件职责：观察台的两页新视图——「决策证据」（L7 账本）与「自进化」（元层优化点与提案）。

Two read-only pages: the L7 evidence ledger and the meta layer (`rsi.evolve`) output.

职责范围（只管渲染）：
- 管：从 `<workdir>/.rsi/flow_runs/<run>/evidence/*.jsonl` 与 `<workdir>/.rsi/evolve/` 读出来，
  排成表：步数 / 成本 / 版本 / 判定 / 轮次上下文 / 三类优化点 / 提案。
- 不管：任何判定、任何动作。这两页没有按钮：它们只显示"系统留下了什么、元层看出了什么"。
- 不做第二遍计算：读现成的记录与已落盘的扫描结果，数字不在页面里重新算。

依赖方向：`rsi.flow.ui` → `rsi.evolve`（只读），反向没有依赖；`rsi.evolve` 不 import 本模块。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...evolve import read as evolve_read
from . import pages

BUCKET_LABEL = {"flow": "流程", "tool": "工具", "experience": "经验"}
SEVERITY_CLASS = {"high": "bad", "medium": "warn", "low": "dim"}


def _run_root(ctx: Any) -> Path:
    """这个 run 的目录（`<workdir>/.rsi/flow_runs/<run_id>`）。"""
    return Path(ctx.workspace.root) / ".rsi" / "flow_runs" / str(ctx.run_id)


def _evidence_root(ctx: Any) -> Path:
    """这个 run 的证据目录。"""
    return _run_root(ctx) / "evidence"


def _hours(seconds: Any) -> str:
    """秒 → 小时（保留一位小数）。"""
    if not isinstance(seconds, (int, float)):
        return "—"
    return f"{float(seconds) / 3600.0:.1f} h"


def _card_seconds(costs: list[dict[str, Any]]) -> tuple[dict[str, float], int]:
    """按 alloc_id 配对拿卡 / 还卡，算每个实验的卡时；返回（实验 → 卡时, 还开着的分配数）。"""
    open_allocs: dict[str, tuple[Any, int, str]] = {}
    totals: dict[str, float] = {}
    for record in sorted(costs, key=lambda item: str(item.get("at") or "")):
        alloc_id = str(record.get("alloc_id") or "")
        moment = evolve_read.at(record.get("at"))
        exp_id = str(record.get("exp_id") or "")
        if not alloc_id or moment is None:
            continue
        if record.get("event") == "granted":
            open_allocs[alloc_id] = (moment, int(record.get("card_count") or 0), exp_id)
        elif record.get("event") == "released" and alloc_id in open_allocs:
            granted_at, cards, owner = open_allocs.pop(alloc_id)
            key = owner or exp_id
            totals[key] = totals.get(key, 0.0) + (moment - granted_at).total_seconds() * cards
    return totals, len(open_allocs)


def evidence_page(ctx: Any) -> str:
    """「决策证据」：这个 run 的 L7 账本（步、回执、迁移、成本、判定、版本）。"""
    root = _evidence_root(ctx)
    if not root.is_dir():
        body = pages.callout(
            "这个 run 还没有证据",
            "<p>L7 账本从 2026-12-10 之后的 run 才开始写；更早的 run 只有 <code>state.json</code> 与"
            " <code>incidents.jsonl</code>。</p>"
            "<p class=\"small muted\">证据由 engine 在每次处理时追加写：<code>evidence/step.jsonl</code>、"
            "<code>reply.jsonl</code>、<code>transition.jsonl</code>、<code>cost.jsonl</code>、"
            "<code>outcome.jsonl</code>、<code>round.jsonl</code>、<code>run.jsonl</code>、<code>version.jsonl</code>。</p>",
            "warn",
        )
        return pages._page(ctx, title="决策证据", active="evidence", body=body, subtitle=str(root))

    streams = evolve_read.streams(_run_root(ctx))
    steps = streams.get("step") or []
    replies = streams.get("reply") or []
    transitions = streams.get("transition") or []
    costs = streams.get("cost") or []
    outcomes = streams.get("outcome") or []
    rounds = streams.get("round") or []
    versions = streams.get("version") or []
    failures = [item for item in replies if item.get("ok") is False]
    card_seconds, open_allocs = _card_seconds(costs)
    first, last = evolve_read.spans([*steps, *replies, *outcomes, *costs])

    body: list[str] = []
    body.append(
        pages.panel(
            pages.kv(
                [
                    ("run", pages.mono(ctx.run_id)),
                    ("证据文件", pages.mono(f"{len(streams)} 个流（含坏行 {len(streams.get('bad_lines') or [])} 处）")),
                    ("步 / 回执 / 迁移", pages.mono(f"{len(steps)} / {len(replies)} / {len(transitions)}")),
                    ("失败回执", pages.badge(len(failures), "bad" if failures else "ok")),
                    ("卡时合计", pages.mono(_hours(sum(card_seconds.values())))),
                    ("还开着的分配", pages.badge(open_allocs, "warn" if open_allocs else "ok")),
                    (
                        "墙钟",
                        pages.mono(
                            _hours((last - first).total_seconds()) if (first and last) else "—"
                        ),
                    ),
                ]
            ),
            title="这一本账",
            anchor="summary",
        )
    )

    body.append(pages.panel(_version_block(versions), title="版本：自进化要的「当时版本的代码」", anchor="versions"))
    body.append(pages.panel(_cost_block(costs, card_seconds), title="成本：卡时怎么算出来的", anchor="cost"))
    body.append(pages.panel(_outcome_block(outcomes), title="判定与决定", anchor="outcomes"))
    body.append(pages.panel(_round_block(rounds), title="每轮的诊断上下文（决策点）", anchor="rounds"))
    body.append(pages.panel(_step_block(steps), title="出去的请求（最近 60 条）", anchor="steps"))
    body.append(pages.panel(_reply_block(replies), title="进来的回执（最近 40 条）", anchor="replies"))
    body.append(pages.panel(_transition_block(transitions), title="状态迁移（最近 40 条）", anchor="transitions"))
    return pages._page(
        ctx,
        title="决策证据",
        active="evidence",
        body="".join(body),
        subtitle="L7 账本：每一步的请求、回执、迁移、成本、判定与版本——只追加，元层与人评看的是同一份事实",
    )


def _version_block(versions: list[dict[str, Any]]) -> str:
    """版本记录表：流程代码（commit / 未提交改动）、经验库修订、契约指纹。"""
    if not versions:
        return '<p class="muted">没有版本记录。</p>'
    rows = []
    for item in versions:
        code = item.get("code") if isinstance(item.get("code"), dict) else {}
        rows.append(
            [
                pages.esc(item.get("kind")),
                pages.mono((code.get("commit") or item.get("revision") or "—")),
                pages.esc(code.get("branch") or "—"),
                pages.esc(code.get("dirty_lines") if code else item.get("entries", "—")),
                pages.esc(item.get("spec_version") or "—"),
            ]
        )
    return pages.table(["种类", "commit / revision", "分支", "未提交行 / 条目", "spec"], rows)


def _cost_block(costs: list[dict[str, Any]], card_seconds: dict[str, float]) -> str:
    """成本表：每个实验拿到几张卡、算了多少卡时。"""
    if not costs:
        return '<p class="muted">没有分卡记录（这个 run 还没申请过卡）。</p>'
    rows = []
    for exp_id, seconds in sorted(card_seconds.items()):
        cards = max(
            (int(item.get("card_count") or 0) for item in costs if str(item.get("exp_id") or "") == exp_id),
            default=0,
        )
        rows.append([pages.mono(exp_id or "—"), pages.esc(cards), pages.mono(_hours(seconds))])
    body = pages.table(["实验", "卡数", "卡时"], rows, num_cols=(1, 2))
    body += (
        '<p class="small muted">卡时 = 拿到卡的记录 → 还卡请求（或 <code>released_at</code>）的时长 × 卡数；'
        "没有还卡的按现在算。原始事件在 <code>cost.jsonl</code>。</p>"
    )
    return body


def _outcome_block(outcomes: list[dict[str, Any]]) -> str:
    """判定表：每条 verdict / decision 与它的理由码。"""
    if not outcomes:
        return '<p class="muted">还没有判定（还没有实验跑到 compare）。</p>'
    rows = []
    for item in outcomes:
        verdict = str(item.get("verdict") or "—")
        kind = {"PASS": "ok", "FAIL": "bad", "INCONCLUSIVE": "warn", "BLOCKED": "bad"}.get(verdict, "dim")
        rows.append(
            [
                pages.mono(item.get("exp_id")),
                pages.esc(item.get("round") or "—"),
                pages.esc((item.get("title") or "—")[:36]),
                pages.badge(verdict, kind),
                pages.esc(item.get("decision") or "—"),
                pages.esc("，".join(item.get("reasons") or []) or "—"),
                pages.mono(item.get("best_qps_per_card")),
                pages.mono(item.get("baseline_qps_per_card")),
            ]
        )
    return pages.table(["实验", "轮", "标题", "判定", "决定", "理由", "候选 QPS", "对照 QPS"], rows, num_cols=(1, 6, 7))


def _round_block(rounds: list[dict[str, Any]]) -> str:
    """每轮上下文：出了哪些卡、诊断引用了什么。"""
    if not rounds:
        return '<p class="muted">还没有轮次上下文。</p>'
    blocks = []
    for item in rounds:
        cards = item.get("cards") or []
        rows = [
            [
                pages.mono(card.get("exp_id")),
                pages.esc((card.get("title") or "—")[:32]),
                pages.esc(card.get("surface") or card.get("kind") or "—"),
                pages.mono(card.get("baseline_exp_id")),
                pages.esc(card.get("card_count") or "—"),
            ]
            for card in cards
        ]
        inner = pages.table(["实验", "标题", "类型", "对照", "卡数"], rows, num_cols=(4,)) if rows else '<p class="muted">这一轮没有登记卡。</p>'
        head = f"轮 {item.get('round')} · {item.get('at') or ''}"
        blocks.append(pages.details(head, inner, key=f"round-{item.get('round')}-{item.get('at')}"))
    return "".join(blocks)


def _step_block(steps: list[dict[str, Any]]) -> str:
    """出去的请求：谁发给谁、哪一步、载荷多大、摘要前 8 位。"""
    if not steps:
        return '<p class="muted">还没有出站请求。</p>'
    rows = []
    for item in steps[-60:]:
        rows.append(
            [
                pages.esc((item.get("at") or "")[11:19]),
                pages.esc(item.get("stage") or "—"),
                pages.mono(item.get("message_type")),
                pages.esc(item.get("recipient") or "—"),
                pages.mono(item.get("exp_id") or item.get("operation") or "—"),
                pages.esc(item.get("bytes")),
                pages.mono(str(item.get("sha256") or "")[:8]),
            ]
        )
    return pages.table(["时间", "阶段", "消息", "发给", "实验 / 操作", "字节", "sha256"], rows, num_cols=(5,))


def _reply_block(replies: list[dict[str, Any]]) -> str:
    """进来的回执：成功与否、等了多久、错误摘要。"""
    if not replies:
        return '<p class="muted">还没有回执。</p>'
    rows = []
    for item in replies[-40:]:
        ok = item.get("ok")
        rows.append(
            [
                pages.esc((item.get("at") or "")[11:19]),
                pages.mono(item.get("message_type")),
                pages.esc(item.get("actor") or "—"),
                pages.badge("成功" if ok else "失败", "ok" if ok else "bad"),
                pages.mono(item.get("latency_seconds") if item.get("latency_seconds") is not None else "—"),
                pages.esc(item.get("error") or "—"),
            ]
        )
    return pages.table(["时间", "消息", "来自", "结果", "等了(秒)", "错误"], rows, num_cols=(4,))


def _transition_block(transitions: list[dict[str, Any]]) -> str:
    """状态迁移：谁从哪走到哪、被哪条消息推进。"""
    if not transitions:
        return '<p class="muted">还没有迁移。</p>'
    rows = []
    for item in transitions[-40:]:
        rows.append(
            [
                pages.esc((item.get("at") or "")[11:19]),
                pages.mono(item.get("owner")),
                pages.esc(item.get("from") or "（起点）"),
                pages.esc(item.get("to") or "—"),
                pages.mono(item.get("by") or "—"),
            ]
        )
    return pages.table(["时间", "谁", "从", "到", "推进者"], rows)


def evolve_page(ctx: Any) -> str:
    """「自进化」：元层的扫描结果、三类优化点、待评审提案与最近一份报告。"""
    root = Path(ctx.workspace.root) / ".rsi" / "evolve"
    runs_index = evolve_read.read_json(root / "runs.json")
    findings = evolve_read.read_json(root / "findings.json")
    findings_list = findings if isinstance(findings, list) else []
    proposals = _proposals(root)
    reports = sorted(root.glob("reports/report-*.md")) if root.is_dir() else []

    body: list[str] = []
    body.append(
        pages.panel(
            pages.kv(
                [
                    ("扫描结果", pages.mono(str(root / "runs.json"))),
                    ("优化点", pages.badge(len(findings_list), "warn" if findings_list else "ok")),
                    ("提案", pages.badge(len(proposals), "warn" if proposals else "ok")),
                    ("报告", pages.mono(str(reports[-1]) if reports else "还没出过")),
                ]
            )
            + '<p class="small muted">这两页只读。要更新这份东西，请在仓库根跑 '
            "<code>python -m rsi.evolve scan --workdir &lt;workdir&gt;</code>（或 <code>report --proposals</code>）。"
            "调优流程不会调用它，它也不改流程。</p>",
            title="元层状态",
            anchor="summary",
        )
    )

    body.append(pages.panel(_totals_block(runs_index), title="总账（上次扫描时的样子）", anchor="runs"))
    body.append(pages.panel(_findings_block(findings_list), title="优化点（流程 / 工具 / 经验）", anchor="findings"))
    body.append(pages.panel(_proposals_block(proposals), title="提案（待人评，一律 trial_only）", anchor="proposals"))
    body.append(pages.panel(_report_block(reports), title="最近一份报告", anchor="report"))
    return pages._page(
        ctx,
        title="自进化",
        active="evolve",
        body="".join(body),
        subtitle="元层：只读 L7 证据，产出「流程 / 工具 / 经验」三类优化点与待评审提案；判定器不在它的可写面",
    )


def _proposals(root: Path) -> list[dict[str, Any]]:
    """读提案（按创建时间倒序）。"""
    folder = root / "proposals"
    if not folder.is_dir():
        return []
    items = []
    for file in sorted(folder.glob("*.json")):
        record = evolve_read.read_json(file)
        if record is not None:
            items.append(record)
    return sorted(items, key=lambda item: str(item.get("created_at") or ""), reverse=True)


def _totals_block(index: Any) -> str:
    """扫描索引里的总账。"""
    if not isinstance(index, dict):
        return '<p class="muted">还没扫描过。先跑 <code>python -m rsi.evolve scan --workdir …</code>。</p>'
    totals = index.get("totals") or {}
    runs = index.get("runs") or []
    rows = [
        [
            pages.mono(run.get("run_id")),
            pages.esc(run.get("stage") or run.get("status") or "—"),
            pages.esc(run.get("rounds")),
            pages.esc(len(run.get("experiments") or [])),
            pages.esc("，".join(f"{key}={value}" for key, value in (run.get("verdicts") or {}).items()) or "—"),
            pages.mono(_hours(run.get("card_seconds"))),
            pages.esc(run.get("failures")),
            pages.mono(((run.get("versions") or {}).get("workflow_commit") or "—")[:8]),
        ]
        for run in runs
    ]
    head = pages.kv(
        [
            ("生成时间", pages.mono(index.get("generated_at"))),
            ("run 数", pages.esc(totals.get("runs"))),
            ("轮次", pages.esc(totals.get("rounds"))),
            ("实验", pages.esc(totals.get("experiments"))),
            ("卡时", pages.mono(_hours(totals.get("card_seconds")))),
            ("失败", pages.esc(totals.get("failures"))),
        ]
    )
    table = pages.table(["run", "阶段", "轮次", "实验", "判定", "卡时", "失败", "流程版本"], rows, num_cols=(2, 3, 6))
    return head + table


def _findings_block(findings: list[dict[str, Any]]) -> str:
    """三类优化点，按桶分组。"""
    if not findings:
        return '<p class="muted">上次扫描没有命中任何规则（要么数据还少，要么这几条规则没覆盖到）。</p>'
    blocks = []
    for bucket in ("flow", "tool", "experience"):
        picked = [item for item in findings if item.get("bucket") == bucket]
        if not picked:
            continue
        rows = [
            [
                pages.badge(item.get("severity"), SEVERITY_CLASS.get(str(item.get("severity")), "dim")),
                pages.mono(item.get("finding_id")),
                pages.esc(item.get("statement")),
                pages.esc(item.get("suggested_action") or "—"),
            ]
            for item in picked
        ]
        blocks.append(
            pages.details(
                f"{BUCKET_LABEL[bucket]}（{len(picked)}）",
                pages.table(["级别", "规则", "看到什么", "建议动哪"], rows),
                open_=True,
                key=f"bucket-{bucket}",
            )
        )
    return "".join(blocks)


def _proposals_block(proposals: list[dict[str, Any]]) -> str:
    """提案表：目标、状态、晋升口径、回滚、证据。"""
    if not proposals:
        return '<p class="muted">没有待评审提案。跑 <code>python -m rsi.evolve propose --workdir …</code> 会按命中的优化点起草。</p>'
    rows = [
        [
            pages.mono(item.get("proposal_id")),
            pages.esc(BUCKET_LABEL.get(str(item.get("target")), item.get("target"))),
            pages.badge(item.get("status"), "warn" if item.get("status") == "pending_review" else "dim"),
            pages.esc(item.get("promotion") or "—"),
            pages.esc((item.get("change") or "—")[:80]),
            pages.esc(item.get("rollback") or "—"),
        ]
        for item in proposals
    ]
    return pages.table(["提案", "对象", "状态", "晋升", "改动（摘要）", "回滚"], rows)


def _report_block(reports: list[Path]) -> str:
    """最近一份 Markdown 报告（原样渲染）。"""
    if not reports:
        return '<p class="muted">还没出过报告。跑 <code>python -m rsi.evolve report --workdir …</code>。</p>'
    latest = reports[-1]
    try:
        text = latest.read_text(encoding="utf-8")
    except OSError as error:
        return pages.callout("报告读不出来", pages.esc(f"{type(error).__name__}: {error}"), "warn")
    return f'<p class="small muted">{pages.esc(latest)}</p>' + pages.pre(text, limit=20000)


__all__ = ["evolve_page", "evidence_page"]
