"""文件职责：workflow 引擎的壳，负责接收消息、认领在途等待、分派给状态机、推进流程，并把状态原子落盘、把出口消息交出去。

workflow 引擎的外壳：收到一条消息 → 找到在等它的那一个 → 交给它 → 落盘 → 把要发的交出去。

职责范围（只管"消息怎么进出、状态怎么落盘"）：
- 管：run 的建立与状态文件（`<runs_root>/<run_id>/state.json`）；进来的消息按 task_id / call_id
  认领与幂等重放；所有出口消息都从这里按定义发出（`Ctx.send`）；到了期限没人回音的重发与判
  失败（模块调用的期限从"轮到它"算起：一个邮箱一次只处理一条消息，前面的处理完了它才开跑）；
  "一步失败了算谁失败"的唯一一处判定；每条消息处理完之后推进一次。
- 不管：有哪些状态、每一步发什么、回执来了去哪（phases.py / experiment.py / machine.py）；
  等待怎么登记与取消（waits.py）；回执合不合规（spec_check.py / steps.py）；事故怎么记
  （reporting.py）；命令做什么（commands.py）；外环（outer_loop.py）；任何具体工作——测试与
  采 prof 归 eval，判定归 compare，卡与端口归 resource，经验归 experience，对齐契约、准备
  环境、拉代码、分析与出卡、开发调试、写 RESULT.md、合入 main、复盘归 subAgent。不读别的
  模块的文件：模块的数据只从 msg 回执里拿。

一次 handle（加载 → 处理 → 推进 → 保存 → 发出）是一个整体：中途报错就不保存，这次发出的
消息也一并作废，这条消息由 handler 进死信或重试。

启动（串行）：工作目录由 `start --workdir` 给出（CLI 必填），run 从 ALIGN_CONTRACT 开始，状态
全部写在 `<workdir>/.rsi/` 下；SELECT_WORKDIR 只保留给拿不到工作目录的调用方。
ALIGN_CONTRACT（SE 与人对齐，workflow 保存 contract.yaml）→ EVAL_INIT（subAgent 把测压环境存给
eval）→ BASELINE（exp0：workflow 建资源池、申请卡；subAgent 起服务探并发；eval.final 存最终
测试记录；未达标则采两份 prof；subAgent 收尾；还卡）。

内环（并行；规划与复盘用同一个 SE 实例）：PULL_CODE（仅首轮）→ SE_PLAN（出本轮实验卡）→
EXPERIMENTS（每张卡一个实验，各自申请卡、准备、开发、最终测试、判定、采 prof、收尾、还卡）→
SE_REVIEW（合入 main、处理冲突、给下一轮卡或宣告达标）。

调模块 = 给模块邮箱发一条 COMMAND，立即返回；回执（EVENT）到了再续下一步，等待期间不阻塞。
回执按定义核对，它的类型写在定义的 `reply_type` 里（不从请求的名字推）；回执必须有人接——挂在
状态上的由状态接，不挂的由 `on_reply` 接，只有外环里"只是告知对方"的调用可以谁都不接。
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ..filelock import FileLock
from ..incident import BYPASS, DEFAULT_ESCALATION_THRESHOLD, escalate
from ..messages import MessageEnvelope, MessageKind, MessageStatus, ProtocolError, new_id, utc_now
from . import commands, evidence, experiment, outer_loop, phases, reporting, spec_check, steps, waits
from .common import atomic_write
from .contract import load_contract
from .experiment import TERMINAL_STATUSES, ExperimentMachine

# 采 prof 的两个步骤：它们的失败只影响诊断材料，不参与"实验成没成"的判定。
PROF_STEPS = ("prof_single", "prof_multi")
from .judge import policy_from_contract
from .machine import (
    MODULE_ACTOR,
    Cancelled,
    ExperimentFinished,
    Failed,
    Machine,
    Reply,
    TimedOut,
    check_or_raise,
)
from .machine import running as machine_running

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
# An agent task that never answers must not hang the run forever either. These are the
# fallbacks; each step's own deadline comes from its definition file.
DEFAULT_AGENT_TIMEOUT_SECONDS = 3600.0
DEFAULT_AGENT_MAX_ATTEMPTS = 3

# run 自己的、不挂在阶段上的调用：回执（与失败）由哪个函数接。键在发出时写进等待里。
RUN_CALLS: dict[str, Callable[[Any, dict[str, Any], Any], None]] = {
    "pool_updated": phases.pool_updated,
    "review_package": outer_loop.review_package,
}


def workspace_roots(workdir: str | Path) -> tuple[Path, Path]:
    """给出一个工作区的 (runs_root, mailbox_root)：run 的全部状态都写在这两个目录下。

    `(runs_root, mailbox_root)` of one workspace: all of a run's state lives under it.
    """
    base = Path(workdir).resolve() / WORKSPACE_STATE_DIRNAME
    return base / "flow_runs", base / "mailbox"


def scan_workspace(workdir: str | Path, *, limit: int = 50) -> dict[str, Any]:
    """只看工作目录本身（绝不越出目录）扫一遍现有文件与已有的 contract.yaml，供 `start --workdir` 直接判断新建还是沿用。做法：列出目录里的名字（截断到 limit）并跳过 run 自己的状态目录，有 contract.yaml 就尝试解析，解析失败把错误记进 contract_error、契约留空。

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


# ----------------------------------------------------------------------
# 状态机能用的全部出口
# ----------------------------------------------------------------------


