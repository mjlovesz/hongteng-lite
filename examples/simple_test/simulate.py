"""Pure-simulation driver for the simple RSI workflow: no machine, no GPU, no real benchmark.

It plays the role of `mainAgent` + `EXEC`/`SE` and feeds mocked numbers back into
`rsi.simple_workflow` through the real file mailbox + handler pipeline.

    PYTHONPATH=src python examples/simple_test/simulate.py

Every step prints what was received and what was answered, so the whole loop
(alignment -> baseline -> inner loop -> review -> stop) can be eyeballed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT / "src"))

from rsi.mailbox import FileMailbox  # noqa: E402
from rsi.messages import MessageEnvelope, MessageKind, MessageStatus  # noqa: E402
from rsi.post_send import MessageBus  # noqa: E402
from rsi.simple_workflow import SimpleWorkflowEngine  # noqa: E402


def log(title: str, body: object) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(body, ensure_ascii=False, indent=2))


def reply_for(action: MessageEnvelope, cycle: dict[str, int], qps_ladder: list[float]) -> MessageEnvelope | None:
    """Mock the human + subagents: return the message that should answer `action`."""
    message_type = action.message_type

    if message_type == "control.stop":
        return None

    if message_type == "user.interaction":
        kind = action.payload.get("interaction_kind")
        answers = (
            {"confirmed": True, "contract_patch": {}}
            if kind == "project.alignment"
            else {"decision": "accept"}
        )
        return MessageEnvelope.completion(
            action, actor="mainAgent", status=MessageStatus.SUCCEEDED, payload={"answers": answers}
        )

    if message_type == "subagent.task":
        operation = action.payload["operation"]
        if operation == "baseline":
            output = {
                "qps": 80.0,
                "ttft_p50_ms": 85.0,
                "tpot_p50_ms": 12.0,
                "profiles": {"single": "sim://prof/single", "multi": "sim://prof/multi"},
            }
        elif operation == "inner_loop":
            index = cycle["inner"] = cycle["inner"] + 1
            qps = qps_ladder[min(index, len(qps_ladder) - 1)]
            output = {
                "proposal": {"title": f"simulated proposal #{index}", "may_affect_accuracy": False},
                "qps": qps,
                "ttft_p50_ms": 80.0,
                "tpot_p50_ms": 11.5,
                "profiles": {"single": "sim://prof/single", "multi": "sim://prof/multi"},
                "execution_experience": f"[sim] 第 {index} 次改动的环境准备与排障经验",
                "optimization_experience": f"[sim] 模拟优化经验，QPS 目标 {qps}",
            }
        else:
            output = {"note": f"unsupported simulated operation: {operation}"}
        return MessageEnvelope.completion(
            action, actor=action.payload["role"], status=MessageStatus.SUCCEEDED, payload={"output": output}
        )

    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="simulate.py")
    parser.add_argument("--workdir", help="scratch directory (default: a temp dir)")
    parser.add_argument("--keep", action="store_true", help="keep the scratch directory")
    parser.add_argument("--contract", default=str(PROJECT / "examples" / "simple_test" / "contract.yaml"))
    parser.add_argument("--run-id", default="sim-demo")
    parser.add_argument("--qps-ladder", default="95,115", help="mocked inner-loop QPS per cycle")
    parser.add_argument("--max-steps", type=int, default=40)
    args = parser.parse_args(argv)

    # Must be absolute: handler settings are resolved relative to handlers.json when not absolute.
    workdir = (Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="rsi-sim-"))).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    mailbox_root = workdir / "mailbox"
    state_root = workdir / "runs"
    knowledge_root = workdir / "knowledge"
    handlers = workdir / "handlers.json"
    handlers.write_text(
        json.dumps(
            {
                "version": 2,
                "handlers": {
                    "workflow": {
                        "entrypoint": "rsi.simple_workflow:handle",
                        "settings": {
                            "state_root": str(state_root),
                            "knowledge_root": str(knowledge_root),
                        },
                        "timeout": 60,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    mailbox = FileMailbox(mailbox_root)
    bus = MessageBus(mailbox, config_file=handlers)
    engine = SimpleWorkflowEngine(state_root, knowledge_root)
    from rsi.contract import load_contract

    state, outbound = engine.create_and_start(load_contract(args.contract), args.run_id)
    for message in outbound:
        bus.send(message)
    log("run created", {"run_id": args.run_id, "stage": state["stage"], "workdir": str(workdir)})

    ladder = [float(value) for value in args.qps_ladder.split(",") if value.strip()]
    cycle = {"inner": 0}

    for step in range(1, args.max_steps + 1):
        pending = mailbox.peek("mainAgent", limit=1)
        if not pending:
            log("idle", {"step": step, "note": "mainAgent mailbox empty"})
            break
        action = pending[0]

        log(
            f"step {step}: mainAgent received",
            {
                "kind": action.kind.value,
                "message_type": action.message_type,
                "operation": action.payload.get("operation"),
                "interaction_kind": action.payload.get("interaction_kind"),
                "task_id": action.task_id,
            },
        )

        if action.message_type == "control.stop":
            mailbox.acknowledge("mainAgent", action.message_id)
            log("STOPPED", {"reason": action.payload.get("reason")})
            break

        if action.message_type == "subagent.task":
            started = MessageEnvelope(
                kind=MessageKind.EVENT,
                message_type="subagent.started",
                run_id=action.run_id,
                actor="mainAgent",
                recipient="workflow",
                task_id=action.task_id,
                session_id=action.session_id,
                correlation_id=action.message_id,
                causation_id=action.message_id,
                payload={"role": action.payload["role"]},
            )
            bus.send(started)

        reply = reply_for(action, cycle, ladder)
        if reply is None:
            mailbox.acknowledge("mainAgent", action.message_id)
            continue
        receipt = bus.send(reply)
        mailbox.acknowledge("mainAgent", action.message_id)
        log("mainAgent answered", {"sent": reply.message_type, "receipt": receipt.to_dict()})
    else:
        print(f"\n!! stopped after {args.max_steps} steps without reaching control.stop")

    final = engine.get_state(args.run_id)
    print("\n" + (state_root / args.run_id / "progress.md").read_text(encoding="utf-8"))
    log(
        "final state",
        {
            "status": final["status"],
            "stage": final["stage"],
            "cycle": final["cycle"],
            "stop_reason": final["stop_reason"],
            "experiments": len(final["experiments"]),
            "experiences": len(final["experiences"]),
        },
    )
    if not args.keep:
        print(f"\n(scratch dir kept for inspection: {workdir})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
