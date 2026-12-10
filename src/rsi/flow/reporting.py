"""文件职责：把每一类出错都记成 incident 落盘并推给协调者，事故文案集中写在这里。

异常告知：出了什么事，都必须让用户看到。

职责范围（只管"把一件出错的事记下来、推给协调者"）：
- 管：incident 落盘（`incidents.jsonl`）并记进 run 状态；同一个来源连续失败的计数；模块回执里的
  `warnings`、没有说明的有洞记录，转成 incident；每一类失败事故的说法——哪一级、影响什么、
  下一步谁做什么——一个函数一类，文案只写在这里。
- 不管：出了错流程怎么走（状态类 / engine）；连续失败几次才升级（engine 按配置给 severity）。

写盘是尽力而为：磁盘出了问题也不能把"报告磁盘问题"的那条事故吞掉——事件照发，并带上
写盘错误。
"""

from __future__ import annotations

from typing import Any

from ..incident import BYPASS, FATAL, RETRYABLE, Incident, IncidentLog
from . import steps

# run 状态里最多留多少条事故（完整的在磁盘上）。
INCIDENT_STATE_LIMIT = 200


def incident(
    ctx: Any,
    *,
    severity: str,
    source: str,
    action: str,
    error: str,
    error_type: str = "",
    impact: str = "",
    next_step: str = "",
    exp_id: str | None = None,
    step: str | None = None,
    message_type: str | None = None,
    call_id: str | None = None,
    attempt: int | None = None,
    max_attempts: int | None = None,
    detail: dict[str, Any] | None = None,
) -> Any:
    """记一条事故：写 incidents.jsonl、追加进 run 状态，并作为 workflow.incident 事件发给协调者。做法：组装 Incident，尽力写盘并把写盘错误记进 detail，把记录追加到 state 的 incidents 且只保留最近若干条，最后经 ctx.send 推事件。

    记下一条事故，并把它作为 `workflow.incident` 事件推给协调者。"""
    state = ctx.state
    record = Incident(
        severity=severity,  # type: ignore[arg-type]
        source=source,
        action=action,
        error=str(error),
        error_type=error_type,
        impact=impact,
        next_step=next_step,
        run_id=state["run_id"],
        exp_id=exp_id,
        stage=state.get("stage"),
        step=step,
        message_type=message_type,
        call_id=call_id,
        attempt=attempt,
        max_attempts=max_attempts,
        detail=dict(detail or {}),
    )
    try:
        IncidentLog(ctx.runs_root / state["run_id"] / "incidents.jsonl").append(record)
    except OSError as write_error:
        record.detail["log_error"] = f"{type(write_error).__name__}: {write_error}"
    records = state.setdefault("incidents", [])
    records.append(record.to_dict())
    del records[:-INCIDENT_STATE_LIMIT]
    return ctx.send("event.workflow.incident", record.to_dict())


def source_of(message_type: str) -> str:
    """从消息类型里取出模块名，例如 eval.final 归到 eval。

    `eval.final` -> `eval`：这条消息属于哪个模块。"""
    return str(message_type or "").split(".", 1)[0] or "module"


def note_failure(ctx: Any, source: str) -> int:
    """把某个来源的连续失败次数加一并返回。

    同一个来源又失败了一次；返回连着失败了几次。"""
    streaks = ctx.state.setdefault("failure_streaks", {})
    streaks[source] = int(streaks.get(source, 0)) + 1
    return streaks[source]


def clear_failures(ctx: Any, source: str) -> None:
    """清掉某个来源的连续失败计数。"""
    ctx.state.setdefault("failure_streaks", {}).pop(source, None)


