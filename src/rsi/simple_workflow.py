"""Minimal testable RSI workflow for quick end-to-end verification.

Implements the simplified 4-stage loop:
    INIT (alignment) -> BASELINE -> [INNER_LOOP -> OUTER_REVIEW] x N -> STOPPED

Interface contract:
    - Engine entry: SimpleWorkflowEngine.handle(message) -> list[MessageEnvelope]
    - Registered handler: handle(message, context) -> HandlerResult
    - Standalone CLI for creating a run and rendering status; mailbox consumption
      is owned by rsi.handler_worker.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .contract import deep_merge, load_contract, normalize_contract
from .evaluation import evaluate
from .handler import HandlerContext, HandlerResult, PermanentMessageError
from .knowledge import KnowledgeStore
from .mailbox import FileMailbox
from .messages import (
    MessageEnvelope,
    MessageKind,
    MessageStatus,
    ProtocolError,
    new_id,
    utc_now,
)
from .post_send import MessageBus
from .state import _FileLock

DEFAULT_STATE_ROOT = ".rsi/simple_runs"
DEFAULT_KNOWLEDGE_ROOT = ".rsi/simple_knowledge"
DEFAULT_MAILBOX_ROOT = ".rsi/mailbox"


class SimpleWorkflowEngine:
    """Minimal file-backed passive workflow engine with unified list-returning handle()."""

    def __init__(
        self,
        state_root: str | Path = DEFAULT_STATE_ROOT,
        knowledge_root: str | Path = DEFAULT_KNOWLEDGE_ROOT,
    ) -> None:
        self.state_root = Path(state_root)
        self.knowledge = KnowledgeStore(knowledge_root)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_and_start(
        self,
        contract: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> tuple[dict[str, Any], list[MessageEnvelope]]:
        run_id = run_id or new_id("simple-run")
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=False)
        state: dict[str, Any] = {
            "run_id": run_id,
            "contract": normalize_contract(contract),
            "stage": "INIT",
            "status": "ACTIVE",
            "cycle": 0,
            "state_version": 0,
            "pending_action": None,
            "task_status": None,
            "initial_baseline": None,
            "champion": None,
            "experiments": [],
            "experiences": [],
            "processed_completions": [],
            "applied_commands": [],
            "message_responses": {},
            "command_responses": {},
            "pending_env_patches": [],
            "events": [],
            "stop_reason": None,
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
        self._event(state, "run_created", {"run_id": run_id})
        outbound = self._advance(state, emit_terminal=True)
        self._save(state)
        return state, outbound

    def get_state(self, run_id: str) -> dict[str, Any]:
        run_dir = self._run_dir(run_id)
        with _FileLock(run_dir / ".lock"):
            return self._load_unlocked(run_id)

    def handle(self, message: MessageEnvelope) -> list[MessageEnvelope]:
        """Unified message entry point returning zero or more outbound messages."""
        message.validate_envelope()
        run_dir = self._run_dir(message.run_id)
        if not self._state_path(message.run_id).exists():
            raise ProtocolError(f"unknown run_id: {message.run_id}")

        with _FileLock(run_dir / ".lock"):
            state = self._load_unlocked(message.run_id)
            if message.kind == MessageKind.COMPLETION:
                if message.message_id in state["message_responses"]:
                    return [MessageEnvelope.from_dict(item) for item in state["message_responses"][message.message_id]]
                outbound = self._on_completion(state, message)
                state["message_responses"][message.message_id] = [item.to_dict() for item in outbound]
            elif message.kind == MessageKind.COMMAND:
                key = message.extensions.get("idempotency_key")
                if key in state["command_responses"]:
                    return [MessageEnvelope.from_dict(item) for item in state["command_responses"][key]]
                outbound = self._on_command(state, message)
                state["command_responses"][key] = [item.to_dict() for item in outbound]
            elif message.kind == MessageKind.EVENT:
                if message.message_id in state["message_responses"]:
                    return [MessageEnvelope.from_dict(item) for item in state["message_responses"][message.message_id]]
                outbound = self._on_event(state, message)
                state["message_responses"][message.message_id] = [item.to_dict() for item in outbound]
            else:
                raise ProtocolError(f"simple workflow does not accept kind={message.kind.value}")
            state["updated_at"] = utc_now()
            self._save(state)
            return outbound

    def rebind_pending_action(self, run_id: str, outbound: list[MessageEnvelope]) -> None:
        """Adopt the message ids a handler will actually deliver.

        `HandlerContext.outbound()` rewrites message ids to replay-stable hashes, so the
        persisted pending action must learn that id or later completions will not match.
        """
        if not outbound:
            return
        run_dir = self._run_dir(run_id)
        with _FileLock(run_dir / ".lock"):
            state = self._load_unlocked(run_id)
            pending = state.get("pending_action")
            if not pending:
                return
            for message in outbound:
                if message.task_id != pending.get("task_id") or message.state_version != pending.get("state_version"):
                    continue
                if message.message_id == pending.get("message_id"):
                    return
                pending["message_id"] = message.message_id
                state["pending_action"] = pending
                self._event(
                    state,
                    "pending_action_rebound",
                    {"action_id": message.message_id, "task_id": message.task_id},
                )
                state["updated_at"] = utc_now()
                self._save(state)
                return

    # ------------------------------------------------------------------
    # Inbound handlers
    # ------------------------------------------------------------------

    def _on_event(self, state: dict[str, Any], event: MessageEnvelope) -> list[MessageEnvelope]:
        if event.message_type != "subagent.started":
            return []
        action = self._pending_action(state)
        if not action or action.message_id != event.correlation_id or action.task_id != event.task_id:
            raise ProtocolError("subagent.started does not match pending action")
        if state["task_status"] == "PENDING":
            state["task_status"] = "RUNNING"
            self._event(state, "action_started", {"action_id": action.message_id, "task_id": action.task_id})
        return []

    def _on_command(self, state: dict[str, Any], command: MessageEnvelope) -> list[MessageEnvelope]:
        key = command.extensions.get("idempotency_key")
        if not key:
            raise ProtocolError("command requires extensions.idempotency_key")
        if key in state["applied_commands"]:
            self._event(state, "command_duplicate_ignored", {"idempotency_key": key})
            return []
        state["applied_commands"].append(key)
        self._event(state, "command_received", {"message_type": command.message_type, "payload": command.payload})

        cmd_type = command.message_type
        if cmd_type == "run.stop":
            state["status"] = "STOPPING"
            state["stop_reason"] = str(command.payload.get("reason") or "human_stop")
        elif cmd_type == "run.pause":
            if state["status"] == "ACTIVE":
                state["status"] = "PAUSED"
        elif cmd_type == "run.resume":
            if state["status"] == "PAUSED":
                state["status"] = "ACTIVE"
        elif cmd_type == "target.change":
            patch = command.payload.get("patch")
            if not isinstance(patch, dict):
                raise ProtocolError("target.change requires payload.patch object")
            state["contract"] = normalize_contract(deep_merge(state["contract"], {"target": patch}))
            self._event(state, "target_changed", {"target": state["contract"]["target"]})
        elif cmd_type == "environment.change":
            patch = command.payload.get("patch")
            if not isinstance(patch, dict):
                raise ProtocolError("environment.change requires payload.patch object")
            state["pending_env_patches"].append(patch)
        elif cmd_type == "review.submit":
            self._apply_review_decision(
                state,
                decision=str(command.payload.get("decision", "")),
                experience_ids=command.payload.get("experience_ids"),
                reviewer=str(command.payload.get("reviewer") or "user"),
            )
            if state["stage"] == "OUTER_REVIEW" and state["pending_action"]:
                state["pending_action"] = None
                state["task_status"] = "COMPLETED"
                self._finish_cycle(state)
        else:
            raise ProtocolError(f"unsupported command: {cmd_type}")

        return self._advance(state, emit_terminal=True)

    def _on_completion(self, state: dict[str, Any], completion: MessageEnvelope) -> list[MessageEnvelope]:
        if completion.message_id in state["processed_completions"]:
            self._event(state, "completion_duplicate_ignored", {"message_id": completion.message_id})
            return []

        if state["status"] == "STOPPING":
            state["processed_completions"].append(completion.message_id)
            state["pending_action"] = None
            state["task_status"] = None
            self._event(state, "completion_ignored_due_stop", {"message_id": completion.message_id})
            return self._advance(state, emit_terminal=True)

        action = self._pending_action(state)
        if not action:
            raise ProtocolError("no pending action for completion")
        if completion.correlation_id != action.message_id or completion.task_id != action.task_id:
            raise ProtocolError("completion does not reference pending action")
        if completion.state_version != action.state_version:
            raise ProtocolError("stale completion state_version")

        state["processed_completions"].append(completion.message_id)
        state["pending_action"] = None
        state["task_status"] = "COMPLETED"
        self._event(state, "action_completed", {"action_id": action.message_id, "status": completion.status.value})

        if completion.status == MessageStatus.FAILED:
            state["status"] = "FAILED"
            state["stage"] = "FAILED"
            state["stop_reason"] = str(completion.payload.get("error") or "subagent_failed")
            return self._advance(state, emit_terminal=True)

        if completion.status == MessageStatus.CANCELLED:
            if state["pending_env_patches"]:
                self._apply_env_patches(state)
            return self._advance(state, emit_terminal=True)

        if completion.status != MessageStatus.SUCCEEDED:
            raise ProtocolError(f"unsupported completion status: {completion.status}")

        stage = state["stage"]
        if stage == "INIT":
            self._complete_init(state, completion)
        elif stage == "BASELINE":
            self._complete_baseline(state, completion)
        elif stage == "INNER_LOOP":
            self._complete_inner_loop(state, completion)
        elif stage == "OUTER_REVIEW":
            self._complete_outer_review(state, completion)
        else:
            raise ProtocolError(f"unexpected completion in stage={stage}")

        return self._advance(state, emit_terminal=True)

    # ------------------------------------------------------------------
    # Stage transitions
    # ------------------------------------------------------------------

    def _advance(self, state: dict[str, Any], *, emit_terminal: bool) -> list[MessageEnvelope]:
        for _ in range(16):
            if state["status"] in {"STOPPED", "FAILED"} or state["stage"] in {"STOPPED", "FAILED"}:
                if emit_terminal:
                    return [self._control(state, "control.stop", {"reason": state["stop_reason"] or state["status"].lower()})]
                return []

            if state["status"] == "STOPPING":
                action = self._pending_action(state)
                if action and action.message_type == "subagent.task" and state["task_status"] != "CANCELLING":
                    state["task_status"] = "CANCELLING"
                    return [self._cancel(state, action, state["stop_reason"] or "human_stop")]
                if state["task_status"] == "CANCELLING":
                    return []
                state["pending_action"] = None
                state["task_status"] = None
                state["status"] = "STOPPED"
                state["stage"] = "STOPPED"
                state["stop_reason"] = state["stop_reason"] or "human_stop"
                self._event(state, "run_stopped", {"reason": state["stop_reason"]})
                emit_terminal = True
                continue

            if state["status"] == "PAUSED":
                return []

            action = self._pending_action(state)
            if action and state["pending_env_patches"] and action.message_type == "subagent.task":
                if state["task_status"] == "PENDING":
                    state["pending_action"] = None
                    state["task_status"] = None
                    self._event(state, "action_invalidated_before_start", {"action_id": action.message_id})
                    self._apply_env_patches(state)
                    continue
                if state["task_status"] == "RUNNING":
                    state["task_status"] = "CANCELLING"
                    return [self._cancel(state, action, "environment_changed")]
                return []

            if action:
                return []

            if state["pending_env_patches"]:
                self._apply_env_patches(state)
                continue

            emitted = self._enter_stage(state)
            if emitted:
                return emitted

        raise RuntimeError("simple workflow made no progress within 16 transitions")

    def _enter_stage(self, state: dict[str, Any]) -> list[MessageEnvelope]:
        stage = state["stage"]
        if stage == "INIT":
            return [
                self._issue(
                    state,
                    "user.interaction",
                    {
                        "interaction_kind": "project.alignment",
                        "title": "确认立项契约（简测版）",
                        "questions": [
                            {"field": "project.workdir", "label": "项目工程路径", "required": True},
                            {"field": "environment", "label": "服务器/可用卡/权重/镜像", "required": True},
                            {"field": "target.qps", "label": "目标 QPS 与 TTFT/TPOT 约束", "required": True},
                            {"field": "confirmed", "label": "确认启动基线测试", "required": True},
                        ],
                        "contract_draft": state["contract"],
                        "response_type": "project.alignment.answer",
                    },
                    task_id=f"{state['run_id']}-alignment",
                )
            ]

        if stage == "BASELINE":
            role = state["contract"]["roles"]["executor"]
            return [
                self._issue(
                    state,
                    "subagent.task",
                    {
                        "role": role,
                        "operation": "baseline",
                        "objective": "准备环境、测量性能基线并采集单/多并发 prof",
                        "inputs": {"contract": state["contract"]},
                        "output_type": "baseline.metrics",
                    },
                    task_id=f"{state['run_id']}-baseline-{len(state['processed_completions'])}",
                    session_id=f"{state['run_id']}-{role.lower()}-baseline",
                )
            ]

        if stage == "INNER_LOOP":
            role = state["contract"]["roles"]["optimizer"]
            return [
                self._issue(
                    state,
                    "subagent.task",
                    {
                        "role": role,
                        "operation": "inner_loop",
                        "objective": f"第 {state['cycle']} 轮内环：分析基线与 prof、提出并验证提案、总结执行与优化经验",
                        "inputs": {
                            "cycle": state["cycle"],
                            "initial_baseline": state["initial_baseline"],
                            "champion": state["champion"],
                            "constraints": state["contract"]["constraints"],
                            "target": state["contract"]["target"],
                            "knowledge": self._active_experiences(state),
                        },
                        "output_type": "se.inner_loop",
                    },
                    task_id=f"{state['run_id']}-cycle-{state['cycle']}-inner-{len(state['processed_completions'])}",
                    session_id=f"{state['run_id']}-{role.lower()}-cycle-{state['cycle']}",
                )
            ]

        if stage == "OUTER_REVIEW":
            window = float(state["contract"]["review"]["window_seconds"])
            cycle_exps = self._cycle_experiences(state)
            if window == 0:
                self._event(state, "review_auto_continued", {"experience_ids": [e["experience_id"] for e in cycle_exps]})
                self._finish_cycle(state)
                return []
            deadline = (datetime.now(timezone.utc) + timedelta(seconds=window)).isoformat()
            return [
                self._issue(
                    state,
                    "user.interaction",
                    {
                        "interaction_kind": "review.experience",
                        "title": f"第 {state['cycle']} 轮外环经验人评",
                        "questions": [{"field": "decision", "label": "accept（入共享库资格）或 reject（排除）", "required": True}],
                        "experience_ids": [e["experience_id"] for e in cycle_exps],
                        "experiences": cycle_exps,
                        "experiment_summary": state["experiments"][-1] if state["experiments"] else None,
                        "response_type": "review.experience.answer",
                    },
                    task_id=f"{state['run_id']}-review-{state['cycle']}",
                    deadline_at=deadline,
                )
            ]

        return []

    # ------------------------------------------------------------------
    # Stage completion handlers
    # ------------------------------------------------------------------

    def _complete_init(self, state: dict[str, Any], completion: MessageEnvelope) -> None:
        answers = completion.payload.get("answers")
        if not isinstance(answers, dict) or answers.get("confirmed") is not True:
            raise ProtocolError("project alignment requires answers.confirmed=true")
        patch = answers.get("contract_patch", {})
        if not isinstance(patch, dict):
            raise ProtocolError("contract_patch must be an object")
        state["contract"] = normalize_contract(deep_merge(state["contract"], patch))
        state["stage"] = "BASELINE"
        self._event(state, "contract_aligned", {"project": state["contract"]["project"], "target": state["contract"]["target"]})

    def _complete_baseline(self, state: dict[str, Any], completion: MessageEnvelope) -> None:
        output = self._resolve_output(completion)
        result = self._evaluate_metrics(output, state["contract"], baseline=None)
        if result["status"] == "INVALID":
            state["status"] = "FAILED"
            state["stage"] = "FAILED"
            state["stop_reason"] = f"baseline_invalid: {result['reasons']}"
            return

        snapshot = {
            "baseline_id": new_id("baseline"),
            "evaluation": result,
            "profiles": output.get("profiles") or {"single": "mock://single", "multi": "mock://multi"},
            "created_at": utc_now(),
        }
        if state["initial_baseline"] is None:
            state["initial_baseline"] = snapshot
        state["champion"] = snapshot
        self._event(state, "baseline_ready", {"baseline_id": snapshot["baseline_id"], "best_qps": result["best_qps"]})

        if result["target_reached"]:
            self._stop(state, "target_reached")
        else:
            state["cycle"] = 1
            state["stage"] = "INNER_LOOP"

    def _complete_inner_loop(self, state: dict[str, Any], completion: MessageEnvelope) -> None:
        output = self._resolve_output(completion)
        champion = state["champion"]
        if champion is None:
            raise ProtocolError("champion baseline missing before inner_loop")

        proposal = output.get("proposal") or {"title": "unnamed-proposal"}
        may_affect_accuracy = bool(proposal.get("may_affect_accuracy", False)) if isinstance(proposal, dict) else False
        result = self._evaluate_metrics(
            output,
            state["contract"],
            baseline=champion,
            may_affect_accuracy=may_affect_accuracy,
        )

        experiment_id = new_id("exp")
        promoted_id = champion["baseline_id"]
        if result["status"] == "EFFECTIVE":
            new_champion = {
                "baseline_id": new_id("champion"),
                "parent_id": champion["baseline_id"],
                "evaluation": result,
                "profiles": output.get("profiles") or champion["profiles"],
                "created_at": utc_now(),
            }
            state["champion"] = new_champion
            promoted_id = new_champion["baseline_id"]
            self._event(state, "champion_promoted", {"baseline_id": promoted_id, "best_qps": result["best_qps"]})
        else:
            self._event(state, "champion_kept", {"baseline_id": promoted_id, "reasons": result["reasons"]})

        experiment = {
            "experiment_id": experiment_id,
            "cycle": state["cycle"],
            "proposal": proposal,
            "evaluation": result,
            "champion_before": champion["baseline_id"],
            "champion_after": promoted_id,
        }
        state["experiments"].append(experiment)

        # Always record both execution and optimization experiences regardless of verdict.
        for kind, key in (("execution", "execution_experience"), ("optimization", "optimization_experience")):
            content = str(output.get(key) or "").strip()
            if not content:
                content = f"[auto-placeholder] cycle {state['cycle']} {kind} experience ({result['status']})"
            experience = {
                "experience_id": new_id("experience"),
                "run_id": state["run_id"],
                "cycle": state["cycle"],
                "experiment_id": experiment_id,
                "kind": kind,
                "status": "pending_review",
                "content": content,
                "created_at": utc_now(),
            }
            state["experiences"].append(experience)
            self.knowledge.save(experience)
            self._event(state, "experience_created", {"experience_id": experience["experience_id"], "kind": kind})

        state["stage"] = "OUTER_REVIEW"

    def _complete_outer_review(self, state: dict[str, Any], completion: MessageEnvelope) -> None:
        answers = completion.payload.get("answers", {})
        decision = str(answers.get("decision", ""))
        self._apply_review_decision(state, decision=decision, experience_ids=None, reviewer="user")
        self._finish_cycle(state)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_output(self, completion: MessageEnvelope) -> dict[str, Any]:
        output = dict(completion.payload.get("output") or {})
        # Support large raw_samples passed via envelope artifacts.
        if "runs" not in output:
            for artifact in completion.artifacts:
                if artifact.kind == "raw_samples" and artifact.uri:
                    path = Path(artifact.uri)
                    if path.exists():
                        loaded = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict) and "runs" in loaded:
                            output["runs"] = loaded["runs"]
                        elif isinstance(loaded, list):
                            output["runs"] = loaded
                        break
        return output

    def _evaluate_metrics(
        self,
        output: dict[str, Any],
        contract: dict[str, Any],
        *,
        baseline: dict[str, Any] | None,
        may_affect_accuracy: bool = False,
    ) -> dict[str, Any]:
        """Accept either full raw `runs` samples or shorthand `{qps, ttft_p50_ms, tpot_p50_ms}` for simple tests."""
        normalized = dict(output)
        if "runs" not in normalized and "qps" in normalized:
            constraints = contract["constraints"]
            ttft = float(normalized.get("ttft_p50_ms", constraints["ttft_p50_ms"] * 0.8))
            tpot = float(normalized.get("tpot_p50_ms", constraints["tpot_p50_ms"] * 0.8))
            concurrency = int(normalized.get("concurrency", 4))
            normalized["runs"] = [
                {
                    "concurrency": concurrency,
                    "qps": float(normalized["qps"]),
                    "ttft_ms": [ttft],
                    "tpot_ms": [tpot],
                }
            ]
        return evaluate(normalized, contract, baseline=baseline, may_affect_accuracy=may_affect_accuracy)

    def _apply_review_decision(
        self,
        state: dict[str, Any],
        *,
        decision: str,
        experience_ids: list[str] | None,
        reviewer: str,
    ) -> None:
        if decision not in {"accept", "reject"}:
            raise ProtocolError("review decision must be accept or reject")
        target_ids = experience_ids or [e["experience_id"] for e in self._cycle_experiences(state)]
        if not target_ids:
            raise ProtocolError("no experience_ids found for review")
        status = "accepted" if decision == "accept" else "rejected"
        known = {e["experience_id"] for e in state["experiences"]}
        if any(eid not in known for eid in target_ids):
            raise ProtocolError("review references unknown experience_id")
        for exp in state["experiences"]:
            if exp["experience_id"] in target_ids:
                exp["status"] = status
                exp["reviewer"] = reviewer
                exp["reviewed_at"] = utc_now()
                self.knowledge.save(exp)
        self._event(state, "review_finished", {"experience_ids": target_ids, "status": status, "reviewer": reviewer})

    def _finish_cycle(self, state: dict[str, Any]) -> None:
        champion_qps = float((state["champion"] or {}).get("evaluation", {}).get("best_qps", 0.0))
        target_qps = float(state["contract"]["target"]["qps"])
        max_cycles = int(state["contract"]["execution"]["max_cycles"])
        if champion_qps >= target_qps:
            self._stop(state, "target_reached")
        elif state["cycle"] >= max_cycles:
            self._stop(state, "max_cycles_reached")
        else:
            state["cycle"] += 1
            state["stage"] = "INNER_LOOP"
            self._event(state, "cycle_started", {"cycle": state["cycle"]})

    def _apply_env_patches(self, state: dict[str, Any]) -> None:
        patches = state["pending_env_patches"]
        state["pending_env_patches"] = []
        for patch in patches:
            state["contract"] = normalize_contract(deep_merge(state["contract"], {"environment": patch}))
        state["champion"] = None
        state["stage"] = "BASELINE"
        state["cycle"] = 0
        self._event(state, "environment_changed_rebaseline_required", {"environment": state["contract"]["environment"]})

    def _active_experiences(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        return [e for e in state["experiences"] if e["status"] in {"pending_review", "accepted"}]

    def _cycle_experiences(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        return [e for e in state["experiences"] if e["cycle"] == state["cycle"]]

    def _pending_action(self, state: dict[str, Any]) -> MessageEnvelope | None:
        raw = state.get("pending_action")
        return MessageEnvelope.from_dict(raw) if raw else None

    def _issue(
        self,
        state: dict[str, Any],
        message_type: str,
        payload: dict[str, Any],
        *,
        task_id: str,
        session_id: str | None = None,
        deadline_at: str | None = None,
    ) -> MessageEnvelope:
        state["state_version"] += 1
        action = MessageEnvelope.action(
            run_id=state["run_id"],
            message_type=message_type,
            payload=payload,
            state_version=state["state_version"],
            actor="workflow",
            recipient=state["contract"]["roles"]["coordinator"],
            task_id=task_id,
            session_id=session_id,
            deadline_at=deadline_at,
        )
        state["pending_action"] = action.to_dict()
        state["task_status"] = "PENDING"
        self._event(state, "action_issued", {"action_id": action.message_id, "message_type": message_type, "stage": state["stage"]})
        return action

    def _control(
        self, state: dict[str, Any], message_type: str, payload: dict[str, Any], task_id: str | None = None
    ) -> MessageEnvelope:
        return MessageEnvelope.action(
            run_id=state["run_id"],
            message_type=message_type,
            payload=payload,
            state_version=state["state_version"],
            actor="workflow",
            recipient=state["contract"]["roles"]["coordinator"],
            task_id=task_id,
        )

    def _cancel(self, state: dict[str, Any], original: MessageEnvelope, reason: str) -> MessageEnvelope:
        self._event(state, "cancellation_requested", {"task_id": original.task_id, "reason": reason})
        return self._control(
            state,
            "control.cancel",
            {"reason": reason, "original_action": original.to_dict()},
            task_id=original.task_id,
        )

    def _stop(self, state: dict[str, Any], reason: str) -> None:
        state["stage"] = "STOPPED"
        state["status"] = "STOPPED"
        state["stop_reason"] = reason
        self._event(state, "run_stopped", {"reason": reason})

    def _event(self, state: dict[str, Any], event_type: str, payload: dict[str, Any]) -> None:
        state["events"].append({"at": utc_now(), "event_type": event_type, "state_version": state["state_version"], **payload})

    # ------------------------------------------------------------------
    # Persistence & lightweight Markdown progress visualization
    # ------------------------------------------------------------------

    def _run_dir(self, run_id: str) -> Path:
        return self.state_root / run_id

    def _state_path(self, run_id: str) -> Path:
        return self._run_dir(run_id) / "state.json"

    def _load_unlocked(self, run_id: str) -> dict[str, Any]:
        return json.loads(self._state_path(run_id).read_text(encoding="utf-8"))

    def _save(self, state: dict[str, Any]) -> None:
        path = self._state_path(state["run_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write(path, json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True))
        self._atomic_write(path.parent / "progress.md", render_progress_markdown(state))

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def render_progress_markdown(state: dict[str, Any]) -> str:
    """Human-readable progress view updated on every workflow step."""
    init_qps = (state.get("initial_baseline") or {}).get("evaluation", {}).get("best_qps", "-")
    champ_qps = (state.get("champion") or {}).get("evaluation", {}).get("best_qps", "-")
    target_qps = state["contract"]["target"]["qps"]
    lines = [
        f"# RSI Simple Test Run: `{state['run_id']}`",
        "",
        f"- **Status**: `{state['status']}` | **Stage**: `{state['stage']}` | **Cycle**: `{state['cycle']}` | **Version**: `{state['state_version']}`",
        f"- **Target QPS**: `{target_qps}` | **Initial Baseline QPS**: `{init_qps}` | **Current Champion QPS**: `{champ_qps}`",
        f"- **Stop Reason**: `{state.get('stop_reason') or '-'}`",
        "",
        "## Experiments",
        "",
        "| Cycle | Proposal | Status | Best QPS | Improvement |",
        "|---|---|---|---|---|",
    ]
    for exp in state["experiments"]:
        ev = exp["evaluation"]
        title = exp["proposal"].get("title", "-") if isinstance(exp["proposal"], dict) else str(exp["proposal"])
        imp = f"{ev['improvement_ratio'] * 100:.1f}%" if ev.get("improvement_ratio") is not None else "-"
        lines.append(f"| {exp['cycle']} | {title} | {ev['status']} | {ev['best_qps']} | {imp} |")

    lines.extend(["", "## Experiences", "", "| Cycle | Kind | Status | Content |", "|---|---|---|---|"])
    for exp in state["experiences"]:
        preview = exp["content"].replace("\n", " ")[:120]
        lines.append(f"| {exp['cycle']} | {exp['kind']} | {exp['status']} | {preview} |")
    lines.append("")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Standard entrypoint for the non-resident handler worker
# ----------------------------------------------------------------------


def _setting_path(context: HandlerContext, key: str, default: str) -> Path:
    value = Path(context.settings.get(key, default))
    return value if value.is_absolute() else context.config_file.parent / value


def handle(message: MessageEnvelope, context: HandlerContext) -> HandlerResult:
    """Registered handler entrypoint: `rsi.simple_workflow:handle`."""
    engine = SimpleWorkflowEngine(
        state_root=_setting_path(context, "state_root", DEFAULT_STATE_ROOT),
        knowledge_root=_setting_path(context, "knowledge_root", DEFAULT_KNOWLEDGE_ROOT),
    )
    try:
        outbound = engine.handle(message)
    except ProtocolError as error:
        raise PermanentMessageError(str(error)) from error
    delivered = [context.outbound(item, f"{index}:{item.recipient}:{item.message_type}") for index, item in enumerate(outbound)]
    engine.rebind_pending_action(message.run_id, delivered)
    return HandlerResult(outbound=delivered)


# ----------------------------------------------------------------------
# Standalone CLI for run creation and status rendering
# ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rsi.simple_workflow")
    parser.add_argument("--state-root", default=os.environ.get("RSI_SIMPLE_STATE_ROOT", DEFAULT_STATE_ROOT))
    parser.add_argument("--knowledge-root", default=os.environ.get("RSI_SIMPLE_KNOWLEDGE_ROOT", DEFAULT_KNOWLEDGE_ROOT))
    parser.add_argument("--mailbox", default=os.environ.get("RSI_MAILBOX_ROOT", DEFAULT_MAILBOX_ROOT))
    parser.add_argument("--namespace")
    parser.add_argument("--handlers", default="handlers.json")
    sub = parser.add_subparsers(dest="command", required=True)

    start_cmd = sub.add_parser("start", help="create a simple test run and emit the first alignment Action")
    start_cmd.add_argument("--contract", required=True)
    start_cmd.add_argument("--run-id")

    status_cmd = sub.add_parser("status", help="print readable progress of a simple test run")
    status_cmd.add_argument("--run-id", required=True)

    args = parser.parse_args(argv)
    if args.command == "start":
        engine = SimpleWorkflowEngine(args.state_root, args.knowledge_root)
        mailbox = FileMailbox(args.mailbox, namespace=args.namespace)
        bus = MessageBus(mailbox, config_file=args.handlers)
        state, outbound = engine.create_and_start(load_contract(args.contract), args.run_id)
        deliveries = [bus.send(message).to_dict() for message in outbound]
        print(
            json.dumps(
                {
                    "run_id": state["run_id"],
                    "stage": state["stage"],
                    "deliveries": deliveries,
                    "progress_file": str(Path(args.state_root) / state["run_id"] / "progress.md"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "status":
        engine = SimpleWorkflowEngine(args.state_root, args.knowledge_root)
        print(render_progress_markdown(engine.get_state(args.run_id)))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
