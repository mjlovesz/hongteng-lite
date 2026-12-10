"""投影层：把事实变成视图模型。全是纯函数——不读磁盘、不看时钟（时间由调用方给）。

职责范围（只管"事实怎么变成一行一列"）：
- 管：run 概览（阶段、状态、轮次、结论 KPI）、阶段轨、等待簿、实验列表、事故列表、
  总线矩阵、交互链（请求↔回执配对）。
- 不管：DOM/HTML（`pages.py`）、路由（`server.py`）、磁盘（`facts.py`）**做任何判断**：
  `verdict` / `decision` / `severity` / `status` 一律照抄账本里的字段，这里不产生一个结论。

诚实的推断：账本里没有的字段就显示 `—`；由回执时间反推的值标 `inferred=True`，
页面会给它加 `~` 前缀并写明依据（见 docs/webui-design.md §4.3）。
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .. import experiment as experiment_machine
from .. import phases
from .. import steps
from .facts import HEAVY_STATE_KEYS, env_payload, env_str, json_bytes

# 交互链里"一条消息属于哪一类"：只有真正会有人等的才需要配对。
REQUEST_KINDS = ("ACTION", "COMMAND", "DIRECT", "TASK_MESSAGE")
REPLY_KINDS = ("EVENT", "COMPLETION")

# 账本 `waits[*].state` 的四种取值（waits.py）。
WAIT_PENDING = "pending"
WAIT_ANSWERED = "answered"
WAIT_CANCELLED = "cancelled"
WAIT_EXPIRED = "expired"

# 这些角色是 run 自己的模块入口（`state.roles` 里出现），其余是 subAgent 邮箱。
MODULE_ROLE_KEYS = (
    "eval_module",
    "experience_module",
    "resource_module",
    "compare_module",
)


# ----------------------------------------------------------------------
# 时间与标签
# ----------------------------------------------------------------------


def parse_iso(text: Any) -> datetime | None:
    """ISO 时间串 -> datetime（带时区）；解析不了返回 None。"""
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def local_text(moment: datetime | None, *, with_date: bool = False) -> str:
    if moment is None:
        return "—"
    local = moment.astimezone()
    return local.strftime("%m-%d %H:%M:%S" if with_date else "%H:%M:%S")


def ago_text(seconds: float | None) -> str:
    """`(秒) -> 3m12s`；负数（期限已过）也照实说。"""
    if seconds is None:
        return "—"
    total = int(abs(seconds))
    if total < 60:
        return f"{total}s" if seconds >= 0 else f"-{total}s"
    minutes, rest = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{rest:02d}s" if seconds >= 0 else f"-{minutes}m{rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if seconds >= 0 else f"-{hours}h{minutes:02d}m"


def stage_label(name: Any) -> str:
    """阶段名 -> 中文名（从状态类取，不另写一份表）。"""
    text = str(name or "")
    state_cls = phases.RunMachine.states.get(text)
    return getattr(state_cls, "label", "") if state_cls else text


def step_label(step: Any) -> str:
    """实验步骤名 -> 中文名。"""
    text = str(step or "")
    state_cls = experiment_machine.ExperimentMachine.states.get(text)
    return getattr(state_cls, "label", "") if state_cls else text


def status_kind(status: Any) -> str:
    """状态 -> 徽标颜色类（ok / warn / bad / dim / acc）。"""
    text = str(status or "")
    if text in ("ACTIVE", "running", "planned"):
        return "acc"
    if text in ("STOPPING", "queued"):
        return "warn"
    if text in ("STOPPED", "succeeded", "done"):
        return "ok"
    if text in ("FAILED", "failed", "cancelled"):
        return "bad"
    return "dim"


# ----------------------------------------------------------------------
# run 概览
# ----------------------------------------------------------------------


def run_head(state: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    """标题行要的几样东西：阶段、状态、轮次、更新了多久、契约版本、工作目录。"""
    moment = time.time() if now is None else float(now)
    updated = parse_iso(state.get("updated_at"))
    age = None if updated is None else moment - updated.timestamp()
    contract = state.get("contract") if isinstance(state.get("contract"), dict) else {}
    return {
        "run_id": state.get("run_id"),
        "stage": state.get("stage"),
        "stage_label": stage_label(state.get("stage")),
        "status": state.get("status"),
        "round": state.get("round"),
        "spec_version": state.get("spec_version"),
        "updated_at": local_text(updated, with_date=True),
        "age_seconds": age,
        "age_text": ago_text(age) if age is not None else "—",
        "workdir": state.get("workdir"),
        "workspace_mode": state.get("workspace_mode"),
        "contract_id": contract.get("project", {}).get("name") if isinstance(contract.get("project"), dict) else None,
        "contract_version": contract.get("version"),
        "stop_reason": state.get("stop_reason"),
        "end_status": state.get("end_status"),
    }


def stage_order() -> list[str]:
    """run 图里边的主线顺序 = 状态类的声明顺序（`SELECT_WORKDIR` 是拿不到 workdir 的兜底）。"""
    order = [name for name in phases.RunMachine.states if name not in phases.RunMachine.common_targets]
    order += [name for name in phases.RunMachine.common_targets if name in phases.RunMachine.states]
    order += [name for name in phases.RunMachine.terminals]
    return order


def visited_stages(state: dict[str, Any], incidents: Iterable[dict[str, Any]], waits: Iterable[Any]) -> dict[str, str]:
    """哪些阶段走过了，以及"从什么痕迹看出来的"（`stage` / `wait` / `current`）。

    证据只有三处：当前阶段、事故记录里的 `stage`、在途/在案的等待记录里的 `step`。
    一个都没有的阶段就是"没走过"——不按顺序猜。

    `waits` 既接受 `wait_rows()` 出来的列表，也接受账本里的 `state["waits"]` 字典（传字典时取 values）。
    """
    wait_items = list(waits.values()) if isinstance(waits, dict) else list(waits)
    known = set(phases.RunMachine.states) | set(phases.RunMachine.terminals)
    marks: dict[str, str] = {}
    for item in incidents:
        stage = str(item.get("stage") or "")
        if stage in known:
            marks.setdefault(stage, "incident")
    for wait in wait_items:
        if not isinstance(wait, dict):
            continue
        step = str(wait.get("step") or "")
        if step in known:
            marks.setdefault(step, "wait")
    current = str(state.get("stage") or "")
    if current:
        marks[current] = "current"
    return marks


def stage_track(state: dict[str, Any], incidents: Iterable[dict[str, Any]], waits: Iterable[Any]) -> list[dict[str, Any]]:
    """阶段条：顺序 + 走过没走过 + 依据。"""
    marks = visited_stages(state, incidents, waits)
    current = str(state.get("stage") or "")
    # `SELECT_WORKDIR` 只是"拿不到 workdir 的调用方"的兜底；有 workdir 的 run 永远不会经过它，
    # 摆在阶段条里只会让人以为漏了一步。
    skipped = not state.get("workdir")
    rows: list[dict[str, Any]] = []
    for name in stage_order():
        evidence = marks.get(name)
        klass = "done" if evidence and evidence != "current" else ("doing" if evidence == "current" else "")
        if name in phases.RunMachine.terminals:
            klass = "done" if name == str(state.get("end_status") or "") else ("pause" if evidence else "")
        rows.append(
            {
                "name": name,
                "label": stage_label(name),
                "current": name == current,
                "visited": bool(evidence),
                "evidence": evidence,
                "klass": klass,
                "terminal": name in phases.RunMachine.terminals,
                "skipped": name == "SELECT_WORKDIR" and not skipped,
                # 公共出边（`STOPPING`）：任何阶段都可能被叫停/失败，它不是流水线的一站
                "branch": name in phases.RunMachine.common_targets,
            }
        )
    return rows


def waiting_summary(state: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    """在途等待的三条统计：在途几条、其中阻塞收场几条、已过期没人处理几条。"""
    moment = time.time() if now is None else float(now)
    waits = _waits(state)
    pending = [item for item in waits if item.get("state") == WAIT_PENDING]
    overdue = [
        item
        for item in pending
        if float(item.get("deadline") or 0.0) > 0 and float(item["deadline"]) <= moment
    ]
    return {
        "pending": len(pending),
        "gating": len([item for item in pending if item.get("gating")]),
        "overdue": len(overdue),
        "total": len(waits),
    }


def champion_id(state: dict[str, Any]) -> str:
    """当前最优是谁。账本里 `main_exp` 有两种形态：一份基线样子的**记录**（`exp_id/exp_dir/summary`），
    或者一个实验编号字符串（老版本）。两种都认，认不出来就说空。
    """
    main_exp = state.get("main_exp")
    if isinstance(main_exp, dict):
        exp_id = main_exp.get("exp_id")
        if isinstance(exp_id, str) and exp_id:
            return exp_id
        exp_dir = main_exp.get("exp_dir")
        if isinstance(exp_dir, str) and exp_dir:
            return Path(exp_dir).name.split("_")[0]
        return ""
    return str(main_exp or "")


def record_digest(record: Any) -> str:
    """一份"基线样子的记录"能说的三件事（`summary` 里有的才说，没有就空）。"""
    if not isinstance(record, dict):
        return ""
    summary = record.get("summary") if isinstance(record.get("summary"), dict) else {}
    parts: list[str] = []
    if summary.get("status"):
        parts.append(str(summary["status"]))
    if isinstance(summary.get("best_qps_per_card"), (int, float)):
        parts.append(f"最优 {float(summary['best_qps_per_card']):.4f} qps/卡")
    if summary.get("target_reached") is not None:
        parts.append("达标" if summary.get("target_reached") else "未达标")
    if not parts and record.get("exp_id"):
        parts.append(str(record["exp_id"]))
    return " · ".join(parts)


def run_kpis(state: dict[str, Any], *, incidents: Iterable[dict[str, Any]], now: float | None = None) -> list[dict[str, Any]]:
    """概览第一屏的几块 KPI。全部照抄账本字段，不做换算。"""
    moment = time.time() if now is None else float(now)
    experiments = _experiments(state)
    live = [exp for exp in experiments.values() if exp.get("status") not in experiment_machine.TERMINAL_STATUSES]
    done = [exp for exp in experiments.values() if exp.get("status") in experiment_machine.TERMINAL_STATUSES]
    waiting = waiting_summary(state, now=moment)
    baseline = state.get("baseline") if isinstance(state.get("baseline"), dict) else {}
    champion = champion_id(state)
    champion_record = state.get("main_exp") if isinstance(state.get("main_exp"), dict) else {}
    current = experiments.get(champion) or {}
    unacked = list(incident_rows(state, incidents, include_acked=False))
    return [
        {
            "key": "阶段",
            "value": stage_label(state.get("stage")),
            "sub": f"{state.get('stage') or '—'} · 轮次 {state.get('round', 0)}",
            "kind": status_kind(state.get("status")),
        },
        {
            "key": "当前最优",
            "value": champion or "—",
            "sub": record_digest(champion_record) or (_verdict_text(current) if current else "账本里 main_exp 为空"),
            "kind": "info",
        },
        {
            "key": "基线",
            "value": baseline.get("exp_id") or "—",
            "sub": record_digest(baseline) or "基线还没建立（BASELINE 阶段会写它）",
            "kind": "dim",
        },
        {
            "key": "实验",
            "value": f"{len(experiments)}",
            "sub": f"在跑 {len(live)} · 已终态 {len(done)}",
            "kind": "dim",
        },
        {
            "key": "在途等待",
            "value": f"{waiting['pending']}",
            "sub": f"阻塞 {waiting['gating']} · 已过期 {waiting['overdue']}",
            "kind": "bad" if waiting["overdue"] else "dim",
        },
        {
            "key": "未处理事故",
            "value": f"{len(unacked)}",
            "sub": f"全部 {len(list(incidents))} 条（含已确认）",
            "kind": "bad" if unacked else "ok",
        },
    ]


def _verdict_text(exp: dict[str, Any]) -> str:
    parts = []
    if exp.get("verdict"):
        parts.append(f"verdict {exp['verdict']}")
    if exp.get("decision"):
        parts.append(f"decision {exp['decision']}")
    if not parts:
        parts.append(f"步骤 {step_label(exp.get('step'))}")
    return " · ".join(parts)


def state_size(state: dict[str, Any]) -> dict[str, Any]:
    """账本里那些"会一直长"的大块：只报条数和字节数，不展开。"""
    rows = []
    for key in HEAVY_STATE_KEYS:
        value = state.get(key)
        if isinstance(value, dict):
            rows.append({"key": key, "count": len(value), "bytes": json_bytes(value)})
    return {"entries": rows, "bytes": json_bytes(state)}


# ----------------------------------------------------------------------
# 等待簿
# ----------------------------------------------------------------------


def _waits(state: dict[str, Any]) -> list[dict[str, Any]]:
    waits = state.get("waits")
    return [item for item in waits.values() if isinstance(item, dict)] if isinstance(waits, dict) else []


# 一条等待"在等什么"的人话说法：agent 任务 / 模块调用 / 问人。
WAIT_KIND_LABEL = {
    "agent": "等 subAgent 干活",
    "module": "等模块回执",
    "human": "等人回答",
}


def wait_objective(message: str) -> str:
    """这条消息要对方做什么（取消息定义里的 `objective` 中文说明；取不到就空）。"""
    spec = steps.REGISTRY.get(str(message or ""))
    objective = getattr(spec, "objective", "") if spec is not None else ""
    return str(objective or "")


def wait_rows(state: dict[str, Any], *, now: float | None = None) -> list[dict[str, Any]]:
    """等待簿的一行：谁在等、等什么、发到哪、还剩多久、第几次、是不是阻塞收场。

    时间全用账本里保存的 epoch（`sent_at` / `deadline`），它们是精确值——只有"发出时所在步骤"
    在等待结束后仍保留（`waits.finish` 只丢 `sent/spec/io_spec`），所以这里几乎没有推断。
    """
    moment = time.time() if now is None else float(now)
    rows: list[dict[str, Any]] = []
    for wait in _waits(state):
        sent = wait.get("sent") if isinstance(wait.get("sent"), dict) else {}
        sent_at = float(wait.get("sent_at") or 0.0)
        deadline = float(wait.get("deadline") or 0.0)
        pending = wait.get("state") == WAIT_PENDING
        # 已结束的等待不再谈"还剩多久"：`finish()` 只丢大字段，`deadline` 还在账本里，
        # 直接拿它减现在会算出"-8h14m"这种把人吓一跳的数。
        era = (deadline - moment) if (pending and deadline > 0) else None
        if pending:
            remaining_text = ago_text(era) if era is not None else "无期限"
        else:
            remaining_text = f'已结束（{wait.get("state") or "?"}）'
        purpose = wait.get("message") or wait.get("message_type") or "—"
        operation = env_str(env_payload(sent), "operation") if sent else ""
        objective = wait_objective(str(wait.get("message") or ""))
        kind_label = WAIT_KIND_LABEL.get(str(wait.get("kind") or ""), str(wait.get("kind") or "—"))
        waited = (moment - sent_at) if sent_at else None
        if pending:
            summary = (
                f'{wait.get("owner") or "run"} 在等 {sent.get("recipient") or "对方"} '
                f'把「{objective or purpose}」做完'
                f'（{kind_label} · 第 {wait.get("attempts")}/{wait.get("max_attempts")} 次 · '
                f'{"还剩 " + (remaining_text) if era is not None else "无期限"}）'
            )
        else:
            summary = (
                f'{wait.get("owner") or "run"} 等过 {sent.get("recipient") or "对方"} 的'
                f'「{objective or purpose}」——{remaining_text}'
            )
        rows.append(
            {
                "id": wait.get("id"),
                "kind": wait.get("kind"),
                "owner": wait.get("owner"),
                "message": wait.get("message"),
                "message_type": wait.get("message_type"),
                "operation": operation,
                "objective": objective,
                "kind_label": kind_label,
                "waited": waited,
                "waited_text": ago_text(waited) if waited is not None else "—",
                "summary": summary,
                "purpose": f"{purpose} · {operation}" if operation else purpose,
                "step": wait.get("step"),
                "step_label": stage_label(wait.get("step")),
                "to": sent.get("recipient") if sent else None,
                "sent_at": sent_at,
                "sent_text": local_text(datetime.fromtimestamp(sent_at, timezone.utc)) if sent_at else "—",
                "deadline": deadline,
                "remaining": era,
                "remaining_text": remaining_text,
                "attempts": wait.get("attempts"),
                "max_attempts": wait.get("max_attempts"),
                "state": wait.get("state"),
                "gating": bool(wait.get("gating")),
                "outer": bool(wait.get("outer")),
                "bound": bool(wait.get("bound")),
                "on_reply": wait.get("on_reply"),
                "late_replies": int(wait.get("late_replies") or 0),
                "pending": pending,
                "overdue": pending and deadline > 0 and deadline <= moment,
                "sent": sent or None,
                "spec_version": (wait.get("spec") or {}).get("id") if isinstance(wait.get("spec"), dict) else None,
                "state_version": wait.get("state_version"),
            }
        )
    rows.sort(key=lambda item: (not item["pending"], item["sent_at"]))
    return rows


# ----------------------------------------------------------------------
# 实验
# ----------------------------------------------------------------------


def _experiments(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    experiments = state.get("experiments")
    return {str(k): v for k, v in experiments.items() if isinstance(v, dict)} if isinstance(experiments, dict) else {}


def experiment_rows(state: dict[str, Any]) -> list[dict[str, Any]]:
    """实验列表：一台实验一行，字段全部照抄（`verdict/decision` 是 compare 给的，不重算）。

    两个"最优"要分清，否则界面上会自相矛盾：
    - `champion`：账本 `main_exp` 指向的那台（**账本自己的"当前最优"指针**，合并前可能还停在基线）；
    - `best_adopted`：`决定=ADOPT` 的实验里单卡 QPS 最高的那台（看板 KPI 用的就是这个）。
    两个标记各自有名字，页面上分别写成 `main_exp` 和「采纳最优」。
    """
    rows: list[dict[str, Any]] = []
    champion = champion_id(state)
    adopted = [
        (exp_id, _best_point(exp.get("final_record")))
        for exp_id, exp in _experiments(state).items()
        if str(exp.get("decision") or "") == "ADOPT"
    ]
    adopted = [(exp_id, point) for exp_id, point in adopted if point.get("qps") is not None]
    adopted.sort(key=lambda item: item[1]["qps"], reverse=True)
    best_adopted = adopted[0][0] if adopted else ""
    for exp_id, exp in _experiments(state).items():
        allocation = exp.get("allocation") if isinstance(exp.get("allocation"), dict) else {}
        compare = exp.get("compare") if isinstance(exp.get("compare"), dict) else {}
        profiles = exp.get("profiles") if isinstance(exp.get("profiles"), dict) else {}
        final_record = exp.get("final_record") if isinstance(exp.get("final_record"), dict) else {}
        concurrencies = exp.get("concurrencies") or final_record.get("concurrencies")
        best = _best_point(final_record)
        rows.append(
            {
                "exp_id": exp_id,
                "champion": exp_id == champion,
                "best_adopted": exp_id == best_adopted,
                "kind": exp.get("kind"),
                "round": exp.get("round"),
                "title": exp.get("title"),
                "status": exp.get("status"),
                "status_kind": status_kind(exp.get("status")),
                "step": exp.get("step"),
                "step_label": step_label(exp.get("step")),
                "cards": exp.get("cards"),
                "card_count": allocation.get("card_count"),
                "alloc_id": allocation.get("alloc_id"),
                "endpoint": exp.get("endpoint"),
                "concurrencies": concurrencies,
                "best_qps": best.get("qps"),
                "best_ttft": best.get("ttft"),
                "best_tpot": best.get("tpot"),
                "best_concurrency": best.get("concurrency"),
                "verdict": exp.get("verdict"),
                "decision": exp.get("decision"),
                "target_reached": exp.get("target_reached"),
                "profiles": sorted(profiles),
                "baseline_exp_id": exp.get("baseline_exp_id"),
                "exp_dir": exp.get("exp_dir"),
                "error": exp.get("error"),
                "abort_reason": exp.get("abort_reason"),
                "final_status": exp.get("final_status"),
                "cited": list(exp.get("cited_experiences") or []),
                "failure_tags": list(exp.get("failure_tags") or []),
                "compare_reasons": compare.get("reasons") or [],
                "threshold_qps_per_card": compare.get("threshold_qps_per_card"),
                # 实验卡（账本里存着 SE 出的那张卡；`card_file` 指向 cycles/round_N/cards/*.md 原文）
                "card_data": exp.get("card") if isinstance(exp.get("card"), dict) else {},
            }
        )
    rows.sort(key=lambda item: (item["round"] or 0, item["exp_id"]))
    return rows


# ----------------------------------------------------------------------
# 事故
# ----------------------------------------------------------------------


def incident_rows(
    state: dict[str, Any],
    incidents: Iterable[dict[str, Any]],
    *,
    severity: str | None = None,
    include_acked: bool = False,
) -> list[dict[str, Any]]:
    """事故列表：`incidents.jsonl` 是全量权威，`incident_acks` 决定确认状态。"""
    acked = {str(item) for item in (state.get("incident_acks") or [])}
    streaks = state.get("failure_streaks") if isinstance(state.get("failure_streaks"), dict) else {}
    rows: list[dict[str, Any]] = []
    for item in incidents:
        incident_id = str(item.get("incident_id") or "")
        is_acked = incident_id in acked
        if not include_acked and is_acked:
            continue
        if severity and item.get("severity") != severity:
            continue
        rows.append(
            {
                "incident_id": incident_id,
                "at": parse_iso(item.get("occurred_at")),
                "at_text": local_text(parse_iso(item.get("occurred_at")), with_date=True),
                "severity": item.get("severity"),
                "source": item.get("source"),
                "action": item.get("action"),
                "error": item.get("error"),
                "error_type": item.get("error_type"),
                "impact": item.get("impact"),
                "next": item.get("next"),
                "exp_id": item.get("exp_id"),
                "stage": item.get("stage"),
                "step": item.get("step"),
                "message_type": item.get("message_type"),
                "call_id": item.get("call_id"),
                "attempt": item.get("attempt"),
                "max_attempts": item.get("max_attempts"),
                "acked": is_acked,
                "streak": streaks.get(str(item.get("source") or "")),
                "detail": item.get("detail") if isinstance(item.get("detail"), dict) else {},
            }
        )
    rows.reverse()  # 新的在前
    return rows


def incident_groups(state: dict[str, Any], incidents: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按三级分组（一级一块，不混排）。"""
    groups = []
    for severity in ("fatal", "retryable", "bypass"):
        rows = incident_rows(state, incidents, severity=severity, include_acked=True)
        groups.append(
            {
                "severity": severity,
                "rows": rows,
                "unacked": len([row for row in rows if not row["acked"]]),
                "total": len(rows),
            }
        )
    return groups


