"""文件职责：msg 核心的对外入口——文件邮箱、统一发送入口与 worker 启动，把常用类型从各文件导出。

Role-agnostic file messaging for RSI: mailboxes, the send facade and the worker entry points.

The workflow that runs on top of it lives in `rsi.flow` (`python -m rsi.flow start|drive|status|incidents`).
"""

from .handler import HandlerContext, HandlerResult, ModuleFailure, PermanentMessageError
from .mailbox import FileMailbox, InvalidMessageError, MailboxError
from .messages import (
    ArtifactRef,
    MessageEnvelope,
    MessageKind,
    MessageStatus,
    default_registry,
    validate_role_name,
)
from .post_send import DeliveryReceipt, MessageBus, PostSendRegistry

__all__ = [
    "ArtifactRef",
    "DeliveryReceipt",
    "FileMailbox",
    "HandlerContext",
    "HandlerResult",
    "InvalidMessageError",
    "MailboxError",
    "MessageBus",
    "MessageEnvelope",
    "MessageKind",
    "MessageStatus",
    "ModuleFailure",
    "PermanentMessageError",
    "PostSendRegistry",
    "default_registry",
    "validate_role_name",
]

__version__ = "0.7.0"