def spec_violation(
    ctx: Any,
    spec: steps.StepSpec,
    violations: list[steps.Violation],
    *,
    direction: str,
    severity: str = BYPASS,
    action: str = "spec_violation",
    impact: str = "",
    next_step: str = "",
    task_id: str | None = None,
    call_id: str | None = None,
    exp_id: str | None = None,
    step: str | None = None,
) -> Any:
    """把一条不符合步骤定义的消息（请求或回执）记成事故。做法：按 direction 区分请求与回执，组装错误文案和 violations 明细后交给 incident。

    一条消息的定义不符（请求或回执），记成事故。"""
    side = "回执" if direction == "output" else "请求"
    return incident(
        ctx,
        severity=severity,
        source="workflow",
        action=action,
        error=f"{spec.step_id} 的{side}不符合定义（{len(violations)} 处）",
        error_type="StepSpecViolation",
        impact=impact or f"该步骤的{side}与声明不符",
        next_step=next_step or "按 violations 修正后重传",
        exp_id=exp_id,
        step=step,
        message_type=spec.message_type,
        call_id=call_id,
        detail={
            "step_id": spec.step_id,
            "direction": direction,
            "task_id": task_id,
            "violations": [item.to_dict() for item in violations],
        },
    )


def module_warnings(
    ctx: Any,
    message_type: str,
    payload: dict[str, Any],
    *,
    exp_id: str | None,
    step: str | None,
    call_id: str | None,
) -> list[Any]:
    """把模块降级回执里的 warnings 以及 eval 未声明的不完整记录转成事故。做法：先清掉该来源的失败计数，逐条 warnings 记 bypass 事故；eval.final 里 complete 为 false 又没 warnings 时再补一条不完整记录事故。

    模块降级完成了，但必须说清楚它跳过了什么。

    这里沉默是最坏的结果：流程带着一个洞往下走，而用户永远不知道少了一个数、跳了一个文件。
    """
    source = source_of(message_type)
    clear_failures(ctx, source)
    outbound: list[Any] = []
    where = {"exp_id": exp_id, "step": step, "message_type": message_type, "call_id": call_id}

    for item in payload.get("warnings") or []:
        text = str(item).strip()
        if not text:
            continue
        outbound.append(
            incident(
                ctx,
                severity=BYPASS,
                source=source,
                action="degraded",
                error=text,
                error_type="ModuleWarning",
                impact="该步骤降级完成，结果可能不完整",
                next_step="无需操作；需要完整结果时重跑这一步",
                **where,
            )
        )

    if message_type == "eval.final":
        # `eval` reports its own gaps in `warnings`; this only catches a record that came
        # back incomplete without saying so, so a hole never passes for a clean result.
        if payload.get("complete") is False and not payload.get("warnings"):
            outbound.append(
                incident(
                    ctx,
                    severity=BYPASS,
                    source=source,
                    action="degraded",
                    error="最终测试记录不完整，但模块没有说明缺了什么",
                    error_type="IncompleteRecord",
                    impact="本轮判定可能用不到缺失的部分",
                    next_step="无需操作；要补测就重跑这一步",
                    **where,
                    detail={"problems": payload.get("problems") or []},
                )
            )
    return outbound


# ----------------------------------------------------------------------
# 一类事故一个函数：说什么、算哪一级，只写在这里
# ----------------------------------------------------------------------
#
# `scope` 把事故定位到一次调用上（engine 的 `_scope` 给出），键就是 `incident` 的同名参数：
#     exp_id / step / message_type / call_id / attempt / max_attempts


def outer_loop_failed(
    ctx: Any, *, source: str, error: str, error_type: str, severity: str, streak: int, scope: dict[str, Any]
) -> None:
    """外环一步没做成：内环不受影响，记录连续失败次数。

    外环（经验治理）的一步没做成：内环不受影响，同一个来源连续失败才升级。"""
    incident(
        ctx,
        severity=severity,
        source=source,
        action="ignored",
        error=error,
        error_type=error_type,
        impact="经验治理这一步没做成；内环实验不受影响",
        next_step="无需操作；连续失败时再处理",
        step=scope.get("step"),
        message_type=scope.get("message_type"),
        call_id=scope.get("call_id"),
        attempt=scope.get("attempt"),
        max_attempts=scope.get("max_attempts"),
        detail={"consecutive_failures": streak},
    )