def repair_rows(repairs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """修复账本逐条转述（新的在前）：修了什么、归谁的责、在哪个分支、怎么验的。

    照抄字段，不补默认值、不判"修得好不好"——`blame` / `level` / `status` 都是账本里写的原话。
    """
    rows: list[dict[str, Any]] = []
    for item in repairs:
        if not isinstance(item, dict):
            continue
        where = item.get("where") if isinstance(item.get("where"), dict) else {}
        branch = str(item.get("branch") or "")
        commit = str(item.get("commit") or "")
        rows.append(
            {
                "repair_id": str(item.get("repair_id") or "—"),
                "at": parse_iso(item.get("at")),
                "at_text": local_text(parse_iso(item.get("at")), with_date=True),
                "blame": str(item.get("blame") or ""),
                "level": str(item.get("level") or ""),
                "status": str(item.get("status") or ""),
                "symptom": str(item.get("symptom") or ""),
                "cause": str(item.get("cause") or ""),
                "action": str(item.get("action") or ""),
                "verification": str(item.get("verification") or ""),
                "resumed": str(item.get("resumed") or ""),
                "files": [str(one) for one in (item.get("files") or [])],
                "branch": branch,
                "commit": commit,
                "branch_text": f"{branch} @ {commit}" if branch and commit else (branch or commit or "—"),
                "where_text": " / ".join(
                    str(value)
                    for value in (where.get("stage"), where.get("exp_id"), where.get("step"), where.get("message_type"))
                    if value
                )
                or "—",
                "incident_ids": [str(one) for one in (where.get("incident_ids") or [])],
                "state_changes": item.get("state_changes") if isinstance(item.get("state_changes"), list) else [],
                "operator": str(item.get("operator") or ""),
                "warnings": [str(one) for one in (item.get("warnings") or [])],
            }
        )
    rows.reverse()
    return rows


def repair_summary(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """一眼能看的那几个数：几条、几条是代码修复、几条不是我们的问题、在哪些分支上。"""
    items = list(rows)
    return {
        "total": len(items),
        "by_code": len([item for item in items if item["level"] == "L2"]),
        "by_env": len([item for item in items if item["blame"] == "env"]),
        "by_state": len([item for item in items if item["level"] == "L3"]),
        "unfinished": len([item for item in items if item["status"] in {"open", "escalated"}]),
        "branches": sorted({item["branch"] for item in items if item["branch"]}),
    }


# ----------------------------------------------------------------------
# 总线
# ----------------------------------------------------------------------


def bus_rows(
    state: dict[str, Any],
    *,
    roles: Iterable[str],
    inbox: dict[str, list[dict[str, Any]]],
    cursors: dict[str, dict[str, Any]],
    attempts: dict[str, dict[str, Any]],
    dead_letters: dict[str, list[dict[str, Any]]],
    registered: dict[str, dict[str, Any]],
    log_tails: dict[str, list[str]],
    now: float | None = None,
) -> list[dict[str, Any]]:
    """总线矩阵：每角色 一行——未读、条数、重试、死信、谁在处理、多久超时。"""
    moment = time.time() if now is None else float(now)
    state_roles = state.get("roles") if isinstance(state.get("roles"), dict) else {}
    by_role = _role_purpose(state_roles)
    rows: list[dict[str, Any]] = []
    for role in roles:
        messages = inbox.get(role) or []
        cursor = cursors.get(role) or {}
        unread = _unread_count(messages, cursor)
        last = messages[-1] if messages else {}
        last_at = parse_iso(last.get("created_at"))
        handler = registered.get(role)
        rows.append(
            {
                "role": role,
                "purpose": by_role.get(role, ""),
                "total": len(messages),
                "unread": unread,
                "cursor_position": cursor.get("position"),
                "cursor_offset": cursor.get("offset"),
                "acked_out_of_order": len(cursor.get("acked") or []),
                "last_type": last.get("message_type"),
                "last_from": last.get("actor"),
                "last_at": last_at,
                "last_text": local_text(last_at, with_date=True) if last_at else "—",
                "last_age": ago_text(moment - last_at.timestamp()) if last_at else "—",
                "attempts": len(attempts.get(role) or {}),
                "attempt_rows": _attempt_rows(attempts.get(role) or {}),
                "dead_letters": len(dead_letters.get(role) or []),
                "dead_rows": (dead_letters.get(role) or [])[-5:],
                "registered": bool(handler),
                "entrypoint": (handler or {}).get("entrypoint"),
                "mode": (handler or {}).get("mode") or "—",
                "timeout": (handler or {}).get("timeout"),
                "max_attempts": (handler or {}).get("max_attempts"),
                "log_tail": log_tails.get(role) or [],
                "unread_ids": [item.get("message_id") for item in messages[max(0, len(messages) - unread):]] if unread else [],
            }
        )
    rows.sort(key=lambda item: (not item["unread"], item["role"]))
    return rows


def _role_purpose(state_roles: dict[str, Any]) -> dict[str, str]:
    """角色邮箱名 -> 它在 `state.roles` 里叫什么（给人看"这个邮箱是谁"）。"""
    out: dict[str, str] = {}
    for key, value in state_roles.items():
        if isinstance(value, str) and value:
            out.setdefault(value, str(key))
    return out


def _unread_count(messages: list[dict[str, Any]], cursor: dict[str, Any]) -> int:
    """未读 = 游标之后、且不在"乱序已确认"名单里的行数。

    不调 `FileMailbox.unread_count`：那个会取 `.mailbox.lock`，观察台不该跟 worker 抢锁。
    """
    position = int(cursor.get("position") or 0)
    acked = {str(item) for item in (cursor.get("acked") or [])}
    tail = messages[position:] if position <= len(messages) else []
    return len([item for item in tail if str(item.get("message_id") or "") not in acked])


def _attempt_rows(attempts: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for message_id, item in attempts.items():
        if isinstance(item, dict):
            rows.append(
                {
                    "message_id": message_id,
                    "attempts": item.get("attempts"),
                    "error": item.get("error"),
                    "at": item.get("at") or item.get("updated_at"),
                }
            )
    rows.sort(key=lambda row: str(row.get("at") or ""))
    return rows[-5:]


# ----------------------------------------------------------------------
# 交互链
# ----------------------------------------------------------------------


def chain_items(
    state: dict[str, Any],
    messages: Iterable[dict[str, Any]],
    *,
    now: float | None = None,
    limit: int = 300,
) -> list[dict[str, Any]]:
    """把邮箱里的信封按时间排成一条链，并给每条请求配它的回执。

    配对键的顺序（与模块实际回执方式一致）：`correlation_id` / `causation_id` /
    `payload.call_id` / 同一 `task_id`。配不到就说"仍在等"或"不等了"，不猜。
    """
    moment = time.time() if now is None else float(now)
    envelopes = [item for item in messages if isinstance(item, dict)]
    envelopes.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("message_id") or "")))
    requests = [item for item in envelopes if str(item.get("kind") or "") in REQUEST_KINDS]
    replies = [item for item in envelopes if str(item.get("kind") or "") in REPLY_KINDS]

    by_id = {env_str(item, "message_id"): item for item in envelopes if env_str(item, "message_id")}
    request_call: dict[str, str] = {}
    request_task: dict[str, str] = {}
    for item in requests:
        message_id = env_str(item, "message_id")
        call_id = env_str(env_payload(item), "call_id")
        if call_id:
            request_call.setdefault(call_id, message_id)
        task_id = env_str(item, "task_id")
        if task_id:
            request_task.setdefault(task_id, message_id)

    reply_of: dict[str, dict[str, Any]] = {}
    for reply in replies:
        target = _claim(reply, request_call, request_task, by_id)
        if target:
            reply_of[target] = reply

    waits = {str(item.get("id") or ""): item for item in _waits(state)}
    rows: list[dict[str, Any]] = []
    previous_at: datetime | None = None
    for item in envelopes:
        kind_text = str(item.get("kind") or "")
        message_id = env_str(item, "message_id")
        at = parse_iso(item.get("created_at"))
        payload = env_payload(item)
        is_request = kind_text in REQUEST_KINDS
        reply = reply_of.get(message_id) if is_request else None
        wait = None
        if is_request:
            wait_id = env_str(item, "task_id") or env_str(payload, "call_id")
            wait = waits.get(wait_id)
        wait_for_reply = None
        if not is_request:
            target = _claim(item, request_call, request_task, by_id)
            wait_for_reply = by_id.get(target or "")
        result, result_kind = _result_text(
            item,
            reply=reply,
            request=wait_for_reply,
            wait=wait,
            now=moment,
        )
        rows.append(
            {
                "n": len(rows) + 1,
                "message_id": message_id,
                "at": at,
                "at_text": local_text(at, with_date=True) if at else "—",
                "gap_text": _gap_text(previous_at, at),
                "stage": _chain_stage(item, wait, state),
                "subject": _chain_subject(item, state),
                "actor": env_str(item, "actor") or "—",
                "recipient": env_str(item, "recipient") or "—",
                "kind": kind_text,
                "message_type": env_str(item, "message_type"),
                "operation": env_str(payload, "operation"),
                "purpose": _purpose(item, payload),
                "payload_summary": _payload_summary(payload),
                "result": result,
                "result_kind": result_kind,
                "artifact": f"{item.get('_role') or '?'}/inbox.jsonl",
                "role": item.get("_role"),
                "reply_message_id": env_str(reply, "message_id") if reply else None,
                "request_message_id": env_str(wait_for_reply, "message_id") if wait_for_reply else None,
                "wait_id": (wait or {}).get("id") or (env_str(item, "task_id") or env_str(payload, "call_id")),
                "duration_text": _duration_text(item, reply, wait_for_reply),
                "inferred_stage": bool(_chain_stage(item, wait, state).startswith("~")),
                "payload": payload,
                "envelope": item,
            }
        )
        if at is not None:
            previous_at = at
    return rows[-limit:]


