"""Standard handler entrypoint for the RSI workflow mailbox."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .handler import HandlerContext, HandlerResult, PermanentMessageError
from .knowledge import KnowledgeStore
from .messages import MessageEnvelope, ProtocolError, default_registry
from .state import FileRunRepository
from .workflow import WorkflowEngine

_engines: dict[tuple[str, str, bool], WorkflowEngine] = {}


def _path(context: HandlerContext, key: str, default: str) -> Path:
    value = Path(context.settings.get(key, default))
    return value if value.is_absolute() else context.config_file.parent / value


def _engine(context: HandlerContext) -> WorkflowEngine:
    runs_root = _path(context, "runs_root", ".rsi/runs")
    knowledge_root = _path(context, "knowledge_root", ".rsi/knowledge")
    load_plugins = bool(context.settings.get("load_plugins", False))
    key = (str(runs_root), str(knowledge_root), load_plugins)
    if key not in _engines:
        _engines[key] = WorkflowEngine(
            FileRunRepository(runs_root),
            registry=default_registry(load_plugins=load_plugins),
            knowledge=KnowledgeStore(knowledge_root),
        )
    return _engines[key]


def handle(message: MessageEnvelope, context: HandlerContext) -> HandlerResult:
    try:
        outbound = _engine(context).handle(message)
    except ProtocolError as error:
        raise PermanentMessageError(str(error)) from error
    return HandlerResult(
        outbound=[
            context.outbound(item, f"{index}:{item.recipient}:{item.message_type}")
            for index, item in enumerate(outbound)
        ]
    )
