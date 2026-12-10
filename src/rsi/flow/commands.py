"""文件职责：处理人与 driver 发给 workflow 的 COMMAND——按 message_type 分派给停止、中止、卡变更、唤醒、确认、人评等处理函数。

命令：人（经协调者）和 driver 发给 workflow 的 COMMAND，一条命令一个处理函数。

职责范围（只管"这条命令让 workflow 做什么"）：
- 管：停止 run、中止实验、卡变更、定时唤醒、事故确认、经验人评两条命令的转交。
- 不管：命令合不合定义（engine 先按定义校验，不合规直接报错，消息进死信）；停下来之后怎么
  收场（phases.py）；实验怎么收尾（experiment.py）；人评窗口怎么开（outer_loop.py）。
"""

from __future__ import annotations

from typing import Any, Callable

from ..messages import ProtocolError
from . import experiment, outer_loop, phases
from .machine import Aborted


def stop(ctx: Any, command: Any) -> None:
    """停下整个 run，原因写进结论。

    人让 run 停下。已经结束或已经在收场的 run 不受影响（保持原来的结论）。"""
    ctx.end_run(phases.STOPPED, str(command.payload.get("reason") or "human_stop"))


def abort(ctx: Any, command: Any) -> None:
    """中止指定的几个实验，实验各自收尾而 run 继续。

    人中止某几个实验；它们各自收尾（停服务、还卡），run 照常走。"""
    reason = str(command.payload.get("reason") or "aborted")
    for raw_id in command.payload["exp_ids"]:
        exp = ctx.state["experiments"].get(str(raw_id))
        if exp is None:
            raise ProtocolError(f"experiments.abort: unknown exp_id {str(raw_id)!r}")
        experiment.interrupt(ctx, exp, Aborted(reason))


def resource_changed(ctx: Any, command: Any) -> None:
    """把用户报来的卡池变更交给 workflow 更新。

    人通知卡变了：卡池由 workflow 更新，不靠主 Agent。"""
    phases.pool_change(ctx, command.payload["machines"], command.payload.get("ports"))


def wake(ctx: Any, command: Any) -> None:
    """处理 driver 的定时唤醒：本身不做事，处理末尾的推进就是唤醒的目的。

    driver 的定时唤醒：什么都不用做，这次处理末尾的推进就是唤醒的目的。"""


def ack(ctx: Any, command: Any) -> None:
    """记录用户已确认的事故，让它们不再出现在未处理汇总里。做法：payload 里 all 为真则把当前所有事故 id 加入确认列表，否则加入指定的 id，最后去重排序。

    用户已经看过了；确认过的事故不再出现在未处理汇总里。"""
    state = ctx.state
    acks = state.setdefault("incident_acks", [])
    if command.payload.get("all") is True:
        acks.extend(
            str(item.get("incident_id"))
            for item in state.get("incidents", [])
            if str(item.get("incident_id")) not in acks
        )
    else:
        acks.extend(str(item) for item in command.payload["incident_ids"] if str(item) not in acks)
    state["incident_acks"] = sorted(set(acks))


HANDLERS: dict[str, Callable[[Any, Any], None]] = {
    "run.stop": stop,
    "experiments.abort": abort,
    "resource.changed": resource_changed,
    "workflow.wake": wake,
    "incident.ack": ack,
    "experience.review.request": outer_loop.review_request,
    "experience.review": outer_loop.review_verdict,
}


def dispatch(ctx: Any, command: Any) -> None:
    """按 message_type 在 HANDLERS 里找处理函数，找不到就报协议错误。"""
    handler = HANDLERS.get(command.message_type)
    if handler is None:
        raise ProtocolError(f"unsupported command: {command.message_type}")
    handler(ctx, command)