def _claim(
    reply: dict[str, Any],
    request_call: dict[str, str],
    request_task: dict[str, str],
    by_id: dict[str, dict[str, Any]],
) -> str | None:
    """一条回执在认领哪条请求。"""
    for key in ("correlation_id", "causation_id"):
        value = env_str(reply, key)
        if value and value in by_id:
            return value
    call_id = env_str(env_payload(reply), "call_id")
    if call_id and call_id in request_call:
        return request_call[call_id]
    task_id = env_str(reply, "task_id")
    if task_id and task_id in request_task:
        return request_task[task_id]
    return None


def _result_text(
    item: dict[str, Any],
    *,
    reply: dict[str, Any] | None,
    request: dict[str, Any] | None,
    wait: dict[str, Any] | None,
    now: float,
) -> tuple[str, str]:
    """这条消息的结果，只用五种说法（`ok` / `bad` / `wait` / `muted` / `late`）。"""
    kind_text = str(item.get("kind") or "")
    if reply is not None:
        reply_type = env_str(reply, "message_type")
        status = env_str(reply, "status")
        bad = reply_type.endswith(".failed") or reply_type.endswith("module_failed") or status == "failed"
        text = f"失败回执：{reply_type}" if bad else f"已回：{reply_type}"
        if status and not bad:
            text += f"（{status}）"
        if wait is not None and wait.get("state") == WAIT_ANSWERED and int(wait.get("late_replies") or 0):
            return f"{text}（迟到 {wait['late_replies']} 次）", "late"
        return text, "bad" if bad else "ok"
    if kind_text in REPLY_KINDS:
        return (f"回执：{env_str(item, 'message_type')}", "muted") if request else ("无对应请求（迟到回执）", "late")
    if wait is not None:
        state_text = str(wait.get("state") or "")
        if state_text == WAIT_PENDING:
            deadline = float(wait.get("deadline") or 0.0)
            era = deadline - now if deadline > 0 else None
            return (
                f"仍在等（剩 {ago_text(era) if era is not None else '无期限'}"
                f"，第 {wait.get('attempts')}/{wait.get('max_attempts')} 次）",
                "wait",
            )
        return f"不等了（{state_text}）", "muted"
    return "无回执（不在等待簿里）", "muted"


