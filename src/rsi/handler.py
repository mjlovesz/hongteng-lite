"""文件职责：定义非常驻 Python 消息处理器要遵守的统一契约（结果、上下文、错误类型与可重放的消息 id）。

Standard contract for non-resident Python message handlers.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .messages import MessageEnvelope

if TYPE_CHECKING:
    from .mailbox import FileMailbox
    from .post_send import MessageBus

Disposition = Literal["ack", "retry", "reject"]


class PermanentMessageError(RuntimeError):
    """The message cannot succeed and should be moved to the dead-letter log.

    Use this only when the *message* is broken: a missing field, a wrong type, an unknown
    message_type. Retrying cannot help, and nobody is waiting for a result that would
    never arrive.
    """


class ModuleFailure(RuntimeError):
    """The message was understood, but the work it asked for failed.

    The difference from `PermanentMessageError` matters to whoever is waiting: a caller
    that sent a request and never got a reply hangs forever, because a dead-lettered
    message produces no reply at all. A module that was asked to measure a service and
    could not (service down, tool missing, timeout) understood the request perfectly well —
    the *attempt* failed, and the caller has to be told so it can wind the work down,
    release the cards and report the reason.

    The worker answers the requester with a `<message_type>.failed` event carrying the
    original `call_id` and the error, then acknowledges the message.
    """


@dataclass(slots=True)
class HandlerResult:
    outbound: list[MessageEnvelope] = field(default_factory=list)
    disposition: Disposition = "ack"
    reason: str | None = None

    def __post_init__(self) -> None:
        """校验 disposition 取值、outbound 元素类型，以及 reject 必须带原因。"""
        if self.disposition not in {"ack", "retry", "reject"}:
            raise ValueError("disposition must be ack, retry or reject")
        if not isinstance(self.outbound, list) or not all(
            isinstance(message, MessageEnvelope) for message in self.outbound
        ):
            raise ValueError("outbound must be a list of MessageEnvelope")
        if self.disposition == "reject" and not self.reason:
            raise ValueError("reject requires a reason")


@dataclass(slots=True)
class HandlerContext:
    bus: "MessageBus"
    mailbox: "FileMailbox"
    recipient: str
    source: MessageEnvelope
    settings: dict[str, Any]
    config_file: Path
    attempt: int

    def outbound(self, message: MessageEnvelope, key: str) -> MessageEnvelope:
        """基于来源消息派生一条可重放稳定的出站消息。做法：要求非空 key，复制原 extensions 并写入 handler_key，再用来源 message_id 与 key 计算的稳定 id 替换 message_id，同时补上 causation_id 与来源时间戳。

        Create a replay-stable outbound message caused by the source message.
        """
        if not isinstance(key, str) or not key:
            raise ValueError("outbound key must be a non-empty string")
        extensions = dict(message.extensions)
        extensions["handler_key"] = key
        return replace(
            message,
            message_id=stable_message_id(self.source.message_id, key),
            causation_id=self.source.message_id,
            created_at=self.source.created_at,
            extensions=extensions,
        )


def stable_message_id(source_message_id: str, key: str) -> str:
    """用来源 message_id 与 key 计算确定性消息 id：msg- 加 sha256 摘要前 32 位。"""
    digest = hashlib.sha256(f"{source_message_id}\0{key}".encode("utf-8")).hexdigest()
    return f"msg-{digest[:32]}"
