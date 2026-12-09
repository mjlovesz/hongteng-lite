"""RSI workflow engine — flow control only.

职责范围（只管流程，不干活）：
- 管：阶段与顺序；每一步该谁做——派 subAgent，或经 msg 交给 Python 模块；收结果、定下一步；
  中止与停止条件。
- 不管（一律归对应的 subAgent 或模块，engine 不代劳）：
  - 测试与采 prof → `eval`；最终测试对基线的判定 → `compare`；卡与端口 → `resource`；
    经验 → `experience`；数字计算 → `judge`（纯函数）。
  - 对齐契约、准备测试环境、拉框架代码、分析与出卡、准备实验目录与分支、开发调试、
    写 RESULT.md、合入 main、复盘 → subAgent。
  - 不读别的模块的文件：模块的数据只从 msg 回执里拿。

启动（串行）：
1. 工作目录由 `start --workdir` 给出（CLI 必填），run 从 ALIGN_CONTRACT 开始，状态全部写在
   `<workdir>/.rsi/` 下；`SELECT_WORKDIR` 只保留给拿不到工作目录的调用方。
2. ALIGN_CONTRACT：subAgent（SE 知识库 + 对齐事务）与人对齐，workflow 保存 contract.yaml。
3. EVAL_INIT：测试环境准备的 subAgent 把测压环境直接存给 eval（eval.env_save）。
4. BASELINE（exp0）：workflow 初始化资源池、申请卡；subAgent 起服务探并发；
   eval.final 存最终测试记录；未达标则采两份 prof；subAgent 收尾；释放卡。

内环（并行；规划与复盘用同一个 SE 实例）：
5. PULL_CODE（仅首轮）：subAgent 把框架代码从容器拉到本地建 git 仓（main = exp0）。
6. SE_PLAN：SE 分析并出本轮实验卡（默认 5 张，卡数之和须超过总卡数）。
7. EXPERIMENTS：workflow 替每张卡申请卡（分到才派）。每个实验依次是
   准备（建目录、拷基线 cmd、拉分支）→ 开发到就绪 → eval.final → compare.run →
   采纳时采 prof → 收尾（RESULT.md、经验、停服务）→ 释放卡。
8. SE_REVIEW：整轮结果交 SE，合入 main、处理冲突、按需给一张特性合并实验、给下一轮卡。

调模块 = 给模块邮箱发一条 COMMAND，立即返回；回执（EVENT）到了再续下一步，等待期间不阻塞。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping

from ..incident import (
    BYPASS,
    FATAL,
    RETRYABLE,
    DEFAULT_ESCALATION_THRESHOLD,
    Incident,
    IncidentLog,
    escalate,
)
from ..messages import (
    MessageEnvelope,
    MessageKind,
    MessageStatus,
    ProtocolError,
    new_id,
    utc_now,
)
from ..filelock import FileLock
from . import steps
from .common import atomic_write
from .contract import DEFAULT_CONTRACT, load_contract, save_contract, validate_contract
from .judge import best_prof_concurrency, policy_from_contract, summarize_view

DEFAULT_RUNS_ROOT = ".rsi/flow_runs"
# Everything a run writes lives under `<workdir>/.rsi/`; nothing is kept next to the code.
WORKSPACE_STATE_DIRNAME = ".rsi"
DEFAULT_EVAL_MODULE = "eval"
DEFAULT_EXPERIENCE_MODULE = "experience"
DEFAULT_RESOURCE_MODULE = "resource"
DEFAULT_COMPARE_MODULE = "compare"
DEFAULT_EXPERIMENTER = "EXPERIMENTER"
DEFAULT_CODE_PULLER = "CODE_PULLER"
DEFAULT_POLL_INTERVAL_SECONDS = 15.0
# A module call that never answers must not hang the run forever: every pending call gets a
# deadline, and passing it makes the call a retryable failure instead of silence.
DEFAULT_MODULE_TIMEOUT_SECONDS = 300.0
DEFAULT_MODULE_MAX_ATTEMPTS = 3
# How many incidents of one run are kept in the state file (the full log is on disk).
INCIDENT_STATE_LIMIT = 200
# An agent task that never answers must not hang the run forever either. These are the
# fallbacks; each step's own deadline comes from its StepSpec.
DEFAULT_AGENT_TIMEOUT_SECONDS = 3600.0
DEFAULT_AGENT_MAX_ATTEMPTS = 3

# The engine calls modules as `workflow`; module replies come back to the `workflow` mailbox.
MODULE_ACTOR = "workflow"

TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
# Agent tasks that may be interrupted when a run stops or an experiment is aborted.
INTERRUPTIBLE_OPERATIONS = ("prepare_experiment", "baseline", "develop_experiment")
# Work steps that wait for a module reply.
WAITING_STEPS = frozenset({"applying", "polling", "final", "compare", "prof_single", "prof_multi", "release"})
# Work steps that wait for a subAgent.
AGENT_STEPS = frozenset({"prepare", "develop", "wrap_up"})
WORK_KINDS = ("baseline", "cards", "merge")
_SLUG_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")

# Every agent task that may use experiences has to say which ones it actually used:
# a retrieval hit is not a citation, and undeclared experiments count for no metric.
_CITATION_HINT = {
    "required": True,
    "field": "cited_experiences",
    "failure_tags_field": "failure_tags",
    "note": (
        "list the experience_ids you actually relied on (empty list when you used none); "
        "tag the pitfalls you hit this time with failure_tags, reusing the tags of the "
        "experience entries that were supposed to prevent them"
    ),
}


def workspace_roots(workdir: str | Path) -> tuple[Path, Path]:
    """`(runs_root, mailbox_root)` of one workspace: all of a run's state lives under it."""
    base = Path(workdir).resolve() / WORKSPACE_STATE_DIRNAME
    return base / "flow_runs", base / "mailbox"


def scan_workspace(workdir: str | Path, *, limit: int = 50) -> dict[str, Any]:
    """Look at the workspace itself — never outside it — so `start --workdir` needs no question.

    `existing_files` is what is in the directory right now (capped), `existing_contract` is the
    parsed `contract.yaml` when there is one. The run's own state directory is not project content
    and never counts. A `contract.yaml` that cannot be read is reported as `contract_error` with
    `existing_contract = None`: the caller must tell the user, not guess.
    """
    root = Path(workdir)
    if not root.is_dir():
        raise ValueError(f"workdir does not exist: {root}")
    scan: dict[str, Any] = {
        "existing_files": sorted(
            item.name for item in root.iterdir() if item.name != WORKSPACE_STATE_DIRNAME
        )[:limit],
        "existing_contract": None,
    }
    contract_path = root / "contract.yaml"
    if contract_path.exists():
        try:
            contract = load_contract(contract_path)
        except Exception as error:  # noqa: BLE001 - a broken file must not stop the run
            scan["contract_error"] = f"{type(error).__name__}: {error}"
        else:
            scan["existing_contract"] = contract if isinstance(contract, dict) and contract else None
    return scan