def _duration_text(
    item: dict[str, Any], reply: dict[str, Any] | None, request: dict[str, Any] | None
) -> str | None:
    """请求 → 回执 的间隔（请求行显示）；回执行显示"距请求"。"""
    if reply is not None:
        start, end = parse_iso(item.get("created_at")), parse_iso(reply.get("created_at"))
        return _between(start, end)
    if request is not None:
        start, end = parse_iso(request.get("created_at")), parse_iso(item.get("created_at"))
        return _between(start, end)
    return None


def _between(start: datetime | None, end: datetime | None) -> str | None:
    if start is None or end is None:
        return None
    seconds = (end - start).total_seconds()
    return ago_text(seconds) if seconds >= 0 else f"-{ago_text(-seconds)}"


def _gap_text(previous: datetime | None, current: datetime | None) -> str:
    if previous is None or current is None:
        return "—"
    seconds = (current - previous).total_seconds()
    return ago_text(seconds) if seconds >= 0 else f"-{ago_text(-seconds)}"


def _chain_stage(item: dict[str, Any], wait: dict[str, Any] | None, state: dict[str, Any]) -> str:
    """这条消息发生在哪一步：先看等待记录里的 `step`（精确），否则用当前阶段并标 `~`。"""
    step = str((wait or {}).get("step") or "")
    if step:
        label = stage_label(step) if step in phases.RunMachine.states else step_label(step)
        return label if label != step else step
    payload = env_payload(item)
    exp_id = env_str(payload, "exp_id")
    if exp_id:
        exp = _experiments(state).get(exp_id) or {}
        label = step_label(exp.get("step"))
        if label:
            return f"~{exp_id}/{label}"
    stage = stage_label(state.get("stage"))
    return f"~{stage}" if stage else "—"


