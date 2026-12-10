"""文件职责：按下发时的定义核对收到的命令与任务回执，并把不合规的地方退回给同一个实例重传、在重传用尽时记事故。

回执校验：收到的命令和任务回执按定义核对，不合规的退回去重传。

职责范围（只管"按定义核对收到的回执，并把不合规告诉对方"）：
- 管：命令 payload 的校验（不合规抛错，消息进死信）；subAgent 回执的校验——不合规就发
  `subagent.task.failed`，把违规项退回给同一个实例，用同一 task_id 重传；重传次数用完的
  事故。
- 不管：次数用完之后算谁失败（engine）；回执合格之后流程怎么走（状态类）。

回执按"下发那一刻的定义快照"校验（`waits` 里存的 `spec`），所以改了定义文件也不会让
在途的任务突然不合规。条件规则是代码，取当前定义里的那份。
"""

from __future__ import annotations

from typing import Any, Mapping

from ..incident import BYPASS, FATAL
from ..messages import ProtocolError
from . import reporting, steps, waits

DEFAULT_MAX_ATTEMPTS = 3


def command_violations(ctx: Any, command: Any) -> list[steps.Violation]:
    """一条命令哪里不符合它的定义；空列表表示合规。"""
    spec = steps.command_spec(command.message_type)
    if spec is None:
        return []
    return steps.check_command_payload(spec, command.payload)


def snapshot(wait: dict[str, Any]) -> steps.StepSpec:
    """这条等待发出时的定义（字段表取快照，规则取当前定义）。"""
    return steps.spec_from_dict(wait.get("spec") or {}, hooks=steps.DEFINITIONS.get(wait["message"]))


def _context(ctx: Any, wait: dict[str, Any], reported: Any) -> dict[str, Any]:
    """给条件规则准备它需要知道的 run 上下文。
    做法：先取实验编号，规划/复盘轮次的规则再补上每轮实验数、工作目录（校验回报路径真实存在）、
    已知诊断 id（卡的 diagnosis_id 要能对上）与契约允许的改动面；复盘时还要判断是否必须给出下一批卡
    （未达标、没合入实验、轮次未到上限三个条件同时成立）。"""
    state = ctx.state
    owner = wait["owner"]
    exp = state["experiments"].get(owner) if owner != waits.RUN else None
    spec = snapshot(wait)
    context: dict[str, Any] = {"exp_id": exp["exp_id"] if exp else None}
    if spec.operation in {"plan_round", "review_round"}:
        context["experiments_per_round"] = int(state["contract"]["execution"]["experiments_per_round"])
        context["workdir"] = state.get("workdir")
        context["known_diagnosis_ids"] = list((state.get("diagnoses") or {}).keys())
        contract = state.get("contract") or {}
        context["allowed_surfaces"] = (contract.get("optimization") or {}).get("allowed_surfaces")
    if spec.operation == "review_round":
        from .phases import target_reached_by  # local import: phases does not depend on this module

        output = reported if isinstance(reported, dict) else {}
        merge = output.get("merge_experiment")
        contract = state.get("contract") or {}
        max_cycles = int(((contract.get("execution") or {}).get("max_cycles")) or 0)
        context["require_next_cards"] = (
            not target_reached_by(state)
            and not (isinstance(merge, dict) and merge)
            and int(state["round"]) < max_cycles
        )
    return context


def output_violations(ctx: Any, wait: dict[str, Any], reported: Any) -> list[steps.Violation]:
    """一份回执哪里不符合定义；空列表表示合规。"""
    return steps.check_agent_output(snapshot(wait), reported, _context(ctx, wait, reported))


def normalized(wait: dict[str, Any], reported: Any) -> dict[str, Any]:
    """一份合格的回执按定义归一化之后的样子，状态类拿到的就是它。

    例如 SE 可能把契约直接摊开回报，定义里的归一化会把它包回 `contract` 里。
    """
    spec = snapshot(wait)
    data = reported if isinstance(reported, Mapping) else {}
    if spec.normalize_output is not None:
        data = spec.normalize_output(data)
    return dict(data)


def send_back(ctx: Any, wait: dict[str, Any], violations: list[steps.Violation]) -> bool:
    """把不合规的回执退回给协调者，任务保持在途、state_version 不变，可以重传。

    返回 False 表示重传次数已经用完，调用方按失败处理。
    """
    spec = snapshot(wait)
    attempts = int(wait.get("attempts") or 1)
    limit = int(wait.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)
    if attempts >= limit:
        return False
    wait["attempts"] = attempts + 1
    ctx.send(
        "event.subagent.task.failed",
        {
            "step_id": spec.step_id,
            "operation": spec.operation,
            "task_id": wait["id"],
            "violations": [item.to_dict() for item in violations],
            "attempt": attempts,
            "max_attempts": limit,
            "io_spec": wait.get("io_spec"),
            "note": "按 violations 补齐或修正后，用同一 task_id 重传 COMPLETION（state_version 不变）；不要重起服务或重复申请卡。",
        },
    )
    return True


def exhausted(ctx: Any, wait: dict[str, Any], violations: list[steps.Violation], *, fatal: bool) -> str:
    """重传次数用完：记一条事故，返回这一步失败的原因。"""
    spec = snapshot(wait)
    attempts = int(wait.get("attempts") or 1)
    reason = f"{spec.step_id} 的回执连续 {attempts} 次不符合输入输出定义"
    owner = wait["owner"]
    reporting.spec_violation(
        ctx,
        spec,
        violations,
        direction="output",
        severity=FATAL if fatal else BYPASS,
        action="spec_rejected",
        task_id=wait["id"],
        exp_id=owner if owner != waits.RUN else None,
        step=wait.get("step"),
        impact="流程无法继续，run 失败" if fatal else "这一步没有交出可用的结果，按失败处理",
        next_step="需要人决定：修正定义文件或重跑这一步",
    )
    return reason


def refuse_human_answer(violations: list[steps.Violation]) -> None:
    """主 Agent 报告的是工作目录的事实，不是可以"补齐重传"的任务输出：不合规直接报错。"""
    raise ProtocolError("; ".join(f"{item.field}: {item.message}" for item in violations))
