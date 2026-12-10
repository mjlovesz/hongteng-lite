"""文件职责：把优化点变成提案（Proposal）——写清改哪一类、改什么、凭哪些证据、预期什么、怎么回滚。

Findings -> proposals. Proposals are drafts for a human; nothing here changes the system.

职责范围（只管"起草"，不管"落地"）：
- 管：同一个桶里命中的优化点合成一条提案；提案带证据引用、预期效果、回滚办法、试用/已验证的
  晋升口径；落盘到 `<workdir>/.rsi/evolve/proposals/<id>.json`。
- 不管：改代码、改经验库、改判定器、发布。落地永远是"人批 + 另一个 agent 施工"。

三条硬规矩（写进每条提案里）：
1. **只发试用版**：`promotion = trial_only`；已验证版必须另一次人工评审 + 迁移评测；
2. **判定器与门槛不可写**：提案只能动流程 / 工具 / 经验三类对象，动 `judge` / `compare` / 契约门槛
   的提案在这里直接被拒绝（`_forbidden`）；
3. **可回滚**：每提案都写明回滚点（哪一版代码 / 哪一版经验库 / 哪个开关），回滚是一步操作。
"""

from __future__ import annotations

import hashlib

from pathlib import Path
from typing import Any

from . import layout
from .findings import EXPERIENCE, FLOW, TOOL

# 这些词出现在改动里，说明它想动判定器/门槛——直接拒（红线）。只认具体文件与配置键，不认
# "门槛"这种口语词（优化点里正常会提到它）。
_FORBIDDEN = (
    "judge.py",
    "compare.py",
    "policy_from_contract",
    "min_qps_improvement_ratio",
    "max_cv",
    "judge_round",
    "compare_records",
)

_TARGET_LABEL = {FLOW: "流程", TOOL: "工具", EXPERIENCE: "经验"}
_TARGET_SURFACE = {
    FLOW: "phases.py / experiment.py / skills/transaction/*（编排与技能）",
    TOOL: "flow/eval.py、flow/resource.py、eval_env 口径（动手的模块）",
    EXPERIENCE: "experiences/<kind>/*.md 与 skills/knowledge/experience-library（经验条目与检索）",
}
_ROLLBACK = {
    FLOW: "切回上一版代码（git commit）+ 上一版技能；在途 run 不受影响",
    TOOL: "切回上一版模块代码；已落盘的测量记录不重算，新测量按旧口径跑",
    EXPERIENCE: "切回上一版经验库（library revision）+ 条目状态回退；历史判定按当时 revision 冻结",
}


def build(snapshot: dict[str, Any], findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按桶合并优化点，产出提案（同一桶一次一条，避免刷屏）。"""
    proposals: list[dict[str, Any]] = []
    for target in (FLOW, TOOL, EXPERIENCE):
        picked = [item for item in findings if item.get("bucket") == target]
        if not picked:
            continue
        proposal = _compose(snapshot, target, picked)
        if proposal is not None:
            proposals.append(proposal)
    return proposals


def _compose(snapshot: dict[str, Any], target: str, findings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """把一个桶里的优化点合成一条提案；想动判定器就丢掉（并把原因写回去）。"""
    actions = []
    for item in findings:
        action = str(item.get("suggested_action") or "").strip()
        if action and action not in actions:
            actions.append(action)
    change = "；".join(actions) or "（无具体动作，见证据）"
    if _forbidden(f"{change} {' '.join(item['finding_id'] for item in findings)}"):
        return None
    finding_ids = [item["finding_id"] for item in findings]
    fingerprint = hashlib.sha256("|".join(sorted(finding_ids)).encode("utf-8")).hexdigest()[:8]
    versions = _versions(snapshot)
    return {
        "proposal_id": f"evolve-{target}-{fingerprint}",
        "target": target,
        "target_label": _TARGET_LABEL[target],
        "title": f"{_TARGET_LABEL[target]}类优化（{len(findings)} 条优化点）",
        "change": change,
        "surface": _TARGET_SURFACE[target],
        "finding_ids": finding_ids,
        "evidence_refs": [
            {"finding_id": item["finding_id"], "evidence": item.get("evidence") or []} for item in findings
        ],
        "expected_effect": "; ".join(
            str(item.get("expected_effect") or "") for item in findings if item.get("expected_effect")
        ),
        "promotion": "trial_only",
        "promotion_note": "先发试用版；已验证版要另一次人工评审 + 迁移评测（本项目暂无任务库，先按 low_n 处理）",
        "rollback": _ROLLBACK[target],
        "status": "pending_review",
        "created_at": snapshot.get("generated_at"),
        "source": "rsi.evolve",
        "workflow_commit": versions.get("workflow_commit"),
        "library_revision": versions.get("library_revision"),
        "scope": {"workdir": snapshot.get("workdir"), "runs": len(snapshot.get("runs") or [])},
    }


def _forbidden(text: str) -> bool:
    """改动里出现判定器相关词就判红（判定器不进自进化的可写面）。"""
    lowered = text.lower()
    return any(word.lower() in lowered for word in _FORBIDDEN)


def _versions(snapshot: dict[str, Any]) -> dict[str, Any]:
    """取最近一个 run 的流程版本与经验库修订，写进提案（可追溯"基于哪一版提的"）。"""
    runs = snapshot.get("runs") or []
    if not runs:
        return {}
    latest = runs[-1]
    versions = latest.get("versions") if isinstance(latest.get("versions"), dict) else {}
    return {"workflow_commit": versions.get("workflow_commit"), "library_revision": versions.get("library_revision")}


def save(workdir: str | Path, proposals: list[dict[str, Any]]) -> list[Path]:
    """把提案落盘（`evolve/proposals/<id>.json`）；已存在的同 id 提案不覆盖（幂等）。"""
    import json

    folder = layout.proposals_dir(workdir)
    written: list[Path] = []
    for proposal in proposals:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{proposal['proposal_id']}.json"
        if path.exists():
            written.append(path)
            continue
        path.write_text(json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8")
        written.append(path)
    return written


def load_all(workdir: str | Path) -> list[dict[str, Any]]:
    """读全部提案（按创建时间倒序），给 CLI 与 web 用。"""
    from . import read

    folder = layout.proposals_dir(workdir)
    if not folder.is_dir():
        return []
    items = []
    for file in sorted(folder.glob("*.json")):
        record = read.read_json(file)
        if record is not None:
            record.setdefault("_file", str(file))
            items.append(record)
    return sorted(items, key=lambda item: str(item.get("created_at") or ""), reverse=True)


__all__ = ["build", "load_all", "save"]