def _chain_subject(item: dict[str, Any], state: dict[str, Any]) -> str:
    """这条消息说的是谁的事：某个实验、卡池、契约、还是 run 自己。"""
    payload = env_payload(item)
    exp_id = env_str(payload, "exp_id")
    if exp_id:
        return exp_id
    message_type = env_str(item, "message_type")
    if message_type.startswith("resource."):
        return "卡池"
    if message_type in ("se.align_contract", "cmd.resource.changed"):
        return "契约" if message_type == "se.align_contract" else "卡池"
    if message_type.startswith("experience."):
        return "经验"
    if str(payload.get("interaction_kind") or "") == "experience.review":
        return "经验人评"
    return "run"


def _purpose(item: dict[str, Any], payload: dict[str, Any]) -> str:
    """这条消息要做的事：`message_type` +（agent 任务）`operation` +（模块调用）`call_id`。"""
    message_type = env_str(item, "message_type") or "—"
    parts = [message_type]
    operation = env_str(payload, "operation")
    if operation:
        parts.append(operation)
    call_id = env_str(payload, "call_id")
    if call_id:
        parts.append(call_id)
    interaction = env_str(payload, "interaction_kind")
    if interaction:
        parts.append(interaction)
    return " · ".join(parts)


def _payload_summary(payload: dict[str, Any], *, limit: int = 200) -> str:
    """payload 的一句话摘要：先给键名，再给短值（完整内容在抽屉里）。"""
    if not payload:
        return "—"
    keys = sorted(payload)
    pairs = []
    for key in keys[:8]:
        value = payload[key]
        pairs.append(f"{key}={_short_value(value)}")
    text = " · ".join(pairs)
    if len(keys) > 8:
        text += f" · …共 {len(keys)} 个键"
    return text if len(text) <= limit else text[:limit] + "…"


def _short_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return f"{type(value).__name__}({len(value)})"
    text = str(value)
    return text if len(text) <= 40 else text[:40] + "…"


# ----------------------------------------------------------------------
# 经验与人评（`experience` 模块的数据，只读转述）
# ----------------------------------------------------------------------

# 条目状态 -> 中文说法（状态机见 DESIGN §20.5；观察台只转述，不改）。
EXPERIENCE_STATUS_LABEL = {
    "draft": "草稿",
    "submitted": "已提交",
    "pending_review": "待评",
    "accepted": "已接受",
    "rejected": "已拒绝",
    "retired": "已退休",
    "project_accepted": "超时·项目内可用",
    "patch_pending": "提案未落盘",
}
EXPERIENCE_STATUS_KIND = {
    "draft": "dim",
    "submitted": "info",
    "pending_review": "warn",
    "accepted": "ok",
    "rejected": "bad",
    "retired": "dim",
    "project_accepted": "info",
    "patch_pending": "warn",
}
KIND_LABEL_CN = {"execution": "执行经验", "optimization": "调优经验", "process": "流程改进"}


def _first_sentence(text: Any, limit: int = 90) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return "—"
    for mark in ("。", "；", ". "):
        cut = raw.find(mark)
        if 0 < cut <= limit:
            return raw[: cut + 1]
    return raw if len(raw) <= limit else raw[:limit] + "…"


