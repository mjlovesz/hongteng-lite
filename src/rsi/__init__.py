"""Role-agnostic file messaging and a passive workflow core for RSI."""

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
from .workflow import WorkflowEngine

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
    "WorkflowEngine",
    "default_registry",
    "validate_role_name",
]

__version__ = "0.7.0"
