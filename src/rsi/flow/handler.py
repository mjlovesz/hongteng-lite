"""文件职责：rsi.flow 的消息接入层与命令行——把 workflow 邮箱的消息交给 FlowEngine 并发出其结果，同时提供 start/status/incidents/drive/steps。

Standard msg-core handler entrypoint and CLI for `rsi.flow`.

职责范围（只做接入）：
- 管：把 workflow 邮箱里的消息交给 `FlowEngine`，把 engine 产生的消息发出去；提供命令行
  `start`（发起一个 run）、`status`（看状态）、`drive`（启动驱动进程）。
- 不管：任何流程内容（在 `engine.py` 及其状态机各模块里）。

`handlers.json` 里 `workflow` 的 `settings`：
- `poll_interval_seconds`：实验排队时两次轮询资源池的最短间隔（默认 15）。
- `eval_dry_run`：演练开关，true 时 engine 调 eval 带 `dry_run`，不跑真实压测。

状态根**不在** `handlers.json` 里：run 账本与邮箱一律放在 `<workdir>/.rsi/` 下，由
`start` / `drive` / `status` / `incidents` 的 `--workdir` 推导，并通过 `RSI_FLOW_RUNS_ROOT`、
`RSI_MAILBOX_ROOT` 传给 handler worker 子进程。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from ..handler import HandlerContext, HandlerResult
from ..incident import BYPASS, FATAL, RETRYABLE, Incident, IncidentLog
from ..mailbox import FileMailbox
from ..messages import MessageEnvelope, MessageKind, ProtocolError
from ..post_send import MessageBus, PostSendError, PostSendRegistry
from . import steps
from .driver import drive
from .engine import (
    DEFAULT_COMPARE_MODULE,
    DEFAULT_EVAL_MODULE,
    DEFAULT_EXPERIMENTER,
    DEFAULT_EXPERIENCE_MODULE,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_RESOURCE_MODULE,
    DEFAULT_RUNS_ROOT,
    DEFAULT_CODE_PULLER,
    FlowEngine,
    workspace_roots,
)

DEFAULT_COORDINATOR = "mainAgent"
# `src/rsi/flow/handler.py` -> repository root; handlers.json is code-level config and stays there.
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_HANDLERS_FILE = REPO_ROOT / "handlers.json"


def _runs_root(config_file: Path, settings: dict) -> Path:
    """算 runs_root 的绝对路径：settings 或环境变量里的值相对 handlers.json 所在目录解析。"""
    raw = settings.get("runs_root") or os.environ.get("RSI_FLOW_RUNS_ROOT") or DEFAULT_RUNS_ROOT
    path = Path(str(raw))
    return path if path.is_absolute() else (config_file.parent / path).resolve()


def _resolve_runs_root(context: HandlerContext) -> Path:
    """从 handler 上下文里的配置文件和 settings 解析出 runs_root。"""
    return _runs_root(context.config_file, context.settings)


def _registry_limits(config_file: Path) -> tuple[dict[str, float], dict[str, int], set[str]]:
    """从 handlers.json 读出各模块的超时、最大尝试次数与是否并行。做法：解析注册表，失败时返回三个空值，成功则按模块名分别汇总 timeout、max_attempts 和 parallel 集合。

    Deadlines, attempt limits and parallel mailboxes of the registered modules, so the engine
    waits exactly as long as each module is allowed to run and queues calls where they do queue."""
    try:
        registry = PostSendRegistry.from_file(config_file)
    except (PostSendError, OSError, ValueError):
        return {}, {}, set()
    items = registry.items()
    return (
        {name: item.timeout for name, item in items.items()},
        {name: item.max_attempts for name, item in items.items()},
        {name for name, item in items.items() if item.parallel},
    )


def _engine(context: HandlerContext) -> FlowEngine:
    """按上下文里的 settings 与注册表限制组装一个 FlowEngine。"""
    settings = context.settings
    timeouts, attempts, parallel = _registry_limits(context.config_file)
    return FlowEngine(
        runs_root=_resolve_runs_root(context),
        poll_interval=float(settings.get("poll_interval_seconds") or DEFAULT_POLL_INTERVAL_SECONDS),
        eval_dry_run=bool(settings.get("eval_dry_run", False)),
        module_timeouts=timeouts,
        module_max_attempts=attempts,
        parallel_modules=parallel,
        step_spec_mode=str(settings.get("step_spec_mode") or steps.ENFORCE),
    )


def _incident_envelope(
    context: HandlerContext,
    message: MessageEnvelope,
    *,
    severity: str,
    action: str,
    error: str,
    error_type: str,
    impact: str,
    next_step: str,
) -> MessageEnvelope:
    """为 engine 自己记不下来的失败（坏消息、坏状态）构造一条 incident 事件。做法：组装 Incident 并尽力写进 run 的 incidents.jsonl，写盘失败就把错误记进 detail，然后包成 workflow.incident 发给协调者。

    Report a failure the engine could not record itself (bad message, broken state).

    The engine writes incidents from inside a healthy state; this path is for the cases
    where there is no usable state to write into, so the record is made here instead.
    """
    incident = Incident(
        severity=severity,  # type: ignore[arg-type]
        source="workflow",
        action=action,
        error=error,
        error_type=error_type,
        impact=impact,
        next_step=next_step,
        run_id=message.run_id,
        message_type=message.message_type,
        call_id=str(message.payload.get("call_id") or "") or None,
    )
    try:
        IncidentLog(_resolve_runs_root(context) / str(message.run_id) / "incidents.jsonl").append(incident)
    except OSError as write_error:
        incident.detail["log_error"] = f"{type(write_error).__name__}: {write_error}"
    coordinator = str(context.settings.get("coordinator") or DEFAULT_COORDINATOR)
    return MessageEnvelope(
        kind=MessageKind.EVENT,
        message_type="workflow.incident",
        run_id=message.run_id,
        actor="workflow",
        recipient=coordinator,
        payload=incident.to_dict(),
    )


def handle(message: MessageEnvelope, context: HandlerContext) -> HandlerResult:
    """handlers.json 里的 workflow 入口：交给 engine 处理，并按异常类型决定重试还是进死信。做法：调用 engine.handle，ProtocolError 视为坏消息记事故后拒收，其余异常记为可重试并重试，成功则把 engine 产出的消息按稳定 key 转成 outbound。

    Entrypoint for `handlers.json`: `rsi.flow.handler:handle`.

    An exception here used to end in the dead-letter log with nobody the wiser. Now the
    message still goes to the dead-letter log (or is retried), but the user is told first.
    """
    engine = _engine(context)
    try:
        outbound = engine.handle(message)
    except ProtocolError as error:
        # The message itself is broken: retrying cannot help, so it is dead-lettered.
        report = _incident_envelope(
            context,
            message,
            severity=FATAL if "unknown run_id" in str(error) else BYPASS,
            action="rejected",
            error=str(error),
            error_type=type(error).__name__,
            impact="这条消息无法处理，已进死信；发送方收不到回执",
            next_step="需人工介入：确认发送方与 run 状态" if "unknown run_id" in str(error) else "无需操作",
        )
        return HandlerResult(
            outbound=[context.outbound(report, f"incident:{report.message_type}")],
            disposition="reject",
            reason=str(error),
        )
    except Exception as error:  # noqa: BLE001 - a bug or an unreadable state, worth one more try
        report = _incident_envelope(
            context,
            message,
            severity=RETRYABLE,
            action="retrying",
            error=f"{type(error).__name__}: {error}",
            error_type=type(error).__name__,
            impact="流程这一步没处理成功，稍后重试",
            next_step="无需操作；若反复出现请查 run 状态文件",
        )
        return HandlerResult(
            outbound=[context.outbound(report, f"incident:{report.message_type}")],
            disposition="retry",
            reason=f"{type(error).__name__}: {error}",
        )

    return HandlerResult(
        outbound=[
            context.outbound(item, f"{index}:{item.recipient}:{item.message_type}")
            for index, item in enumerate(outbound)
        ],
        disposition="ack",
    )


def _add_flow_options(parser: argparse.ArgumentParser) -> None:
    """给 start 子命令加上协调者、各角色与各模块名等选项。"""
    parser.add_argument("--coordinator", default="mainAgent")
    parser.add_argument("--optimizer", default="SE")
    parser.add_argument("--baseline-executor", default="BASELINE_EXEC")
    parser.add_argument("--eval-initializer", default="EVAL_INIT")
    parser.add_argument("--experimenter", default=DEFAULT_EXPERIMENTER)
    parser.add_argument("--code-puller", default=DEFAULT_CODE_PULLER)
    parser.add_argument("--eval-module", default=DEFAULT_EVAL_MODULE)
    parser.add_argument("--experience-module", default=DEFAULT_EXPERIENCE_MODULE)
    parser.add_argument("--resource-module", default=DEFAULT_RESOURCE_MODULE)
    parser.add_argument("--compare-module", default=DEFAULT_COMPARE_MODULE)


def main(argv: list[str] | None = None) -> int:
    """命令行入口：解析 start/status/incidents/drive/steps 子命令并执行。做法：解析参数后按子命令分别创建 run 并发首批消息、打印状态与未处理事故、打印事故列表、启动驱动循环或导出步骤定义。"""
    parser = argparse.ArgumentParser(prog="python -m rsi.flow")
    parser.add_argument(
        "--handlers",
        default=os.environ.get("RSI_HANDLERS_FILE") or str(DEFAULT_HANDLERS_FILE),
        help="recipient-to-handler registry (code-level config, lives in the repository)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    workdir_help = "workspace directory; all state of the run is kept under <workdir>/.rsi/"

    start_cmd = sub.add_parser("start", help="create a run in a workspace and emit its first task")
    start_cmd.add_argument("--workdir", required=True, help=workdir_help)
    start_cmd.add_argument("--run-id", help="optional explicit run_id")
    _add_flow_options(start_cmd)

    status_cmd = sub.add_parser("status", help="print persisted run state")
    status_cmd.add_argument("--workdir", required=True, help=workdir_help)
    status_cmd.add_argument("--run-id", required=True)

    incidents_cmd = sub.add_parser("incidents", help="print what went wrong in a run")
    incidents_cmd.add_argument("--workdir", required=True, help=workdir_help)
    incidents_cmd.add_argument("--run-id", required=True)
    incidents_cmd.add_argument("--all", action="store_true", help="include incidents the user already acknowledged")
    incidents_cmd.add_argument(
        "--severity", choices=["fatal", "retryable", "bypass"], help="only incidents of this severity"
    )

    drive_cmd = sub.add_parser("drive", help="keep the workflow mailbox draining (start once per workspace)")
    drive_cmd.add_argument("--workdir", required=True, help=workdir_help)
    drive_cmd.add_argument("--interval", type=float, default=5.0, help="seconds between two looks at the mailbox")

    steps_cmd = sub.add_parser("steps", help="read-only export of the step input/output definitions")
    steps_cmd.add_argument("--step", help="only this step_id (e.g. se.plan_round)")
    steps_cmd.add_argument("--format", choices=["md", "json"], default="md")

    # repair 自带完整的参数表（--workdir / --run-id 挂在它自己的子命令上），这里只把剩下的原样交过去。
    repair_cmd = sub.add_parser("repair", help="repair journal, repair branch and the state.json interface")
    repair_cmd.add_argument("rest", nargs=argparse.REMAINDER, help="begin | add | list | state get | state set ...")

    args = parser.parse_args(argv)
    handlers = Path(args.handlers).resolve()

    if args.command == "repair":
        from .repair import main as repair_main

        return repair_main(list(args.rest))

    if args.command == "steps":
        # Definitions are code-level and need no workspace; this path is read-only by design.
        try:
            if args.format == "json":
                print(json.dumps(steps.export(args.step), ensure_ascii=False, indent=2))
            else:
                print(steps.render_markdown(args.step), end="")
        except KeyError as error:
            parser.error(str(error))
        return 0

    workdir = Path(args.workdir).expanduser()
    if not workdir.is_dir():
        parser.error(f"--workdir does not exist: {workdir} (create the workspace first, then start the run)")
    workdir = workdir.resolve()
    runs_root, mailbox_root = workspace_roots(workdir)
    # Handler workers are spawned with `os.environ.copy()`, so exporting the roots here is what
    # keeps every module writing into this workspace instead of next to the code.
    os.environ["RSI_FLOW_RUNS_ROOT"] = str(runs_root)
    os.environ["RSI_MAILBOX_ROOT"] = str(mailbox_root)
    engine = FlowEngine(runs_root=runs_root)

    if args.command == "start":
        runs_root.mkdir(parents=True, exist_ok=True)
        mailbox_root.mkdir(parents=True, exist_ok=True)
        state, outbound = engine.create_and_start(
            run_id=args.run_id,
            coordinator=args.coordinator,
            optimizer=args.optimizer,
            baseline_executor=args.baseline_executor,
            eval_initializer=args.eval_initializer,
            experimenter=args.experimenter,
            code_puller=args.code_puller,
            eval_module=args.eval_module,
            experience_module=args.experience_module,
            resource_module=args.resource_module,
            compare_module=args.compare_module,
            workdir=str(workdir),
        )
        bus = MessageBus(FileMailbox(mailbox_root), config_file=handlers)
        emitted = []
        for msg in outbound:
            receipt = bus.send(msg)
            emitted.append(
                {
                    "message_id": msg.message_id,
                    "to": msg.recipient,
                    "type": msg.message_type,
                    "interaction_kind": msg.payload.get("interaction_kind"),
                    "triggered": receipt.triggered,
                }
            )
        print(
            json.dumps(
                {
                    "run_id": state["run_id"],
                    "stage": state["stage"],
                    "workdir": state["workdir"],
                    "workspace_mode": state["workspace_mode"],
                    "runs_root": str(runs_root),
                    "mailbox_root": str(mailbox_root),
                    "roles": state["roles"],
                    "emitted": emitted,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "status":
        state = engine.get_state(args.run_id)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        unhandled = _unhandled_incidents(runs_root, args.run_id, state)
        if unhandled:
            # The state dump is long; what went wrong belongs at the end where it cannot be missed.
            print(
                json.dumps(
                    {
                        "unhandled_incidents": len(unhandled),
                        "summary": [Incident.from_dict(item).summary() for item in unhandled],
                        "hint": f"python -m rsi.flow incidents --run-id {args.run_id}",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return 0

    if args.command == "incidents":
        state = engine.get_state(args.run_id)
        records = _unhandled_incidents(runs_root, args.run_id, state, include_acked=args.all)
        if args.severity:
            records = [item for item in records if item.get("severity") == args.severity]
        print(
            json.dumps(
                {
                    "run_id": args.run_id,
                    "count": len(records),
                    "incidents": records,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "drive":
        drive(mailbox_root=mailbox_root, handlers_file=handlers, runs_root=runs_root, interval=args.interval)
        return 0

    return 1


def _unhandled_incidents(
    runs_root: Path, run_id: str, state: dict[str, Any], *, include_acked: bool = False
) -> list[dict[str, Any]]:
    """取某个 run 里用户还没确认的事故，磁盘日志优先于状态里的副本。

    Every incident of the run the user has not acknowledged yet (durable log wins over state)."""
    records = IncidentLog(runs_root / run_id / "incidents.jsonl").read()
    if not records:
        records = list(state.get("incidents") or [])
    if include_acked:
        return records
    acked = {str(item) for item in (state.get("incident_acks") or [])}
    return [item for item in records if str(item.get("incident_id")) not in acked]


if __name__ == "__main__":
    raise SystemExit(main())