class Ctx:
    """一次处理里，状态机和各模块能用的全部出口。状态类只认这个接口，不碰 engine 的私有方法。"""

    def __init__(self, engine: "FlowEngine", state: dict[str, Any]) -> None:
        """记下引擎与这次处理的状态，并准备这次处理要发出的消息列表。"""
        self.engine = engine
        self.state = state
        # 这次处理要发出去的消息，按发出的先后。
        self.outbound: list[MessageEnvelope] = []
        self._machine: Machine | None = None

    @property
    def runs_root(self) -> Path:
        """run 状态文件所在的根目录。"""
        return self.engine.runs_root

    @property
    def eval_dry_run(self) -> bool:
        """是否处于演练模式：eval 调用带 dry_run，不真跑压测。"""
        return self.engine.eval_dry_run

    def now(self) -> float:
        """当前时间（秒）；引擎的时钟可注入，便于确定性地驱动排队与超时。"""
        return self.engine._now()

    def policy(self) -> dict[str, Any]:
        """从当前契约里取出判定策略。"""
        return policy_from_contract(self.state["contract"])

    def poll_due(self, exp: dict[str, Any]) -> bool:
        """排队的实验到没到下一次查询的时候。"""
        return self.now() - float(exp.get("last_poll") or 0.0) >= self.engine.poll_interval

    def running(self, machine: Machine) -> Any:
        """标记"现在处在哪台状态机的哪个状态里"：期间发出的消息就算它发的、由它等回执。"""
        return machine_running(self, machine)

    def send(
        self,
        name: str,
        fields: Mapping[str, Any],
        *,
        owner: str | None = None,
        standalone: bool = False,
        gating: bool = True,
        on_reply: str | None = None,
        wait_label: str | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
        role_key: str | None = None,
        objective: str | None = None,
        where: str | None = None,
    ) -> MessageEnvelope:
        """发出一条消息——workflow 的唯一出口。先按定义文件严格构造，再登记谁在等它的回执。做法：先用 `steps.build_request` 校验消息体，再按模块调用 / agent 任务 / 问人 / 事件 / 控制五类分别构造信封、算期限并登记等待，最后收进 `outbound`。

        `name` 是定义文件名（`schemas/messages/<name>.json`），`fields` 是消息体：它的每个字段都
        必须在定义里（不多、不少、类型对），否则什么都不发。消息体必须是位置参数——"怎么发"
        （下面这些关键字参数）和"发什么"在结构上就分开了，不可能因为同名字段被悄悄吞掉。

        在状态的 `enter` 里发出时，等回执的就是这个状态（离开状态时一并取消）；
        `standalone=True` 表示不挂在状态上。`owner` / `on_reply` 只给不挂在状态上的 run 级
        调用用（见 `outer_loop._call`、`phases.update_pool`）；`task_id` / `session_id` /
        `role_key` / `objective` 只给 agent 任务用。
        """
        spec = steps.definition(name)
        state = self.state
        machine = self._machine
        waits_reply = spec.kind in (
            steps.AGENT_TASK,
            steps.HUMAN_INPUT,
            steps.MODULE_CALL,
            steps.OUTER_CALL,
        )
        if machine is not None:
            if owner is not None and owner != machine.owner:
                raise ProtocolError(f"{name}：状态「{machine.owner}/{machine.current}」不能替 {owner!r} 发消息")
            owner = machine.owner
            step: str | None = machine.current
        else:
            if owner is None and waits_reply:
                raise ProtocolError(f"{name}：不在任何状态里发出，必须指明谁在等它的回执")
            step = state.get("stage")
        payload = steps.build_request(spec, fields, where=where or "请求")
        wait: dict[str, Any] | None = None
        # 每种等待都一样的部分；随消息种类不同的几项在各个分支里给。
        common: dict[str, Any] = {
            "message": name,
            "message_type": spec.message_type,
            "owner": owner,
            "step": step,
            "label": wait_label,
            "bound": machine is not None and not standalone,
        }
        # 回执得有谁接：挂在阶段上的由阶段接，不挂的由 on_reply 接。只有外环的调用可以谁都不接
        # （只是告知对方，失败也只记一笔）；别的 run 级调用不指明就会把回执投错人，发出前就拒绝。
        if owner == waits.RUN and not common["bound"] and not on_reply and spec.kind != steps.OUTER_CALL:
            raise ProtocolError(f"{name}：不挂在阶段上的 run 级调用必须指明 on_reply")
        now = self.now()
        run_id = state["run_id"]

        if spec.kind in (steps.MODULE_CALL, steps.OUTER_CALL):
            seq = int(state.get("module_seq", 0)) + 1
            state["module_seq"] = seq
            call_id = f"{run_id}:m{seq}"
            mailbox = state["roles"][spec.to]
            timeout = self.engine._module_deadline(mailbox)
            payload["call_id"] = call_id
            envelope = MessageEnvelope.command(
                run_id=run_id,
                message_type=spec.message_type,
                payload=payload,
                idempotency_key=f"{run_id}:module:{seq}",
                actor=MODULE_ACTOR,
                recipient=mailbox,
            )
            wait = waits.new_wait(
                wait_id=call_id,
                kind=waits.MODULE,
                sent=envelope.to_dict(),
                now=now,
                timeout=timeout,
                max_attempts=self.engine._module_attempt_limit(mailbox),
                on_reply=on_reply,
                gating=bool(gating) and spec.kind != steps.OUTER_CALL,
                outer=spec.kind == steps.OUTER_CALL,
                # 发出那一刻的定义：回执按它校验，之后改了定义文件也不影响在途的调用。
                spec=spec.to_dict(),
                **common,
            )
            # 一个邮箱一次只处理一条消息：它的期限从"轮到它"算起，不是从发出时算起，否则排在
            # 后面的调用还没开始就会被判超时（eval 一次测一个，几个实验同时来就会排队）。
            # 并行邮箱（一条消息一个进程，到了就开始）没有"轮到它"一说，期限就从发出算。
            if not self.engine._module_parallel(mailbox):
                send_seq = int(state.get("send_seq", 0)) + 1
                state["send_seq"] = send_seq
                wait["recipient"] = mailbox
                wait["send_seq"] = send_seq
                wait["deadline"] = now + timeout * (waits.queued_ahead(state, wait) + 1)
        elif spec.kind == steps.AGENT_TASK:
            if not task_id:
                raise ProtocolError(f"{name}：agent 任务必须给 task_id")
            io = steps.io_spec(spec)  # agent 拿到的是它这一步的定义
            payload = {
                "role": state["roles"][role_key or spec.role_key],
                "operation": spec.operation,
                "objective": objective or spec.objective,
                "inputs": payload,
                "output_type": spec.output_type,
                "io_spec": io,
            }
            state_version = int(state["state_version"]) + 1
            state["state_version"] = state_version
            state["task_seq"] = int(state.get("task_seq", 0)) + 1
            timeout = float(spec.deadline_seconds or DEFAULT_AGENT_TIMEOUT_SECONDS)
            envelope = MessageEnvelope.action(
                run_id=run_id,
                message_type=spec.message_type,
                payload=payload,
                state_version=state_version,
                actor=MODULE_ACTOR,
                recipient=state["roles"][spec.to],
                task_id=task_id,
                session_id=session_id,
                deadline_at=_iso(now + timeout),
            )
            wait = waits.new_wait(
                wait_id=task_id,
                kind=waits.AGENT,
                sent=envelope.to_dict(),
                now=now,
                timeout=timeout,
                max_attempts=int(spec.max_attempts or DEFAULT_AGENT_MAX_ATTEMPTS),
                state_version=state_version,
                spec=spec.to_dict(),
                io_spec=io,
                interruptible=bool(spec.interruptible),
                resend_on_timeout=bool(spec.resend_on_timeout),
                gating=bool(gating),
                **common,
            )
        elif spec.kind == steps.HUMAN_INPUT:
            if not task_id:
                raise ProtocolError(f"{name}：问人的消息必须给 task_id")
            io = steps.io_spec(spec)
            payload["io_spec"] = io
            state_version = int(state["state_version"]) + 1
            state["state_version"] = state_version
            state["task_seq"] = int(state.get("task_seq", 0)) + 1
            envelope = MessageEnvelope.action(
                run_id=run_id,
                message_type=spec.message_type,
                payload=payload,
                state_version=state_version,
                actor=MODULE_ACTOR,
                recipient=state["roles"][spec.to],
                task_id=task_id,
                session_id=session_id,
            )
            wait = waits.new_wait(
                wait_id=task_id,
                kind=waits.HUMAN,
                sent=envelope.to_dict(),
                now=now,
                timeout=0.0,  # 问人的事不设期限
                max_attempts=1,
                state_version=state_version,
                spec=spec.to_dict(),
                io_spec=io,
                gating=bool(gating),
                **common,
            )
        elif spec.kind == steps.EVENT:
            envelope = MessageEnvelope(
                kind=MessageKind.EVENT,
                message_type=spec.message_type,
                run_id=run_id,
                actor=MODULE_ACTOR,
                recipient=state["roles"][spec.to],
                payload=payload,
            )
        elif spec.kind == steps.CONTROL:
            envelope = MessageEnvelope.action(
                run_id=run_id,
                message_type=spec.message_type,
                payload=payload,
                state_version=int(state["state_version"]),
                actor=MODULE_ACTOR,
                recipient=state["roles"][spec.to],
                task_id=task_id,
            )
        else:
            raise ProtocolError(f"workflow 不发送这种消息：{spec.kind}（{name}）")

        self.outbound.append(envelope)
        if wait is not None:
            waits.add(state, wait)
        return envelope

    def end_run(self, status: str, reason: str) -> None:
        """run 要结束了（STOPPED / FAILED）：先收场，收完了才落终点。

        给不在阶段回执处理里的调用方用（命令、不挂在阶段上的调用）；阶段自己的处理函数
        直接返回 STOPPING（`Phase.end`）。
        """
        phases.begin_end(self, status, reason)

    def experiment_finished(self, exp: dict[str, Any]) -> None:
        """一个实验走到了头：外环登记它的经验引用（不阻塞）；run 还在走，就告诉它当前的阶段。"""
        outer_loop.experiment_finished(self, exp)
        if self.state["status"] == phases.ACTIVE:
            phases.RunMachine(self.state).deliver(self, ExperimentFinished(exp["exp_id"]))