def experience_rows(
    entries: Iterable[dict[str, Any]],
    *,
    citations: Iterable[dict[str, Any]] = (),
    now: float | None = None,
) -> list[dict[str, Any]]:
    """经验条目一行一条，字段照抄 front matter；引用次数来自 `.events/citations.jsonl`。"""
    moment = time.time() if now is None else float(now)
    per_entry: dict[str, int] = {}
    cited_by: dict[str, set[str]] = {}
    for event in citations:
        ids = event.get("experience_ids")
        if not isinstance(ids, list):
            single = event.get("experience_id")
            ids = [single] if isinstance(single, str) else []
        for raw in ids:
            key = str(raw)
            per_entry[key] = per_entry.get(key, 0) + 1
            if event.get("exp_id"):
                cited_by.setdefault(key, set()).add(str(event["exp_id"]))
    rows: list[dict[str, Any]] = []
    for entry in entries:
        experience_id = str(entry.get("experience_id") or entry.get("_name") or "")
        created = parse_iso(entry.get("created_at"))
        status = str(entry.get("status") or "")
        promotion = entry.get("promotion") if isinstance(entry.get("promotion"), dict) else {}
        incomplete = entry.get("incomplete")
        rows.append(
            {
                "id": experience_id,
                "kind": str(entry.get("kind") or entry.get("_kind_dir") or ""),
                "kind_label": KIND_LABEL_CN.get(str(entry.get("kind") or entry.get("_kind_dir")), str(entry.get("kind") or "")),
                "status": status,
                "status_label": EXPERIENCE_STATUS_LABEL.get(status, status or "—"),
                "status_kind": EXPERIENCE_STATUS_KIND.get(status, "dim"),
                "project_visible": entry.get("project_visible"),
                "shared_status": str(entry.get("shared_status") or ""),
                "promotion_status": str(promotion.get("status") or ""),
                "promotion_reason": str(promotion.get("reason") or ""),
                "review_id": str(entry.get("review_id") or ""),
                "review_expired": bool(entry.get("review_expired")),
                "review_expired_at": entry.get("review_expired_at"),
                "conclusion": str(entry.get("conclusion") or ""),
                "conclusion_short": _first_sentence(entry.get("conclusion")),
                "reason": str(entry.get("reason") or ""),
                "evidence": str(entry.get("evidence") or ""),
                "applies_when": str(entry.get("applies_when") or ""),
                "not_applies_when": str(entry.get("not_applies_when") or ""),
                "source": str(entry.get("source") or ""),
                "owner": str(entry.get("owner") or ""),
                "exp_id": str(entry.get("exp_id") or ""),
                "tags": list(entry.get("tags") or []),
                "incomplete": list(incomplete) if isinstance(incomplete, list) else [],
                "citations": per_entry.get(experience_id, 0),
                "cited_by_exps": sorted(cited_by.get(experience_id) or []),
                "created_at": created,
                "created_text": local_text(created, with_date=True) if created else "—",
                "age_text": ago_text(moment - created.timestamp()) if created else "—",
                "bytes": int(entry.get("_bytes") or 0),
                "body": str(entry.get("_body") or ""),
                "path": str(entry.get("_path") or ""),
            }
        )
    rows.sort(key=lambda item: (item["kind"], item["created_at"].timestamp() if item["created_at"] else 0))
    return rows


def experience_summary(rows: Iterable[dict[str, Any]], *, retrievals: Iterable[dict[str, Any]] = ()) -> dict[str, Any]:
    """概览：按 kind、按状态、未评与超时、引用与检索次数。

    入参是 `experience_rows()` 的**投影行**（不是原始 front matter）；字段缺失按"没有"处理，
    这样调用方传错对象时是少一条统计，而不是整页 500。
    """
    items = [row for row in rows if isinstance(row, dict)]
    by_kind: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for row in items:
        kind = str(row.get("kind") or "")
        status = str(row.get("status") or "")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        by_status[status] = by_status.get(status, 0) + 1
    retrieval_list = list(retrievals)
    hits = sum(len(event.get("hit_ids") or []) for event in retrieval_list if isinstance(event.get("hit_ids"), list))
    return {
        "total": len(items),
        "by_kind": by_kind,
        "by_status": by_status,
        "unreviewed": sum(
            1
            for row in items
            if row.get("status") in ("submitted", "pending_review", "project_accepted") or row.get("review_expired")
        ),
        "promoted": sum(1 for row in items if row.get("promotion_status") in ("promoted", "shared", "accepted")),
        "with_citations": sum(1 for row in items if row.get("citations")),
        "citations": sum(int(row.get("citations") or 0) for row in items),
        "retrievals": len(retrieval_list),
        "retrieval_hits": hits,
        "incomplete": sum(1 for row in items if row.get("incomplete")),
        "process": by_kind.get("process", 0),
    }


