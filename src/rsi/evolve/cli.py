"""文件职责：自进化的命令行入口——扫描证据、出报告、出提案、看状态。全部离线、只读证据、只写 `evolve/`。

`python -m rsi.evolve scan|report|propose|status --workdir <workdir>`

职责范围（只管命令与打印）：
- 管：四个子命令的参数、调 `scan` / `findings` / `propose` / `report`，把产物写到 `<workdir>/.rsi/evolve/`。
- 不管：任何判断（在 `findings.py`）、任何落地（永远是人评 + 人工施工）。

和调优流程的关系：**零耦合**。它不读 `state.json` 以外的流程内部结构、不发邮箱消息、不改流程
状态；调优流程也不知道它存在。两边唯一的交点就是 `flow_runs/*/evidence/`。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from . import findings as findings_mod
from . import layout, propose as propose_mod, report as report_mod, scan


def _snapshot(workdir: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """扫一遍并跑规则：返回（扫描结果, 优化点）。"""
    snapshot = scan.build(workdir)
    return snapshot, findings_mod.analyze(snapshot)


def _write_json(path: Path, payload: Any) -> Path:
    """把结果写成 JSON（目录按需创建）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _print_summary(snapshot: dict[str, Any], findings: list[dict[str, Any]]) -> None:
    """打印一屏摘要：总账、三四条最要紧的优化点。"""
    totals = snapshot.get("totals") or {}
    print(f"workdir   : {snapshot.get('workdir')}")
    print(
        f"收益账    : {totals.get('runs')} 个 run / {totals.get('rounds')} 轮 / "
        f"{totals.get('experiments')} 个实验 / 卡时 {(totals.get('card_seconds') or 0) / 3600.0:.1f} h"
    )
    print(f"判定      : {_counts(totals.get('verdicts'))}")
    print(f"优化点    : {len(findings)} 条（流程 {_bucket(findings, 'flow')} / 工具 {_bucket(findings, 'tool')} / 经验 {_bucket(findings, 'experience')}）")
    for item in findings[:5]:
        print(f"  [{item['severity']:6}] {item['finding_id']}: {item['statement']}")


def _counts(counts: Any) -> str:
    """计数字典排成一行。"""
    if not isinstance(counts, dict) or not counts:
        return "无"
    return "，".join(f"{key}={value}" for key, value in sorted(counts.items()))


def _bucket(findings: list[dict[str, Any]], bucket: str) -> int:
    """某个桶里有几条。"""
    return len([item for item in findings if item.get("bucket") == bucket])


def cmd_scan(args: argparse.Namespace) -> int:
    """`scan`：扫证据、跑规则、落索引与优化点清单。"""
    workdir = Path(args.workdir).resolve()
    snapshot, findings = _snapshot(workdir)
    if not args.no_write:
        _write_json(layout.runs_index_path(workdir), snapshot)
        _write_json(layout.findings_path(workdir), findings)
    if args.json:
        print(json.dumps({"snapshot": snapshot, "findings": findings}, ensure_ascii=False, indent=2))
    else:
        _print_summary(snapshot, findings)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """`report`：出 Markdown 报告；`--proposals` 时顺带把提案写出来。"""
    workdir = Path(args.workdir).resolve()
    snapshot, findings = _snapshot(workdir)
    proposals = propose_mod.build(snapshot, findings) if args.proposals else []
    if proposals and not args.no_write:
        propose_mod.save(workdir, proposals)
    if args.no_write:
        text = report_mod.render(snapshot, findings, proposals)
        print(text)
        return 0
    _write_json(layout.runs_index_path(workdir), snapshot)
    _write_json(layout.findings_path(workdir), findings)
    path = report_mod.write(workdir, snapshot, findings, proposals)
    _print_summary(snapshot, findings)
    print(f"报告      : {path}")
    if proposals:
        print(f"提案      : {len(proposals)} 条（{', '.join(item['proposal_id'] for item in proposals)}）")
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    """`propose`：把命中的优化点变成待评审提案（trial_only）。"""
    workdir = Path(args.workdir).resolve()
    snapshot, findings = _snapshot(workdir)
    proposals = propose_mod.build(snapshot, findings)
    if not args.no_write:
        _write_json(layout.findings_path(workdir), findings)
        propose_mod.save(workdir, proposals)
    if args.json:
        print(json.dumps(proposals, ensure_ascii=False, indent=2))
    else:
        if not proposals:
            print("没有可出的提案（没有命中规则，或者命中的都想动判定器被拒）。")
        for item in proposals:
            print(f"{item['proposal_id']}  [{item['target_label']}]  {item['change']}")
            print(f"  晋升={item['promotion']}  回滚={item['rollback']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """`status`：看现有提案与最近一次扫描。"""
    workdir = Path(args.workdir).resolve()
    proposals = propose_mod.load_all(workdir)
    last = None
    try:
        last = json.loads(layout.findings_path(workdir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        last = None
    print(f"workdir   : {workdir}")
    print(f"提案      : {len(proposals)} 条")
    for item in proposals:
        print(f"  {item.get('proposal_id')}  [{item.get('target_label', item.get('target'))}]  {item.get('status')}  {str(item.get('title') or '')[:40]}")
    if isinstance(last, list):
        print(f"上次扫描  : {len(last)} 条优化点")
        for item in last[:10]:
            print(f"  [{item.get('severity')}] {item.get('finding_id')}: {item.get('statement')}")
    else:
        print("上次扫描  : 无（先跑 `scan`）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """命令行解析器。"""
    parser = argparse.ArgumentParser(prog="python -m rsi.evolve", description="红藤自进化（元层）：只读证据，出优化点与提案")
    sub = parser.add_subparsers(dest="command", required=True)

    scan_parser = sub.add_parser("scan", help="扫证据并跑规则")
    scan_parser.add_argument("--workdir", required=True)
    scan_parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    scan_parser.add_argument("--no-write", action="store_true", help="只看不落盘")
    scan_parser.set_defaults(func=cmd_scan)

    report_parser = sub.add_parser("report", help="出 Markdown 报告")
    report_parser.add_argument("--workdir", required=True)
    report_parser.add_argument("--proposals", action="store_true", help="顺带写提案")
    report_parser.add_argument("--no-write", action="store_true", help="只打印报告，不落盘")
    report_parser.set_defaults(func=cmd_report)

    propose_parser = sub.add_parser("propose", help="出待评审提案")
    propose_parser.add_argument("--workdir", required=True)
    propose_parser.add_argument("--json", action="store_true")
    propose_parser.add_argument("--no-write", action="store_true")
    propose_parser.set_defaults(func=cmd_propose)

    status_parser = sub.add_parser("status", help="看提案与上次扫描")
    status_parser.add_argument("--workdir", required=True)
    status_parser.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    """入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


__all__ = ["build_parser", "main"]