def failure_after_conclusion(
    ctx: Any, *, exp_id: str, error: str, error_type: str, source: str, scope: dict[str, Any]
) -> None:
    """实验已有结论后才到的失败：记录但不影响该实验。

    实验已经有结论了，这个失败不再影响它（比如收尾之后还卡这一步没成）。"""
    incident(
        ctx,
        severity=BYPASS,
        source=source,
        action="ignored",
        error=error,
        error_type=error_type,
        impact=f"{exp_id} 已经结束，这个迟到的失败不再影响它",
        next_step="无需操作",
        **scope,
    )


def baseline_failed(ctx: Any, *, error: str, error_type: str, source: str, scope: dict[str, Any]) -> None:
    """基线没建立起来：记为致命事故，后续实验无从对比。

    基线没建立起来：后面的实验没有可对比的参照。"""
    incident(
        ctx,
        severity=FATAL,
        source=source,
        action="run_failed",
        error=error,
        error_type=error_type,
        impact="基线没建立起来，后续实验无从对比",
        next_step="需人工介入：排查测试环境后重新开始",
        **scope,
    )


def experiment_failed(
    ctx: Any,
    *,
    exp_id: str,
    error: str,
    error_type: str,
    source: str,
    severity: str,
    streak: int,
    scope: dict[str, Any],
) -> None:
    """某个实验的一步没做成：只影响它自己，记录连续失败次数。

    一个实验的这一步没做成：只影响它自己，SE 复盘时会看到；同一个来源连续失败才升级。"""
    incident(
        ctx,
        severity=severity,
        source=source,
        action="work_failed",
        error=error,
        error_type=error_type,
        impact=f"{exp_id} 本轮没有结果；其余实验继续",
        next_step="无需操作；SE 复盘时会看到这次失败",
        **scope,
        detail={"consecutive_failures": streak},
    )


def module_retrying(
    ctx: Any, *, message_type: str, timeout: float, scope: dict[str, Any]
) -> None:
    """模块在期限内没回音、已重发：记一条可重试事故。

    模块在期限内没回音：同一个调用已经重发。"""
    incident(
        ctx,
        severity=RETRYABLE,
        source=source_of(message_type),
        action="retrying",
        error=f"{message_type} did not answer within {timeout:.0f}s",
        error_type="ModuleTimeout",
        impact="该调用仍在等待，已重新发送",
        next_step="无需操作，等待重试结果",
        **scope,
    )


def task_retrying(
    ctx: Any, *, step_id: str, task_id: str, timeout: float, scope: dict[str, Any]
) -> None:
    """agent 任务超时且这一步允许重发：记一条可重试事故。

    agent 任务在期限内没回音，而这一步声明了重发是安全的：已经重新下发。"""
    incident(
        ctx,
        severity=RETRYABLE,
        source="workflow",
        action="retrying",
        error=f"{step_id} 在 {timeout:.0f}s 内没有回执",
        error_type="AgentTimeout",
        impact="该任务仍在等待，已重新下发",
        next_step="无需操作；若 agent 已在处理，按 task_id 幂等即可",
        **scope,
        detail={"step_id": step_id, "task_id": task_id},
    )


def task_timed_out(
    ctx: Any,
    *,
    reason: str,
    step_id: str,
    operation: str,
    task_id: str,
    fatal: bool,
    scope: dict[str, Any],
) -> None:
    """agent 任务到期没回执：按 fatal 决定是整个 run 失败还是只失败该实验。

    agent 任务到期限也没回音：run 自己的步骤和基线因此失败，单个实验只失败它自己。"""
    incident(
        ctx,
        severity=FATAL if fatal else BYPASS,
        source="workflow",
        action="task_timeout",
        error=reason,
        error_type="AgentTimeout",
        impact="流程无法继续，run 失败" if fatal else "该实验按失败收尾；服务可能仍在运行，卡照常归还",
        next_step="需要人决定：重跑这一步或修 agent",
        **scope,
        detail={"step_id": step_id, "operation": operation, "task_id": task_id},
    )
