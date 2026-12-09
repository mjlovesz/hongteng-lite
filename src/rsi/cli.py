"""Management CLI; all outbound messages use the unified message bus."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from . import simpleyaml
from .contract import load_contract
from .knowledge import GitPublisher, KnowledgeStore
from .mailbox import DEFAULT_MAX_MESSAGE_BYTES, FileMailbox
from .messages import MessageEnvelope
from .post_send import DeliveryError, MessageBus
from .report import render_report
from .state import FileRunRepository
from .workflow import WorkflowEngine


def _engine(args: argparse.Namespace) -> WorkflowEngine:
    return WorkflowEngine(FileRunRepository(args.root), knowledge=KnowledgeStore(args.knowledge))


def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _bus(args: argparse.Namespace) -> MessageBus:
    mailbox = FileMailbox(
        args.mailbox,
        namespace=args.namespace,
        max_message_bytes=args.max_message_bytes,
    )
    return MessageBus(mailbox, config_file=args.handlers)


def _deliver(args: argparse.Namespace, message: MessageEnvelope) -> dict[str, Any]:
    try:
        return _bus(args).send(message).to_dict()
    except DeliveryError as error:
        _print({**error.receipt.to_dict(), "processed": False, "error": str(error)})
        raise SystemExit(1) from error


def _send_command(
    args: argparse.Namespace, message_type: str, payload: dict[str, Any], key: str
) -> dict[str, Any]:
    command = MessageEnvelope.command(
        run_id=args.run_id,
        message_type=message_type,
        payload=payload,
        idempotency_key=key,
        actor="user",
        recipient=args.workflow,
    )
    return _deliver(args, command)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rsi")
    parser.add_argument("--root", default=".rsi/runs", help="run state directory")
    parser.add_argument("--knowledge", default=".rsi/knowledge", help="experience Markdown directory")
    parser.add_argument("--mailbox", default=".rsi/mailbox", help="file mailbox directory")
    parser.add_argument("--namespace", help="project/environment mailbox namespace")
    parser.add_argument("--handlers", default="handlers.json", help="recipient-to-handler registry")
    parser.add_argument("--workflow", default="workflow", help="registered workflow mailbox name")
    parser.add_argument("--max-message-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES)
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="create a run and deliver its first messages")
    create.add_argument("--contract", required=True)
    create.add_argument("--run-id")

    command_parser = commands.add_parser("command", help="send a structured human command to workflow")
    command_parser.add_argument("--run-id", required=True)
    command_parser.add_argument("--type", required=True)
    command_parser.add_argument("--payload", required=True, help="JSON/YAML object file")
    command_parser.add_argument("--idempotency-key", required=True)

    show = commands.add_parser("show", help="show persisted run state")
    show.add_argument("--run-id", required=True)

    review = commands.add_parser("review", help="send an experience review decision")
    review.add_argument("--run-id", required=True)
    review.add_argument("--decision", choices=["accept", "reject"], required=True)
    review.add_argument("--experience-id", action="append", dest="experience_ids")
    review.add_argument("--reviewer", default="user")

    publish = commands.add_parser("publish", help="commit one accepted experience to a Git repository")
    publish.add_argument("--repository", required=True)
    publish.add_argument("--experience-id", required=True)

    report = commands.add_parser("report", help="render an HTML run report")
    report.add_argument("--run-id", required=True)
    report.add_argument("--output", required=True)

    args = parser.parse_args(argv)
    engine = _engine(args)
    if args.command == "create":
        state = engine.create_run(load_contract(args.contract), args.run_id)
        deliveries = [_deliver(args, message) for message in engine.start(state.run_id)]
        _print({"run_id": state.run_id, "deliveries": deliveries})
    elif args.command == "command":
        payload = simpleyaml.safe_load(Path(args.payload).read_text(encoding="utf-8"))
        _print(_send_command(args, args.type, payload, args.idempotency_key))
    elif args.command == "show":
        _print(engine.get_state(args.run_id).to_dict())
    elif args.command == "review":
        _print(
            _send_command(
                args,
                "review.submit",
                {
                    "decision": args.decision,
                    "experience_ids": args.experience_ids,
                    "reviewer": args.reviewer,
                },
                f"review-{args.run_id}-{args.decision}-{'-'.join(args.experience_ids or ['current'])}",
            )
        )
    elif args.command == "publish":
        path = GitPublisher(KnowledgeStore(args.knowledge), args.repository).publish(args.experience_id)
        print(path)
    elif args.command == "report":
        print(render_report(engine.get_state(args.run_id), args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
