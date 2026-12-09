"""Stable message envelopes and versioned interaction strategies."""

from __future__ import annotations

import json
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Mapping

PROTOCOL_VERSION = "rsi.message.v1.0"
PROTOCOL_MAJOR = 1
_PROTOCOL_PATTERN = re.compile(r"^rsi\.message\.v(\d+)(?:\.(\d+))?$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

# Role names are shared by the protocol and the file mailbox. Unicode word
# characters are allowed so non-ASCII role names work, while path separators,
# control characters, Windows-reserved device names and leading/trailing dots
# are rejected so a role name is always a safe single directory name.
_ROLE_PATTERN = re.compile(r"^[\w.-]+$")
MAX_ROLE_NAME_LENGTH = 128
BROADCAST_RECIPIENT = "*"
_RESERVED_ROLE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{index}" for index in range(1, 10)), *(f"LPT{index}" for index in range(1, 10))}
)


def validate_role_name(value: Any, *, field: str = "role") -> str:
    """Validate a role/mailbox name used by both the protocol and the mailbox."""
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"{field} must be a non-empty string")
    if len(value) > MAX_ROLE_NAME_LENGTH:
        raise ProtocolError(f"{field} must be at most {MAX_ROLE_NAME_LENGTH} characters")
    if not _ROLE_PATTERN.fullmatch(value):
        raise ProtocolError(f"{field} may contain only letters, digits, underscore, dot and hyphen")
    if value.startswith(".") or value.endswith("."):
        raise ProtocolError(f"{field} must not start or end with a dot")
    if value.split(".")[0].upper() in _RESERVED_ROLE_NAMES:
        raise ProtocolError(f"{field} must not use a reserved device name")
    return value


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


class MessageKind(str, Enum):
    ACTION = "ACTION"
    COMPLETION = "COMPLETION"
    COMMAND = "COMMAND"
    EVENT = "EVENT"
    TASK_MESSAGE = "TASK_MESSAGE"
    DIRECT = "DIRECT"