def review_rows(
    windows: dict[str, Any],
    packages: dict[str, Any],
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """人评窗口 + 评审包：`state["experience_reviews"]` 给状态与期限，`.reviews/*.json` 给内容摘要。"""
    moment = time.time() if now is None else float(now)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for review_id, package in packages.items():
        window = windows.get(review_id) if isinstance(windows, dict) else None
        window = window if isinstance(window, dict) else {}
        seen.add(review_id)
        rows.append(_review_row(review_id, window, package, moment))
    for review_id, window in (windows or {}).items():
        if review_id in seen or not isinstance(window, dict):
            continue
        rows.append(_review_row(review_id, window, {}, moment))
    rows.sort(key=lambda item: item["sort_key"], reverse=True)
    return rows


def _review_row(review_id: str, window: dict[str, Any], package: dict[str, Any], moment: float) -> dict[str, Any]:
    status = str(window.get("status") or package.get("status") or "")
    deadline = window.get("deadline")
    deadline_value = float(deadline) if isinstance(deadline, (int, float)) else None
    remaining = (deadline_value - moment) if deadline_value else None
    if not window:
        status_label, status_kind, deadline_text = "无窗口（只剩评审包）", "dim", "—"
    elif remaining is None:
        status_label, status_kind, deadline_text = (
            {"open": "进行中", "resolved": "已裁决", "timed_out": "已超时"}.get(status, status or "—"),
            {"open": "warn", "resolved": "ok", "timed_out": "dim"}.get(status, "dim"),
            "—",
        )
    else:
        status_label = {"open": "进行中", "resolved": "已裁决", "timed_out": "已超时"}.get(status, status or "—")
        status_kind = {"open": "warn", "resolved": "ok", "timed_out": "dim"}.get(status, "dim")
        deadline_text = (
            f"{ago_text(remaining)} 后到期" if remaining >= 0 else f"{ago_text(-remaining)} 前到期"
        )
    summary = package.get("summary") if isinstance(package.get("summary"), dict) else {}
    metrics = package.get("metrics") if isinstance(package.get("metrics"), dict) else {}
    trigger = package.get("trigger") if isinstance(package.get("trigger"), dict) else {}
    entries = package.get("entries")
    entry_count = len(entries) if isinstance(entries, list) else summary.get("total")
    entry_ids = [str(item) for item in (window.get("exp_ids") or []) if str(item).strip()]
    if not entry_ids and isinstance(entries, list):
        entry_ids = [
            str(entry.get("experience_id"))
            for entry in entries
            if isinstance(entry, dict) and entry.get("experience_id")
        ]
    by_kind = metrics.get("by_kind") if isinstance(metrics.get("by_kind"), dict) else {}
    metric_bits = []
    for kind, values in by_kind.items():
        if not isinstance(values, dict):
            continue
        hit = values.get("hit") if isinstance(values.get("hit"), dict) else {}
        metric_bits.append(
            f'{KIND_LABEL_CN.get(str(kind), str(kind))}：条目 {values.get("entries")}'
            f' · 引用 {values.get("citations")} · 采纳率 {values.get("adoption_rate")}'
            f' · 命中率 {hit.get("rate")}'
        )
    return {
        "review_id": review_id,
        "status": status,
        "status_label": status_label,
        "status_kind": status_kind,
        "deadline_text": deadline_text,
        "remaining": remaining,
        "overdue": bool(remaining is not None and remaining < 0),
        "trigger_text": " · ".join(
            str(item)
            for item in (
                trigger.get("run_id"),
                trigger.get("exp_id"),
                f'round {trigger.get("round")}' if trigger.get("round") is not None else None,
                trigger.get("source"),
            )
            if item not in (None, "")
        )
        or "—",
        "scope": str(package.get("scope") or "—"),
        "entry_count": entry_count,
        "entry_ids": entry_ids,
        "total": summary.get("total"),
        "conflicts": len(package.get("conflicts") or []) or summary.get("conflict_candidates"),
        "duplicates": len(package.get("duplicates") or []) or summary.get("duplicate_pairs"),
        "incomplete": summary.get("incomplete"),
        "retire": len(package.get("retire_suggestions") or []) or summary.get("retire_suggestions"),
        "metrics_text": "；".join(metric_bits),
        "generated_at": package.get("generated_at"),
        "library": package.get("library") if isinstance(package.get("library"), dict) else {},
        "has_package": bool(package),
        "sort_key": deadline_value or 0.0,
    }


def event_rows(events: Iterable[dict[str, Any]], *, limit: int = 20) -> list[dict[str, Any]]:
    """引用/检索事件流：新的在前。"""
    rows = []
    for event in events:
        at = parse_iso(event.get("at"))
        ids = event.get("experience_ids")
        if not isinstance(ids, list):
            single = event.get("experience_id")
            ids = [single] if isinstance(single, str) else []
        hit_ids = event.get("hit_ids")
        rows.append(
            {
                "at": at,
                "at_text": local_text(at, with_date=True) if at else "—",
                "actor": str(event.get("actor") or event.get("source_role") or ""),
                "run_id": str(event.get("run_id") or ""),
                "exp_id": str(event.get("exp_id") or ""),
                "role": str(event.get("role") or ""),
                "decision": str(event.get("decision") or ""),
                "declared": event.get("declared"),
                "kind": str(event.get("kind") or ""),
                "ids": [str(item) for item in (ids or [])],
                "hit_ids": [str(item) for item in (hit_ids or [])] if isinstance(hit_ids, list) else [],
                "statuses": event.get("statuses"),
            }
        )
    rows.sort(key=lambda item: item["at"].timestamp() if item["at"] else 0)
    return rows[-limit:][::-1]


def experience_text(row: dict[str, Any], *, include_body: bool = True) -> str:
    """一条经验的"可粘贴文本"：拷到聊天窗口/文档里也能直接读，不靠渲染。

    刻意用 Markdown 标题 + 全角冒号的纯文本：粘到哪里都还看得出层次；字段一条不缺、缺的就是"—"。
    """
    promotion = f'{row.get("promotion_status") or "—"}（{row.get("promotion_reason") or "无原因"}）'
    shared = "生效" if row.get("shared_status") == "shared" else "不生效（只在项目内）"
    visible = "生效" if row.get("project_visible") else "不生效"
    header = [
        f'# {row.get("kind_label") or row.get("kind") or "经验"} · {row.get("id") or ""}',
        "",
    ]
    if row.get("conclusion"):
        header.append(f'结论：{row["conclusion"]}')
        header.append("")
    facts = [
        ("状态", f'{row.get("status_label") or "—"}（{row.get("status") or "—"}）'),
        ("项目内检索", visible),
        ("hongteng 共享库", shared),
        ("提升", promotion),
        ("来源", " · ".join(str(item) for item in (row.get("exp_id"), row.get("owner"), row.get("source")) if item) or "—"),
        ("创建", row.get("created_text") or "—"),
        ("引用", f'{row.get("citations") or 0} 次'
                 + (f'（{", ".join(row.get("cited_by_exps") or [])}）' if row.get("cited_by_exps") else "")),
        ("人评", row.get("review_id") or ("已超时" if row.get("review_expired") else "—")),
        ("标签", ", ".join(row.get("tags") or []) or "—"),
        ("缺字段", ", ".join(row.get("incomplete") or []) or "—"),
    ]
    header.extend(f"- {key}：{value}" for key, value in facts)
    sections = [
        ("原因", row.get("reason")),
        ("适用条件", row.get("applies_when")),
        ("不适用条件", row.get("not_applies_when")),
        ("证据", row.get("evidence")),
    ]
    body = []
    for title, value in sections:
        text = str(value or "").strip()
        if not text:
            continue
        body.extend(["", f"## {title}", text])
    if include_body:
        raw = str(row.get("body") or "").strip()
        if raw:
            # 正文自己带标题（很多条目就是 `## 正文` 开头）就不再套一层，免得出现两个一样的标题
            body.extend(["", raw] if raw.startswith("#") else ["", "## 正文", raw])
    body.extend(["", "---", f'来源文件：{row.get("path") or "—"}'])
    return "\n".join(header + body).strip() + "\n"


# ----------------------------------------------------------------------
# 首页图表：每个实验一个点（数字全部照抄 final_record，取该实验最好的并发点）
# ----------------------------------------------------------------------


def _best_point(record: Any) -> dict[str, Any]:
    """一个最终测试记录里"最好的那个并发点"：qps/卡 中位数最大的点。

    只做"取最大"，不做"有效/达标"的判定——那是 `compare` 的活。
    """
    if not isinstance(record, dict):
        return {}
    best: dict[str, Any] = {}
    for point in record.get("points") or []:
        if not isinstance(point, dict):
            continue
        qps = point.get("qps_per_card")
        median = qps.get("median") if isinstance(qps, dict) else None
        if not isinstance(median, (int, float)):
            continue
        if not best or median > best.get("qps", float("-inf")):
            ttft = None
            tpot = None
            runs = point.get("runs") or []
            for run in runs:
                if not isinstance(run, dict) or not run.get("ok", True):
                    continue
                ttft = _num(run.get("ttft_ms"), "p50")
                tpot = _num(run.get("tpot_ms"), "p50")
                break
            best = {"concurrency": point.get("concurrency"), "qps": float(median), "ttft": ttft, "tpot": tpot}
    return best


def _num(raw: Any, key: str) -> float | None:
    if isinstance(raw, dict):
        value = raw.get(key)
        return float(value) if isinstance(value, (int, float)) else None
    return float(raw) if isinstance(raw, (int, float)) else None


def metric_series(state: dict[str, Any]) -> dict[str, Any]:
    """首页两张图要的序列：每个实验一个点（按轮次与编号排序），外加"历史最优包络"。

    数据来源只有账本：`experiments[exp].final_record`（最终测试记录）。没测过的实验留空（`None`），
    不补默认值——图上就是断点，和"没测"一致。
    """
    experiments = _experiments(state)
    champion = champion_id(state)
    labels: list[str] = []
    kinds: list[str] = []
    qps: list[float | None] = []
    ttft: list[float | None] = []
    tpot: list[float | None] = []
    concurrencies: list[Any] = []
    envelope: list[float | None] = []
    best_so_far: float | None = None
    for exp_id, exp in sorted(experiments.items(), key=lambda item: (item[1].get("round") or 0, item[0])):
        point = _best_point(exp.get("final_record"))
        labels.append(exp_id)
        decision = str(exp.get("decision") or "")
        verdict = str(exp.get("verdict") or "")
        # 颜色只表示"判定"，不掺账本指针：采纳=best，否决=worse，基线=base，失败=fail，其余=ctrl
        if decision == "ADOPT":
            kinds.append("best")
        elif decision == "REJECT":
            kinds.append("worse")
        elif exp.get("status") == "failed":
            kinds.append("fail")
        elif exp.get("kind") == "baseline":
            kinds.append("base")
        elif verdict:
            kinds.append("ctrl")
        else:
            kinds.append("ctrl")
        qps.append(point.get("qps"))
        ttft.append(point.get("ttft"))
        tpot.append(point.get("tpot"))
        concurrencies.append(point.get("concurrency"))
        if point.get("qps") is not None and decision == "ADOPT":
            best_so_far = point["qps"] if best_so_far is None else max(best_so_far, point["qps"])
        envelope.append(best_so_far)
    return {
        "labels": labels,
        "kinds": kinds,
        "qps": qps,
        "ttft": ttft,
        "tpot": tpot,
        "concurrencies": concurrencies,
        "envelope": envelope,
        "with_data": sum(1 for value in qps if value is not None),
    }


def metric_board(state: dict[str, Any]) -> list[dict[str, Any]]:
    """KPI 卡：当前最优 vs 基线，三个指标各一张（数字照抄账本，差值只是相减的百分比）。

    账本里 `main_exp`（当前最优）有时还停在基线记录上（合并前不更新）。这种情况下再拿它跟基线比
    就是"+0.0%"，等于没信息——所以再加一路**有标签的兜底**：`决定=ADOPT` 的实验里 QPS 最高的那台。
    两路都写清来源，不假装 `main_exp` 已经更新。
    """
    champion = champion_id(state)
    champion_record = state.get("main_exp") if isinstance(state.get("main_exp"), dict) else {}
    baseline = state.get("baseline") if isinstance(state.get("baseline"), dict) else {}
    experiments = _experiments(state)
    if not champion_record and champion in experiments:
        champion_record = {"exp_id": champion, "final_record": experiments[champion].get("final_record")}
    champion_point = _best_point(champion_record.get("final_record"))
    baseline_point = _best_point(baseline.get("final_record"))

    adopted = [
        (exp_id, _best_point(exp.get("final_record")))
        for exp_id, exp in experiments.items()
        if str(exp.get("decision") or "") == "ADOPT"
    ]
    adopted = [(exp_id, point) for exp_id, point in adopted if point.get("qps") is not None]
    adopted.sort(key=lambda item: item[1]["qps"], reverse=True)
    best_adopted_id, best_adopted_point = adopted[0] if adopted else ("", {})

    baseline_id = str(baseline.get("exp_id") or "")
    use_adopted = bool(best_adopted_point) and (
        champion == baseline_id or champion_point.get("qps") is None
    )
    if use_adopted:
        current_point = best_adopted_point
        current_id = best_adopted_id
        current_source = f"采纳实验里 QPS 最高（main_exp 指针仍是 {champion or '—'}）"
    else:
        current_point = champion_point
        current_id = champion
        current_source = "账本 main_exp"

    cards: list[dict[str, Any]] = []
    for key, label, unit, better_low in (
        ("qps", "单卡 QPS", "qps/卡", False),
        ("ttft", "TTFT P50", "ms", True),
        ("tpot", "TPOT P50", "ms", True),
    ):
        current = current_point.get(key)
        base = baseline_point.get(key)
        delta = None
        if isinstance(current, (int, float)) and isinstance(base, (int, float)) and base:
            delta = (float(current) - float(base)) / float(base) * 100.0
        good = None if delta is None else ((delta < 0) if better_low else (delta > 0))
        cards.append(
            {
                "key": key,
                "label": label,
                "value": _fmt(current, 4 if key == "qps" else 3),
                "unit": unit,
                "baseline": _fmt(base, 4 if key == "qps" else 3),
                "delta": None if delta is None else f"{delta:+.1f}%",
                "delta_good": good,
                "concurrency": current_point.get("concurrency"),
                "baseline_concurrency": baseline_point.get("concurrency"),
                "current_exp": current_id,
                "baseline_exp": baseline_id or "—",
                "source": current_source,
            }
        )
    contract = state.get("contract") if isinstance(state.get("contract"), dict) else {}
    target = None
    if isinstance(contract.get("target"), dict):
        target = contract["target"].get("qps_per_card")
    cards.append(
        {
            "key": "target",
            "label": "目标 qps/卡",
            "value": _fmt(target, 4),
            "unit": "qps/卡",
            "baseline": "契约 target.qps_per_card",
            "delta": None,
            "delta_good": None,
            "concurrency": None,
            "baseline_concurrency": None,
        }
    )
    return cards


def _fmt(value: Any, digits: int) -> str:
    if isinstance(value, (int, float)):
        return f"{float(value):.{digits}f}"
    return "—"


# ----------------------------------------------------------------------
# 文档（SE 复盘报告 / 实验卡 / RESULT.md）
# ----------------------------------------------------------------------

_KIND_ORDER = {"report": 0, "prof": 1, "card": 2, "theory": 3, "rca": 4, "result": 5}


def _doc_title(row: dict[str, Any]) -> str:
    """有文件里的一级标题就用它（"第 1 轮分析报告" / "第 2 轮复盘报告" 一看就分得清），否则按文件名推。"""
    heading = str(row.get("heading") or "").strip()
    if heading:
        return heading
    name = str(row.get("name") or "")
    stem = name[:-3] if name.endswith(".md") else name
    if row.get("kind") == "result":
        exp_id = str(row.get("rel") or "").split("/", 1)[0]
        return f"{exp_id} · RESULT"
    if row.get("kind") in ("theory", "rca"):
        # 实验自己的两份留痕：文件名固定（ANALYSIS.md / RCA.md），没有一级标题时也得看得懂
        exp_id = str(row.get("rel") or "").split("/", 1)[0]
        label = "理论分析" if row.get("kind") == "theory" else "根因分析"
        return f"{exp_id} · {label}"
    if row.get("kind") == "report":
        return f"第 {row.get('round')} 轮 · SE 分析报告" if row.get("round") is not None else stem
    cleaned = re.sub(r"^(next_r\d+_|\d+_)", "", stem).replace("_", " ").replace("-", "·")
    return cleaned.strip() or stem


def first_heading(text: str) -> str:
    """文档里第一个 `#` 标题（清单上一眼分清"第 1 轮分析报告"和"第 2 轮复盘报告"）。"""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()[:80]
    return ""


def report_rows(
    rows: Iterable[dict[str, Any]],
    *,
    ledger_report: str | None = None,
    baseline_result: str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """文档清单。`current` 标账本 `analysis_report` 指向的那份；`baseline` 标账本 `baseline.result_md`。"""
    moment = time.time() if now is None else float(now)
    ledger = str(ledger_report or "").lower()
    baseline = str(baseline_result or "").lower()
    out: list[dict[str, Any]] = []
    for row in rows:
        mtime = row.get("mtime")
        title = _doc_title(row)
        path = str(row.get("path") or "")
        out.append(
            {
                "id": str(row.get("id")),
                "rel": str(row.get("rel")),
                "kind": str(row.get("kind")),
                "kind_label": str(row.get("kind_label") or ""),
                "round": row.get("round"),
                "title": title,
                "name": str(row.get("name") or ""),
                "bytes": int(row.get("bytes") or 0),
                "bytes_text": f'{max(1, int(row.get("bytes") or 0) // 1024)} KiB',
                "mtime": mtime,
                "mtime_text": local_text(
                    datetime.fromtimestamp(float(mtime), timezone.utc), with_date=True
                )
                if isinstance(mtime, (int, float))
                else "—",
                "age_text": ago_text(moment - float(mtime)) if isinstance(mtime, (int, float)) else "—",
                "current": bool(ledger) and path.lower() == ledger,
                "baseline": bool(baseline) and path.lower() == baseline,
                "sort_key": (_KIND_ORDER.get(str(row.get("kind")), 9), -(row.get("round") or 0), title),
            }
        )
    out.sort(key=lambda item: item["sort_key"])
    return out


__all__ = [
    "EXPERIENCE_STATUS_KIND",
    "EXPERIENCE_STATUS_LABEL",
    "KIND_LABEL_CN",
    "ago_text",
    "bus_rows",
    "chain_items",
    "champion_id",
    "event_rows",
    "experience_rows",
    "experience_summary",
    "experience_text",
    "experiment_rows",
    "first_heading",
    "incident_groups",
    "incident_rows",
    "local_text",
    "metric_board",
    "metric_series",
    "parse_iso",
    "record_digest",
    "repair_rows",
    "repair_summary",
    "report_rows",
    "review_rows",
    "run_head",
    "run_kpis",
    "stage_label",
    "stage_order",
    "stage_track",
    "state_size",
    "status_kind",
    "step_label",
    "wait_rows",
    "waiting_summary",
    "MODULE_ROLE_KEYS",
]
