"""文件职责：把扫描结果与优化点渲染成一份人读的报告（Markdown），落在 `<workdir>/.rsi/evolve/reports/`。

Render the meta-layer report (Markdown): what the system did, what it cost, what looked wrong.

职责范围（只管排版，不管判断）：
- 管：概览、每个 run 的账、成本、判定分布、噪声与重判、经验引用与结局、三类优化点、已出的提案。
- 不管：任何新结论。所有数字都来自 `scan.build` 与 `findings.analyze`，报告不自己算第二遍。

为什么要有这份东西：自进化 agent 和人评看的是同一份事实。报告里的每条结论都能顺着 `run_id` /
`exp_id` / `finding_id` 回到证据行，不靠叙述。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import layout

BUCKET_LABEL = {"flow": "流程", "tool": "工具", "experience": "经验"}
SEVERITY_LABEL = {"high": "高", "medium": "中", "low": "低"}


def _hours(seconds: float | None) -> str:
    """秒 → 小时（保留一位小数）；没有就写"—"。"""
    if seconds is None:
        return "—"
    return f"{float(seconds) / 3600.0:.1f} h"


def _pct(value: Any) -> str:
    """小数 → 百分比；没有就写"—"。"""
    if isinstance(value, (int, float)):
        return f"{float(value):.1%}"
    return "—"


def render(snapshot: dict[str, Any], findings: list[dict[str, Any]], proposals: list[dict[str, Any]]) -> str:
    """渲染整份报告。"""
    totals = snapshot.get("totals") or {}
    lines: list[str] = []
    lines.append("# 自进化扫描报告")
    lines.append("")
    lines.append(f"- 工作目录：`{snapshot.get('workdir')}`")
    lines.append(f"- 生成时间：{snapshot.get('generated_at')}")
    lines.append(
        f"- 总账：{totals.get('runs')} 个 run / {totals.get('rounds')} 轮 / "
        f"{totals.get('experiments')} 个实验 / {totals.get('steps')} 步 / "
        f"卡时 {_hours(totals.get('card_seconds'))} / 失败 {totals.get('failures')} 次"
    )
    lines.append(
        f"- 判定分布：{_counts(totals.get('verdicts'))}；决定分布：{_counts(totals.get('decisions'))}"
    )
    lines.append("")

    lines.extend(_run_section(snapshot))
    lines.extend(_noise_section(snapshot))
    lines.extend(_experience_section(snapshot))
    lines.extend(_finding_section(findings))
    lines.extend(_proposal_section(proposals))
    lines.append("## 口径与边界")
    lines.append("")
    lines.append("- 本报告只读证据，不改调优流程、不改经验库、不改判定器。")
    lines.append("- 卡时由 `evidence/cost.jsonl` 拿到卡 / 还卡两条记录配对算出（时长 × 卡数）。")
    lines.append("- 重判用的是同一批已录样本（n=3 对，标 `low_n`），只当嫌疑不当定论。")
    lines.append("- 提案一律 `trial_only`：先试用版，已验证版要另一次人工评审。")
    lines.append("")
    return "\n".join(lines)


def _counts(counts: Any) -> str:
    """把计数字典排成 `a=1, b=2`；空就写"无"。"""
    if not isinstance(counts, dict) or not counts:
        return "无"
    return "，".join(f"{key}={value}" for key, value in sorted(counts.items()))


def _run_section(snapshot: dict[str, Any]) -> list[str]:
    """每个 run 的账：阶段、轮次、实验、判定、卡时、墙钟、失败、版本。"""
    runs = snapshot.get("runs") or []
    lines = ["## 每个 run 的账", ""]
    if not runs:
        lines.append("还没有证据（run 起来之后 `evidence/` 才会有东西）。")
        lines.append("")
        return lines
    lines.append("| run | 阶段 | 轮次 | 实验 | 判定 | 卡时 | 墙钟 | 失败 | 流程版本 | 经验库 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for run in runs:
        versions = run.get("versions") or {}
        lines.append(
            "| {run} | {stage} | {rounds} | {exps} | {verdicts} | {cards} | {wall} | {fail} | {commit} | {lib} |".format(
                run=run.get("run_id"),
                stage=run.get("stage") or run.get("status") or "—",
                rounds=run.get("rounds"),
                exps=len(run.get("experiments") or []),
                verdicts=_counts(run.get("verdicts")),
                cards=_hours(run.get("card_seconds")),
                wall=_hours(run.get("wallclock_seconds")),
                fail=run.get("failures"),
                commit=(versions.get("workflow_commit") or "—")[:8],
                lib=versions.get("library_revision") or "—",
            )
        )
    lines.append("")
    for run in runs:
        if not run.get("experiments"):
            continue
        lines.append(f"**{run.get('run_id')} 的实验**")
        lines.append("")
        lines.append("| 实验 | 类型 | 标题 | 轮 | 判定 | 决定 | 卡数 | 卡时 | 理由 |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for exp in run.get("experiments") or []:
            lines.append(
                "| {exp} | {kind} | {title} | {round} | {verdict} | {decision} | {cards} | {hours} | {reasons} |".format(
                    exp=exp.get("exp_id"),
                    kind=exp.get("kind") or "—",
                    title=(exp.get("title") or "—")[:40],
                    round=exp.get("round") or "—",
                    verdict=exp.get("verdict") or "—",
                    decision=exp.get("decision") or "—",
                    cards=exp.get("card_count") or "—",
                    hours=_hours(exp.get("card_seconds")),
                    reasons="，".join(exp.get("reasons") or []) or "—",
                )
            )
        lines.append("")
    return lines


def _noise_section(snapshot: dict[str, Any]) -> list[str]:
    """噪声与历史重判。"""
    noise = snapshot.get("noise") or {}
    rejudged = noise.get("rejudge") or {}
    lines = ["## 测量噪声与历史重判", ""]
    lines.append(f"- 判定记录 {noise.get('compare_results')} 份；候选侧 CV 中位数 {_pct(noise.get('candidate_cv_median'))}，基线侧 {_pct(noise.get('baseline_cv_median'))}")
    lines.append(
        f"- 重判：可复算 {rejudged.get('total')} 条，一致 {rejudged.get('agree')}，"
        f"宽松判独有 PASS {rejudged.get('loose_pass_only')}，严格判独有 PASS {rejudged.get('strict_pass_only')}，"
        f"跳过 {rejudged.get('skipped')}"
    )
    lines.append(f"- 说明：{rejudged.get('note') or '—'}")
    for detail in (rejudged.get("details") or [])[:10]:
        interval = detail.get("interval") or {}
        lines.append(
            f"  - {detail.get('exp_id')} vs {detail.get('baseline_exp_id')}："
            f"记录 {detail.get('recorded')} / 严格 {detail.get('strict')}"
            f"（中位改善 {_pct(interval.get('median_ratio'))}，区间 [{_pct(interval.get('low'))}, {_pct(interval.get('high'))}]）"
        )
    lines.append("")
    return lines


def _experience_section(snapshot: dict[str, Any]) -> list[str]:
    """经验引用与结局。"""
    experience = snapshot.get("experience") or {}
    lines = ["## 经验：被引用之后怎么样", ""]
    lines.append(f"- 项目经验库条目 {experience.get('entries')} 条；被引用 {len(experience.get('cited') or [])} 条；从未被引用 {len(experience.get('uncited') or [])} 条")
    cited = experience.get("cited") or []
    if cited:
        lines.append("")
        lines.append("| 经验 | 引用 | 采纳 | 驳回 | 未知 |")
        lines.append("|---|---|---|---|---|")
        for item in cited:
            lines.append(
                f"| {item.get('experience_id')} | {item.get('citations')} | {item.get('adopt')} | {item.get('reject')} | {item.get('unknown')} |"
            )
    lines.append("")
    return lines


def _finding_section(findings: list[dict[str, Any]]) -> list[str]:
    """三类优化点。"""
    lines = ["## 优化点", ""]
    if not findings:
        lines.append("没有命中任何规则（要么数据还少，要么这几条规则没覆盖到）。")
        lines.append("")
        return lines
    for bucket in ("flow", "tool", "experience"):
        picked = [item for item in findings if item.get("bucket") == bucket]
        if not picked:
            continue
        lines.append(f"### {BUCKET_LABEL[bucket]}（{len(picked)}）")
        lines.append("")
        for item in picked:
            lines.append(
                f"- **[{SEVERITY_LABEL.get(item.get('severity'), item.get('severity'))}] "
                f"{item.get('statement')}**（`{item.get('finding_id')}`）"
            )
            lines.append(f"  - 建议：{item.get('suggested_action')}")
            lines.append(f"  - 预期：{item.get('expected_effect')}")
        lines.append("")
    return lines


def _proposal_section(proposals: list[dict[str, Any]]) -> list[str]:
    """已出的提案。"""
    lines = ["## 提案（待人评）", ""]
    if not proposals:
        lines.append("本次没有新提案。")
        lines.append("")
        return lines
    for item in proposals:
        lines.append(f"### {item.get('proposal_id')} · {item.get('title')}")
        lines.append("")
        lines.append(f"- 可写面：{item.get('surface')}")
        lines.append(f"- 改动：{item.get('change')}")
        lines.append(f"- 预期效果：{item.get('expected_effect') or '—'}")
        lines.append(f"- 晋升：{item.get('promotion')}（{item.get('promotion_note')}）")
        lines.append(f"- 回滚：{item.get('rollback')}")
        lines.append(f"- 证据：{', '.join(item.get('finding_ids') or [])}")
        lines.append("")
    return lines


def write(workdir: str | Path, snapshot: dict[str, Any], findings: list[dict[str, Any]], proposals: list[dict[str, Any]]) -> Path:
    """渲染并写到 `evolve/reports/report-<时间>.md`，返回路径。"""
    folder = layout.reports_dir(workdir)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = str(snapshot.get("generated_at") or "report").replace(":", "").replace("+", "-")
    path = folder / f"report-{stamp}.md"
    path.write_text(render(snapshot, findings, proposals), encoding="utf-8")
    return path


__all__ = ["render", "write"]
