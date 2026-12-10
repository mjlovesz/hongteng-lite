"""控制面：把网页上的一个动作变成一条 `COMMAND`，走和 CLI / 主 Agent 完全相同的路径。

职责范围（只管"怎么把命令递进去"）：
- 管：白名单（只允许几条人做的命令）、payload 按定义校验、构造信封、经 `MessageBus` 投递、返回回执。
- 不管：命令生效之后状态怎么变（那是 `workflow` / `experience` / `resource` 的事），也不改账本。

三条纪律：
1. **网页不是第二个 workflow**：只发 `COMMAND` 到 `workflow` 邮箱，状态只由 workflow 改。
2. **幂等键带随机后缀**：一次点击就是一条新命令；重复点击产生的是另一条（人可能真想再点一次），
   而"同一条消息重复投递"由邮箱自己的去重兜住。
3. **投递失败要说清楚**：消息已经落盘但 worker 没被触发时（`handlers.json` 没注册、或注册坏了），
   返回 `delivered=true, triggered=false`，页面要照实显示"已落盘，但没人处理"。
"""

from __future__ import annotations

from typing import Any

from ...mailbox import FileMailbox
from ...messages import MessageEnvelope, ProtocolError, new_id
from ...post_send import DeliveryError, MessageBus
from .. import steps
from . import facts

# 命令名 -> 定义文件（`schemas/messages/<id>.json`）。只有这里列出来的能发。
ALLOWED: dict[str, str] = {
    "experience.review": "cmd.experience.review",
    "experience.review.request": "cmd.experience.review.request",
    "incident.ack": "cmd.incident.ack",
    "experiments.abort": "cmd.experiments.abort",
    "run.stop": "cmd.run.stop",
}

# workflow 自己的邮箱名（与 `machine.MODULE_ACTOR` / driver 一致，不是 `state["roles"]` 里的键）。
WORKFLOW_MAILBOX = "workflow"
WEBUI_ACTOR = "webui"


class ControlError(RuntimeError):
    """命令不该发：白名单外、payload 不合定义、或 run 不存在。"""

    def __init__(self, message: str, *, status: int = 400, code: str = "bad_request") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def allowed_commands() -> list[str]:
    return sorted(ALLOWED)


def send_command(
    workspace: facts.Workspace,
    *,
    run_id: str,
    message_type: str,
    payload: dict[str, Any],
    actor: str = WEBUI_ACTOR,
) -> dict[str, Any]:
    """校验并投递一条命令；返回回执（不解释命令的效果，效果去页面/账本上看）。"""
    definition = ALLOWED.get(message_type)
    if definition is None:
        raise ControlError(f"命令不在白名单里：{message_type}", status=403, code="forbidden")
    spec = steps.definition(definition)
    try:
        built = steps.build_request(spec, dict(payload or {}), where="网页命令")
    except ProtocolError as error:
        raise ControlError(f"{message_type} 的 payload 不符合定义：{error}") from error

    envelope = MessageEnvelope.command(
        run_id=run_id,
        message_type=message_type,
        payload=built,
        idempotency_key=f"webui:{run_id}:{new_id('cmd')}",
        actor=actor,
        recipient=WORKFLOW_MAILBOX,
    )
    try:
        receipt = MessageBus(FileMailbox(workspace.mailbox_root), config_file=workspace.handlers_file).send(
            envelope
        )
    except DeliveryError as error:
        # 消息已经落盘，只是没触发 worker：流程会在下一次唤醒时处理它，页面要照实说。
        return {
            "message_id": envelope.message_id,
            "message_type": message_type,
            "recipient": WORKFLOW_MAILBOX,
            "payload": built,
            "delivered": True,
            "triggered": False,
            "reason": f"{type(error).__name__}: {error}",
        }
    return {
        "message_id": envelope.message_id,
        "message_type": message_type,
        "recipient": WORKFLOW_MAILBOX,
        "payload": built,
        "delivered": bool(getattr(receipt, "delivered", True)),
        "triggered": bool(getattr(receipt, "triggered", False)),
        "reason": str(getattr(receipt, "reason", "") or ""),
    }


def review_payload(
    experience_ids: list[str],
    *,
    decision: str,
    reviewer: str,
    review_id: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """一条人评裁决的 payload（字段与 `cmd.experience.review` 的定义一一对应）。"""
    payload: dict[str, Any] = {
        "experience_ids": [str(item) for item in experience_ids if str(item).strip()],
        "decision": str(decision or "").strip().lower(),
        "reviewer": str(reviewer or WEBUI_ACTOR),
        "note": str(note or ""),
    }
    if review_id:
        payload["review_id"] = str(review_id)
    return payload


__all__ = ["ALLOWED", "ControlError", "WEBUI_ACTOR", "WORKFLOW_MAILBOX", "allowed_commands", "review_payload", "send_command"]
