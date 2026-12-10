"""文件职责：扫描与汇总——把一个工作目录里所有 run 的 L7 证据读成"这套系统这段时间是怎么跑的"。

Build the cross-run picture the meta layer reasons about.

职责范围（只管"读出来、算出来"，不管"该改什么"）：
- 管：逐个 run 的步数、卡时、墙钟、失败、轮次、实验与判定；跨 run 的经验引用与结局；噪声与
  同一批样本上"宽松判 vs 严格判"的差异；总数。
- 不管：任何建议、任何提案（在 `findings.py` / `propose.py`）；不写文件（`cli` 负责落盘）。

为什么卡时能算出来：`evidence/cost.jsonl` 在拿到卡 / 还卡时各记一条，按 alloc_id 配对，
时长 × 卡数就是卡时；没有还卡（run 还在跑）的按"现在"算，并标 `open=true`。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import read
from .rejudge import rejudge


def now_iso() -> str:
    """当前 UTC 时间（秒级 ISO 字符串）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build(workdir: str | Path) -> dict[str, Any]:
    """扫一个工作目录：返回 run 明细、总数、经验引用与噪声/重判三块。"""
    root = Path(workdir).resolve()
    runs = [_one_run(folder) for folder in read.run_dirs(root)]
    return {
        "generated_at": now_iso(),
        "workdir": str(root),
        "runs": runs,
        "totals": _totals(runs),
        "experience": _experience(runs, root),
        "noise": _noise(root),
    }


def _one_run(folder: Path) -> dict[str, Any]:
    """一个 run 的明细：它的证据流、每个实验的卡时与判定、引用、版本、失败分布。"""
    streams = read.streams(folder)
    state = read.read_json(folder / "state.json") or {}
    steps = streams.get("step") or []
    replies = streams.get("reply") or []
    outcomes = streams.get("outcome") or []
    costs = streams.get("cost") or []
    rounds = streams.get("round") or []
    versions = streams.get("version") or []
    transitions = streams.get("transition") or []

    experiments = _experiments(state, outcomes, costs, transitions)
    failures = [item for item in replies if item.get("ok") is False]
    first, last = read.spans([*steps, *replies, *outcomes, *costs])
    cited = [item for item in steps if item.get("message_type") == "experience.cite"]
    prof_steps = [item for item in steps if item.get("message_type") == "eval.prof"]
    library = next((item for item in versions if item.get("kind") == "library"), None)
    workflow = next((item for item in versions if item.get("kind") == "workflow"), None)

    return {
        "run_id": str(state.get("run_id") or folder.name),
        "dir": str(folder),
        "status": state.get("status"),
        "stage": state.get("stage"),
        "created_at": state.get("created_at"),
        "updated_at": state.get("updated_at"),
        "spec_version": state.get("spec_version"),
        "rounds": int(state.get("round") or _max_round(rounds) or 0),
        "round_contexts": [_round_view(item) for item in rounds],
        "steps": len(steps),
        "replies": len(replies),
        "failures": len(failures),
        "failure_by_actor": _count_by(failures, "actor"),
        "prof_steps": len(prof_steps),
        "experiments": experiments,
        "verdicts": _count_by(outcomes, "verdict"),
        "decisions": _count_by(outcomes, "decision"),
        "card_seconds": round(sum(item.get("card_seconds") or 0.0 for item in experiments), 1),
        "cards": sum(int(item.get("card_count") or 0) for item in experiments),
        "wallclock_seconds": round((last - first).total_seconds(), 1) if (first and last) else None,
        "started_at": first.isoformat() if first else None,
        "ended_at": last.isoformat() if last else None,
        "citations": [
            {
                "exp_id": item.get("exp_id"),
                "round": item.get("round"),
                "experience_ids": [str(x) for x in (item.get("view") or {}).get("experience_ids") or []],
                "declared": (item.get("view") or {}).get("declared"),
                "decision_at_cite": (item.get("view") or {}).get("decision"),
            }
            for item in cited
        ],
        "versions": {
            "workflow_commit": ((workflow or {}).get("code") or {}).get("commit"),
            "workflow_dirty_lines": ((workflow or {}).get("code") or {}).get("dirty_lines"),
            "library_revision": (library or {}).get("revision"),
            "library_entries": (library or {}).get("entries"),
        },
        "bad_lines": len(streams.get("bad_lines") or []),
    }