class MessageStatus(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ProtocolError(ValueError):
    """Raised when a message violates the envelope or payload contract."""


@dataclass(slots=True)
class ArtifactRef:
    """Minimal reference to a large or immutable external artifact."""

    kind: str
    uri: str
    media_type: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None
    extensions: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not self.kind:
            raise ProtocolError("artifact kind must be a non-empty string")
        if not isinstance(self.uri, str) or not self.uri:
            raise ProtocolError("artifact uri must be a non-empty string")
        if self.media_type is not None and not isinstance(self.media_type, str):
            raise ProtocolError("artifact media_type must be a string or null")
        if self.sha256 is not None and not _SHA256_PATTERN.fullmatch(self.sha256):
            raise ProtocolError("artifact sha256 must be 64 lowercase hexadecimal characters")
        if self.size_bytes is not None and (not isinstance(self.size_bytes, int) or self.size_bytes < 0):
            raise ProtocolError("artifact size_bytes must be a non-negative integer")
        if not isinstance(self.extensions, dict):
            raise ProtocolError("artifact extensions must be an object")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ArtifactRef":
        if not isinstance(data, Mapping):
            raise ProtocolError("artifact reference must be an object")
        known = {item.name for item in fields(cls)}
        values = {key: value for key, value in data.items() if key in known}
        unknown = {key: value for key, value in data.items() if key not in known}
        extensions = dict(values.pop("extensions", {}) or {})
        if unknown:
            extensions["_unknown_fields"] = {**extensions.get("_unknown_fields", {}), **unknown}
        return cls(**values, extensions=extensions)


@dataclass(slots=True)
class MessageEnvelope:
    message_type: str
    kind: MessageKind
    run_id: str
    actor: str
    recipient: str
    payload: dict[str, Any] = field(default_factory=dict)
    payload_version: int = 1
    protocol_version: str = PROTOCOL_VERSION
    message_id: str = field(default_factory=lambda: new_id("msg"))
    task_id: str | None = None
    session_id: str | None = None
    correlation_id: str | None = None
    causation_id: str | None = None
    sequence: int | None = None
    state_version: int | None = None
    created_at: str = field(default_factory=utc_now)
    status: MessageStatus | None = None
    artifacts: list[ArtifactRef] = field(default_factory=list)
    extensions: dict[str, Any] = field(default_factory=dict)
    # Fields introduced by a newer minor protocol are preserved across round trips.
    unknown_fields: dict[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.kind, str):
            self.kind = MessageKind(self.kind.upper())
        if isinstance(self.status, str):
            self.status = MessageStatus(self.status.lower())
        if not isinstance(self.artifacts, list):
            raise ProtocolError("artifacts must be a list")
        self.artifacts = [
            ArtifactRef.from_dict(item) if isinstance(item, Mapping) else item for item in self.artifacts
        ]
        if not all(isinstance(item, ArtifactRef) for item in self.artifacts):
            raise ProtocolError("artifacts must contain ArtifactRef objects")
        if not isinstance(self.extensions, dict):
            raise ProtocolError("extensions must be an object")
        if not isinstance(self.unknown_fields, dict):
            raise ProtocolError("unknown_fields must be an object")
        self.validate_envelope()

    def validate_envelope(self) -> None:
        match = _PROTOCOL_PATTERN.fullmatch(self.protocol_version)
        if not match or int(match.group(1)) != PROTOCOL_MAJOR:
            raise ProtocolError(f"unsupported protocol_version: {self.protocol_version}")
        if not self.message_type or "." not in self.message_type:
            raise ProtocolError("message_type must be a namespaced, non-empty string")
        if self.payload_version < 1:
            raise ProtocolError("payload_version must be >= 1")
        if not self.run_id or not self.message_id:
            raise ProtocolError("run_id and message_id are required")
        validate_role_name(self.actor, field="actor")
        if not isinstance(self.recipient, str) or not self.recipient:
            raise ProtocolError("recipient must be a non-empty string")
        if self.recipient != BROADCAST_RECIPIENT:
            validate_role_name(self.recipient, field="recipient")
        if not isinstance(self.payload, dict):
            raise ProtocolError("payload must be a JSON object")
        if self.sequence is not None and self.sequence < 1:
            raise ProtocolError("sequence must be >= 1")
        if self.kind == MessageKind.COMPLETION:
            if not self.correlation_id or not self.task_id or self.status is None:
                raise ProtocolError("completion requires correlation_id, task_id and status")
            if self.state_version is None:
                raise ProtocolError("completion requires state_version")
        if self.kind == MessageKind.TASK_MESSAGE and not self.task_id:
            raise ProtocolError("task message requires task_id")
        if self.kind == MessageKind.COMMAND:
            if not self.extensions.get("idempotency_key"):
                raise ProtocolError("command requires extensions.idempotency_key")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        unknown = data.pop("unknown_fields")
        data["kind"] = self.kind.value
        data["status"] = self.status.value if self.status else None
        data.update(unknown)
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MessageEnvelope":
        if not isinstance(data, Mapping):
            raise ProtocolError("message envelope must be an object")
        known = {item.name for item in fields(cls)} - {"unknown_fields"}
        values = {key: value for key, value in data.items() if key in known}
        unknown = {key: value for key, value in data.items() if key not in known}
        return cls(**values, unknown_fields=unknown)

    @classmethod
    def from_json(cls, raw: str) -> "MessageEnvelope":
        return cls.from_dict(json.loads(raw))

    @classmethod
    def action(
        cls,
        *,
        run_id: str,
        message_type: str,
        payload: dict[str, Any],
        state_version: int,
        actor: str,
        recipient: str,
        task_id: str | None = None,
        session_id: str | None = None,
        payload_version: int = 1,
        deadline_at: str | None = None,
    ) -> "MessageEnvelope":
        extensions = {"deadline_at": deadline_at} if deadline_at else {}
        return cls(
            kind=MessageKind.ACTION,
            message_type=message_type,
            payload_version=payload_version,
            run_id=run_id,
            task_id=task_id,
            session_id=session_id,
            state_version=state_version,
            actor=actor,
            recipient=recipient,
            payload=payload,
            extensions=extensions,
        )

    @classmethod
    def completion(
        cls,
        action: "MessageEnvelope",
        *,
        actor: str,
        status: MessageStatus,
        payload: dict[str, Any],
        artifacts: list[ArtifactRef | dict[str, Any]] | None = None,
    ) -> "MessageEnvelope":
        if action.kind != MessageKind.ACTION:
            raise ProtocolError("completion must reference an action")
        return cls(
            kind=MessageKind.COMPLETION,
            message_type=action.message_type,
            payload_version=action.payload_version,
            run_id=action.run_id,
            task_id=action.task_id,
            session_id=action.session_id,
            correlation_id=action.message_id,
            causation_id=action.message_id,
            state_version=action.state_version,
            actor=actor,
            recipient=action.actor,
            status=status,
            payload=payload,
            artifacts=artifacts or [],
        )

    @classmethod
    def command(
        cls,
        *,
        run_id: str,
        message_type: str,
        payload: dict[str, Any],
        idempotency_key: str,
        actor: str,
        recipient: str,
        payload_version: int = 1,
    ) -> "MessageEnvelope":
        return cls(
            kind=MessageKind.COMMAND,
            message_type=message_type,
            payload_version=payload_version,
            run_id=run_id,
            actor=actor,
            recipient=recipient,
            payload=payload,
            extensions={"idempotency_key": idempotency_key},
        )


class InteractionStrategy(ABC):
    """Validation/normalization strategy for one versioned information type."""

    message_type: str
    payload_version: int = 1

    @abstractmethod
    def validate(self, message: MessageEnvelope) -> None:
        raise NotImplementedError

    def normalize(self, message: MessageEnvelope) -> MessageEnvelope:
        return message


class SchemaInteractionStrategy(InteractionStrategy):
    """Declarative required-field strategy suitable for most new payloads."""

    def __init__(
        self,
        message_type: str,
        *,
        payload_version: int = 1,
        required: Mapping[MessageKind | str, tuple[str, ...]] | None = None,
        validators: Mapping[MessageKind | str, Callable[[dict[str, Any]], None]] | None = None,
    ) -> None:
        self.message_type = message_type
        self.payload_version = payload_version
        self.required = {MessageKind(k) if isinstance(k, str) else k: v for k, v in (required or {}).items()}
        self.validators = {
            MessageKind(k) if isinstance(k, str) else k: v for k, v in (validators or {}).items()
        }

    def validate(self, message: MessageEnvelope) -> None:
        if message.message_type != self.message_type or message.payload_version != self.payload_version:
            raise ProtocolError("strategy does not match message type/version")
        missing = [key for key in self.required.get(message.kind, ()) if key not in message.payload]
        if missing:
            raise ProtocolError(f"{self.message_type} missing payload fields: {', '.join(missing)}")
        validator = self.validators.get(message.kind)
        if validator:
            validator(message.payload)


class InteractionRegistry:
    def __init__(self) -> None:
        self._strategies: dict[tuple[str, int], InteractionStrategy] = {}

    def register(self, strategy: InteractionStrategy, *, replace: bool = False) -> None:
        key = (strategy.message_type, strategy.payload_version)
        if key in self._strategies and not replace:
            raise ProtocolError(f"interaction strategy already registered: {key}")
        self._strategies[key] = strategy

    def validate(self, message: MessageEnvelope) -> MessageEnvelope:
        message.validate_envelope()
        key = (message.message_type, message.payload_version)
        strategy = self._strategies.get(key)
        if strategy is None:
            raise ProtocolError(f"no interaction strategy registered for {key}")
        strategy.validate(message)
        return strategy.normalize(message)

    def load_entry_points(self) -> None:
        from importlib.metadata import entry_points

        for entry_point in entry_points(group="rsi.interactions"):
            strategy = entry_point.load()()
            self.register(strategy)


def _valid_questions(payload: dict[str, Any]) -> None:
    if not isinstance(payload["questions"], list) or not payload["questions"]:
        raise ProtocolError("questions must be a non-empty list")


def _valid_subagent_action(payload: dict[str, Any]) -> None:
    if not isinstance(payload.get("role"), str) or not payload["role"]:
        raise ProtocolError("role must be a non-empty string")
    if not isinstance(payload.get("objective"), str) or not payload["objective"]:
        raise ProtocolError("objective must be a non-empty string")
    if not isinstance(payload.get("inputs"), dict):
        raise ProtocolError("inputs must be an object")


def _valid_subagent_completion(payload: dict[str, Any]) -> None:
    if "output" in payload and not isinstance(payload["output"], dict):
        raise ProtocolError("completion output must be an object")


def _valid_question(payload: dict[str, Any]) -> None:
    if not isinstance(payload.get("target"), str) or not payload["target"]:
        raise ProtocolError("question target must be a non-empty string")
    if not isinstance(payload.get("question"), str) or not payload["question"]:
        raise ProtocolError("question must be a non-empty string")
    if not isinstance(payload.get("response_schema"), dict):
        raise ProtocolError("response_schema must be an object")


def _valid_answer(payload: dict[str, Any]) -> None:
    if not isinstance(payload["answer"], dict):
        raise ProtocolError("answer must be an object")
    if not isinstance(payload.get("source"), str) or not payload["source"]:
        raise ProtocolError("answer source must be a non-empty string")


def default_registry(*, load_plugins: bool = False) -> InteractionRegistry:
    registry = InteractionRegistry()
    registry.register(
        SchemaInteractionStrategy(
            "user.interaction",
            required={MessageKind.ACTION: ("interaction_kind", "questions")},
            validators={MessageKind.ACTION: _valid_questions},
        )
    )
    registry.register(
        SchemaInteractionStrategy(
            "subagent.task",
            required={MessageKind.ACTION: ("role", "operation", "objective", "inputs", "output_type")},
            validators={
                MessageKind.ACTION: _valid_subagent_action,
                MessageKind.COMPLETION: _valid_subagent_completion,
            },
        )
    )
    registry.register(
        SchemaInteractionStrategy(
            "subagent.question",
            required={MessageKind.TASK_MESSAGE: ("question_kind", "target", "question", "response_type", "response_schema")},
            validators={MessageKind.TASK_MESSAGE: _valid_question},
        )
    )
    registry.register(
        SchemaInteractionStrategy(
            "subagent.answer",
            required={MessageKind.TASK_MESSAGE: ("answer", "source")},
            validators={MessageKind.TASK_MESSAGE: _valid_answer},
        )
    )
    for command_type in ("run.stop", "run.pause", "run.resume", "environment.change", "target.change", "review.submit"):
        registry.register(SchemaInteractionStrategy(command_type))
    registry.register(
        SchemaInteractionStrategy(
            "agent.message",
            required={MessageKind.DIRECT: ("context",)},
        )
    )
    registry.register(SchemaInteractionStrategy("subagent.started"))
    registry.register(SchemaInteractionStrategy("control.stop"))
    registry.register(SchemaInteractionStrategy("control.cancel"))
    registry.register(SchemaInteractionStrategy("run.event"))
    if load_plugins:
        registry.load_entry_points()
    return registry
