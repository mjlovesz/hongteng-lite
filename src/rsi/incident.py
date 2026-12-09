"""Incident records — every exception becomes something the user can see.

Shared infrastructure, not a business module: the flow engine, the handler worker and the
driver all raise incidents, and none of them may own the record format.

Three severities, decided by *whether the work can still go on*:

- ``fatal``      — the next step needs this result and nothing can replace it. The affected
                   scope stops and the user has to decide.
- ``retryable``  — the failure looks transient (timeout, crashed worker, lock contention,
                   dropped connection). The same request is tried again; once the attempts
                   run out the severity is re-decided by impact.
- ``bypass``     — the result can be missing or has a substitute, and the main goal (QPS
                   tuning) is unaffected. The flow goes on, but the user is still told what
                   was skipped.

An incident that is only written to a file is not "handled": the same record is pushed to
the coordinator as a ``workflow.incident`` event, and the coordinator has to relay it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .messages import new_id, utc_now

__all__ = [
    "BYPASS",
    "FATAL",
    "RETRYABLE",
    "SEVERITIES",
    "Incident",
    "IncidentLog",
    "escalate",
    "retry_delay",
]

Severity = Literal["fatal", "retryable", "bypass"]

FATAL: Severity = "fatal"
RETRYABLE: Severity = "retryable"
BYPASS: Severity = "bypass"
SEVERITIES: tuple[Severity, ...] = (FATAL, RETRYABLE, BYPASS)

# A source that keeps failing is not having a bad minute: what looked like something we
# could skip becomes something that has to be retried, and then something that stops us.
DEFAULT_ESCALATION_THRESHOLD = 3
# Retry backoff: 2s, 4s, 8s ... capped, so a stuck module does not turn into a busy loop.
DEFAULT_BACKOFF_BASE = 2.0
DEFAULT_BACKOFF_CAP = 60.0


@dataclass(slots=True)
class Incident:
    """One thing that went wrong, in the shape the user is told about."""

    severity: Severity
    source: str
    action: str
    error: str
    error_type: str = ""
    impact: str = ""
    next_step: str = ""
    run_id: str | None = None
    exp_id: str | None = None
    stage: str | None = None
    step: str | None = None
    message_type: str | None = None
    call_id: str | None = None
    attempt: int | None = None
    max_attempts: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    incident_id: str = field(default_factory=lambda: new_id("inc"))
    occurred_at: str = field(default_factory=utc_now)
    handled: bool = False

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {', '.join(SEVERITIES)}")
        if not self.source:
            raise ValueError("incident requires a source")
        if not self.action:
            raise ValueError("incident requires an action")

    def to_dict(self) -> dict[str, Any]:
        return {
            "incident_id": self.incident_id,
            "occurred_at": self.occurred_at,
            "severity": self.severity,
            "source": self.source,
            "action": self.action,
            "error": self.error,
            "error_type": self.error_type,
            "impact": self.impact,
            "next": self.next_step,
            "run_id": self.run_id,
            "exp_id": self.exp_id,
            "stage": self.stage,
            "step": self.step,
            "message_type": self.message_type,
            "call_id": self.call_id,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "detail": self.detail,
            "handled": self.handled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Incident":
        return cls(
            severity=data.get("severity", BYPASS),
            source=str(data.get("source") or ""),
            action=str(data.get("action") or ""),
            error=str(data.get("error") or ""),
            error_type=str(data.get("error_type") or ""),
            impact=str(data.get("impact") or ""),
            next_step=str(data.get("next") or ""),
            run_id=data.get("run_id"),
            exp_id=data.get("exp_id"),
            stage=data.get("stage"),
            step=data.get("step"),
            message_type=data.get("message_type"),
            call_id=data.get("call_id"),
            attempt=data.get("attempt"),
            max_attempts=data.get("max_attempts"),
            detail=data.get("detail") if isinstance(data.get("detail"), dict) else {},
            incident_id=str(data.get("incident_id") or new_id("inc")),
            occurred_at=str(data.get("occurred_at") or utc_now()),
            handled=bool(data.get("handled")),
        )

    def summary(self) -> str:
        """One line for a status dump: what happened, how bad, what happens next."""
        where = " / ".join(part for part in (self.exp_id, self.stage, self.step) if part)
        head = f"[{self.severity}] {self.source}"
        if where:
            head += f" ({where})"
        tail = f" -> {self.action}"
        if self.next_step:
            tail += f"; {self.next_step}"
        return f"{head}: {self.error or self.error_type or 'unknown error'}{tail}"


class IncidentLog:
    """Append-only JSONL incident log; a torn tail can never lose an earlier record."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(self, incident: Incident) -> Incident:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(incident.to_dict(), ensure_ascii=False)
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return incident

    def read(self) -> list[dict[str, Any]]:
        """Every readable record; a corrupt line is skipped rather than failing the read."""
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        for raw in self.path.read_text(encoding="utf-8").splitlines():
            text = raw.strip()
            if not text:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                records.append(data)
        return records

    def unhandled(self) -> list[dict[str, Any]]:
        return [item for item in self.read() if not item.get("handled")]

    def count(self) -> int:
        return len(self.read())


def escalate(severity: Severity, consecutive_failures: int, threshold: int = DEFAULT_ESCALATION_THRESHOLD) -> Severity:
    """Bump a severity when the same source keeps failing.

    One skipped thing is fine to walk around; three in a row is a pattern, so the caller
    has to start retrying it — and a retryable failure that keeps happening is fatal.
    """
    if severity == BYPASS and int(consecutive_failures) >= int(threshold):
        return RETRYABLE
    return severity


def retry_delay(attempt: int, *, base: float = DEFAULT_BACKOFF_BASE, cap: float = DEFAULT_BACKOFF_CAP) -> float:
    """Exponential backoff in seconds for the given 1-based attempt number."""
    step = max(1, int(attempt))
    return float(min(cap, base * (2 ** (step - 1))))
