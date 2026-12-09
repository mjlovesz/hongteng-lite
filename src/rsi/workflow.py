"""Message-driven RSI workflow: consume messages and return outbound messages."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .contract import deep_merge, normalize_contract
from .evaluation import evaluate
from .messages import (
    InteractionRegistry,
    MessageEnvelope,
    MessageKind,
    MessageStatus,
    ProtocolError,
    default_registry,
    new_id,
    utc_now,
)
from .state import RunRepository, RunState, RunStatus, Stage, TaskStatus


class WorkflowEngine:
    """Deterministic, passive decision engine driven by a main agent."""

    def __init__(self, repository: RunRepository, registry: InteractionRegistry | None = None, knowledge: Any = None) -> None:
        self.repository = repository
        self.registry = registry or default_registry()
        self.knowledge = knowledge

    def create_run(self, contract: dict[str, Any] | None = None, run_id: str | None = None) -> RunState:
        return self.repository.create(normalize_contract(contract), run_id)

    def get_state(self, run_id: str) -> RunState:
        return self.repository.get(run_id)

    def start(self, run_id: str) -> list[MessageEnvelope]:
        """Start a run and return its first outbound messages."""
        return self._advance(run_id, emit_terminal=True)

    def handle(self, message: MessageEnvelope) -> list[MessageEnvelope]:
        """Consume one message and return all replay-stable outbound messages."""
        self.registry.validate(message)
        with self.repository.edit(message.run_id) as state:
            if message.kind == MessageKind.COMPLETION:
                return self._handle_completion(state, message)
            if message.kind == MessageKind.COMMAND:
                return self._handle_command(state, message)
            if message.kind == MessageKind.EVENT:
                return self._handle_event(state, message)
            raise ProtocolError(f"workflow cannot process {message.kind.value}/{message.message_type}")

    def _handle_completion(self, state: RunState, completion: MessageEnvelope) -> list[MessageEnvelope]:
        if completion.message_id in state.message_responses:
            state.add_event("completion_duplicate_replayed", {"message_id": completion.message_id})
            return _messages(state.message_responses[completion.message_id])
        if state.status == RunStatus.STOPPING:
            state.processed_completions.append(completion.message_id)
            state.pending_action = None
            state.task_status = None
            state.add_event("completion_ignored_due_stop", {"message_id": completion.message_id})
        else:
            self._consume(state, completion)
        outbound = self._advance_state(state, emit_terminal=True)
        state.message_responses[completion.message_id] = [message.to_dict() for message in outbound]
        return outbound

    def _handle_command(self, state: RunState, command: MessageEnvelope) -> list[MessageEnvelope]:
        key = command.extensions["idempotency_key"]
        if key in state.command_responses:
            state.add_event("command_duplicate_replayed", {"idempotency_key": key})
            return _messages(state.command_responses[key])
        self._apply_command(state, command)
        outbound = self._advance_state(state, emit_terminal=True)
        state.command_responses[key] = [message.to_dict() for message in outbound]
        return outbound

    def _handle_event(self, state: RunState, event: MessageEnvelope) -> list[MessageEnvelope]:
        if event.message_id in state.message_responses:
            return _messages(state.message_responses[event.message_id])
        if event.message_type != "subagent.started":
            raise ProtocolError("unsupported workflow event")
        action = state.action()
        if not action or action.message_id != event.correlation_id or action.task_id != event.task_id:
            raise ProtocolError("subagent.started does not reference the pending action")
        if state.task_status == TaskStatus.PENDING:
            state.task_status = TaskStatus.RUNNING
            state.add_event("action_started", {"action_id": action.message_id, "task_id": action.task_id})
        state.message_responses[event.message_id] = []
        return []

    def advance(self, run_id: str) -> list[MessageEnvelope]:
        """Process time-based transitions once; scheduling belongs to the caller."""
        return self._advance(run_id, emit_terminal=False)

    def _advance(self, run_id: str, *, emit_terminal: bool) -> list[MessageEnvelope]:
        with self.repository.edit(run_id) as state:
            return self._advance_state(state, emit_terminal=emit_terminal)

    def _advance_state(self, state: RunState, *, emit_terminal: bool) -> list[MessageEnvelope]:
        for _ in range(32):
            if state.status == RunStatus.STOPPED or state.stage == Stage.STOPPED:
                state.status = RunStatus.STOPPED
                state.stage = Stage.STOPPED
                if emit_terminal:
                    return [self._control(state, "control.stop", {"reason": state.stop_reason or "stopped"})]
                return []
            if state.status == RunStatus.FAILED or state.stage == Stage.FAILED:
                if emit_terminal:
                    return [self._control(state, "control.stop", {"reason": state.stop_reason or "failed"})]
                return []
            if state.status == RunStatus.STOPPING:
                action = state.action()
                if action and action.message_type == "subagent.task" and state.task_status != TaskStatus.CANCELLING:
                    state.task_status = TaskStatus.CANCELLING
                    return [self._cancel(state, action)]
                if state.task_status == TaskStatus.CANCELLING:
                    return []
                state.pending_action = None
                state.task_status = None
                state.status = RunStatus.STOPPED
                state.stage = Stage.STOPPED
                state.stop_reason = state.stop_reason or "human_stop"
                state.add_event("run_stopped", {"reason": state.stop_reason})
                emit_terminal = True
                continue
            if state.status == RunStatus.PAUSED:
                return []

            action = state.action()
            if action and state.pending_commands and action.message_type == "subagent.task" and state.task_status == TaskStatus.PENDING:
                state.pending_action = None
                state.task_status = None
                state.add_event("action_invalidated_before_start", {"action_id": action.message_id})
                self._apply_pending_commands(state)
                continue
            if action and self._environment_cancel_needed(state, action):
                state.task_status = TaskStatus.CANCELLING
                return [self._cancel(state, action)]
            if action and self._review_expired(action):
                self._timeout_review(state, action)
                emit_terminal = True
                action = None
            if action:
                return []

            if state.pending_commands:
                self._apply_pending_commands(state)
                continue
            created = self._enter(state)
            if created is not None:
                return [created]
        raise RuntimeError("workflow made no progress within 32 transitions")

    def _apply_command(self, state: RunState, command: MessageEnvelope) -> None:
        key = command.extensions["idempotency_key"]
        state.applied_commands.append(key)
        state.add_event("command_received", {"message_type": command.message_type, "payload": command.payload})
        if command.message_type == "run.stop":
            state.status = RunStatus.STOPPING
            state.stop_reason = command.payload.get("reason", "human_stop")
        elif command.message_type == "run.pause":
            if state.status == RunStatus.ACTIVE:
                state.status = RunStatus.PAUSED
        elif command.message_type == "run.resume":
            if state.status == RunStatus.PAUSED:
                state.status = RunStatus.ACTIVE
        elif command.message_type == "target.change":
            patch = command.payload.get("patch")
            if not isinstance(patch, dict):
                raise ProtocolError("target.change requires payload.patch object")
            state.contract = normalize_contract(deep_merge(state.contract, {"target": patch}))
            state.add_event("target_changed", {"target": state.contract["target"]})
        elif command.message_type == "environment.change":
            if not isinstance(command.payload.get("patch"), dict):
                raise ProtocolError("environment.change requires payload.patch object")
            state.pending_commands.append(command.to_dict())
        elif command.message_type == "review.submit":
            self._submit_review(state, command.payload)
        self._sync_knowledge(state)

    def _consume(self, state: RunState, completion: MessageEnvelope) -> None:
        action = state.action()
        if not action:
            raise ProtocolError("no pending action for completion")
        if completion.correlation_id != action.message_id or completion.task_id != action.task_id:
            raise ProtocolError("completion does not reference the pending action")
        if completion.state_version != action.state_version:
            raise ProtocolError("stale completion state_version")
        if completion.message_type != action.message_type or completion.payload_version != action.payload_version:
            raise ProtocolError("completion type/version does not match action")
        state.processed_completions.append(completion.message_id)
        state.pending_action = None
        state.task_status = TaskStatus.COMPLETED
        state.add_event("action_completed", {"action_id": action.message_id, "status": completion.status.value})
        if completion.status == MessageStatus.FAILED:
            state.status = RunStatus.FAILED
            state.stage = Stage.FAILED
            state.stop_reason = completion.payload.get("error", "subagent_failed")
            return
        if completion.status == MessageStatus.CANCELLED:
            if state.pending_commands:
                self._apply_pending_commands(state)
            return
        if completion.status != MessageStatus.SUCCEEDED:
            raise ProtocolError(f"unsupported completion status: {completion.status}")

        handlers = {
            Stage.INIT: self._complete_init,
            Stage.BASELINE: self._complete_baseline,
            Stage.ANALYZE: self._complete_analyze,
            Stage.PROPOSE: self._complete_propose,
            Stage.DEVELOP: self._complete_develop,
            Stage.EVALUATE: self._complete_evaluate,
            Stage.SUMMARIZE: self._complete_summarize,
            Stage.REVIEW: self._complete_review,
        }
        handlers[state.stage](state, completion)
        self._sync_knowledge(state)

    def _enter(self, state: RunState) -> MessageEnvelope | None:
        if state.stage == Stage.INIT:
            return self._issue(
                state,
                "user.interaction",
                {
                    "interaction_kind": "project.alignment",
                    "title": "确认立项契约",
                    "questions": [{"field": "confirmed", "label": "确认当前契约并启动基线", "required": True}],
                    "contract_draft": state.contract,
                    "response_type": "project.alignment.answer",
                },
                task_id=f"{state.run_id}-alignment",
            )
        if state.stage == Stage.BASELINE:
            return self._issue_subagent(state, self._role(state, "executor"), "baseline", "测量基线并采集单/多并发 prof", {"contract": state.contract}, "baseline.metrics")
        if state.stage == Stage.ANALYZE:
            return self._issue_subagent(
                state,
                self._role(state, "optimizer"),
                "analyze",
                "分析基线、prof 与历史经验",
                {"baseline": self._current_baseline(state), "knowledge": self._active_knowledge(state)},
                "se.analysis",
            )
        if state.stage == Stage.PROPOSE:
            return self._issue_subagent(
                state, self._role(state, "optimizer"), "propose", "提出多个结构化优化提案", {"analysis": state.context.get("analysis")}, "se.proposals"
            )
        if state.stage == Stage.DEVELOP:
            return self._issue_subagent(
                state,
                self._role(state, "optimizer"),
                "develop",
                "开发选中的提案",
                {"proposal": state.context["selected_proposal"], "experiment_id": state.context["current_experiment_id"]},
                "se.development",
            )
        if state.stage == Stage.EVALUATE:
            return self._issue_subagent(
                state,
                self._role(state, "executor"),
                "evaluate",
                "执行最终固定评估并返回原始样本",
                {
                    "proposal": state.context["selected_proposal"],
                    "baseline": self._current_baseline(state),
                    "contract": state.contract,
                },
                "candidate.metrics",
            )
        if state.stage == Stage.SUMMARIZE:
            return self._issue_subagent(
                state,
                self._role(state, "optimizer"),
                "summarize",
                "分别总结执行经验和优化经验",
                {"experiment": state.context["experiments"][-1]},
                "se.experience",
            )
        if state.stage == Stage.REVIEW:
            window = float(state.contract["review"]["window_seconds"])
            if window == 0:
                state.add_event("review_timed_out", {"experience_ids": self._cycle_experience_ids(state)})
                self._finish_cycle(state)
                return None
            deadline = datetime.now(timezone.utc) + timedelta(seconds=window)
            return self._issue(
                state,
                "user.interaction",
                {
                    "interaction_kind": "review.experience",
                    "title": "评审本轮经验",
                    "questions": [{"field": "decision", "label": "accept 或 reject", "required": True}],
                    "experience_ids": self._cycle_experience_ids(state),
                    "response_type": "review.experience.answer",
                },
                task_id=f"{state.run_id}-review-{state.cycle}",
                deadline_at=deadline.isoformat(),
            )
        if state.stage == Stage.STOPPED:
            state.status = RunStatus.STOPPED
            return None
        raise RuntimeError(f"no stage handler for {state.stage}")

    @staticmethod
    def _role(state: RunState, capability: str) -> str:
        return state.contract["roles"][capability]

    def _issue_subagent(
        self, state: RunState, role: str, operation: str, objective: str, inputs: dict[str, Any], output_type: str
    ) -> MessageEnvelope:
        session_id = f"{state.run_id}-{role.lower()}-cycle-{state.cycle}"
        return self._issue(
            state,
            "subagent.task",
            {
                "role": role,
                "operation": operation,
                "objective": objective,
                "inputs": inputs,
                "output_type": output_type,
            },
            task_id=f"{state.run_id}-{state.cycle}-{operation}-{len(state.processed_completions)}",
            session_id=session_id,
        )

    def _issue(
        self,
        state: RunState,
        message_type: str,
        payload: dict[str, Any],
        *,
        task_id: str,
        session_id: str | None = None,
        deadline_at: str | None = None,
    ) -> MessageEnvelope:
        state.state_version += 1
        action = MessageEnvelope.action(
            run_id=state.run_id,
            message_type=message_type,
            payload=payload,
            payload_version=1,
            state_version=state.state_version,
            actor="workflow",
            recipient=self._role(state, "coordinator"),
            task_id=task_id,
            session_id=session_id,
            deadline_at=deadline_at,
        )
        self.registry.validate(action)
        state.pending_action = action.to_dict()
        state.task_status = TaskStatus.PENDING
        state.add_event("action_issued", {"action_id": action.message_id, "message_type": message_type, "stage": state.stage.value})
        return action

    def _complete_init(self, state: RunState, completion: MessageEnvelope) -> None:
        answers = completion.payload.get("answers")
        if not isinstance(answers, dict) or answers.get("confirmed") is not True:
            raise ProtocolError("project alignment requires answers.confirmed=true")
        patch = answers.get("contract_patch", {})
        if not isinstance(patch, dict):
            raise ProtocolError("contract_patch must be an object")
        state.contract = normalize_contract(deep_merge(state.contract, patch))
        state.stage = Stage.BASELINE
        state.add_event("contract_aligned", {"contract": state.contract})

    def _complete_baseline(self, state: RunState, completion: MessageEnvelope) -> None:
        output = self._output(completion)
        result = evaluate(output, state.contract)
        if result["status"] == "INVALID" or not self._profiles_complete(output):
            state.status = RunStatus.FAILED
            state.stage = Stage.FAILED
            state.stop_reason = "baseline_invalid_or_profile_incomplete"
            return
        baseline = self._new_baseline(state, result, output, parent=None)
        state.context["baselines"].append(baseline)
        state.context["current_baseline_id"] = baseline["baseline_id"]
        state.add_event("baseline_created", {"baseline_id": baseline["baseline_id"], "evaluation": result})
        if result["target_reached"]:
            self._stop(state, "target_reached")
        else:
            state.cycle = 1
            state.stage = Stage.ANALYZE

    def _complete_analyze(self, state: RunState, completion: MessageEnvelope) -> None:
        output = self._output(completion)
        if not isinstance(output.get("summary"), str):
            raise ProtocolError("se.analysis requires output.summary")
        state.context["analysis"] = output
        state.stage = Stage.PROPOSE

    def _complete_propose(self, state: RunState, completion: MessageEnvelope) -> None:
        proposals = self._output(completion).get("proposals")
        if not isinstance(proposals, list) or not proposals:
            raise ProtocolError("se.proposals requires a non-empty proposals list")
        for proposal in proposals:
            if not isinstance(proposal, dict) or not isinstance(proposal.get("may_affect_accuracy"), bool):
                raise ProtocolError("each proposal requires may_affect_accuracy boolean")
        selected = max(proposals, key=lambda proposal: float(proposal.get("priority", 0)))
        state.context["proposals"] = proposals
        state.context["selected_proposal"] = selected
        state.context["current_experiment_id"] = new_id("experiment")
        state.stage = Stage.DEVELOP
        state.add_event("proposal_selected", {"proposal": selected})

    def _complete_develop(self, state: RunState, completion: MessageEnvelope) -> None:
        state.context["development"] = self._output(completion)
        state.stage = Stage.EVALUATE

    def _complete_evaluate(self, state: RunState, completion: MessageEnvelope) -> None:
        output = self._output(completion)
        baseline = self._current_baseline(state)
        proposal = state.context["selected_proposal"]
        result = evaluate(
            output,
            state.contract,
            baseline=baseline,
            may_affect_accuracy=proposal["may_affect_accuracy"],
        )
        experiment = {
            "experiment_id": state.context["current_experiment_id"],
            "cycle": state.cycle,
            "proposal": proposal,
            "evaluation": result,
            "baseline_before": baseline["baseline_id"],
            "baseline_after": baseline["baseline_id"],
        }
        if result["status"] == "EFFECTIVE" and not self._profiles_complete(output):
            result["status"] = "INFRA_ERROR"
            result["reasons"].append("PROFILE_INCOMPLETE")
        if result["status"] == "EFFECTIVE":
            promoted = self._new_baseline(state, result, output, parent=baseline)
            state.context["baselines"].append(promoted)
            state.context["current_baseline_id"] = promoted["baseline_id"]
            experiment["baseline_after"] = promoted["baseline_id"]
            state.add_event("baseline_promoted", {"baseline_id": promoted["baseline_id"]})
        else:
            state.add_event("baseline_restored", {"baseline_id": baseline["baseline_id"], "reasons": result["reasons"]})
        state.context["experiments"].append(experiment)
        state.context["last_evaluation"] = result
        state.stage = Stage.SUMMARIZE

    def _complete_summarize(self, state: RunState, completion: MessageEnvelope) -> None:
        output = self._output(completion)
        pair = (("execution", output.get("execution_experience")), ("optimization", output.get("optimization_experience")))
        for kind, content in pair:
            if not isinstance(content, str) or not content.strip():
                raise ProtocolError(f"se.experience requires non-empty {kind}_experience")
            experience = {
                "experience_id": new_id("experience"),
                "run_id": state.run_id,
                "cycle": state.cycle,
                "experiment_id": state.context["current_experiment_id"],
                "kind": kind,
                "status": "pending_review",
                "content": content,
                "created_at": utc_now(),
            }
            state.context["experiences"].append(experience)
            state.add_event("experience_created", {"experience_id": experience["experience_id"], "kind": kind})
        state.stage = Stage.REVIEW

    def _complete_review(self, state: RunState, completion: MessageEnvelope) -> None:
        answers = completion.payload.get("answers", {})
        decision = answers.get("decision")
        if decision not in {"accept", "reject"}:
            raise ProtocolError("review decision must be accept or reject")
        self._set_review_status(state, self._cycle_experience_ids(state), decision, "user")
        self._finish_cycle(state)

    def _submit_review(self, state: RunState, payload: dict[str, Any]) -> None:
        decision = payload.get("decision")
        if decision not in {"accept", "reject"}:
            raise ProtocolError("review.submit decision must be accept or reject")
        experience_ids = payload.get("experience_ids") or self._cycle_experience_ids(state)
        if not isinstance(experience_ids, list) or not experience_ids:
            raise ProtocolError("review.submit requires experience_ids outside an active review")
        self._set_review_status(state, experience_ids, decision, payload.get("reviewer", "user"))
        action = state.action()
        if state.stage == Stage.REVIEW and action:
            state.pending_action = None
            state.task_status = TaskStatus.COMPLETED
            self._finish_cycle(state)

    def _set_review_status(self, state: RunState, ids: list[str], decision: str, reviewer: str) -> None:
        status = "accepted" if decision == "accept" else "rejected"
        known = {item["experience_id"] for item in state.context["experiences"]}
        if any(experience_id not in known for experience_id in ids):
            raise ProtocolError("review references unknown experience_id")
        for experience in state.context["experiences"]:
            if experience["experience_id"] in ids:
                experience["status"] = status
                experience["reviewer"] = reviewer
                experience["reviewed_at"] = utc_now()
        state.add_event("review_finished", {"experience_ids": ids, "status": status, "reviewer": reviewer})

    def _timeout_review(self, state: RunState, action: MessageEnvelope) -> None:
        state.pending_action = None
        state.task_status = TaskStatus.COMPLETED
        state.add_event("review_timed_out", {"action_id": action.message_id, "experience_ids": self._cycle_experience_ids(state)})
        self._finish_cycle(state)

    def _finish_cycle(self, state: RunState) -> None:
        if state.context.get("last_evaluation", {}).get("target_reached"):
            self._stop(state, "target_reached")
        elif state.cycle >= int(state.contract["execution"]["max_cycles"]):
            self._stop(state, "max_cycles_reached")
        else:
            state.cycle += 1
            state.stage = Stage.ANALYZE
            state.add_event("cycle_started", {"cycle": state.cycle})

    def _apply_pending_commands(self, state: RunState) -> None:
        commands = state.pending_commands
        state.pending_commands = []
        for raw in commands:
            command = MessageEnvelope.from_dict(raw)
            if command.message_type == "environment.change":
                state.contract = normalize_contract(deep_merge(state.contract, {"environment": command.payload["patch"]}))
                state.context["current_baseline_id"] = None
                state.context["lineage_id"] = new_id("lineage")
                state.stage = Stage.BASELINE
                state.cycle = 0
                state.add_event("environment_changed_rebaseline_required", {"environment": state.contract["environment"]})

    def _environment_cancel_needed(self, state: RunState, action: MessageEnvelope) -> bool:
        return bool(state.pending_commands) and action.message_type == "subagent.task" and state.task_status == TaskStatus.RUNNING

    def _review_expired(self, action: MessageEnvelope) -> bool:
        if action.payload.get("interaction_kind") != "review.experience":
            return False
        deadline = action.extensions.get("deadline_at")
        return bool(deadline and datetime.now(timezone.utc) >= datetime.fromisoformat(deadline))

    def _new_baseline(
        self, state: RunState, result: dict[str, Any], output: dict[str, Any], parent: dict[str, Any] | None
    ) -> dict[str, Any]:
        return {
            "baseline_id": new_id("baseline"),
            "lineage_id": state.context.get("lineage_id") or (parent or {}).get("lineage_id") or new_id("lineage"),
            "parent_id": parent["baseline_id"] if parent else None,
            "evaluation": result,
            "profiles": output["profiles"],
            "backend_state": output.get("backend_state", {}),
            "created_at": utc_now(),
        }

    def _current_baseline(self, state: RunState) -> dict[str, Any]:
        current_id = state.context.get("current_baseline_id")
        for baseline in reversed(state.context["baselines"]):
            if baseline["baseline_id"] == current_id:
                return baseline
        raise RuntimeError("current baseline is not available")

    def _active_knowledge(self, state: RunState) -> list[dict[str, Any]]:
        return [item for item in state.context["experiences"] if item["status"] in {"pending_review", "accepted"}]

    def _cycle_experience_ids(self, state: RunState) -> list[str]:
        return [item["experience_id"] for item in state.context["experiences"] if item["cycle"] == state.cycle]

    def _sync_knowledge(self, state: RunState) -> None:
        if self.knowledge:
            for experience in state.context["experiences"]:
                self.knowledge.save(experience)

    def _output(self, completion: MessageEnvelope) -> dict[str, Any]:
        output = completion.payload.get("output")
        if not isinstance(output, dict):
            raise ProtocolError("subagent completion requires payload.output object")
        return output

    def _profiles_complete(self, output: dict[str, Any]) -> bool:
        profiles = output.get("profiles")
        return isinstance(profiles, dict) and bool(profiles.get("single")) and bool(profiles.get("multi"))

    def _control(
        self, state: RunState, message_type: str, payload: dict[str, Any], task_id: str | None = None
    ) -> MessageEnvelope:
        action = MessageEnvelope.action(
            run_id=state.run_id,
            message_type=message_type,
            payload=payload,
            state_version=state.state_version,
            actor="workflow",
            recipient=self._role(state, "coordinator"),
            task_id=task_id,
        )
        self.registry.validate(action)
        return action

    def _cancel(self, state: RunState, original: MessageEnvelope) -> MessageEnvelope:
        action = self._control(
            state,
            "control.cancel",
            {"reason": state.stop_reason or "workflow_mutation", "original_action": original.to_dict()},
            task_id=original.task_id,
        )
        state.add_event("cancellation_requested", {"task_id": original.task_id})
        return action

    def _stop(self, state: RunState, reason: str) -> None:
        state.stage = Stage.STOPPED
        state.status = RunStatus.STOPPED
        state.stop_reason = reason
        state.add_event("run_stopped", {"reason": reason})


def _messages(records: list[dict[str, Any]]) -> list[MessageEnvelope]:
    return [MessageEnvelope.from_dict(record) for record in records]