class FlowEngine:
    """Passive, deterministic workflow state machine driven via msg envelopes."""

    def __init__(
        self,
        runs_root: str | Path = DEFAULT_RUNS_ROOT,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
        eval_dry_run: bool = False,
        clock: Callable[[], float] | None = None,
        module_timeouts: dict[str, float] | None = None,
        module_max_attempts: dict[str, int] | None = None,
        escalation_threshold: int = DEFAULT_ESCALATION_THRESHOLD,
        step_spec_mode: str = steps.ENFORCE,
    ) -> None:
        self.runs_root = Path(runs_root)
        self.poll_interval = float(poll_interval)
        # Rehearsal switch only: adds dry_run to the eval calls so no real benchmark runs.
        self.eval_dry_run = bool(eval_dry_run)
        # Wall-clock seconds; injectable so the queue polling can be driven deterministically.
        self._now = clock or time.time
        # Per-mailbox deadlines, normally taken from handlers.json so the engine waits exactly
        # as long as the module is allowed to run.
        self.module_timeouts = {str(k): float(v) for k, v in (module_timeouts or {}).items()}
        self.module_max_attempts = {str(k): int(v) for k, v in (module_max_attempts or {}).items()}
        self.escalation_threshold = int(escalation_threshold)
        # `enforce` acts on a contract violation (a structured failure receipt, a rejected
        # command); `shadow` only records what would have been rejected.
        self.step_spec_mode = step_spec_mode if step_spec_mode in steps.MODES else steps.ENFORCE

    def create_and_start(
        self,
        *,
        run_id: str | None = None,
        coordinator: str = "mainAgent",
        optimizer: str = "SE",
        baseline_executor: str = "BASELINE_EXEC",
        eval_initializer: str = "EVAL_INIT",
        experimenter: str = DEFAULT_EXPERIMENTER,
        code_puller: str = DEFAULT_CODE_PULLER,
        eval_module: str = DEFAULT_EVAL_MODULE,
        experience_module: str = DEFAULT_EXPERIENCE_MODULE,
        resource_module: str = DEFAULT_RESOURCE_MODULE,
        compare_module: str = DEFAULT_COMPARE_MODULE,
        workdir: str | None = None,
    ) -> tuple[dict[str, Any], list[MessageEnvelope]]:
        """Create a run and emit its first message.

        With `workdir` the workspace is already chosen, so the run starts in `ALIGN_CONTRACT`
        and never asks for a directory. Without it the run starts in `SELECT_WORKDIR` and the
        coordinator asks the user — that path exists for callers that cannot know the
        workspace yet; the CLI always passes `workdir`.
        """
        run_id = run_id or new_id("rsi")
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=False)

        state: dict[str, Any] = {
            "run_id": run_id,
            "status": "ACTIVE",
            "stage": "SELECT_WORKDIR",
            "round": 0,
            "state_version": 0,
            "task_seq": 0,
            "module_seq": 0,
            "roles": {
                "coordinator": coordinator,
                "optimizer": optimizer,
                "baseline_executor": baseline_executor,
                "eval_initializer": eval_initializer,
                "experimenter": experimenter,
                "code_puller": code_puller,
                "eval_module": eval_module,
                "experience_module": experience_module,
                "resource_module": resource_module,
                "compare_module": compare_module,
            },
            "workdir": None,
            "workspace_mode": None,
            "workspace_scan": {},
            "contract_path": None,
            "contract": None,
            "eval_env_ready": False,
            "eval_env_file": None,
            "resource_pool_ready": False,
            "pool_update_in_flight": False,
            "pool": None,
            "exp_counter": 0,
            "baseline": None,
            "main_exp": None,
            "code_repo": None,
            "analysis_report": None,
            "current_batch": None,
            "experiments": {},
            "pending_actions": {},
            # The contract each issued task was given, kept as a snapshot so a definition
            # change never turns an in-flight task into a violation.
            "pending_specs": {},
            # Events produced while building a message (contract self-checks); drained by the
            # caller so an engine-side problem still reaches the coordinator.
            "pending_events": [],
            # Which version of the step definitions this run was started with.
            "spec_version": steps.spec_version(),
            "pending_modules": {},
            # Outer loop: one open human review of unreviewed experiences at a time.
            "experience_reviews": {},
            # Everything that went wrong, so the user can be told even when the flow goes on.
            "incidents": [],
            "incident_acks": [],
            "failure_streaks": {},
            "cancels_sent": [],
            "stop_notified": False,
            "message_responses": {},
            "command_responses": {},
            "stop_reason": None,
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
        if workdir is not None:
            scan = scan_workspace(workdir)
            state["workdir"] = str(Path(workdir).resolve())
            state["workspace_mode"] = "existing" if scan["existing_files"] else "new"
            state["workspace_scan"] = scan
            state["stage"] = "ALIGN_CONTRACT"
        outbound = self._advance(state)
        self._drain_events(state, outbound)
        self._save(state)
        return state, outbound

    def get_state(self, run_id: str) -> dict[str, Any]:
        run_dir = self._run_dir(run_id)
        with FileLock(run_dir / ".lock"):
            return self._load_unlocked(run_id)

    def handle(self, message: MessageEnvelope) -> list[MessageEnvelope]:
        message.validate_envelope()
        run_dir = self._run_dir(message.run_id)
        if not self._state_path(message.run_id).exists():
            raise ProtocolError(f"unknown run_id: {message.run_id}")

        with FileLock(run_dir / ".lock"):
            state = self._load_unlocked(message.run_id)
            if message.kind == MessageKind.COMPLETION:
                outbound = self._handle_completion(state, message)
            elif message.kind == MessageKind.COMMAND:
                self._check_command_spec(state, message)
                outbound = self._handle_command(state, message)
            elif message.kind == MessageKind.EVENT:
                outbound = self._handle_event(state, message)
            else:
                raise ProtocolError(f"workflow does not process kind={message.kind.value}/{message.message_type}")
            self._drain_events(state, outbound)
            state["updated_at"] = utc_now()
            self._save(state)
            return outbound

    # ------------------------------------------------------------------
    # Inbound handlers
    # ------------------------------------------------------------------

    def _handle_event(self, state: dict[str, Any], event: MessageEnvelope) -> list[MessageEnvelope]:
        if event.message_id in state["message_responses"]:
            return _from_dicts(state["message_responses"][event.message_id])

        pending = state["pending_modules"].get(str(event.payload.get("call_id") or ""))
        if pending is not None:
            del state["pending_modules"][pending["token"]]
            request = MessageEnvelope.from_dict(pending["request"])
            outbound = self._on_module_reply(state, request, event, pending) + self._advance(state)
            state["message_responses"][event.message_id] = [item.to_dict() for item in outbound]
            return outbound

        if event.message_type != "subagent.started":
            # A reply for a call this run no longer waits for (or a stray event): nothing to do.
            state["message_responses"][event.message_id] = []
            return [
                self._incident(
                    state,
                    severity=BYPASS,
                    source=_module_source(event.message_type),
                    action="ignored",
                    error=f"收到一条不匹配任何在途调用的消息：{event.message_type}",
                    error_type="UnmatchedReply",
                    impact="流程继续；这条消息没有等待方",
                    next_step="无需操作",
                    message_type=event.message_type,
                    call_id=str(event.payload.get("call_id") or "") or None,
                )
            ]
        # Outbound ids are rewritten by the msg core, so actions are matched by their task_id.
        action = state["pending_actions"].get(event.task_id or "")
        if not action:
            raise ProtocolError("subagent.started does not match any pending action")
        work = self._work_by_task(state, event.task_id)
        if work is not None and work["status"] not in TERMINAL_STATUSES:
            work["started_at"] = utc_now()
        state["message_responses"][event.message_id] = []
        return []

    def _handle_command(self, state: dict[str, Any], command: MessageEnvelope) -> list[MessageEnvelope]:
        key = command.extensions.get("idempotency_key")
        if not key:
            raise ProtocolError("command requires extensions.idempotency_key")
        if key in state["command_responses"]:
            return _from_dicts(state["command_responses"][key])

        outbound: list[MessageEnvelope] = []
        if command.message_type == "run.stop":
            if state["status"] not in {"STOPPED", "FAILED"}:
                # A stop arriving after the run already ended changes nothing.
                state["status"] = "STOPPING"
                state["stop_reason"] = str(command.payload.get("reason") or "human_stop")
        elif command.message_type == "experiments.abort":
            exp_ids = command.payload.get("exp_ids")
            if not isinstance(exp_ids, list) or not exp_ids:
                raise ProtocolError("experiments.abort requires a non-empty payload.exp_ids list")
            reason = str(command.payload.get("reason") or "aborted")
            for raw_id in exp_ids:
                work = state["experiments"].get(str(raw_id))
                if work is not None:
                    self._request_abort(state, work, reason)
        elif command.message_type == "resource.changed":
            # The user notified a card change: the pool is updated here, not by the main agent.
            machines = command.payload.get("machines")
            if not isinstance(machines, list) or not machines:
                raise ProtocolError("resource.changed requires a non-empty payload.machines list")
            if state.get("pool_update_in_flight"):
                # A pool update is already on its way; its reply covers the cards as of now.
                pass
            else:
                state["resource_pool_ready"] = True
                outbound.append(self._pool_update(state, "pool_change", machines, command.payload.get("ports")))
        elif command.message_type == "workflow.wake":
            pass  # the driver's tick: only the normal advance runs
        elif command.message_type == "incident.ack":
            # The user has seen it; it stops showing up in the unhandled summary.
            acks = state.setdefault("incident_acks", [])
            if command.payload.get("all") is True:
                acks.extend(
                    str(item.get("incident_id"))
                    for item in state.get("incidents", [])
                    if str(item.get("incident_id")) not in acks
                )
            else:
                ids = command.payload.get("incident_ids")
                if not isinstance(ids, list) or not ids:
                    raise ProtocolError("incident.ack requires a non-empty payload.incident_ids list or payload.all=true")
                acks.extend(str(item) for item in ids if str(item) not in acks)
            state["incident_acks"] = sorted(set(acks))
        elif command.message_type == "experience.review.request":
            # A human asks for every unreviewed experience, whatever the current round is.
            if not state.get("workdir"):
                raise ProtocolError("experience.review.request requires a run that already has a workdir")
            outbound.append(
                self._experience_call(
                    state,
                    "experience.preprocess",
                    {
                        "workdir": state["workdir"],
                        "scope": "all",
                        "contract": state["contract"],
                        "trigger": {"source": "human", "actor": command.actor, "run_id": state["run_id"]},
                    },
                )
            )
        elif command.message_type == "experience.review":
            # The human verdict (through mainAgent); the experience module applies it.
            if not state.get("workdir"):
                raise ProtocolError("experience.review requires a run that already has a workdir")
            ids = command.payload.get("experience_ids")
            if not isinstance(ids, list) or not ids:
                raise ProtocolError("experience.review requires a non-empty payload.experience_ids list")
            decision = str(command.payload.get("decision") or "").strip().lower()
            if decision not in {"accept", "reject", "retire", "edit"}:
                raise ProtocolError("experience.review decision must be accept, reject, retire or edit")
            review_id = str(command.payload.get("review_id") or "")
            outbound.append(
                self._experience_call(
                    state,
                    "experience.review",
                    {
                        "workdir": state["workdir"],
                        "experience_ids": [str(item) for item in ids],
                        "decision": decision,
                        "reviewer": str(command.payload.get("reviewer") or command.actor),
                        "review_id": review_id or None,
                        "patch": command.payload.get("patch") if isinstance(command.payload.get("patch"), dict) else None,
                        "note": str(command.payload.get("note") or ""),
                    },
                )
            )
            review = state.setdefault("experience_reviews", {}).get(review_id)
            if review is not None:
                review["status"] = "resolved"
                review["decision"] = decision
                review["resolved_at"] = utc_now()
                review["resolved_by"] = str(command.payload.get("reviewer") or command.actor)
        else:
            raise ProtocolError(f"unsupported command: {command.message_type}")

        outbound += self._advance(state)
        state["command_responses"][key] = [item.to_dict() for item in outbound]
        return outbound

    def _handle_completion(self, state: dict[str, Any], completion: MessageEnvelope) -> list[MessageEnvelope]:
        if completion.message_id in state["message_responses"]:
            return _from_dicts(state["message_responses"][completion.message_id])

        # Actions are matched by task_id: the msg core rewrites the outbound message id.
        action = state["pending_actions"].get(completion.task_id or "")
        if action is None:
            if state["status"] == "STOPPING":
                # A late completion for a task that was already dropped while stopping.
                outbound = self._advance(state)
                state["message_responses"][completion.message_id] = [item.to_dict() for item in outbound]
                return outbound
            raise ProtocolError("completion does not match any pending action")
        pending_action = MessageEnvelope.from_dict(action)
        if completion.state_version != pending_action.state_version:
            raise ProtocolError("stale completion state_version")
        if completion.message_type != pending_action.message_type:
            raise ProtocolError("completion message_type does not match pending action")

        task_id = pending_action.task_id or ""
        operation = str(pending_action.payload.get("operation") or "")
        work = self._work_by_task(state, task_id)

        if completion.status == MessageStatus.SUCCEEDED:
            # The declared output contract is checked against the snapshot the task was
            # issued with; a violation never dead-letters the answer, it is sent back.
            rejected = self._check_completion_spec(state, completion, pending_action, work)
            if rejected is not None:
                state["message_responses"][completion.message_id] = [item.to_dict() for item in rejected]
                return rejected

        state["pending_actions"].pop(task_id, None)
        state.get("pending_specs", {}).pop(task_id, None)
        if task_id in state["cancels_sent"]:
            state["cancels_sent"].remove(task_id)

        if work is not None:
            work["task_id"] = None

        extra: list[MessageEnvelope] = []
        if completion.status == MessageStatus.CANCELLED:
            if work is not None:
                work["final_status"] = "cancelled"
                work["error"] = str(completion.payload.get("reason") or "cancelled")
                work["step"] = "winding"
        elif completion.status == MessageStatus.FAILED:
            error = str(completion.payload.get("error") or "task_failed")
            if work is not None:
                # One failed experiment never fails the run; SE sees it with the round results.
                work["final_status"] = "failed"
                work["error"] = error
                work["step"] = "wrapped" if operation == "wrap_up" else "winding"
                if operation == "wrap_up":
                    work["wrapped"] = True
            else:
                self._fail(state, error)
        elif completion.status != MessageStatus.SUCCEEDED:
            raise ProtocolError(f"unsupported completion status: {completion.status}")
        elif pending_action.message_type == "user.interaction":
            self._complete_select_workdir(state, completion)
        elif work is not None:
            extra += self._complete_work_task(state, work, operation, completion) or []
        else:
            extra += self._complete_serial(state, operation, completion) or []

        outbound = extra + self._advance(state)
        state["message_responses"][completion.message_id] = [item.to_dict() for item in outbound]
        return outbound

    # ------------------------------------------------------------------
    # Step contracts (input/output definitions owned by the engine)
    # ------------------------------------------------------------------

    def _queue_event(self, state: dict[str, Any], envelope: MessageEnvelope) -> None:
        """Hold an event produced while building a message until the caller can send it."""
        state.setdefault("pending_events", []).append(envelope.to_dict())

    def _drain_events(self, state: dict[str, Any], outbound: list[MessageEnvelope]) -> None:
        for item in state.pop("pending_events", []) or []:
            outbound.append(MessageEnvelope.from_dict(item))

    def _spec_incident(
        self,
        state: dict[str, Any],
        spec: steps.StepSpec,
        violations: list[steps.Violation],
        *,
        direction: str,
        severity: str = BYPASS,
        action: str = "spec_violation",
        impact: str = "",
        next_step: str = "",
        task_id: str | None = None,
        call_id: str | None = None,
        exp_id: str | None = None,
        step: str | None = None,
    ) -> MessageEnvelope:
        side = "回执" if direction == "output" else "请求"
        return self._incident(
            state,
            severity=severity,
            source="workflow",
            action=action,
            error=f"{spec.step_id} 的{side}不符合输入输出定义（{len(violations)} 处）",
            error_type="StepSpecViolation",
            impact=impact or f"该步骤的{side}与声明不符",
            next_step=next_step or "按 violations 修正后重传",
            exp_id=exp_id,
            step=step,
            message_type=spec.message_type,
            call_id=call_id,
            detail={
                "step_id": spec.step_id,
                "direction": direction,
                "mode": self.step_spec_mode,
                "task_id": task_id,
                "violations": [item.to_dict() for item in violations],
            },
        )

    def _register_pending_spec(self, state: dict[str, Any], task_id: str, spec: steps.StepSpec) -> None:
        now = self._now()
        io = steps.io_spec(spec)
        timeout = float(spec.deadline_seconds or 0.0)
        state.setdefault("pending_specs", {})[task_id] = {
            "step_id": spec.step_id,
            "operation": spec.operation,
            "spec": spec.to_dict(),
            "io_spec": io,
            "hash": steps.io_spec_hash(io),
            "sent_at": now,
            "timeout_seconds": timeout,
            "deadline": now + timeout if timeout > 0 else 0.0,
            "attempts": 1,
            "max_attempts": int(spec.max_attempts or DEFAULT_AGENT_MAX_ATTEMPTS),
            "resend_on_timeout": bool(spec.resend_on_timeout),
        }

    def _spec_context(
        self, state: dict[str, Any], spec: steps.StepSpec, work: dict[str, Any] | None, reported: Any
    ) -> dict[str, Any]:
        """What a conditional rule needs to know about the run."""
        context: dict[str, Any] = {"exp_id": work["exp_id"] if work else None}
        if spec.operation in {"plan_round", "review_round"}:
            context["experiments_per_round"] = self._experiments_per_round(state)
        if spec.operation == "review_round":
            output = reported if isinstance(reported, Mapping) else {}
            merge = output.get("merge_experiment")
            contract = state.get("contract") or {}
            max_cycles = int(((contract.get("execution") or {}).get("max_cycles")) or 0)
            context["require_next_cards"] = (
                not self._target_reached_by(state)
                and not (isinstance(merge, dict) and merge)
                and int(state["round"]) < max_cycles
            )
        return context

    def _check_completion_spec(
        self,
        state: dict[str, Any],
        completion: MessageEnvelope,
        pending_action: MessageEnvelope,
        work: dict[str, Any] | None,
    ) -> list[MessageEnvelope] | None:
        """Validate an answer against the contract the task was issued with.

        Returns `None` when the answer is acceptable (or the run is in shadow mode), otherwise
        the outbound messages of the rejection path.
        """
        task_id = pending_action.task_id or ""
        tag = state.get("pending_specs", {}).get(task_id)
        if not tag:
            return None
        spec = steps.spec_from_dict(tag.get("spec") or {}, hooks=steps.REGISTRY.get(str(tag.get("step_id") or "")))
        if spec.kind == steps.HUMAN_INPUT:
            reported = completion.payload.get("answers")
        else:
            reported = completion.payload.get("output")
        violations = steps.check_agent_output(spec, reported, self._spec_context(state, spec, work, reported))
        if not violations:
            return None

        exp_id = work["exp_id"] if work else None
        if self.step_spec_mode == steps.SHADOW:
            self._queue_event(
                state,
                self._spec_incident(
                    state,
                    spec,
                    violations,
                    direction="output",
                    task_id=task_id,
                    exp_id=exp_id,
                    impact="shadow 模式：只记录这次不合规，流程照常继续",
                    next_step="无需操作；切到 enforce 后这类回执会被退回重传",
                ),
            )
            return None

        if spec.kind == steps.HUMAN_INPUT:
            # An answer the main agent reported about the workspace is not something to retry
            # in place: the message is wrong, so it is rejected and the question stays open.
            raise ProtocolError("; ".join(f"{item.field}: {item.message}" for item in violations))

        attempts = int(tag.get("attempts") or 1)
        limit = int(tag.get("max_attempts") or DEFAULT_AGENT_MAX_ATTEMPTS)
        if attempts < limit:
            # Send it back with the exact violations; the task stays pending and its
            # state_version does not move, so the same task_id can be answered again.
            tag["attempts"] = attempts + 1
            return [
                self._event(
                    state,
                    "subagent.task.failed",
                    {
                        "step_id": spec.step_id,
                        "operation": spec.operation,
                        "task_id": task_id,
                        "violations": [item.to_dict() for item in violations],
                        "attempt": attempts,
                        "max_attempts": limit,
                        "io_spec": tag.get("io_spec"),
                        "note": (
                            "按 violations 补齐或修正后，用同一 task_id 重传 COMPLETION"
                            "（state_version 不变）；不要重起服务或重复申请卡。"
                        ),
                    },
                )
            ]

        # Out of attempts: the step is treated as a failed task, with its real impact.
        state["pending_actions"].pop(task_id, None)
        state.get("pending_specs", {}).pop(task_id, None)
        if work is not None:
            work["task_id"] = None
        reason = f"{spec.step_id} 的回执连续 {attempts} 次不符合输入输出定义"
        fatal = work is None or work.get("kind") == "baseline"
        outbound = [
            self._spec_incident(
                state,
                spec,
                violations,
                direction="output",
                severity=FATAL if fatal else BYPASS,
                action="spec_rejected",
                task_id=task_id,
                exp_id=exp_id,
                impact="这一步没有交出可用的结果，按失败处理" if not fatal else "流程无法继续，run 失败",
                next_step="需要人决定：修正步骤定义或重跑这一步",
            )
        ]
        if fatal:
            self._fail(state, reason)
        else:
            work["final_status"] = "failed"
            work["error"] = reason
            work["step"] = "winding"
        return outbound + self._advance(state)

    def _check_command_spec(self, state: dict[str, Any], command: MessageEnvelope) -> None:
        """A command that does not match its contract is rejected, not guessed at."""
        spec = steps.command_spec(command.message_type)
        if spec is None:
            return
        violations = steps.check_command_payload(spec, command.payload)
        if not violations:
            return
        if self.step_spec_mode == steps.SHADOW:
            self._queue_event(
                state,
                self._spec_incident(
                    state,
                    spec,
                    violations,
                    direction="request",
                    impact="shadow 模式：只记录这条不合规的命令，流程照常继续",
                    next_step="无需操作",
                ),
            )
            return
        raise ProtocolError("; ".join(f"{item.field}: {item.message}" for item in violations))

    def _check_agent_timeouts(self, state: dict[str, Any], outbound: list[MessageEnvelope]) -> None:
        """An agent task that never answers must not hang the run forever.

        A task that mutates the workspace is never re-sent blindly (a second service could be
        started); it escalates with its real impact instead.
        """
        now = self._now()
        for task_id, tag in list(state.get("pending_specs", {}).items()):
            deadline = float(tag.get("deadline") or 0.0)
            if deadline <= 0.0 or now < deadline:
                continue
            action = state["pending_actions"].get(task_id)
            if action is None:
                state["pending_specs"].pop(task_id, None)
                continue
            attempts = int(tag.get("attempts") or 1)
            limit = int(tag.get("max_attempts") or DEFAULT_AGENT_MAX_ATTEMPTS)
            step_id = str(tag.get("step_id") or "")
            operation = str(tag.get("operation") or "")
            if tag.get("resend_on_timeout") and attempts < limit:
                original = MessageEnvelope.from_dict(action)
                retry = replace(original, message_id=new_id("msg"), created_at=utc_now())
                state["pending_actions"][task_id] = retry.to_dict()
                tag["attempts"] = attempts + 1
                tag["sent_at"] = now
                tag["deadline"] = now + float(tag.get("timeout_seconds") or DEFAULT_AGENT_TIMEOUT_SECONDS)
                outbound.append(retry)
                outbound.append(
                    self._incident(
                        state,
                        severity=RETRYABLE,
                        source="workflow",
                        action="retrying",
                        error=f"{step_id} 在 {float(tag.get('timeout_seconds') or 0):.0f}s 内没有回执",
                        error_type="AgentTimeout",
                        impact="该任务仍在等待，已重新下发",
                        next_step="无需操作；若 agent 已在处理，按 task_id 幂等即可",
                        exp_id=(self._work_by_task(state, task_id) or {}).get("exp_id"),
                        message_type=original.message_type,
                        attempt=attempts + 1,
                        max_attempts=limit,
                        detail={"step_id": step_id, "task_id": task_id},
                    )
                )
                continue

            state["pending_actions"].pop(task_id, None)
            state["pending_specs"].pop(task_id, None)
            work = self._work_by_task(state, task_id)
            reason = f"{step_id} 超时未回执（{attempts} 次）"
            fatal = work is None or work.get("kind") == "baseline"
            if work is not None:
                work["task_id"] = None
                work["agent_timeout"] = True
            outbound.append(
                self._incident(
                    state,
                    severity=FATAL if fatal else BYPASS,
                    source="workflow",
                    action="task_timeout",
                    error=reason,
                    error_type="AgentTimeout",
                    impact="流程无法继续，run 失败" if fatal else "该实验按失败收尾；服务可能仍在运行，卡照常归还",
                    next_step="需要人决定：重跑这一步或修 agent",
                    exp_id=(work or {}).get("exp_id"),
                    message_type="subagent.task",
                    attempt=attempts,
                    max_attempts=limit,
                    detail={"step_id": step_id, "operation": operation, "task_id": task_id},
                )
            )
            if fatal:
                self._fail(state, reason)
            else:
                work["final_status"] = "failed"
                work["error"] = reason
                work["step"] = "winding"

    # ------------------------------------------------------------------
    # Incidents: every exception reaches the user
    # ------------------------------------------------------------------

    def _incident_path(self, run_id: str) -> Path:
        return self._run_dir(run_id) / "incidents.jsonl"

    def _note_failure(self, state: dict[str, Any], source: str) -> int:
        streaks = state.setdefault("failure_streaks", {})
        streaks[source] = int(streaks.get(source, 0)) + 1
        return streaks[source]

    def _clear_failures(self, state: dict[str, Any], source: str) -> None:
        state.setdefault("failure_streaks", {}).pop(source, None)

    def _incident(
        self,
        state: dict[str, Any],
        *,
        severity: str,
        source: str,
        action: str,
        error: str,
        error_type: str = "",
        impact: str = "",
        next_step: str = "",
        exp_id: str | None = None,
        step: str | None = None,
        message_type: str | None = None,
        call_id: str | None = None,
        attempt: int | None = None,
        max_attempts: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> MessageEnvelope:
        """Record one thing that went wrong and push it to the coordinator.

        Writing the log is best effort on purpose: a disk problem must not swallow the very
        incident that reports it, so the event goes out either way and carries the log error.
        """
        incident = Incident(
            severity=severity,  # type: ignore[arg-type]
            source=source,
            action=action,
            error=str(error),
            error_type=error_type,
            impact=impact,
            next_step=next_step,
            run_id=state["run_id"],
            exp_id=exp_id,
            stage=state.get("stage"),
            step=step,
            message_type=message_type,
            call_id=call_id,
            attempt=attempt,
            max_attempts=max_attempts,
            detail=dict(detail or {}),
        )
        try:
            IncidentLog(self._incident_path(state["run_id"])).append(incident)
        except OSError as write_error:
            incident.detail["log_error"] = f"{type(write_error).__name__}: {write_error}"
        records = state.setdefault("incidents", [])
        records.append(incident.to_dict())
        del records[:-INCIDENT_STATE_LIMIT]
        return self._event(state, "workflow.incident", incident.to_dict())

    def _module_deadline(self, mailbox: str) -> float:
        return float(self.module_timeouts.get(mailbox, DEFAULT_MODULE_TIMEOUT_SECONDS))

    def _module_attempt_limit(self, mailbox: str) -> int:
        return int(self.module_max_attempts.get(mailbox, DEFAULT_MODULE_MAX_ATTEMPTS))

    def _check_module_timeouts(self, state: dict[str, Any], outbound: list[MessageEnvelope]) -> None:
        """A call that passed its deadline is retried, not waited for forever.

        This is what turns "the worker died and nobody answered" from a silent hang into
        something the user is told about: the same `call_id` is sent again, and once the
        attempts run out the call is treated as a module failure with its real impact.
        """
        now = self._now()
        for token, tag in list(state["pending_modules"].items()):
            deadline = float(tag.get("deadline") or 0.0)
            if deadline <= 0.0 or now < deadline:
                continue
            request = MessageEnvelope.from_dict(tag["request"])
            mailbox = request.recipient
            source = _module_source(request.message_type)
            attempts = int(tag.get("attempts") or 1)
            limit = self._module_attempt_limit(mailbox)
            if attempts < limit:
                attempts += 1
                tag["attempts"] = attempts
                tag["sent_at"] = now
                tag["deadline"] = now + self._module_deadline(mailbox)
                retry = replace(
                    request,
                    message_id=new_id("msg"),
                    created_at=utc_now(),
                    extensions={**request.extensions, "idempotency_key": f"{request.extensions.get('idempotency_key')}:retry{attempts}"},
                )
                tag["request"] = retry.to_dict()
                outbound.append(retry)
                outbound.append(
                    self._incident(
                        state,
                        severity=RETRYABLE,
                        source=source,
                        action="retrying",
                        error=f"{request.message_type} did not answer within {self._module_deadline(mailbox):.0f}s",
                        error_type="ModuleTimeout",
                        impact="该调用仍在等待，已重新发送",
                        next_step="无需操作，等待重试结果",
                        exp_id=tag.get("exp_id"),
                        step=tag.get("step"),
                        message_type=request.message_type,
                        call_id=token,
                        attempt=attempts,
                        max_attempts=limit,
                    )
                )
                continue
            del state["pending_modules"][token]
            payload = {
                "error": f"{request.message_type} timed out after {attempts} attempts",
                "error_type": "ModuleTimeout",
                "call_id": token,
            }
            outbound += self._on_module_failure(state, request.message_type, payload, tag, self._work_of(state, tag))

    def _work_of(self, state: dict[str, Any], tag: dict[str, Any]) -> dict[str, Any] | None:
        exp_id = tag.get("exp_id")
        return state["experiments"].get(str(exp_id)) if exp_id else None

    # ------------------------------------------------------------------
    # Advance
    # ------------------------------------------------------------------

    def _advance(self, state: dict[str, Any]) -> list[MessageEnvelope]:
        outbound: list[MessageEnvelope] = []
        # The outer loop never blocks the inner one: an expired review window is handled on
        # whatever message arrives next (the driver's wake included).
        self._expire_reviews(state, outbound)
        self._check_module_timeouts(state, outbound)
        self._check_agent_timeouts(state, outbound)
        if state["status"] not in {"STOPPED", "FAILED"}:
            if state["status"] == "STOPPING":
                for work in self._live_works(state):
                    self._request_abort(state, work, state.get("stop_reason") or "human_stop")
            outbound += self._cancel_interruptible(state)
            if (
                state["status"] == "STOPPING"
                and not state["pending_actions"]
                and not self._inner_pending(state)
                and not self._live_works(state)
            ):
                state["status"] = "STOPPED"
                state["stage"] = "STOPPED"
                state["stop_reason"] = state.get("stop_reason") or "human_stop"
            else:
                outbound += self._advance_stage(state)

        if state["status"] in {"STOPPED", "FAILED"}:
            return outbound + self._notify_stop(state)
        return outbound

    def _notify_stop(self, state: dict[str, Any]) -> list[MessageEnvelope]:
        if state.get("stop_notified"):
            return []
        state["stop_notified"] = True
        reason = state.get("stop_reason") or "stopped"
        if state["status"] != "FAILED":
            state["status"] = "STOPPED"
            state["stage"] = "STOPPED"
            return [self._control(state, "control.stop", {"reason": reason})]
        # A failed run is the one thing the user must never have to discover by themselves.
        outbound = [self._control(state, "control.stop", {"reason": reason})]
        already = any(
            item.get("action") == "run_failed" and item.get("error") == reason for item in state.get("incidents", [])
        )
        if not already:
            outbound.append(
                self._incident(
                    state,
                    severity=FATAL,
                    source="workflow",
                    action="run_failed",
                    error=str(reason),
                    error_type="RunFailed",
                    impact="项目已停止，没有可继续的阶段",
                    next_step="需人工介入：处理原因后重新开始",
                )
            )
        return outbound

    def _cancel_interruptible(self, state: dict[str, Any]) -> list[MessageEnvelope]:
        outbound: list[MessageEnvelope] = []
        stopping = state["status"] == "STOPPING"
        for task_id, raw in list(state["pending_actions"].items()):
            action = MessageEnvelope.from_dict(raw)
            if action.message_type != "subagent.task" or task_id in state["cancels_sent"]:
                continue
            work = self._work_by_task(state, task_id)
            operation = str(action.payload.get("operation") or "")
            if work is None:
                if not stopping:
                    continue
                reason = state.get("stop_reason") or "cancelled"
            else:
                # Wrap-up is cleanup (stop the service, leave a record): it always runs to the end.
                if operation not in INTERRUPTIBLE_OPERATIONS or not (stopping or work.get("final_status")):
                    continue
                reason = work.get("abort_reason") or state.get("stop_reason") or "cancelled"
            state["cancels_sent"].append(task_id)
            outbound.append(self._cancel(state, action, str(reason)))
        return outbound

    def _advance_stage(self, state: dict[str, Any]) -> list[MessageEnvelope]:
        outbound: list[MessageEnvelope] = []
        if state["status"] == "STOPPING":
            # No stage moves while stopping; the live work items are only wound down.
            for work in self._live_works(state):
                outbound += self._advance_work(state, work, True)
            return outbound
        for _ in range(8):
            force = bool(state.pop("queue_kick", False))
            stage = state["stage"]

            if stage == "BASELINE":
                work = state["experiments"].get("exp0")
                if work is not None:
                    outbound += self._advance_work(state, work, force)
                    if work["status"] in TERMINAL_STATUSES:
                        self._complete_baseline(state, work)
            elif stage == "EXPERIMENTS":
                for work in self._batch_works(state):
                    outbound += self._advance_work(state, work, force)
                if all(work["status"] in TERMINAL_STATUSES for work in self._batch_works(state)):
                    state["stage"] = "SE_REVIEW"

            if state["status"] != "ACTIVE":
                return outbound
            if state["pending_actions"] or self._inner_pending(state):
                return outbound
            before = state["stage"]
            outbound += self._enter_stage(state)
            if state["stage"] == before or state["pending_actions"] or self._inner_pending(state):
                return outbound
        return outbound

    def _enter_stage(self, state: dict[str, Any]) -> list[MessageEnvelope]:
        stage = state["stage"]
        run_id = state["run_id"]
        roles = state["roles"]
        workdir = state["workdir"] or ""

        if stage == "SELECT_WORKDIR":
            return [
                self._issue(
                    state,
                    "user.interaction",
                    {
                        "interaction_kind": "workspace.select",
                        "title": "确定工作目录",
                        "questions": [
                            {"field": "mode", "label": "使用已有目录 (existing) 还是新建目录 (new)", "required": True},
                            {"field": "workdir", "label": "工作目录路径", "required": True},
                        ],
                        "response_type": "workspace.select.answer",
                    },
                    task_id=f"{run_id}-select-workdir",
                )
            ]

        if stage == "ALIGN_CONTRACT":
            return [
                self._issue(
                    state,
                    "subagent.task",
                    {
                        "role": roles["optimizer"],
                        "operation": "align_contract",
                        "objective": "查看工作目录内容（已有则查看，新建则从头开始），与人类对齐立项信息并返回契约",
                        "inputs": {
                            "workdir": state["workdir"],
                            "workspace_mode": state["workspace_mode"],
                            "existing_files": state["workspace_scan"].get("existing_files", []),
                            "existing_contract": state["workspace_scan"].get("existing_contract"),
                            "existing_contract_error": state["workspace_scan"].get("contract_error"),
                            "contract_template": DEFAULT_CONTRACT,
                        },
                        "output_type": "contract.aligned",
                    },
                    task_id=f"{run_id}-align-contract",
                    session_id=f"{run_id}-se-align",
                )
            ]

        if stage == "EVAL_INIT":
            return [
                self._issue(
                    state,
                    "subagent.task",
                    {
                        "role": roles["eval_initializer"],
                        "operation": "init_eval_env",
                        "objective": "检查或准备测压端容器、aiperf/evalscope 与测试数据集，并通过 msg 保存到 eval 模块",
                        "inputs": {
                            "workdir": state["workdir"],
                            "contract": state["contract"],
                            "eval_mailbox": roles["eval_module"],
                            "experience_mailbox": roles["experience_module"],
                            "citation": _CITATION_HINT,
                        },
                        "output_type": "eval.env_ready",
                    },
                    task_id=f"{run_id}-eval-init",
                    session_id=f"{run_id}-eval-init",
                )
            ]

        if stage == "BASELINE":
            if not state["resource_pool_ready"]:
                state["resource_pool_ready"] = True  # the pool update is in flight
                return [self._pool_update(state, "pool_init", (state["contract"].get("environment") or {}).get("machines"))]
            self._start_baseline(state)
            return []

        if stage == "PULL_CODE":
            framework = str((state["contract"].get("engine") or {}).get("name") or "vllm")
            return [
                self._issue(
                    state,
                    "subagent.task",
                    {
                        "role": roles["code_puller"],
                        "operation": "pull_code",
                        "objective": "把被测推理框架的源码从容器拉到本地并用 git 管起来：main 分支即 exp0 基线代码，打标签 exp0",
                        "inputs": {
                            "workdir": state["workdir"],
                            "contract": state["contract"],
                            "framework": framework,
                            "target_dir": str(Path(workdir) / "code" / framework),
                        },
                        "output_type": "code_repo.ready",
                    },
                    task_id=f"{run_id}-pull-code",
                    session_id=f"{run_id}-pull-code",
                )
            ]

        if stage == "SE_PLAN":
            round_number = int(state["round"])
            expected = self._experiments_per_round(state)
            return [
                self._issue(
                    state,
                    "subagent.task",
                    {
                        "role": roles["optimizer"],
                        "operation": "plan_round",
                        "objective": (
                            f"第 {round_number} 轮规划：加载知识库；分析模型/prof/host→device，产出分析报告与 {expected} 张实验卡"
                            "（每张写清前因后果、预期收益、卡数、基线实验；所有卡卡数之和须超过资源池总卡数）。"
                            "完成后保持实例不关闭。"
                        ),
                        "inputs": {
                            "round": round_number,
                            "workdir": state["workdir"],
                            "contract": state["contract"],
                            "baseline": state["baseline"],
                            "current_main": state["main_exp"],
                            "code_repo": state.get("code_repo"),
                            "pool": state.get("pool"),
                            "previous_analysis_report": state.get("analysis_report"),
                            "history": self._history(state),
                            "experiments_per_round": expected,
                            "output_dir": str(Path(workdir) / "cycles" / f"round_{round_number}"),
                            "resource_mailbox": roles["resource_module"],
                            "experience_mailbox": roles["experience_module"],
                            "citation": _CITATION_HINT,
                            "keep_agent_alive": True,
                        },
                        "output_type": "se.plan",
                    },
                    task_id=f"{run_id}-round-{round_number}-plan",
                    session_id=self._se_session(state),
                )
            ]

        if stage == "SE_REVIEW":
            round_number = int(state["round"])
            expected = self._experiments_per_round(state)
            batch = state["current_batch"] or {"kind": "cards", "exp_ids": []}
            return [
                self._issue(
                    state,
                    "subagent.task",
                    {
                        "role": roles["optimizer"],
                        "operation": "review_round",
                        "objective": (
                            f"第 {round_number} 轮复盘：本轮实验已全部结束。分析全部结果，判断并解决特性冲突，"
                            "把该合入的合入 main，按需安排一次特性合并 exp，并给出下一轮实验卡"
                            f"（默认 {expected} 张，卡数之和须超过资源池总卡数）。完成后保持实例不关闭。"
                        ),
                        "inputs": {
                            "round": round_number,
                            "workdir": state["workdir"],
                            "contract": state["contract"],
                            "code_repo": state.get("code_repo"),
                            "current_main": state["main_exp"],
                            "pool": state.get("pool"),
                            "batch": batch,
                            "results": [self._experiment_report(state, exp_id) for exp_id in batch["exp_ids"]],
                            "history": self._history(state),
                            "previous_analysis_report": state.get("analysis_report"),
                            "experiments_per_round": expected,
                            "output_dir": str(Path(workdir) / "cycles" / f"round_{round_number}"),
                            "experience_mailbox": roles["experience_module"],
                            "citation": _CITATION_HINT,
                            "citation_report": self._citation_report(state),
                            "keep_agent_alive": True,
                        },
                        "output_type": "se.review",
                    },
                    task_id=f"{run_id}-round-{round_number}-review-{int(state['task_seq'])}",
                    session_id=self._se_session(state),
                )
            ]

        return []

    # ------------------------------------------------------------------
    # Stage completions (serial stages)
    # ------------------------------------------------------------------

    def _complete_serial(self, state: dict[str, Any], operation: str, completion: MessageEnvelope) -> list[MessageEnvelope]:
        handlers = {
            "align_contract": self._complete_align_contract,
            "init_eval_env": self._complete_eval_init,
            "pull_code": self._complete_pull_code,
            "plan_round": self._complete_plan_round,
            "review_round": self._complete_review_round,
        }
        handler = handlers.get(operation)
        if handler is None:
            raise ProtocolError(f"unsupported subagent operation: {operation}")
        return handler(state, completion) or []

    def _complete_select_workdir(self, state: dict[str, Any], completion: MessageEnvelope) -> None:
        """Validate what the main agent reported about the workdir.

        Looking at the directory is the agent's job (it has the tools and can tell the user
        what it found); the engine only checks that the answers are usable. An existing
        directory that is missing is a hard error; a missing `mode` is inferred from the
        scan the agent reported, never by probing the filesystem here.
        """
        answers = completion.payload.get("answers")
        if not isinstance(answers, dict):
            raise ProtocolError("workspace.select requires payload.answers object")
        raw_dir = str(answers.get("workdir") or "").strip()
        if not raw_dir:
            raise ProtocolError("workspace.select requires non-empty answers.workdir")

        mode = str(answers.get("mode") or "").strip().lower()
        if not mode:
            # The agent listed files when it found an existing directory, so the listing decides.
            mode = "existing" if answers.get("existing_files") else "new"
        if mode not in {"existing", "new"}:
            raise ProtocolError("workspace.select answers.mode must be existing or new")

        existing_files = answers.get("existing_files") or []
        if not isinstance(existing_files, list):
            raise ProtocolError("workspace.select answers.existing_files must be a list")
        existing_contract = answers.get("existing_contract")
        if existing_contract is not None and not isinstance(existing_contract, dict):
            raise ProtocolError("workspace.select answers.existing_contract must be an object or null")

        state["workdir"] = raw_dir
        state["workspace_mode"] = mode
        state["workspace_scan"] = {
            "existing_files": [str(item) for item in existing_files],
            "existing_contract": existing_contract,
        }
        state["stage"] = "ALIGN_CONTRACT"


    def _complete_align_contract(self, state: dict[str, Any], completion: MessageEnvelope) -> None:
        output = completion.payload.get("output")
        if not isinstance(output, dict):
            raise ProtocolError("align_contract requires payload.output object")
        raw_contract = output.get("contract") if isinstance(output.get("contract"), dict) else output
        if not isinstance(raw_contract, dict) or not raw_contract:
            raise ProtocolError("align_contract requires non-empty contract object")

        try:
            validated = validate_contract(raw_contract, default_project_name=Path(state["workdir"]).name)
        except ValueError as error:
            raise ProtocolError(str(error)) from error

        contract_path = save_contract(validated, Path(state["workdir"]) / "contract.yaml")
        state["contract"] = validated
        state["contract_path"] = str(contract_path)
        state["stage"] = "EVAL_INIT"

    def _complete_eval_init(self, state: dict[str, Any], completion: MessageEnvelope) -> None:
        output = completion.payload.get("output")
        if not isinstance(output, dict) or output.get("ready") is not True:
            raise ProtocolError("init_eval_env requires output.ready=true after saving env via eval module")
        state["eval_env_ready"] = True
        state["eval_env_file"] = str(output.get("eval_env_file") or "")
        state["stage"] = "BASELINE"

    def _complete_pull_code(self, state: dict[str, Any], completion: MessageEnvelope) -> None:
        output = self._output(completion, "pull_code")
        repo = output.get("code_repo")
        if not isinstance(repo, dict) or not str(repo.get("path") or "").strip():
            raise ProtocolError("pull_code requires output.code_repo.path")
        state["code_repo"] = dict(repo)
        state["stage"] = "SE_PLAN"

    def _complete_plan_round(self, state: dict[str, Any], completion: MessageEnvelope) -> list[MessageEnvelope]:
        output = self._output(completion, "plan_round")
        analysis_report = str(output.get("analysis_report") or "").strip()
        if not analysis_report:
            raise ProtocolError("plan_round requires non-empty output.analysis_report")
        if isinstance(output.get("code_repo"), dict) and output["code_repo"]:
            state["code_repo"] = output["code_repo"]
        state["analysis_report"] = analysis_report

        cards = output.get("experiment_cards")
        if not isinstance(cards, list) or not cards:
            raise ProtocolError("plan_round requires a non-empty output.experiment_cards list")
        expected = self._experiments_per_round(state)
        if len(cards) != expected:
            raise ProtocolError(f"plan_round requires exactly {expected} experiment_cards, got {len(cards)}")
        self._schedule_batch(state, cards, kind="cards")
        return self._record_role_citation(state, output)

    def _complete_review_round(self, state: dict[str, Any], completion: MessageEnvelope) -> list[MessageEnvelope]:
        output = self._output(completion, "review_round")
        if isinstance(output.get("code_repo"), dict) and output["code_repo"]:
            state["code_repo"] = output["code_repo"]
        if output.get("analysis_report"):
            state["analysis_report"] = str(output["analysis_report"])
        state["last_review"] = {
            "round": int(state["round"]),
            "merged_exp_ids": list(output.get("merged_exp_ids") or []),
        }
        outbound = self._record_role_citation(state, output)

        # SE has already merged what should be merged; reaching the target ends the run here.
        if self._target_reached_by(state):
            self._stop(state, "target_reached")
            return outbound

        merge = output.get("merge_experiment")
        if isinstance(merge, dict) and merge:
            # Verify main once before the next round builds on it.
            self._schedule_batch(state, [merge], kind="merge")
            return outbound
        if int(state["round"]) >= int(state["contract"]["execution"]["max_cycles"]):
            self._stop(state, "max_cycles_reached")
            return outbound

        next_cards = output.get("next_cards")
        if not isinstance(next_cards, list) or not next_cards:
            self._stop(state, "no_more_experiments")
            return outbound
        expected = self._experiments_per_round(state)
        if len(next_cards) != expected:
            raise ProtocolError(f"review_round requires exactly {expected} next_cards, got {len(next_cards)}")
        state["round"] = int(state["round"]) + 1
        self._schedule_batch(state, next_cards, kind="cards")
        return outbound

    # ------------------------------------------------------------------
    # Work items (the baseline and every experiment walk the same steps)
    # ------------------------------------------------------------------

    def _new_work(
        self,
        state: dict[str, Any],
        *,
        exp_id: str,
        kind: str,
        round_number: int,
        title: str,
        card: dict[str, Any] | None,
        baseline_exp_id: str | None,
        cards: int,
    ) -> dict[str, Any]:
        date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
        return {
            "exp_id": exp_id,
            "round": round_number,
            "kind": kind,
            "title": title,
            "card": card,
            "baseline_exp_id": baseline_exp_id,
            "cards": int(cards),
            "suggested_exp_dir": str(Path(state["workdir"]) / f"{exp_id}_{date_tag}_{_slug(title)}"),
            "session_id": f"{state['run_id']}-baseline" if kind == "baseline" else f"{state['run_id']}-{exp_id}",
            "status": "planned",
            "step": "apply",
            "task_id": None,
            "started_at": None,
            "request_id": None,
            "queue_position": None,
            "poll_count": 0,
            "last_poll": 0.0,
            "allocation": None,
            "exp_dir": None,
            "branch": None,
            "worktree": None,
            "endpoint": None,
            "concurrencies": None,
            "extra_concurrencies": [],
            "accuracy": None,
            "accuracy_datasets": [],
            "final_record": None,
            "compare": None,
            "verdict": None,
            "decision": None,
            "profiles": {},
            "prof_concurrency": None,
            "result": None,
            "error": None,
            "abort_reason": None,
            "final_status": None,
            "wrapped": False,
            "release_sent": False,
            "target_reached": False,
            "created_at": utc_now(),
        }

    def _start_baseline(self, state: dict[str, Any]) -> None:
        if "exp0" in state["experiments"]:
            return
        state["experiments"]["exp0"] = self._new_work(
            state,
            exp_id="exp0",
            kind="baseline",
            round_number=0,
            title="baseline",
            card=None,
            baseline_exp_id=None,
            cards=int(state["contract"]["execution"]["baseline_cards"]),
        )

    def _schedule_batch(self, state: dict[str, Any], cards: list[Any], *, kind: str) -> None:
        known = self._known_exp_ids(state)
        prepared = [self._normalize_card(state, card, known) for card in cards]
        exp_ids: list[str] = []
        for card in prepared:
            exp_id = f"exp{int(state['exp_counter'])}"
            state["exp_counter"] = int(state["exp_counter"]) + 1
            state["experiments"][exp_id] = self._new_work(
                state,
                exp_id=exp_id,
                kind=kind,
                round_number=int(state["round"]),
                title=card["title"],
                card=card,
                baseline_exp_id=card["baseline_exp_id"],
                cards=card["cards"],
            )
            exp_ids.append(exp_id)
        state["current_batch"] = {"kind": kind, "exp_ids": exp_ids, "started_at": utc_now()}
        state["stage"] = "EXPERIMENTS"

    def _normalize_card(self, state: dict[str, Any], card: Any, known: list[str]) -> dict[str, Any]:
        if not isinstance(card, dict):
            raise ProtocolError("each experiment card must be an object")
        title = str(card.get("title") or "").strip()
        if not title:
            raise ProtocolError("each experiment card requires a title")
        raw_cards = card.get("cards")
        if isinstance(raw_cards, bool) or not isinstance(raw_cards, int) or raw_cards < 1:
            raise ProtocolError(f"experiment card {title!r} requires cards as a positive integer")
        baseline_exp_id = str(card.get("baseline_exp_id") or "").strip() or self._default_baseline(state)
        if baseline_exp_id not in known:
            raise ProtocolError(
                f"experiment card {title!r} references unknown baseline_exp_id {baseline_exp_id!r}"
            )
        may_affect = card.get("may_affect_accuracy", False)
        if not isinstance(may_affect, bool):
            raise ProtocolError(f"experiment card {title!r}: may_affect_accuracy must be boolean")

        normalized = dict(card)
        normalized.update(
            {
                "title": title,
                "cards": int(raw_cards),
                "baseline_exp_id": baseline_exp_id,
                "may_affect_accuracy": may_affect,
                "branch_from": str(card.get("branch_from") or "main").strip() or "main",
            }
        )
        incomplete = [field for field in ("rationale", "expected_gain") if not str(card.get(field) or "").strip()]
        if incomplete:
            # Reported back to SE with the round results instead of failing the run.
            normalized["incomplete_fields"] = incomplete
        return normalized

    def _advance_work(self, state: dict[str, Any], work: dict[str, Any], force_poll: bool = False) -> list[MessageEnvelope]:
        """Move one work item as far as it can go without waiting for a subAgent or a module."""
        outbound: list[MessageEnvelope] = []
        for _ in range(12):
            if work["status"] in TERMINAL_STATUSES:
                return outbound
            step = work["step"]
            if work.get("final_status") and step in {"final", "compare", "prof_single", "prof_multi"}:
                # Aborted while a measurement was running: do not wait for its reply, it is dropped.
                work["step"] = step = "winding"
            if step in WAITING_STEPS or step in AGENT_STEPS:
                return outbound
            if work.get("final_status"):
                if not self._wind_down(state, work, outbound):
                    return outbound
                continue

            if step == "apply":
                work["step"] = "applying"
                outbound.append(
                    self._send_module(
                        state,
                        state["roles"]["resource_module"],
                        "resource.apply",
                        {
                            "workdir": state["workdir"],
                            "requester": MODULE_ACTOR,
                            "exp_id": work["exp_id"],
                            "purpose": work["title"] or work["exp_id"],
                            "cards": int(work["cards"]),
                            "wait": True,
                        },
                        work,
                        "apply",
                    )
                )
                return outbound
            if step == "queued":
                if not (force_poll or self._poll_due(work)):
                    return outbound
                work["poll_count"] = int(work.get("poll_count", 0)) + 1
                work["last_poll"] = self._now()
                work["step"] = "polling"
                outbound.append(
                    self._send_module(
                        state,
                        state["roles"]["resource_module"],
                        "resource.query",
                        {"workdir": state["workdir"], "request_id": work["request_id"]},
                        work,
                        "query",
                    )
                )
                return outbound
            if step == "allocated":
                work["status"] = "running"
                work["step"] = "prepare"
                outbound.append(self._issue_work_task(state, work, "prepare_experiment"))
                return outbound
            if step == "prepared":
                work["step"] = "develop"
                operation = "baseline" if work["kind"] == "baseline" else "develop_experiment"
                outbound.append(self._issue_work_task(state, work, operation))
                return outbound
            if step == "ready":
                work["step"] = "final"
                outbound.append(self._eval_final(state, work))
                return outbound
            if step == "final_done":
                if work["kind"] == "baseline":
                    work["step"] = "wrap_up_ready" if work.get("target_reached") else "prof"
                    continue
                if work["final_record"] is None:
                    work["step"] = "wrap_up_ready"
                    continue
                work["step"] = "compare"
                compare_call = self._compare_call(state, work)
                if compare_call is not None:
                    outbound.append(compare_call)
                    return outbound
                continue
            if step == "prof":
                work["step"] = "prof_single"
                outbound.append(self._prof(state, work, 1, "single"))
                return outbound
            if step == "prof_done":
                concurrency = best_prof_concurrency(work.get("final_record") or {}, self._policy(state)) or 1
                work["prof_concurrency"] = int(concurrency)
                work["step"] = "prof_multi"
                outbound.append(self._prof(state, work, int(concurrency), "multi"))
                return outbound
            if step == "compare_done":
                if work.get("decision") == "ADOPT":
                    work["step"] = "prof"
                    continue
                work["step"] = "wrap_up_ready"
                continue
            if step == "wrap_up_ready":
                work["step"] = "wrap_up"
                outbound.append(self._issue_work_task(state, work, "wrap_up"))
                return outbound
            if step == "wrapped":
                if not self._release_cards(state, work, outbound):
                    return outbound
                continue
            return outbound  # unknown step: nothing to do
        return outbound

    def _wind_down(self, state: dict[str, Any], work: dict[str, Any], outbound: list[MessageEnvelope]) -> bool:
        """Bring a failed or aborted work item to its end. True when the step moved on."""
        allocation = work.get("allocation") or {}
        if allocation.get("state") == "active" and not work.get("release_sent"):
            if work.get("endpoint") and not work.get("wrapped") and not work.get("agent_timeout"):
                # The service may still be running: the subAgent has to stop it before the cards go back.
                work["step"] = "wrap_up"
                outbound.append(self._issue_work_task(state, work, "wrap_up"))
                return False
            if work.get("endpoint") and not work.get("wrapped"):
                # The agent never answered, so nobody can stop the service for us: the cards go
                # back anyway and the incident says the service may still be running.
                outbound.append(
                    self._incident(
                        state,
                        severity=BYPASS,
                        source="workflow",
                        action="service_not_stopped",
                        error=f"{work['exp_id']} 的 agent 超时未回执，服务可能仍在运行",
                        error_type="AgentTimeout",
                        impact="卡已归还，但被测服务可能还占着端口",
                        next_step="需要人确认并手动停掉服务",
                        exp_id=work["exp_id"],
                        step="winding",
                    )
                )
            self._release_cards(state, work, outbound)
            return False
        if work.get("request_id") and not allocation and not work.get("release_sent"):
            # Still in the queue: giving the request back cancels it.
            work["step"] = "release"
            work["release_sent"] = True
            outbound.append(
                self._send_module(
                    state,
                    state["roles"]["resource_module"],
                    "resource.release",
                    {"workdir": state["workdir"], "request_id": work["request_id"]},
                    work,
                    "cancel-queue",
                )
            )
            return False
        self._finish_work(state, work, outbound)
        return True

    def _release_cards(self, state: dict[str, Any], work: dict[str, Any], outbound: list[MessageEnvelope]) -> bool:
        """Send the cards of a work item back. False when there is nothing left to wait for."""
        allocation = work.get("allocation") or {}
        if allocation.get("state") == "active" and not work.get("release_sent"):
            work["step"] = "release"
            work["release_sent"] = True
            outbound.append(
                self._send_module(
                    state,
                    state["roles"]["resource_module"],
                    "resource.release",
                    {"workdir": state["workdir"], "alloc_id": allocation["alloc_id"]},
                    work,
                    "release",
                )
            )
            return True
        self._finish_work(state, work, outbound)
        return False

    def _finish_work(self, state: dict[str, Any], work: dict[str, Any], outbound: list[MessageEnvelope] | None = None) -> None:
        """A work item reached its end; the outer loop is notified without blocking the inner one."""
        if work["status"] in TERMINAL_STATUSES:
            return
        work["status"] = work.get("final_status") or "succeeded"
        work["step"] = "done"
        if outbound is not None:
            outbound += self._outer_loop_on_finish(state, work)

    def _request_abort(self, state: dict[str, Any], work: dict[str, Any], reason: str) -> None:
        if work["status"] in TERMINAL_STATUSES or work.get("final_status"):
            return
        work["final_status"] = "cancelled"
        work["abort_reason"] = reason

    def _complete_work_task(
        self, state: dict[str, Any], work: dict[str, Any], operation: str, completion: MessageEnvelope
    ) -> list[MessageEnvelope]:
        output = completion.payload.get("output")
        if not isinstance(output, dict):
            raise ProtocolError(f"{operation} requires payload.output object")
        reported = str(output.get("exp_id") or work["exp_id"])
        if reported != work["exp_id"]:
            raise ProtocolError(f"experiment result exp_id mismatch: {reported} != {work['exp_id']}")

        if operation == "prepare_experiment":
            exp_dir = str(output.get("exp_dir") or "").strip()
            if not exp_dir:
                raise ProtocolError("prepare_experiment requires output.exp_dir")
            work.update(
                {
                    "exp_dir": exp_dir,
                    "branch": str(output.get("branch") or "").strip() or None,
                    "worktree": str(output.get("worktree") or "").strip() or None,
                    "prepare_notes": output.get("notes"),
                    "step": "prepared",
                }
            )
        elif operation == "baseline":
            endpoint = str(output.get("endpoint") or "").strip()
            concurrencies = output.get("concurrencies")
            if not endpoint:
                raise ProtocolError("baseline requires output.endpoint")
            if not isinstance(concurrencies, list) or not concurrencies:
                raise ProtocolError("baseline requires output.concurrencies (every concurrency probed)")
            datasets = output.get("accuracy_datasets")
            work.update(
                {
                    "endpoint": endpoint,
                    "concurrencies": sorted({int(item) for item in concurrencies}),
                    "accuracy": output.get("accuracy"),
                    "accuracy_datasets": [str(item) for item in datasets] if isinstance(datasets, list) else [],
                    "step": "ready",
                }
            )
        elif operation == "develop_experiment":
            endpoint = str(output.get("endpoint") or "").strip()
            if not endpoint:
                raise ProtocolError("develop_experiment requires output.endpoint")
            extra = output.get("extra_concurrencies")
            work.update(
                {
                    "endpoint": endpoint,
                    "extra_concurrencies": sorted({int(item) for item in extra}) if isinstance(extra, list) else [],
                    "develop_notes": output.get("notes"),
                    "step": "ready",
                }
            )
        elif operation == "wrap_up":
            work.update({"result": output, "wrapped": True, "step": "wrapped"})
        else:
            raise ProtocolError(f"unsupported work operation: {operation}")

        # Explicit citation: retrieval is not usage, so the agent has to say what it used.
        self._collect_citations(work, output)
        return []

    def _complete_baseline(self, state: dict[str, Any], work: dict[str, Any]) -> None:
        if work["status"] == "succeeded":
            view = work.get("final_record") or {}
            summary = summarize_view(view, self._policy(state))
            record = {
                "exp_id": "exp0",
                "exp_dir": work.get("exp_dir"),
                "endpoint": work.get("endpoint"),
                "device_count": (work.get("allocation") or {}).get("card_count"),
                "summary": summary,
                "profiles": work.get("profiles") or {},
                "final_record": view,
                "result_md": (work.get("result") or {}).get("result_md"),
            }
            state["baseline"] = record
            state["main_exp"] = {
                "exp_id": "exp0",
                "exp_dir": work.get("exp_dir"),
                "final_record": view,
                "summary": summary,
                "profiles": work.get("profiles") or {},
            }
            state["exp_counter"] = 1
            if work.get("target_reached"):
                self._stop(state, "target_reached")
            else:
                state["round"] = 1
                state["stage"] = "PULL_CODE" if not state.get("code_repo") else "SE_PLAN"
        elif state["status"] != "STOPPING":
            self._fail(state, f"baseline_failed: {work.get('error') or work['status']}")

    # ------------------------------------------------------------------
    # Module calls and replies
    # ------------------------------------------------------------------

    def _send_module(
        self,
        state: dict[str, Any],
        mailbox: str,
        message_type: str,
        payload: dict[str, Any],
        work: dict[str, Any] | None = None,
        step: str = "",
        *,
        label: str | None = None,
        outer: bool = False,
    ) -> MessageEnvelope:
        """Ask a module to do one step; the reply (an EVENT) continues the flow later.

        `outer` marks an outer-loop call: its reply is still matched, but it never holds back a
        stage change, a stop, or the next experiment.
        """
        seq = int(state.get("module_seq", 0)) + 1
        state["module_seq"] = seq
        token = f"{state['run_id']}:m{seq}"
        request_payload = {**payload, "call_id": token}
        spec = steps.module_spec(message_type)
        if spec is not None:
            violations = steps.check_module_request(spec, request_payload)
            if violations:
                # Again an engine-side problem: report it, but do not hold the call back.
                self._queue_event(
                    state,
                    self._spec_incident(
                        state,
                        spec,
                        violations,
                        direction="request",
                        call_id=token,
                        exp_id=work["exp_id"] if work else None,
                        step=step or None,
                        impact="engine 发给模块的请求不符合步骤定义（engine 侧问题）",
                        next_step="需要人修 steps.py 或 engine 的构造逻辑",
                    ),
                )
        message = MessageEnvelope.command(
            run_id=state["run_id"],
            message_type=message_type,
            payload=request_payload,
            idempotency_key=f"{state['run_id']}:module:{seq}",
            actor=MODULE_ACTOR,
            recipient=mailbox,
        )
        now = self._now()
        state["pending_modules"][token] = {
            "token": token,
            "request": message.to_dict(),
            "exp_id": work["exp_id"] if work else None,
            "step": step,
            "label": label,
            "outer": bool(outer),
            # A call without a deadline can hang the run forever; this one cannot.
            "attempts": 1,
            "sent_at": now,
            "deadline": now + self._module_deadline(mailbox),
        }
        if message_type == "resource.update":
            state["pool_update_in_flight"] = True
        return message

    def _pool_update(
        self, state: dict[str, Any], step: str, machines: Any, ports: Any = None
    ) -> MessageEnvelope:
        payload: dict[str, Any] = {"workdir": state["workdir"], "machines": machines}
        if ports is not None:
            payload["ports"] = ports
        return self._send_module(state, state["roles"]["resource_module"], "resource.update", payload, None, step)

    def _eval_final(self, state: dict[str, Any], work: dict[str, Any]) -> MessageEnvelope | None:
        payload: dict[str, Any] = {
            "workdir": state["workdir"],
            "exp_id": work["exp_id"],
            "endpoint": work["endpoint"],
            "exp_dir": work["exp_dir"],
            "device_count": (work.get("allocation") or {}).get("card_count"),
        }
        if self.eval_dry_run:
            payload["dry_run"] = True
        if work["kind"] == "baseline":
            scenario = state["contract"]["scenario"]
            payload.update(
                {
                    "concurrencies": list(work["concurrencies"]),
                    "isl": scenario["isl"],
                    "osl": scenario["osl"],
                    "apc": scenario["average_prefix_cache"],
                    "dataset": scenario.get("dataset") or None,
                    "accuracy_datasets": work.get("accuracy_datasets") or None,
                }
            )
        else:
            # Same concurrency points and scenario as the baseline record, so both sides measure alike.
            base_work = state["experiments"].get(str(work["baseline_exp_id"])) or {}
            base_points = list(((base_work.get("final_record") or {}).get("concurrencies")) or [])
            payload["sweep_from"] = work["baseline_exp_id"]
            payload["concurrencies"] = sorted(set(base_points) | set(work.get("extra_concurrencies") or []))
        return self._send_module(state, state["roles"]["eval_module"], "eval.final", payload, work, "final")

    def _compare_call(self, state: dict[str, Any], work: dict[str, Any]) -> MessageEnvelope | None:
        baseline_work = state["experiments"].get(str(work.get("baseline_exp_id") or "")) or {}
        baseline_view = baseline_work.get("final_record")
        if not isinstance(baseline_view, dict) or not baseline_view:
            work["final_status"] = "failed"
            work["error"] = f"baseline_record_missing: {work.get('baseline_exp_id')}"
            work["step"] = "winding"
            return None
        payload = {
            "workdir": state["workdir"],
            "exp_id": work["exp_id"],
            "baseline_exp_id": work["baseline_exp_id"],
            "candidate": work["final_record"],
            "baseline": baseline_view,
            "policy": self._policy(state),
        }
        return self._send_module(state, state["roles"]["compare_module"], "compare.run", payload, work, "compare")

    def _prof(self, state: dict[str, Any], work: dict[str, Any], concurrency: int, label: str) -> MessageEnvelope:
        scenario = (work.get("final_record") or {}).get("scenario") or state["contract"]["scenario"]
        payload = {
            "workdir": state["workdir"],
            "endpoint": work["endpoint"],
            "exp_dir": work["exp_dir"],
            "concurrency": int(concurrency),
            "isl": scenario.get("isl"),
            "osl": scenario.get("osl"),
            "apc": scenario.get("apc"),
            "label": label,
        }
        if self.eval_dry_run:
            payload["dry_run"] = True
        return self._send_module(state, state["roles"]["eval_module"], "eval.prof", payload, work, "prof", label=label)

    def _on_module_reply(
        self, state: dict[str, Any], request: MessageEnvelope, reply: MessageEnvelope, tag: dict[str, Any]
    ) -> list[MessageEnvelope]:
        payload = reply.payload if isinstance(reply.payload, dict) else {}
        req_type = request.message_type
        work = state["experiments"].get(str(tag.get("exp_id") or "")) if tag.get("exp_id") else None

        if payload.get("error"):
            return self._on_module_failure(state, req_type, payload, tag, work)

        spec = steps.module_spec(req_type)
        if spec is not None and not payload.get("error"):
            violations = steps.check_module_reply(spec, payload)
            if violations:
                # The answer already arrived, so the flow goes on; a hole must simply never
                # pass for a clean result.
                self._queue_event(
                    state,
                    self._spec_incident(
                        state,
                        spec,
                        violations,
                        direction="output",
                        call_id=str(payload.get("call_id") or tag.get("token") or "") or None,
                        exp_id=work["exp_id"] if work else tag.get("exp_id"),
                        step=tag.get("step"),
                        impact="模块回执与步骤定义不符，缺的部分本轮用不上",
                        next_step="无需操作；要补齐就重跑这一步",
                    ),
                )

        # A module that degraded instead of failing still has to say what it skipped.
        outbound: list[MessageEnvelope] = self._module_warnings(state, req_type, payload, tag, work)

        if req_type.startswith("experience."):
            # Outer loop: the reply never gates the inner loop.
            return outbound + self._on_experience_reply(state, req_type, payload, tag)

        if req_type == "resource.update":
            state["pool_update_in_flight"] = False
            state["resource_pool_ready"] = True
            state["pool"] = {"machines": payload.get("machines"), "capacity": payload.get("capacity")}
            state["queue_kick"] = True
            for item in payload.get("revoked") or []:
                target = state["experiments"].get(str((item or {}).get("exp_id") or ""))
                if target is not None:
                    self._request_abort(state, target, f"cards_revoked: {(item or {}).get('lost_cards')}")
            for item in payload.get("denied_requests") or []:
                target = state["experiments"].get(str((item or {}).get("exp_id") or ""))
                if target is not None and target["status"] not in TERMINAL_STATUSES and not target.get("final_status"):
                    target["final_status"] = "failed"
                    target["error"] = f"resource_denied: {(item or {}).get('reason')}"
            if tag.get("step") == "pool_init" and state["stage"] == "BASELINE":
                self._start_baseline(state)
            return outbound

        if work is None:
            return outbound
        winding = bool(work.get("final_status"))

        if req_type in {"resource.apply", "resource.query"}:
            status = str(payload.get("status") or "")
            if status == "granted":
                work["allocation"] = dict(payload.get("allocation") or {})
                work["status"] = "running"
                work["step"] = "allocated"
            elif status == "queued":
                work["request_id"] = payload.get("request_id") or work.get("request_id")
                work["queue_position"] = payload.get("position")
                work["status"] = "queued"
                work["step"] = "queued"
            else:
                work["final_status"] = "cancelled" if status == "revoked" else "failed"
                work["error"] = f"resource_{status}: {payload.get('reason') or ''}".strip(": ")
                work["step"] = "winding"
        elif req_type == "resource.release":
            allocation = work.get("allocation") or {}
            if allocation:
                allocation["state"] = "released"
            if tag.get("step") == "release":
                self._finish_work(state, work, outbound)
            elif tag.get("step") == "cancel-queue":
                work["request_id"] = None
                self._finish_work(state, work, outbound)
            state["queue_kick"] = True
        elif req_type == "eval.final":
            if winding:
                return outbound
            work["final_record"] = {key: value for key, value in payload.items() if key not in ("operation", "call_id")}
            work["step"] = "final_done"
            if work["kind"] == "baseline":
                work["target_reached"] = bool(summarize_view(work["final_record"], self._policy(state))["target_reached"])
        elif req_type == "compare.run":
            if winding:
                return outbound
            work["compare"] = {key: value for key, value in payload.items() if key != "call_id"}
            work["verdict"] = payload.get("verdict")
            work["decision"] = payload.get("decision")
            work["step"] = "compare_done"
            if work["kind"] == "merge" and work["decision"] == "ADOPT":
                # The merged main is now measured: it becomes the reference for later work.
                state["main_exp"] = {
                    "exp_id": work["exp_id"],
                    "exp_dir": work.get("exp_dir"),
                    "final_record": work.get("final_record"),
                    "summary": payload.get("candidate"),
                    "profiles": work.get("profiles") or {},
                }
        elif req_type == "eval.prof":
            if winding:
                return outbound
            label = str(tag.get("label") or "single")
            work["profiles"][label] = {
                "concurrency": payload.get("concurrency"),
                "prof_dir": payload.get("prof_dir"),
                "hostprof_dir": payload.get("hostprof_dir"),
                "parse_dir": payload.get("parse_dir"),
            }
            work["step"] = "prof_done" if label == "single" else "wrap_up_ready"
        return outbound

    # ------------------------------------------------------------------
    # Outer loop (experience governance): never blocks the inner loop
    # ------------------------------------------------------------------

    def _experience_call(self, state: dict[str, Any], message_type: str, payload: dict[str, Any]) -> MessageEnvelope:
        return self._send_module(
            state,
            state["roles"]["experience_module"],
            message_type,
            payload,
            None,
            "outer",
            outer=True,
        )

    def _collect_citations(self, work: dict[str, Any], output: dict[str, Any]) -> None:
        """Remember which experiences an agent says it actually used (and which pitfalls it hit)."""
        cited = output.get("cited_experiences")
        if isinstance(cited, list):
            known = work.setdefault("cited_experiences", [])
            for item in cited:
                text = str(item).strip()
                if text and text not in known:
                    known.append(text)
            work["citations_declared"] = True
        tags = output.get("failure_tags")
        if isinstance(tags, list):
            known_tags = work.setdefault("failure_tags", [])
            for tag in tags:
                text = str(tag).strip()
                if text and text not in known_tags:
                    known_tags.append(text)

    def _record_role_citation(self, state: dict[str, Any], output: dict[str, Any]) -> list[MessageEnvelope]:
        """SE-level citation (planning / review): no experiment verdict, so it only counts as a citation."""
        cited = output.get("cited_experiences")
        if not isinstance(cited, list):
            return []
        return [
            self._experience_call(
                state,
                "experience.cite",
                {
                    "workdir": state["workdir"],
                    "run_id": state["run_id"],
                    "exp_id": "",
                    "role": state["roles"]["optimizer"],
                    "round": int(state["round"]),
                    "experience_ids": [str(item) for item in cited if str(item).strip()],
                    "declared": True,
                    "decision": None,
                    "failure_tags": [],
                },
            )
        ]

    def _outer_loop_on_finish(self, state: dict[str, Any], work: dict[str, Any]) -> list[MessageEnvelope]:
        """An experiment reached its end: report its citations, then ask for a review package.

        Both calls are outer: their replies never hold back the next experiment, and a human
        review is requested asynchronously — a timeout only keeps the entries project-usable.
        """
        role = state["roles"]["baseline_executor"] if work["kind"] == "baseline" else state["roles"]["experimenter"]
        trigger = {
            "source": "experiment",
            "run_id": state["run_id"],
            "exp_id": work["exp_id"],
            "round": int(work.get("round") or 0),
            "kind": work["kind"],
            "status": work["status"],
        }
        return [
            self._experience_call(
                state,
                "experience.cite",
                {
                    "workdir": state["workdir"],
                    "run_id": state["run_id"],
                    "exp_id": work["exp_id"],
                    "role": role,
                    "round": int(work.get("round") or 0),
                    "kind": work["kind"],
                    "status": work["status"],
                    "experience_ids": work.get("cited_experiences") or [],
                    "declared": bool(work.get("citations_declared")),
                    "decision": work.get("decision"),
                    "failure_tags": work.get("failure_tags") or [],
                },
            ),
            self._experience_call(
                state,
                "experience.preprocess",
                {
                    "workdir": state["workdir"],
                    "scope": "experiment",
                    "contract": state["contract"],
                    "trigger": trigger,
                },
            ),
        ]

    def _module_warnings(
        self,
        state: dict[str, Any],
        req_type: str,
        payload: dict[str, Any],
        tag: dict[str, Any],
        work: dict[str, Any] | None,
    ) -> list[MessageEnvelope]:
        """A module that degraded instead of failing still has to say what it skipped.

        Silence here would be the worst outcome: the flow goes on with a hole in it and the
        user never learns that a number is missing or that a file was skipped.
        """
        source = _module_source(req_type)
        self._clear_failures(state, source)
        exp_id = work["exp_id"] if work else tag.get("exp_id")
        call_id = str(payload.get("call_id") or tag.get("token") or "") or None
        outbound: list[MessageEnvelope] = []

        for item in payload.get("warnings") or []:
            text = str(item).strip()
            if not text:
                continue
            outbound.append(
                self._incident(
                    state,
                    severity=BYPASS,
                    source=source,
                    action="degraded",
                    error=text,
                    error_type="ModuleWarning",
                    impact="该步骤降级完成，结果可能不完整",
                    next_step="无需操作；需要完整结果时重跑这一步",
                    exp_id=exp_id,
                    step=tag.get("step"),
                    message_type=req_type,
                    call_id=call_id,
                )
            )

        if req_type == "eval.final":
            # `eval` reports its own gaps in `warnings`; this only catches a record that came
            # back incomplete without saying so, so a hole never passes for a clean result.
            if payload.get("complete") is False and not payload.get("warnings"):
                outbound.append(
                    self._incident(
                        state,
                        severity=BYPASS,
                        source=source,
                        action="degraded",
                        error="最终测试记录不完整，但模块没有说明缺了什么",
                        error_type="IncompleteRecord",
                        impact="本轮判定可能用不到缺失的部分",
                        next_step="无需操作；要补测就重跑这一步",
                        exp_id=exp_id,
                        step=tag.get("step"),
                        message_type=req_type,
                        call_id=call_id,
                        detail={"problems": payload.get("problems") or []},
                    )
                )
        return outbound

    def _on_module_failure(
        self,
        state: dict[str, Any],
        req_type: str,
        payload: dict[str, Any],
        tag: dict[str, Any],
        work: dict[str, Any] | None,
    ) -> list[MessageEnvelope]:
        """A module understood the call but could not carry it out.

        The module answered instead of dead-lettering, so nothing waits forever: the work
        is failed and wound down (stop the service, give the cards back), exactly like a
        failed subAgent task. One failed experiment never fails the run — SE sees it with
        the round results. A failed baseline does, because there is nothing to build on.

        Whatever the outcome, the user is told: what failed, how bad it is, and whether
        anything has to be done about it.
        """
        reason = f"{req_type}_failed: {payload.get('error') or 'unknown error'}"
        source = _module_source(req_type)
        error_type = str(payload.get("error_type") or "")
        call_id = str(payload.get("call_id") or tag.get("token") or "") or None
        attempt = tag.get("attempts")
        limit = self._module_attempt_limit(state["roles"].get(_module_role(req_type), ""))

        if req_type.startswith("experience.") or tag.get("outer"):
            # Outer loop: governance must never hold the inner loop back, but it is still news.
            streak = self._note_failure(state, source)
            return [
                self._incident(
                    state,
                    severity=escalate(BYPASS, streak, self.escalation_threshold),
                    source=source,
                    action="ignored",
                    error=reason,
                    error_type=error_type,
                    impact="经验治理这一步没做成；内环实验不受影响",
                    next_step="无需操作；连续失败时再处理",
                    step=tag.get("step"),
                    message_type=req_type,
                    call_id=call_id,
                    attempt=attempt,
                    max_attempts=limit,
                    detail={"consecutive_failures": streak},
                )
            ]

        if work is None:
            if req_type == "resource.update" and state["status"] == "ACTIVE":
                # No card pool means no experiment can start at all.
                self._fail(state, reason)
                return [
                    self._incident(
                        state,
                        severity=FATAL,
                        source=source,
                        action="run_failed",
                        error=reason,
                        error_type=error_type,
                        impact="没有可用的卡池，任何实验都无法开始",
                        next_step="需人工介入：确认机器、卡与端口后重发 resource.changed",
                        step=tag.get("step"),
                        message_type=req_type,
                        call_id=call_id,
                        attempt=attempt,
                        max_attempts=limit,
                    )
                ]
            return [
                self._incident(
                    state,
                    severity=BYPASS,
                    source=source,
                    action="ignored",
                    error=reason,
                    error_type=error_type,
                    impact="这个调用已经没有等待方，流程继续",
                    next_step="无需操作",
                    step=tag.get("step"),
                    message_type=req_type,
                    call_id=call_id,
                    attempt=attempt,
                    max_attempts=limit,
                )
            ]

        if work["status"] in TERMINAL_STATUSES or work.get("final_status"):
            return [
                self._incident(
                    state,
                    severity=BYPASS,
                    source=source,
                    action="ignored",
                    error=reason,
                    error_type=error_type,
                    impact=f"{work['exp_id']} 已经结束，这个迟到的失败不再影响它",
                    next_step="无需操作",
                    exp_id=work["exp_id"],
                    step=tag.get("step"),
                    message_type=req_type,
                    call_id=call_id,
                    attempt=attempt,
                    max_attempts=limit,
                )
            ]

        work["final_status"] = "failed"
        work["error"] = reason
        work["step"] = "winding"
        if work["kind"] == "baseline":
            # There is nothing to build on, so this stops the whole run.
            return [
                self._incident(
                    state,
                    severity=FATAL,
                    source=source,
                    action="run_failed",
                    error=reason,
                    error_type=error_type,
                    impact="基线没建立起来，后续实验无从对比",
                    next_step="需人工介入：排查测试环境后重新开始",
                    exp_id=work["exp_id"],
                    step=tag.get("step"),
                    message_type=req_type,
                    call_id=call_id,
                    attempt=attempt,
                    max_attempts=limit,
                )
            ]
        streak = self._note_failure(state, source)
        return [
            self._incident(
                state,
                severity=escalate(BYPASS, streak, self.escalation_threshold),
                source=source,
                action="work_failed",
                error=reason,
                error_type=error_type,
                impact=f"{work['exp_id']} 本轮没有结果；其余实验继续",
                next_step="无需操作；SE 复盘时会看到这次失败",
                exp_id=work["exp_id"],
                step=tag.get("step"),
                message_type=req_type,
                call_id=call_id,
                attempt=attempt,
                max_attempts=limit,
                detail={"consecutive_failures": streak},
            )
        ]

    def _on_experience_reply(
        self, state: dict[str, Any], req_type: str, payload: dict[str, Any], tag: dict[str, Any]
    ) -> list[MessageEnvelope]:
        if req_type != "experience.preprocess":
            return []  # cite / review / timeout acknowledgements need no follow-up
        entry_ids = [str(item) for item in (payload.get("entry_ids") or []) if str(item).strip()]
        if not entry_ids:
            return []  # nothing unreviewed: no review request

        review = self._open_review(state)
        if review is None:
            window = self._review_window(state)
            review = {
                "review_id": str(payload.get("review_id") or new_id("review")),
                "status": "open",
                "requested_at": utc_now(),
                "deadline": self._now() + window,
                "window_seconds": window,
                "exp_ids": [],
            }
            state.setdefault("experience_reviews", {})[review["review_id"]] = review
            event_type = "experience.review.requested"
        else:
            event_type = "experience.review.updated"
        for experience_id in entry_ids:
            if experience_id not in review["exp_ids"]:
                review["exp_ids"].append(experience_id)
        review["updated_at"] = utc_now()
        review["package"] = {
            "detail_path": payload.get("detail_path"),
            "summary": payload.get("summary"),
            "trigger": payload.get("trigger"),
        }
        return [
            self._event(
                state,
                event_type,
                {
                    "review_id": review["review_id"],
                    "exp_ids": review["exp_ids"],
                    "window_seconds": review["window_seconds"],
                    "deadline_at": _iso(review["deadline"]),
                    "summary": payload.get("summary"),
                    "retire_suggestions": payload.get("retire_suggestions"),
                    "duplicates": payload.get("duplicates"),
                    "conflicts": payload.get("conflicts"),
                    "metrics": payload.get("metrics"),
                    "library": payload.get("library"),
                    "detail_path": payload.get("detail_path"),
                    "trigger": payload.get("trigger"),
                    "how_to_decide": {
                        "to": state["roles"]["coordinator"],
                        "command": "experience.review",
                        "payload": {
                            "review_id": review["review_id"],
                            "decision": "accept | reject | retire | edit",
                            "experience_ids": review["exp_ids"],
                            "patch": "only for edit: the fields to change",
                        },
                    },
                    "note": (
                        "A timeout keeps the entries usable inside the project and never promotes them "
                        "to the shared library."
                    ),
                },
            )
        ]

    def _expire_reviews(self, state: dict[str, Any], outbound: list[MessageEnvelope]) -> None:
        for review in list(state.get("experience_reviews", {}).values()):
            if review.get("status") != "open":
                continue
            if self._now() < float(review.get("deadline") or 0.0):
                continue
            review["status"] = "timed_out"
            review["timed_out_at"] = utc_now()
            outbound.append(
                self._experience_call(
                    state,
                    "experience.review.timeout",
                    {
                        "workdir": state["workdir"],
                        "review_id": review["review_id"],
                        "experience_ids": list(review.get("exp_ids") or []),
                        "auto_project_accept": self._auto_project_accept(state),
                    },
                )
            )
            outbound.append(
                self._event(
                    state,
                    "experience.review.timed_out",
                    {
                        "review_id": review["review_id"],
                        "exp_ids": review.get("exp_ids") or [],
                        "auto_project_accept": self._auto_project_accept(state),
                        "note": "usable inside the project; never promoted to the shared library",
                    },
                )
            )

    def _open_review(self, state: dict[str, Any]) -> dict[str, Any] | None:
        for review in state.get("experience_reviews", {}).values():
            if review.get("status") == "open":
                return review
        return None

    def _review_config(self, state: dict[str, Any]) -> dict[str, Any]:
        return ((state.get("contract") or {}).get("review") or {}) if isinstance(state.get("contract"), dict) else {}

    def _review_window(self, state: dict[str, Any]) -> float:
        try:
            return float(self._review_config(state).get("window_seconds", 1800))
        except (TypeError, ValueError):
            return 1800.0

    def _auto_project_accept(self, state: dict[str, Any]) -> bool:
        return bool(self._review_config(state).get("auto_project_accept", True))

    def _inner_pending(self, state: dict[str, Any]) -> bool:
        """Is an inner-loop module call still waiting? Outer-loop calls do not count."""
        return any(not item.get("outer") for item in state["pending_modules"].values())

    def _citation_report(self, state: dict[str, Any]) -> dict[str, Any]:
        """For the SE review: which experiments never declared the experiences they used."""
        undeclared = [
            work["exp_id"]
            for work in state["experiments"].values()
            if work["status"] in TERMINAL_STATUSES and not work.get("citations_declared")
        ]
        return {
            "declared": sum(
                1 for work in state["experiments"].values() if work["status"] in TERMINAL_STATUSES and work.get("citations_declared")
            ),
            "undeclared": len(undeclared),
            "undeclared_exp_ids": undeclared,
        }

    def _event(self, state: dict[str, Any], message_type: str, payload: dict[str, Any]) -> MessageEnvelope:
        """A notification for the coordinator that expects no completion."""
        return MessageEnvelope(
            kind=MessageKind.EVENT,
            message_type=message_type,
            run_id=state["run_id"],
            actor=MODULE_ACTOR,
            recipient=state["roles"]["coordinator"],
            payload=payload,
        )

    # ------------------------------------------------------------------
    # subAgent tasks for work items
    # ------------------------------------------------------------------

    def _allocation_view(self, work: dict[str, Any]) -> dict[str, Any] | None:
        allocation = work.get("allocation") or {}
        if not allocation:
            return None
        return {
            "alloc_id": allocation.get("alloc_id"),
            "cards": allocation.get("cards"),
            "ports": allocation.get("ports"),
            "contiguous": allocation.get("contiguous"),
            "split": allocation.get("split"),
            "card_count": allocation.get("card_count"),
        }

    def _issue_work_task(self, state: dict[str, Any], work: dict[str, Any], operation: str) -> MessageEnvelope:
        roles = state["roles"]
        is_baseline = work["kind"] == "baseline"
        role = roles["baseline_executor"] if is_baseline else roles["experimenter"]
        inputs: dict[str, Any] = {"workdir": state["workdir"], "exp_id": work["exp_id"], "kind": work["kind"]}
        task_id = f"{state['run_id']}-{work['exp_id']}-{operation}"

        if operation == "prepare_experiment":
            objective = (
                "按实验目录规范准备好实验目录与分支：先建目录（先 mkdir -p log），"
                "完整拷贝基线实验的 cmd/ 再改（基线无参考则不拷），在代码仓里拉独立分支（基线不拉分支）"
            )
            inputs.update(
                {
                    "title": work["title"],
                    "card": work.get("card"),
                    "baseline": self._baseline_info(state, work["baseline_exp_id"]) if work["baseline_exp_id"] else None,
                    "code_repo": None if is_baseline else state.get("code_repo"),
                    "suggested_exp_dir": work["suggested_exp_dir"],
                    "allocation": self._allocation_view(work),
                    "keep_agent_alive": True,
                }
            )
            output_type = "experiment.prepared"
        elif operation == "baseline":
            objective = (
                "基线探并发：按契约在 cmd/ 下写基线启动脚本并启动被测服务，从 1 → 4 → 8 往上探到首次超约束，"
                "按契约可选测精度；把已测的全部并发点和 endpoint 回报（最终测试由 workflow 安排）"
            )
            inputs.update(
                {
                    "contract": state["contract"],
                    "exp_dir": work.get("exp_dir"),
                    "allocation": self._allocation_view(work),
                    "eval_mailbox": roles["eval_module"],
                    "experience_mailbox": roles["experience_module"],
                    "keep_agent_alive": True,
                }
            )
            output_type = "baseline.ready"
        elif operation == "develop_experiment":
            objective = f"按实验卡开发「{work['title']}」：在自己的分支上改代码，用分到的卡和端口起服务，调试到可交付后回报就绪"
            inputs.update(
                {
                    "contract": state["contract"],
                    "round": int(state["round"]),
                    "title": work["title"],
                    "card": work.get("card"),
                    "baseline": self._baseline_info(state, work["baseline_exp_id"]),
                    "code_repo": state.get("code_repo"),
                    "exp_dir": work.get("exp_dir"),
                    "branch": work.get("branch"),
                    "worktree": work.get("worktree"),
                    "allocation": self._allocation_view(work),
                    "eval_mailbox": roles["eval_module"],
                    "experience_mailbox": roles["experience_module"],
                    "keep_agent_alive": True,
                }
            )
            output_type = "experiment.ready"
        elif operation == "wrap_up":
            aborted = work.get("final_status") == "cancelled"
            objective = (
                "实验收尾：把给到的最终测试与比较结果原样写进 RESULT.md（不下结论、不改数字），"
                "提交调优与执行经验，停掉被测服务" + ("；本实验已被中止，写明中止原因与进度" if aborted else "")
            )
            inputs.update(
                {
                    "title": work["title"],
                    "exp_dir": work.get("exp_dir"),
                    "endpoint": work.get("endpoint"),
                    "branch": work.get("branch"),
                    "worktree": work.get("worktree"),
                    "allocation": self._allocation_view(work),
                    "final_record": work.get("final_record"),
                    "compare": work.get("compare"),
                    "profiles": work.get("profiles") or {},
                    "aborted": aborted,
                    "abort_reason": work.get("abort_reason"),
                    "error": work.get("error"),
                    "experience_mailbox": roles["experience_module"],
                    "keep_agent_alive": False,
                }
            )
            output_type = "experiment.wrapped"
        else:
            raise ProtocolError(f"unsupported work operation: {operation}")

        inputs["citation"] = _CITATION_HINT
        action = self._issue(
            state,
            "subagent.task",
            {
                "role": role,
                "operation": operation,
                "objective": objective,
                "inputs": inputs,
                "output_type": output_type,
            },
            task_id=task_id,
            session_id=work["session_id"],
        )
        work["task_id"] = action.task_id
        return action

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _policy(self, state: dict[str, Any]) -> dict[str, Any]:
        return policy_from_contract(state["contract"])

    def _poll_due(self, work: dict[str, Any]) -> bool:
        return self._now() - float(work.get("last_poll") or 0.0) >= self.poll_interval

    def _live_works(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        return [work for work in state["experiments"].values() if work["status"] not in TERMINAL_STATUSES]

    def _batch_works(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        batch = state["current_batch"] or {"exp_ids": []}
        return [state["experiments"][exp_id] for exp_id in batch["exp_ids"]]

    def _work_by_task(self, state: dict[str, Any], task_id: str | None) -> dict[str, Any] | None:
        if not task_id:
            return None
        for work in state["experiments"].values():
            if work.get("task_id") == task_id:
                return work
        return None

    def _target_reached_by(self, state: dict[str, Any]) -> str | None:
        """The first adopted experiment whose worst run already meets the target per-card QPS."""
        target = float(state["contract"]["target"]["qps_per_card"])
        for work in state["experiments"].values():
            compare = work.get("compare")
            if not isinstance(compare, dict) or compare.get("decision") != "ADOPT":
                continue
            worst = (compare.get("candidate") or {}).get("min")
            if isinstance(worst, (int, float)) and not isinstance(worst, bool) and float(worst) >= target:
                return str(work["exp_id"])
        return None

    def _baseline_info(self, state: dict[str, Any], exp_id: str) -> dict[str, Any]:
        work = state["experiments"].get(exp_id) or {}
        return {
            "exp_id": exp_id,
            "exp_dir": work.get("exp_dir"),
            "endpoint": work.get("endpoint"),
            "device_count": (work.get("allocation") or {}).get("card_count"),
            "final_record": work.get("final_record"),
            "profiles": work.get("profiles"),
            "status": work.get("status"),
        }

    def _experiment_report(self, state: dict[str, Any], exp_id: str) -> dict[str, Any]:
        work = dict(state["experiments"][exp_id])
        for internal in ("task_id", "session_id", "last_poll", "release_sent", "poll_count"):
            work.pop(internal, None)
        return work

    def _history(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "exp_id": item["exp_id"],
                "round": item["round"],
                "kind": item["kind"],
                "title": item["title"],
                "cards": item["cards"],
                "baseline_exp_id": item["baseline_exp_id"],
                "status": item["status"],
                "verdict": item.get("verdict"),
                "decision": item.get("decision"),
            }
            for item in state["experiments"].values()
        ]

    def _experiments_per_round(self, state: dict[str, Any]) -> int:
        return int(state["contract"]["execution"]["experiments_per_round"])

    def _se_session(self, state: dict[str, Any]) -> str:
        # One SE instance for the whole inner loop: planning and every round review reuse it.
        return f"{state['run_id']}-{state['roles']['optimizer'].lower()}"

    def _default_baseline(self, state: dict[str, Any]) -> str:
        return str((state.get("main_exp") or {}).get("exp_id") or (state.get("baseline") or {}).get("exp_id") or "")

    def _known_exp_ids(self, state: dict[str, Any]) -> list[str]:
        return list(state["experiments"].keys())

    def _output(self, completion: MessageEnvelope, operation: str) -> dict[str, Any]:
        output = completion.payload.get("output")
        if not isinstance(output, dict):
            raise ProtocolError(f"{operation} requires payload.output object")
        return output

    def _issue(
        self,
        state: dict[str, Any],
        message_type: str,
        payload: dict[str, Any],
        *,
        task_id: str,
        session_id: str | None = None,
    ) -> MessageEnvelope:
        spec = steps.spec_for_action(message_type, str(payload.get("operation") or ""))
        deadline_at: str | None = None
        if spec is not None:
            # The agent gets the definition of its own step together with the task.
            payload = {**payload, "io_spec": steps.io_spec(spec)}
            if spec.kind == steps.AGENT_TASK:
                violations = steps.check_agent_inputs(spec, payload)
            else:
                violations = steps.check_fields(spec.inputs, payload)
            if violations:
                # The engine built this payload, so a violation here is an engine bug: say so
                # loudly, but still hand the task over instead of stalling the run.
                self._queue_event(
                    state,
                    self._spec_incident(
                        state,
                        spec,
                        violations,
                        direction="request",
                        task_id=task_id,
                        impact="engine 下发的任务本身不符合步骤定义（engine 侧问题）",
                        next_step="需要人修 steps.py 或 engine 的构造逻辑",
                    ),
                )
            if spec.deadline_seconds:
                deadline_at = _iso(self._now() + float(spec.deadline_seconds))
        state["state_version"] = int(state["state_version"]) + 1
        state["task_seq"] = int(state.get("task_seq", 0)) + 1
        action = MessageEnvelope.action(
            run_id=state["run_id"],
            message_type=message_type,
            payload=payload,
            state_version=state["state_version"],
            actor=MODULE_ACTOR,
            recipient=state["roles"]["coordinator"],
            task_id=task_id,
            session_id=session_id,
            deadline_at=deadline_at,
        )
        state["pending_actions"][action.task_id] = action.to_dict()
        if spec is not None:
            self._register_pending_spec(state, action.task_id or "", spec)
        return action

    def _control(self, state: dict[str, Any], message_type: str, payload: dict[str, Any], task_id: str | None = None) -> MessageEnvelope:
        return MessageEnvelope.action(
            run_id=state["run_id"],
            message_type=message_type,
            payload=payload,
            state_version=state["state_version"],
            actor=MODULE_ACTOR,
            recipient=state["roles"]["coordinator"],
            task_id=task_id,
        )

    def _cancel(self, state: dict[str, Any], original: MessageEnvelope, reason: str) -> MessageEnvelope:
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

    def _fail(self, state: dict[str, Any], reason: str) -> None:
        state["stage"] = "FAILED"
        state["status"] = "FAILED"
        state["stop_reason"] = reason

    def _run_dir(self, run_id: str) -> Path:
        return self.runs_root / run_id

    def _state_path(self, run_id: str) -> Path:
        return self._run_dir(run_id) / "state.json"

    def _load_unlocked(self, run_id: str) -> dict[str, Any]:
        return json.loads(self._state_path(run_id).read_text(encoding="utf-8"))

    def _save(self, state: dict[str, Any]) -> None:
        text = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
        atomic_write(self._state_path(state["run_id"]), text)


def _slug(title: str) -> str:
    slug = _SLUG_UNSAFE.sub("-", title).strip("-").lower()[:40]
    return slug or "exp"


_MODULE_ROLE_KEYS = {
    "eval": "eval_module",
    "resource": "resource_module",
    "compare": "compare_module",
    "experience": "experience_module",
}


def _module_source(message_type: str) -> str:
    """`eval.final` -> `eval`: which module a message type belongs to."""
    return str(message_type or "").split(".", 1)[0] or "module"


def _module_role(message_type: str) -> str:
    """The key in `state["roles"]` that holds the mailbox of this module."""
    return _MODULE_ROLE_KEYS.get(_module_source(message_type), "")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()


def _from_dicts(items: list[dict[str, Any]]) -> list[MessageEnvelope]:
    return [MessageEnvelope.from_dict(item) for item in items]
