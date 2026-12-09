"""Persistent workflow state with atomic, idempotency-friendly transactions."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

from .filelock import FileLock as _FileLock
from .messages import MessageEnvelope, MessageKind, new_id, utc_now


class Stage(str, Enum):
    INIT = "INIT"
    BASELINE = "BASELINE"
    ANALYZE = "ANALYZE"
    PROPOSE = "PROPOSE"
    DEVELOP = "DEVELOP"
    EVALUATE = "EVALUATE"
    SUMMARIZE = "SUMMARIZE"
    REVIEW = "REVIEW"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


class RunStatus(str, Enum):
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    CANCELLING = "CANCELLING"
    COMPLETED = "COMPLETED"


@dataclass(slots=True)
class RunState:
    run_id: str
    contract: dict[str, Any]
    stage: Stage = Stage.INIT
    status: RunStatus = RunStatus.ACTIVE
    state_version: int = 0
    cycle: int = 0
    pending_action: dict[str, Any] | None = None
    task_status: TaskStatus | None = None
    context: dict[str, Any] = field(default_factory=dict)
    processed_completions: list[str] = field(default_factory=list)
    applied_commands: list[str] = field(default_factory=list)
    # Replay-stable outputs keyed by input message or command idempotency key.
    message_responses: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    command_responses: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    pending_commands: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    stop_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["stage"] = self.stage.value
        data["status"] = self.status.value
        data["task_status"] = self.task_status.value if self.task_status else None
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunState":
        values = dict(data)
        values["stage"] = Stage(values["stage"])
        values["status"] = RunStatus(values["status"])
        if values.get("task_status"):
            values["task_status"] = TaskStatus(values["task_status"])
        return cls(**values)

    def action(self) -> MessageEnvelope | None:
        return MessageEnvelope.from_dict(self.pending_action) if self.pending_action else None

    def add_event(self, event_type: str, payload: dict[str, Any]) -> None:
        event = MessageEnvelope(
            kind=MessageKind.EVENT,
            message_type="run.event",
            run_id=self.run_id,
            actor="workflow",
            recipient="*",
            state_version=self.state_version,
            payload={"event_type": event_type, **payload},
        )
        self.events.append(event.to_dict())


class RunRepository(ABC):
    @abstractmethod
    def create(self, contract: dict[str, Any], run_id: str | None = None) -> RunState:
        raise NotImplementedError

    @abstractmethod
    def get(self, run_id: str) -> RunState:
        raise NotImplementedError

    @abstractmethod
    @contextmanager
    def edit(self, run_id: str) -> Iterator[RunState]:
        raise NotImplementedError


class InMemoryRunRepository(RunRepository):
    def __init__(self) -> None:
        self._states: dict[str, RunState] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._guard = threading.Lock()

    def _lock(self, run_id: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(run_id, threading.RLock())

    def create(self, contract: dict[str, Any], run_id: str | None = None) -> RunState:
        run_id = run_id or new_id("run")
        with self._lock(run_id):
            if run_id in self._states:
                raise ValueError(f"run already exists: {run_id}")
            state = RunState(run_id=run_id, contract=deepcopy(contract))
            state.context.update({"baselines": [], "experiences": [], "experiments": []})
            state.add_event("run_created", {"run_id": run_id})
            self._states[run_id] = deepcopy(state)
            return deepcopy(state)

    def get(self, run_id: str) -> RunState:
        with self._lock(run_id):
            return deepcopy(self._states[run_id])

    @contextmanager
    def edit(self, run_id: str) -> Iterator[RunState]:
        with self._lock(run_id):
            working = deepcopy(self._states[run_id])
            yield working
            working.updated_at = utc_now()
            self._states[run_id] = deepcopy(working)


class FileRunRepository(RunRepository):
    """One atomic state.json per run; message handlers are serialized by a run lock."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _run_dir(self, run_id: str) -> Path:
        return self.root / run_id

    def _state_path(self, run_id: str) -> Path:
        return self._run_dir(run_id) / "state.json"

    def create(self, contract: dict[str, Any], run_id: str | None = None) -> RunState:
        run_id = run_id or new_id("run")
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=False)
        state = RunState(run_id=run_id, contract=deepcopy(contract))
        state.context.update({"baselines": [], "experiences": [], "experiments": []})
        state.add_event("run_created", {"run_id": run_id})
        with _FileLock(run_dir / ".lock"):
            self._write(state)
        return state

    def get(self, run_id: str) -> RunState:
        """Read one run under the run lock so a concurrent os.replace cannot race."""
        with _FileLock(self._run_dir(run_id) / ".lock"):
            return self._read(run_id)

    def _read(self, run_id: str) -> RunState:
        return RunState.from_dict(json.loads(self._state_path(run_id).read_text(encoding="utf-8")))

    @contextmanager
    def edit(self, run_id: str) -> Iterator[RunState]:
        run_dir = self._run_dir(run_id)
        lock = _FileLock(run_dir / ".lock")
        lock.__enter__()
        try:
            state = self._read(run_id)
            yield state
            state.updated_at = utc_now()
            self._write(state)
        finally:
            lock.__exit__(None, None, None)

    def _write(self, state: RunState) -> None:
        path = self._state_path(state.run_id)
        fd, temporary = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state.to_dict(), handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
