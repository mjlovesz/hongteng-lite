"""Workflow driver: keeps the workflow mailbox from stalling, and watches for trouble.

职责范围（只管“叫醒”和“巡视”，不管流程内容）：
- 管：定时看 workflow 邮箱——有未读就发一条 `workflow.wake` 让 handler 去处理；
  有实验在排队时定期叫醒 workflow 去轮询资源池；人评窗口到期时叫醒它收尾。
- 管：把 worker 写下的异常、死信、坏掉的 run 状态转成 `workflow.incident` 告诉协调者，
  让用户不必去翻日志才知道出了事。
- 不管：不读不改 run 的状态内容，不替 workflow 推进任何步骤，不判定异常属于哪一类。

Why it exists: a detached module worker (e.g. `eval`) replies to the `workflow` mailbox long
after the workflow worker that made the call has exited. That reply is delivered, but it does
not start a new workflow worker, so something has to look at the mailbox and knock.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ..incident import BYPASS, FATAL, RETRYABLE, Incident, IncidentLog
from ..mailbox import FileMailbox
from ..messages import MessageEnvelope, MessageKind, new_id
from ..post_send import DeliveryError, MessageBus

DRIVER_ACTOR = "driver"
DEFAULT_COORDINATOR = "mainAgent"
# Environment variable through which the msg core tells child workers which mailboxes are
# already being processed. The driver is not a worker: it must always be allowed to start one.
_ACTIVE_RECIPIENTS_ENV = "RSI_ACTIVE_RECIPIENTS"
# Where the driver remembers how far it has already reported the worker incident log.
_INCIDENT_CURSOR = ".driver_incident_offset"
# Where the driver remembers which dead letters it has already told the user about.
_DEAD_LETTER_CURSOR = ".driver_dead_letters.json"


def _load_state(runs_root: Path, run_id: str) -> dict[str, Any] | None:
    path = runs_root / run_id / "state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def unreadable_run_ids(runs_root: str | Path) -> list[str]:
    """Run directories whose state file exists but cannot be read.

    Such a run is invisible to every other check here, so it would stall silently forever.
    """
    root = Path(runs_root)
    if not root.exists():
        return []
    broken = []
    for run_dir in sorted(root.iterdir()):
        if run_dir.is_dir() and (run_dir / "state.json").exists() and _load_state(root, run_dir.name) is None:
            broken.append(run_dir.name)
    return broken


def active_run_ids(runs_root: str | Path) -> list[str]:
    """Runs that are still ACTIVE (not yet stopped or failed)."""
    root = Path(runs_root)
    if not root.exists():
        return []
    found = []
    for run_dir in sorted(root.iterdir()):
        state = _load_state(root, run_dir.name) if run_dir.is_dir() else None
        if state and state.get("status") == "ACTIVE":
            found.append(run_dir.name)
    return found


def queued_run_ids(runs_root: str | Path) -> list[str]:
    """ACTIVE runs that have at least one experiment waiting in the card queue."""
    found = []
    for run_id in active_run_ids(runs_root):
        state = _load_state(Path(runs_root), run_id) or {}
        experiments = state.get("experiments") or {}
        if any(item.get("step") == "queued" for item in experiments.values()):
            found.append(run_id)
    return found


def review_due_run_ids(runs_root: str | Path, *, now: float | None = None) -> list[str]:
    """Runs whose human review window has run out — including runs that already ended.

    The outer loop's timeout must fire even when the inner loop is over (a run that reached its
    target still has unreviewed experiences), so the driver knocks once the deadline has passed.
    """
    root = Path(runs_root)
    if not root.exists():
        return []
    moment = time.time() if now is None else float(now)
    found = []
    for run_dir in sorted(root.iterdir()):
        state = _load_state(root, run_dir.name) if run_dir.is_dir() else None
        if not state:
            continue
        reviews = state.get("experience_reviews") or {}
        if any(
            review.get("status") == "open" and float(review.get("deadline") or 0.0) <= moment
            for review in reviews.values()
            if isinstance(review, dict)
        ):
            found.append(run_dir.name)
    return found


def _coordinator(runs_root: str | Path, run_id: str | None) -> str:
    if run_id:
        state = _load_state(Path(runs_root), run_id) or {}
        roles = state.get("roles") or {}
        name = str(roles.get("coordinator") or "").strip()
        if name:
            return name
    return DEFAULT_COORDINATOR


def report(bus: MessageBus, incident: Incident, coordinator: str) -> None:
    """Push one incident to whoever talks to the user."""
    bus.send(
        MessageEnvelope(
            kind=MessageKind.EVENT,
            message_type="workflow.incident",
            run_id=incident.run_id or "unknown",
            actor=DRIVER_ACTOR,
            recipient=coordinator,
            payload=incident.to_dict(),
        )
    )


def _incident_offset(mailbox_root: Path) -> int:
    try:
        return int((mailbox_root / _INCIDENT_CURSOR).read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def _save_incident_offset(mailbox_root: Path, offset: int) -> None:
    path = mailbox_root / _INCIDENT_CURSOR
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(int(offset)), encoding="utf-8")


def forward_worker_incidents(bus: MessageBus, mailbox_root: Path, runs_root: str | Path) -> int:
    """Relay what the workers recorded (crashes, dead letters, retries) to the coordinator.

    The workers cannot address the coordinator themselves — they do not know who it is —
    so the driver is the one place that turns their log into a message the user will see.
    """
    path = mailbox_root / "incidents.jsonl"
    if not path.exists():
        return 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    start = _incident_offset(mailbox_root)
    if start >= len(lines):
        return 0
    forwarded = 0
    for raw in lines[start:]:
        text = raw.strip()
        if not text:
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        incident = Incident.from_dict(data)
        report(bus, incident, _coordinator(runs_root, incident.run_id))
        forwarded += 1
    _save_incident_offset(mailbox_root, len(lines))
    return forwarded


def report_broken_runs(bus: MessageBus, runs_root: str | Path) -> int:
    """A run whose state cannot be read is stuck with no way to say so by itself."""
    reported = 0
    for run_id in unreadable_run_ids(runs_root):
        report(
            bus,
            Incident(
                severity=FATAL,
                source="driver",
                action="run_failed",
                error=f"run {run_id} 的 state.json 无法读取",
                error_type="UnreadableState",
                impact="这个 run 既不会被唤醒也不会推进，流程停在这里",
                next_step="需人工介入：检查或恢复该 run 的状态文件",
                run_id=run_id,
            ),
            _coordinator(runs_root, None),
        )
        reported += 1
    return reported


def _dead_letter_keys(mailbox_root: Path) -> set[str]:
    try:
        data = json.loads((mailbox_root / _DEAD_LETTER_CURSOR).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(item) for item in data} if isinstance(data, list) else set()


def _save_dead_letter_keys(mailbox_root: Path, keys: set[str]) -> None:
    path = mailbox_root / _DEAD_LETTER_CURSOR
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(keys), ensure_ascii=False), encoding="utf-8")


def report_dead_letters(bus: MessageBus, mailbox: FileMailbox, runs_root: str | Path) -> int:
    """Dead letters are the one place a message can vanish without anybody noticing."""
    reported = 0
    root = mailbox.root
    if not root.exists():
        return 0
    seen = _dead_letter_keys(root)
    for role_dir in sorted(root.iterdir()):
        if not role_dir.is_dir() or role_dir.name.startswith("."):
            continue
        try:
            entries = mailbox.dead_letters(role_dir.name)
        except Exception:  # noqa: BLE001 - a broken log must not stop the patrol
            continue
        for entry in entries:
            message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
            key = f"{role_dir.name}:{message.get('message_id') or entry.get('raw') or entry.get('rejected_at')}"
            if key in seen:
                continue
            seen.add(key)
            run_id = str(message.get("run_id") or "") or None
            report(
                bus,
                Incident(
                    severity=BYPASS,
                    source=role_dir.name,
                    action="dead_lettered",
                    error=str(entry.get("reason") or "message moved to the dead-letter log"),
                    error_type="DeadLetter",
                    impact="这条消息不会再被处理",
                    next_step="无需操作；要恢复就修好内容后重发",
                    run_id=run_id,
                    message_type=str(message.get("message_type") or "") or None,
                    detail={"dead_letter": str(mailbox.dead_letter_path(role_dir.name))},
                ),
                _coordinator(runs_root, run_id),
            )
            reported += 1
    if reported:
        _save_dead_letter_keys(root, seen)
    return reported


def wake(bus: MessageBus, run_id: str, reason: str) -> None:
    bus.send(
        MessageEnvelope.command(
            run_id=run_id,
            message_type="workflow.wake",
            payload={"reason": reason},
            idempotency_key=new_id("wake"),
            actor=DRIVER_ACTOR,
            recipient="workflow",
        )
    )


def drive(
    *,
    mailbox_root: str | Path,
    handlers_file: str | Path,
    runs_root: str | Path,
    interval: float = 5.0,
    once: bool = False,
) -> None:
    """Loop forever: knock on the workflow mailbox when there is something to pick up."""
    os.environ.pop(_ACTIVE_RECIPIENTS_ENV, None)
    mailbox = FileMailbox(mailbox_root)
    handlers = Path(handlers_file)
    while True:
        try:
            # A fresh bus each round: it reads its environment at construction.
            bus = MessageBus(mailbox, config_file=handlers)
            active = active_run_ids(runs_root)
            if active and mailbox.unread_count("workflow"):
                for run_id in active:
                    wake(bus, run_id, "unread")
            else:
                for run_id in queued_run_ids(runs_root):
                    wake(bus, run_id, "queue")
            # Outer loop: an expired review window has to be handled even after the run ended.
            for run_id in review_due_run_ids(runs_root):
                wake(bus, run_id, "review")
            # Anything that went wrong anywhere has to reach the user, not just a log file.
            forward_worker_incidents(bus, Path(mailbox_root), runs_root)
            report_broken_runs(bus, runs_root)
            report_dead_letters(bus, mailbox, runs_root)
        except (DeliveryError, OSError, ValueError) as error:
            print(f"[drive] {type(error).__name__}: {error}", flush=True)
            try:
                IncidentLog(Path(mailbox_root) / "incidents.jsonl").append(
                    Incident(
                        severity=RETRYABLE,
                        source="driver",
                        action="retrying",
                        error=f"{type(error).__name__}: {error}",
                        error_type=type(error).__name__,
                        impact="这一轮巡视没做完，下一轮会重试",
                        next_step="无需操作；反复出现请查驱动进程",
                    )
                )
            except OSError:
                pass
        if once:
            return
        time.sleep(interval)