def _max_round(records: list[dict[str, Any]]) -> int:
    """证据里见过的最大轮次。"""
    values = [int(item.get("round") or 0) for item in records if isinstance(item.get("round"), int)]
    return max(values) if values else 0


def _count_by(records: list[dict[str, Any]], key: str) -> dict[str, int]:
    """按某个字段计数（空值记成 unknown）。"""
    counts: dict[str, int] = {}
    for item in records:
        name = str(item.get(key) or "unknown")
        counts[name] = counts.get(name, 0) + 1
    return counts


def _round_view(record: dict[str, Any]) -> dict[str, Any]:
    """一轮的上下文（证据 `round.jsonl` 的一条）压成给前端/报告看的形状；`at` 留着算单轮墙钟。"""
    return {
        "round": record.get("round"),
        "at": record.get("at"),
        "batch_id": record.get("batch_id"),
        "analysis_report": record.get("analysis_report"),
        "main_exp": record.get("main_exp"),
        "cards": record.get("cards") or [],
    }


def _experiments(
    state: dict[str, Any],
    outcomes: list[dict[str, Any]],
    costs: list[dict[str, Any]],
    transitions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """每个实验一行：类型、标题、判定与理由、卡数、卡时、当前步骤。"""
    seen: dict[str, dict[str, Any]] = {}
    for exp_id, exp in (state.get("experiments") or {}).items():
        if isinstance(exp, dict):
            seen[str(exp_id)] = {
                "exp_id": str(exp_id),
                "kind": exp.get("kind"),
                "title": exp.get("title"),
                "round": exp.get("round"),
                "verdict": exp.get("verdict"),
                "decision": exp.get("decision"),
                "reasons": ((exp.get("compare") or {}).get("reasons") if isinstance(exp.get("compare"), dict) else None),
                "step": exp.get("step"),
                "card_count": (exp.get("allocation") or {}).get("card_count"),
                "card_seconds": None,
            }
    for record in outcomes:
        exp_id = str(record.get("exp_id") or "")
        if not exp_id:
            continue
        row = seen.setdefault(exp_id, {"exp_id": exp_id})
        row.update(
            {
                "kind": record.get("kind") or row.get("kind"),
                "title": record.get("title") or row.get("title"),
                "round": record.get("round") or row.get("round"),
                "verdict": record.get("verdict"),
                "decision": record.get("decision"),
                "reasons": record.get("reasons"),
                "best_qps_per_card": record.get("best_qps_per_card"),
                "baseline_qps_per_card": record.get("baseline_qps_per_card"),
                "threshold": record.get("threshold"),
            }
        )
    for record in transitions:
        if record.get("owner") in (None, "run"):
            continue
        exp_id = str(record.get("owner"))
        row = seen.setdefault(exp_id, {"exp_id": exp_id})
        row.setdefault("kind", record.get("kind"))
        row["last_transition"] = {"to": record.get("to"), "at": record.get("at")}
    for row in seen.values():
        row["card_seconds"] = round(_card_seconds(row["exp_id"], costs), 1)
    return sorted(seen.values(), key=lambda item: item["exp_id"])


def _card_seconds(exp_id: str, costs: list[dict[str, Any]]) -> float:
    """一个实验的卡时：按 alloc_id 配对"拿到卡 / 还了卡"，时长 × 卡数；没还卡的按现在算。

    配对按 **alloc_id**（不是按 exp_id）：还卡请求里没有 exp_id（只有 alloc_id），按 exp_id 筛会
    漏掉那条归还记录，把卡时一路算到"现在"。
    """
    granted: dict[str, tuple[datetime, int]] = {}
    released: dict[str, datetime] = {}
    for record in sorted(costs, key=lambda item: str(item.get("at") or "")):
        alloc_id = str(record.get("alloc_id") or "")
        moment = read.at(record.get("at"))
        if not alloc_id or moment is None:
            continue
        if record.get("event") == "granted" and str(record.get("exp_id") or "") == exp_id:
            granted[alloc_id] = (moment, int(record.get("card_count") or 0))
        elif record.get("event") == "released" and alloc_id in granted:
            released.setdefault(alloc_id, moment)
    now = datetime.now(timezone.utc)
    total = 0.0
    for alloc_id, (granted_at, cards) in granted.items():
        ended = released.get(alloc_id) or now
        total += (ended - granted_at).total_seconds() * cards
    return total


def _totals(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """全部 run 的总数：run 数、轮次、实验、判定分布、卡时与失败。"""
    verdicts: dict[str, int] = {}
    decisions: dict[str, int] = {}
    for run in runs:
        for name, count in (run.get("verdicts") or {}).items():
            verdicts[name] = verdicts.get(name, 0) + count
        for name, count in (run.get("decisions") or {}).items():
            decisions[name] = decisions.get(name, 0) + count
    return {
        "runs": len(runs),
        "rounds": sum(int(run.get("rounds") or 0) for run in runs),
        "experiments": sum(len(run.get("experiments") or []) for run in runs),
        "steps": sum(int(run.get("steps") or 0) for run in runs),
        "failures": sum(int(run.get("failures") or 0) for run in runs),
        "card_seconds": round(sum(float(run.get("card_seconds") or 0.0) for run in runs), 1),
        "verdicts": verdicts,
        "decisions": decisions,
    }


def _experience(runs: list[dict[str, Any]], root: Path) -> dict[str, Any]:
    """经验引用与结局：每条被引用几次、引用它的实验最后怎么样；再列出库里从没被引用的条目。"""
    cited: dict[str, dict[str, Any]] = {}
    for run in runs:
        outcomes = {str(item.get("exp_id")): item for item in run.get("experiments") or []}
        for citation in run.get("citations") or []:
            exp_id = str(citation.get("exp_id") or "")
            outcome = outcomes.get(exp_id) or {}
            decision = outcome.get("decision") or citation.get("decision_at_cite")
            verdict = outcome.get("verdict")
            for experience_id in citation.get("experience_ids") or []:
                row = cited.setdefault(
                    experience_id,
                    {"experience_id": experience_id, "citations": 0, "adopt": 0, "reject": 0, "unknown": 0, "runs": []},
                )
                row["citations"] += 1
                if decision == "ADOPT":
                    row["adopt"] += 1
                elif decision == "REJECT":
                    row["reject"] += 1
                else:
                    row["unknown"] += 1
                reference = {"run_id": run.get("run_id"), "exp_id": exp_id, "verdict": verdict, "decision": decision}
                if reference not in row["runs"]:
                    row["runs"].append(reference)
    entries = read.library_entries(root)
    uncited = [item for item in entries if item not in cited]
    return {
        "entries": len(entries),
        "cited": sorted(cited.values(), key=lambda item: (-item["citations"], item["experience_id"])),
        "uncited": uncited,
    }


def _noise(root: Path) -> dict[str, Any]:
    """测量噪声与"同一批样本换一种判法结论会不会变"（宽松判 vs 严格判）。"""
    results = read.compare_results(root)
    cv_candidates: list[float] = []
    cv_baselines: list[float] = []
    for record in results:
        for key, bucket in (("candidate", cv_candidates), ("baseline", cv_baselines)):
            side = record.get(key)
            if isinstance(side, dict) and isinstance(side.get("cv"), (int, float)):
                bucket.append(float(side["cv"]))
    return {
        "compare_results": len(results),
        "candidate_cv_median": _median(cv_candidates),
        "baseline_cv_median": _median(cv_baselines),
        "rejudge": rejudge(results),
    }


def _median(values: list[float]) -> float | None:
    """中位数（空列表返回 None）。"""
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return round(ordered[middle], 6)
    return round((ordered[middle - 1] + ordered[middle]) / 2.0, 6)


__all__ = ["build", "now_iso"]