# ----------------------------------------------------------------------
# 引擎
# ----------------------------------------------------------------------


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
        parallel_modules: set[str] | None = None,
        escalation_threshold: int = DEFAULT_ESCALATION_THRESHOLD,
        step_spec_mode: str = steps.ENFORCE,
    ) -> None:
        """按注入的时钟与各邮箱的期限、重试上限、是否并行等配置装配引擎，并对两张状态机做启动期图自检。做法：逐个保存构造参数，`step_spec_mode` 不在已知模式里就退回 enforce，最后 `check_or_raise` 确认 RunMachine 与 ExperimentMachine 的图没有洞。"""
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
        # Mailboxes whose messages are handled in parallel (handlers.json `parallel`): a call starts
        # as soon as it arrives, so there is no queue ahead of it to wait for.
        self.parallel_modules = {str(name) for name in (parallel_modules or set())}
        self.escalation_threshold = int(escalation_threshold)
        # 只有 enforce 一种模式：消息不合规就按定义处理（请求发不出去，回执退回或判失败）。
        self.step_spec_mode = step_spec_mode if step_spec_mode in steps.MODES else steps.ENFORCE
        # 图有洞的状态机会静默卡住（没声明的出边、走不到的状态），所以不允许启动。
        check_or_raise(phases.RunMachine)
        check_or_raise(ExperimentMachine)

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
        """建一个 run、铺好初始状态并发第一条消息，返回状态与这批要发出的消息。做法：为 run 建目录并初始化状态字典，给了 workdir 就先扫一遍工作区、从 ALIGN_CONTRACT 开始，否则从 SELECT_WORKDIR 开始，然后推进一次并落盘。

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
            "status": phases.ACTIVE,
            "stage": None,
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
            "pool": None,
            # 卡池更新在途时又来了变更：先记在这里，回执到了再补发。
            "queued_pool_change": None,
            "exp_counter": 0,
            "baseline": None,
            "main_exp": None,
            "code_repo": None,
            "analysis_report": None,
            # 每轮诊断（diagnosis_id → signature / diagnosis / profile_refs）：实验卡的 diagnosis_id 要能对上。
            "diagnoses": {},
            "current_batch": None,
            "experiments": {},
            # 在途等待登记簿：谁在等哪条消息的回执、等到什么时候（见 waits.py）。
            "waits": {},
            "spec_version": steps.spec_version(),
            # Outer loop: one open human review of unreviewed experiences at a time.
            "experience_reviews": {},
            # Everything that went wrong, so the user can be told even when the flow goes on.
            "incidents": [],
            "incident_acks": [],
            "failure_streaks": {},
            "message_responses": {},
            "command_responses": {},
            "stop_reason": None,
            # 收场之后落到哪个终点（STOPPED / FAILED）；收场期间 stage 是 STOPPING。
            "end_status": None,
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
        if workdir is not None:
            scan = scan_workspace(workdir)
            state["workdir"] = str(Path(workdir).resolve())
            state["workspace_mode"] = "existing" if scan["existing_files"] else "new"
            state["workspace_scan"] = scan
        ctx = Ctx(self, state)
        machine = phases.RunMachine(state)
        if workdir is not None:
            machine.goto(ctx, phases.AlignContract.name)
        else:
            machine.start(ctx)
        self._advance(ctx)
        self._save(state)
        # L7 证据账本：run 起点（流程代码版本、契约指纹、经验库修订、首个批次）。写不进去不影响流程。
        evidence.open_ledger(run_dir).begin(state, ctx.outbound)
        return state, ctx.outbound

    def get_state(self, run_id: str) -> dict[str, Any]:
        """读一个 run 的最新状态（先拿这个 run 的文件锁）。"""
        run_dir = self._run_dir(run_id)
        with FileLock(run_dir / ".lock"):
            return self._load_unlocked(run_id)

    def handle(self, message: MessageEnvelope) -> list[MessageEnvelope]:
        """处理一条进来的消息：加载状态、按幂等重放或分派、按需推进、落盘，返回这次要发出的消息。做法：加锁后先查重放，再按 COMPLETION / COMMAND / EVENT 分派给对应处理函数，处理函数说推进就推进一次，最后记下响应并保存。"""
        message.validate_envelope()
        run_dir = self._run_dir(message.run_id)
        if not self._state_path(message.run_id).exists():
            raise ProtocolError(f"unknown run_id: {message.run_id}")

        with FileLock(run_dir / ".lock"):
            state = self._load_unlocked(message.run_id)
            replay = self._replay(state, message)
            if replay is not None:
                return replay
            ctx = Ctx(self, state)
            # L7 证据：处理前留一张底（阶段 / 轮次 / 实验判定 / 分卡），处理后按差异记迁移与成本。
            before = evidence.snapshot(state)
            waits_before = {
                str(key): {"sent_at": wait.get("sent_at")}
                for key, wait in (state.get("waits") or {}).items()
                if isinstance(wait, dict)
            }
            advance = True
            if message.kind == MessageKind.COMPLETION:
                advance = self._completion(ctx, message)
            elif message.kind == MessageKind.COMMAND:
                advance = self._command(ctx, message)
            elif message.kind == MessageKind.EVENT:
                advance = self._event(ctx, message)
            else:
                raise ProtocolError(
                    f"workflow does not process kind={message.kind.value}/{message.message_type}"
                )
            if advance:
                self._advance(ctx)
            self._remember(state, message, ctx.outbound)
            state["updated_at"] = utc_now()
            self._save(state)
            evidence.open_ledger(run_dir).record_handle(
                state,
                incoming=message,
                outbound=ctx.outbound,
                waits_before=waits_before,
                before=before,
                now=self._now(),
            )
            return ctx.outbound

    # ------------------------------------------------------------------
    # 进来的三种消息
    # ------------------------------------------------------------------

    def _replay(self, state: dict[str, Any], message: MessageEnvelope) -> list[MessageEnvelope] | None:
        """同一条消息又送到一次：原样返回上次的结果，不重复处理。做法：命令按 idempotency_key、其他消息按 message_id 查已存的响应，命中就把存的信封还原出来返回。"""
        if message.kind == MessageKind.COMMAND:
            key = message.extensions.get("idempotency_key")
            if not key:
                raise ProtocolError("command requires extensions.idempotency_key")
            if key in state["command_responses"]:
                return _from_dicts(state["command_responses"][key])
            return None
        if message.message_id in state["message_responses"]:
            return _from_dicts(state["message_responses"][message.message_id])
        return None

    def _remember(self, state: dict[str, Any], message: MessageEnvelope, outbound: list[MessageEnvelope]) -> None:
        """把这次处理发出的消息记进状态，供同一条消息重复投递时原样重放：命令按幂等键，其他按 message_id。"""
        if message.kind == MessageKind.COMMAND:
            key = str(message.extensions.get("idempotency_key"))
            state["command_responses"][key] = [item.to_dict() for item in outbound]
        else:
            state["message_responses"][message.message_id] = [item.to_dict() for item in outbound]

    def _command(self, ctx: Ctx, message: MessageEnvelope) -> bool:
        """处理一条命令：先按定义校验 payload，不合规就抛 ProtocolError（消息进死信），合规就交给 `commands.dispatch` 执行。"""
        violations = spec_check.command_violations(ctx, message)
        if violations:
            raise ProtocolError(steps.format_violations(message.message_type, violations, where="payload"))
        commands.dispatch(ctx, message)
        return True

    def _completion(self, ctx: Ctx, message: MessageEnvelope) -> bool:
        """subAgent 任务（或问人的事）的回执：按 task_id 认领。做法：找到等待并核对 state_version 与消息类型，成功回执先校验输出、不合规退回重传，失败 / 取消回执核对原因字段后交给等它的一方。"""
        state = ctx.state
        # Actions are matched by task_id: the msg core rewrites the outbound message id.
        wait = waits.get(state, message.task_id)
        if wait is None:
            raise ProtocolError("completion does not match any pending action")
        if not waits.is_live(wait):
            waits.note_late(wait)  # 取消或超时之后才来的回执：记一笔，不报错
            return True
        if message.state_version != wait.get("state_version"):
            raise ProtocolError("stale completion state_version")
        if message.message_type != wait["message_type"]:
            raise ProtocolError("completion message_type does not match pending action")
        payload = message.payload if isinstance(message.payload, dict) else {}
        status = message.status

        if status == MessageStatus.SUCCEEDED:
            reported = payload.get("answers") if wait["kind"] == waits.HUMAN else payload.get("output")
            violations = spec_check.output_violations(ctx, wait, reported)
            if violations:
                if wait["kind"] == waits.HUMAN:
                    # 主 Agent 报告的是工作目录的事实，不是可以"补齐重传"的任务输出：不合规直接报错。
                    spec_check.refuse_human_answer(violations)
                if spec_check.send_back(ctx, wait, violations):
                    return True  # 退回给同一个实例重传：任务保持在途
                reason = spec_check.exhausted(ctx, wait, violations, fatal=self._fatal(ctx, wait))
                waits.finish(state, wait, waits.EXPIRED)
                self._step_failed(ctx, wait, reason, error_type="StepSpecViolation", incident=False)
                return True
            waits.finish(state, wait, waits.ANSWERED)
            self._deliver(ctx, wait, Reply(wait["message"], spec_check.normalized(wait, reported)))
            return True

        if status == MessageStatus.FAILED:
            receipt = steps.definition("receipt.task_failed")
            error = str(payload.get("error") or "task_failed")
        elif status == MessageStatus.CANCELLED:
            receipt = steps.definition("receipt.task_cancelled")
            error = str(payload.get("reason") or "cancelled")
        else:
            raise ProtocolError(f"unsupported completion status: {status}")
        self._check_receipt(ctx, wait, receipt, payload)
        waits.finish(state, wait, waits.ANSWERED)
        self._fail(ctx, wait, Failed(error) if status == MessageStatus.FAILED else Cancelled(error))
        return True

    def _check_receipt(
        self, ctx: Ctx, wait: dict[str, Any], receipt: steps.StepSpec, payload: dict[str, Any]
    ) -> None:
        """失败 / 取消的回执要说清原因。说不清也按失败处理（状态已经失败了），但让人知道回执不合定义。"""
        violations = steps.check_fields(receipt.inputs, payload, where="payload")
        if violations:
            reporting.spec_violation(
                ctx,
                receipt,
                violations,
                direction="output",
                task_id=wait["id"],
                exp_id=None if wait["owner"] == waits.RUN else wait["owner"],
                step=wait.get("step"),
            )

    def _event(self, ctx: Ctx, message: MessageEnvelope) -> bool:
        """模块的回执（按 call_id 认领），以及 subAgent 开始工作的通知。做法：先处理 subagent.started 记下实验开跑时间，再按 call_id 认领等待、核对回执类型与定义，失败或不合规按失败处理，否则交付给等它的一方。"""
        state = ctx.state
        payload = message.payload if isinstance(message.payload, dict) else {}

        if message.message_type == "subagent.started":
            wait = waits.get(state, message.task_id)
            if wait is None:
                raise ProtocolError("subagent.started does not match any pending action")
            if waits.is_live(wait):
                exp = state["experiments"].get(wait["owner"])
                if exp is not None and exp["status"] not in TERMINAL_STATUSES:
                    exp["started_at"] = utc_now()
            return False

        wait = waits.get(state, str(payload.get("call_id") or ""))
        if wait is None:
            # 没人等过的消息：不猜它是什么，报错进死信（handler 会告诉用户）。
            raise ProtocolError(f"收到一条不匹配任何在途调用的消息：{message.message_type}")
        if wait.get("kind") == waits.MODULE:
            # 邮箱处理完了这条（不管回执来得早晚、合不合规）：排在它后面的调用都往前挪了一位。
            waits.moved_up(state, wait, now=ctx.now())
        if not waits.is_live(wait):
            waits.note_late(wait)  # 取消或超时之后才来的回执
            return True
        spec = spec_check.snapshot(wait)
        # 回执的类型写在定义里（eval.final 的回执是 eval.result）；失败回执是 `<请求>.failed`。都带着 call_id。
        failed_type = f"{wait['message_type']}.failed"
        if message.message_type not in (spec.reply_type, failed_type):
            raise ProtocolError(f"reply message_type does not match pending call: {message.message_type}")
        failed = bool(payload.get("error")) or message.message_type == failed_type

        if failed:
            waits.finish(state, wait, waits.ANSWERED)
            self._step_failed(
                ctx,
                wait,
                f"{wait['message_type']}_failed: {payload.get('error') or 'unknown error'}",
                error_type=str(payload.get("error_type") or ""),
                source=reporting.source_of(wait["message_type"]),
            )
            return True

        owner = wait["owner"]
        exp_id = None if owner == waits.RUN else owner
        violations = steps.check_module_reply(spec, payload)
        if violations:
            # 回执与定义不符：这一步没有可用的结果，按失败处理（不再带着洞往下走）。
            waits.finish(state, wait, waits.ANSWERED)
            reporting.spec_violation(
                ctx,
                spec,
                violations,
                direction="output",
                action="spec_rejected",
                call_id=wait["id"],
                exp_id=exp_id,
                step=wait.get("step"),
                impact="模块回执与定义不符，这一步没有可用的结果，按失败处理",
                next_step="需要人决定：修模块或改定义后重跑这一步",
            )
            reason = f"{wait['message_type']}_reply_invalid: " + "; ".join(
                f"{item.field}: {item.message}" for item in violations
            )
            self._step_failed(ctx, wait, reason, error_type="StepSpecViolation", incident=False)
            return True

        waits.finish(state, wait, waits.ANSWERED)
        reporting.module_warnings(
            ctx,
            wait["message_type"],
            payload,
            exp_id=exp_id,
            step=wait.get("step"),
            call_id=wait["id"],
        )
        if wait.get("on_reply"):
            self._run_call(ctx, wait, Reply(wait["message"], payload))
        else:
            self._deliver(ctx, wait, Reply(wait["message"], payload))
        return True

    # ------------------------------------------------------------------
    # 交给在等它的那一个
    # ------------------------------------------------------------------

    def _deliver(self, ctx: Ctx, wait: dict[str, Any], message: Any) -> None:
        """把一条消息交给在等它的那一个：run 的当前阶段，或某个实验的当前步骤。做法：owner 是 RUN 时，非绑定的等待直接丢弃、阶段已进入终态也丢弃，否则交给 RunMachine；owner 是实验编号时找到那个实验再交给它的状态机。"""
        state = ctx.state
        owner = wait["owner"]
        if owner == waits.RUN:
            # 不挂在阶段上的调用（如登记引用）只是告知对方：回执到了就算完，没有哪个阶段要接它
            # ——不能投给"当前阶段"，那是把别人的回执当成自己的。
            if not wait.get("bound"):
                return
            # run 在收场或已结束：结果不再使用（收场期间在等的只是实验收尾）。
            if state["stage"] not in phases.END_STAGES:
                phases.RunMachine(state).deliver(ctx, message)
            return
        exp = state["experiments"].get(owner)
        if exp is None:
            raise ProtocolError(f"等待 {wait['id']!r} 属于不存在的实验 {owner!r}")
        experiment.deliver(ctx, exp, message)

    def _fatal(self, ctx: Ctx, wait: dict[str, Any]) -> bool:
        """这一步失败会不会让整个 run 失败：run 自己的串行步骤、基线，都会。"""
        owner = wait["owner"]
        if owner == waits.RUN:
            return True
        return (ctx.state["experiments"].get(owner) or {}).get("kind") == "baseline"

    def _step_failed(
        self,
        ctx: Ctx,
        wait: dict[str, Any],
        error: str,
        *,
        error_type: str = "",
        source: str = "workflow",
        incident: bool = True,
    ) -> None:
        """一步失败了——全流程只有这一处决定"算谁失败、有多严重、要不要告诉人"。

        run 自己的串行步骤失败 → run 失败；基线失败 → run 失败（收尾在收场里照常做完）；
        一个实验失败 → 只失败这个实验，SE 复盘时看到；外环（经验治理）失败 → 只记一笔，
        内环不受影响。`incident=False`：调用方已经为这次失败记过事故，这里只管交给等它的那一个。
        事故怎么说（哪一级、影响什么、下一步）都在 `reporting.py`。
        """
        state = ctx.state
        owner = wait["owner"]
        scope = self._scope(wait)

        if owner == waits.RUN:
            if wait.get("outer"):
                if incident:  # 外环的调用没人接失败：告诉用户就够了
                    streak = reporting.note_failure(ctx, source)
                    reporting.outer_loop_failed(
                        ctx,
                        source=source,
                        error=error,
                        error_type=error_type,
                        severity=escalate(BYPASS, streak, self.escalation_threshold),
                        streak=streak,
                        scope=scope,
                    )
                return
            if wait.get("on_reply"):
                self._run_call(ctx, wait, Failed(error, error_type, source))
            else:
                self._deliver(ctx, wait, Failed(error, error_type, source))  # 挂在阶段上的：阶段自己收场
            return

        exp = state["experiments"].get(owner)
        if exp is None:
            raise ProtocolError(f"等待 {wait['id']!r} 属于不存在的实验 {owner!r}")
        # prof 是诊断材料，不参与性能判定（判定只认 eval.final / compare）。采 prof 失败只交给
        # 步骤自己处理（ProfSingle/ProfMulti.on_failed 记错误、报 bypass、照常收尾），
        # 不算实验失败，也不触发「基线没成 → run 失败」。
        if str(wait.get("step") or "") in PROF_STEPS or str(wait.get("message") or "") == "eval.prof":
            experiment.deliver(ctx, exp, Failed(error, error_type, source))
            return
        if incident:
            if exp.get("final_status"):
                reporting.failure_after_conclusion(
                    ctx, exp_id=owner, error=error, error_type=error_type, source=source, scope=scope
                )
            elif exp["kind"] == "baseline":
                reporting.baseline_failed(ctx, error=error, error_type=error_type, source=source, scope=scope)
            else:
                streak = reporting.note_failure(ctx, source)
                reporting.experiment_failed(
                    ctx,
                    exp_id=owner,
                    error=error,
                    error_type=error_type,
                    source=source,
                    severity=escalate(BYPASS, streak, self.escalation_threshold),
                    streak=streak,
                    scope=scope,
                )
        experiment.deliver(ctx, exp, Failed(error, error_type, source))
        self._baseline_decides(ctx, exp)

    def _scope(self, wait: dict[str, Any], **override: Any) -> dict[str, Any]:
        """一条等待在事故里的定位：哪个实验、哪一步、哪条消息、第几次。

        键就是 `reporting.incident` 的同名参数。
        """
        owner = wait["owner"]
        scope: dict[str, Any] = {
            "exp_id": None if owner == waits.RUN else owner,
            "step": wait.get("step"),
            "message_type": wait["message_type"],
            "call_id": wait["id"] if wait["kind"] == waits.MODULE else None,
            "attempt": wait.get("attempts"),
            "max_attempts": wait.get("max_attempts"),
        }
        scope.update(override)
        return scope

    def _run_call(self, ctx: Ctx, wait: dict[str, Any], message: Any) -> None:
        """run 自己的、不挂在阶段上的调用：回执（或失败）交给发出时指定的处理函数。"""
        name = str(wait.get("on_reply") or "")
        handler = RUN_CALLS.get(name)
        if handler is None:
            raise ProtocolError(f"没有接这条回执的处理函数：{name}")
        handler(ctx, wait, message)

    def _fail(self, ctx: Ctx, wait: dict[str, Any], message: Any) -> None:
        """一步失败、被取消或超时：交给等它的那一个，再由基线决定 run 的结论。"""
        self._deliver(ctx, wait, message)
        owner = wait["owner"]
        exp = ctx.state["experiments"].get(owner) if owner != waits.RUN else None
        if exp is not None:
            self._baseline_decides(ctx, exp)

    def _baseline_decides(self, ctx: Ctx, exp: dict[str, Any]) -> None:
        """基线没成就没有可对比的参照：run 当场宣告失败。

        宣告只是记下结论并进入收场；基线自己的收尾（停服务、还卡）在收场里照常做完，
        收完了才落 FAILED——先告诉协调者"停"，收尾任务就都被关掉了。
        """
        if exp["kind"] == "baseline" and exp["status"] != "succeeded":
            ctx.end_run(phases.FAILED, f"baseline_failed: {exp.get('error') or exp['status']}")

    # ------------------------------------------------------------------
    # 推进
    # ------------------------------------------------------------------

    def _advance(self, ctx: Ctx) -> None:
        """每条消息处理完之后推进一次（driver 的定时唤醒靠的也是它）。

        顺序：过了期限的等待 → 到期的人评窗口 → 收场 → 排队的实验。
        """
        self._scan_deadlines(ctx)
        # 外环永不阻塞内环：到期的人评窗口由下一条到的消息顺手处理。
        outer_loop.expire(ctx)
        phases.settle(ctx)
        if ctx.state["status"] == phases.ACTIVE:
            experiment.wake_queued(ctx, force=False, reason="tick")

    def _scan_deadlines(self, ctx: Ctx) -> None:
        """到了期限还没回音的等待：模块调用重发，用完次数按失败；agent 任务重发或直接判失败。

        没有这一步，"对方死了、再没人回话"就是一个无声的永久等待。
        """
        now = ctx.now()
        for wait in waits.pending(ctx.state):  # 先取出来：处理过程中会发出新的等待
            # 轮到它时可能已经不等了：前面一条的判定（比如 run 因此失败进了收场）会把它取消掉。
            if not waits.is_live(wait):
                continue
            deadline = float(wait.get("deadline") or 0.0)
            if deadline <= 0.0 or now < deadline:
                continue
            if wait["kind"] == waits.MODULE:
                self._module_timeout(ctx, wait, now)
            else:
                self._agent_timeout(ctx, wait, now)

    def _module_timeout(self, ctx: Ctx, wait: dict[str, Any], now: float) -> None:
        """一条模块调用到期没回音：还有次数就原样重发，次数用完判这一步失败。做法：重发时换新 message_id、幂等键带上第几次，并按邮箱排队情况重算期限；次数用尽就先结束等待，再走 `_step_failed` 判失败。"""
        request = MessageEnvelope.from_dict(wait["sent"])
        attempts = int(wait.get("attempts") or 1)
        limit = int(wait.get("max_attempts") or DEFAULT_MODULE_MAX_ATTEMPTS)
        if attempts < limit:
            # 同一个 call_id 再发一次；幂等键带上第几次，模块那边不会当成重复投递。
            timeout = self._module_deadline(request.recipient)
            retry = replace(
                request,
                message_id=new_id("msg"),
                created_at=utc_now(),
                extensions={
                    **request.extensions,
                    "idempotency_key": f"{request.extensions.get('idempotency_key')}:retry{attempts + 1}",
                },
            )
            wait.update(
                {
                    "attempts": attempts + 1,
                    "sent_at": now,
                    "timeout_seconds": timeout,
                    "sent": retry.to_dict(),
                }
            )
            # 重发的那条排在队尾：期限从"轮到它"重新算（并行邮箱没有排位，期限从发出算）。
            if wait.get("recipient"):
                send_seq = int(ctx.state.get("send_seq", 0)) + 1
                ctx.state["send_seq"] = send_seq
                wait["send_seq"] = send_seq
                wait["deadline"] = now + timeout * (waits.queued_ahead(ctx.state, wait) + 1)
            else:
                wait["deadline"] = now + timeout
            ctx.outbound.append(retry)
            reporting.module_retrying(
                ctx,
                message_type=request.message_type,
                timeout=timeout,
                scope=self._scope(wait, message_type=request.message_type),
            )
            return
        waits.finish(ctx.state, wait, waits.EXPIRED)
        self._step_failed(
            ctx,
            wait,
            f"{request.message_type} timed out after {attempts} attempts",
            error_type="ModuleTimeout",
            source=reporting.source_of(request.message_type),
        )

    def _agent_timeout(self, ctx: Ctx, wait: dict[str, Any], now: float) -> None:
        """一条 agent / 问人任务到期没回执：只有声明了重发安全且还有次数才重发，否则判超时失败。做法：重发沿用原请求只换 message_id 并顺延期限；判失败时先记一条超时事故（是否致命由 `_fatal` 定），再交给等它的一方。"""
        spec = spec_check.snapshot(wait)
        step_id = str(spec.step_id or wait["message"])
        attempts = int(wait.get("attempts") or 1)
        limit = int(wait.get("max_attempts") or DEFAULT_AGENT_MAX_ATTEMPTS)
        if wait.get("resend_on_timeout") and attempts < limit:
            # 只有声明了"重发是安全的"任务才重发：会改工作区的任务重发可能起第二个服务。
            original = MessageEnvelope.from_dict(wait["sent"])
            timeout = float(wait.get("timeout_seconds") or DEFAULT_AGENT_TIMEOUT_SECONDS)
            retry = replace(original, message_id=new_id("msg"), created_at=utc_now())
            wait.update(
                {
                    "attempts": attempts + 1,
                    "sent_at": now,
                    "deadline": now + timeout,
                    "sent": retry.to_dict(),
                }
            )
            ctx.outbound.append(retry)
            reporting.task_retrying(
                ctx,
                step_id=step_id,
                task_id=wait["id"],
                timeout=timeout,
                scope=self._scope(wait, call_id=None, max_attempts=limit),
            )
            return
        waits.finish(ctx.state, wait, waits.EXPIRED)
        reason = f"{step_id} 超时未回执（{attempts} 次）"
        reporting.task_timed_out(
            ctx,
            reason=reason,
            step_id=step_id,
            operation=spec.operation,
            task_id=wait["id"],
            fatal=self._fatal(ctx, wait),
            scope=self._scope(wait, call_id=None, max_attempts=limit),
        )
        self._fail(ctx, wait, TimedOut(reason, attempts))

    # ------------------------------------------------------------------
    # 落盘
    # ------------------------------------------------------------------

    def _module_deadline(self, mailbox: str) -> float:
        """这个邮箱一次调用允许等多久：优先取 handlers.json 给的配置，没配就用默认值。"""
        return float(self.module_timeouts.get(mailbox, DEFAULT_MODULE_TIMEOUT_SECONDS))

    def _module_parallel(self, mailbox: str) -> bool:
        """这个邮箱是否并行处理消息（到了就开始，没有排队）。"""
        return mailbox in self.parallel_modules

    def _module_attempt_limit(self, mailbox: str) -> int:
        """这个邮箱的调用最多尝试几次：优先取配置，没配就用默认值。"""
        return int(self.module_max_attempts.get(mailbox, DEFAULT_MODULE_MAX_ATTEMPTS))

    def _run_dir(self, run_id: str) -> Path:
        """一个 run 的目录：`<runs_root>/<run_id>`。"""
        return self.runs_root / run_id

    def _state_path(self, run_id: str) -> Path:
        """一个 run 的状态文件路径：run 目录下的 state.json。"""
        return self._run_dir(run_id) / "state.json"

    def _load_unlocked(self, run_id: str) -> dict[str, Any]:
        """读状态文件并解析成字典；调用方负责已经持有这个 run 的文件锁。"""
        return json.loads(self._state_path(run_id).read_text(encoding="utf-8"))

    def _save(self, state: dict[str, Any]) -> None:
        """把状态按 key 排序、不转义中文写成 JSON，并原子替换状态文件。"""
        text = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
        atomic_write(self._state_path(state["run_id"]), text)


def _iso(epoch: float) -> str:
    """把 epoch 秒换成 UTC 的 ISO 8601 时间字符串（信封里的 deadline_at 用它）。"""
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()


def _from_dicts(items: list[dict[str, Any]]) -> list[MessageEnvelope]:
    """把存下来的信封字典列表还原成 MessageEnvelope 列表。"""
    return [MessageEnvelope.from_dict(item) for item in items]
