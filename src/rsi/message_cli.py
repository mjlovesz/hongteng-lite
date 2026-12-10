"""文件职责：提供独立的 readmsg/sendmsg/ackmsg 命令行入口，直接操作文件邮箱收发与确认消息。

Standalone readmsg/sendmsg/ackmsg commands for the file mailbox transport.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .mailbox import DEFAULT_MAX_MESSAGE_BYTES, FileMailbox, InvalidMessageError, direct_message
from .messages import MessageEnvelope
from .post_send import DeliveryError, MessageBus

# `src/rsi/message_cli.py` -> repository root; handlers.json is code-level config and stays there.
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_handlers() -> str:
    """返回处理器注册表文件路径：优先环境变量 RSI_HANDLERS_FILE，否则用仓库根目录的 handlers.json。"""
    return os.environ.get("RSI_HANDLERS_FILE") or str(_REPO_ROOT / "handlers.json")


def _print(messages: list[MessageEnvelope]) -> None:
    """把消息列表按信封字典形式序列化成 JSON 数组打印到标准输出。"""
    print(json.dumps([message.to_dict() for message in messages], ensure_ascii=False, indent=2))


def _mailbox_args(parser: argparse.ArgumentParser) -> None:
    """给参数解析器加上 --root、--namespace 与 --max-message-bytes 三个公共选项。"""
    parser.add_argument(
        "--root",
        help="mailbox root, i.e. <workdir>/.rsi/mailbox; defaults to $RSI_MAILBOX_ROOT",
    )
    parser.add_argument("--namespace", help="project/environment mailbox namespace")
    parser.add_argument("--max-message-bytes", type=int, default=DEFAULT_MAX_MESSAGE_BYTES)


def _mailbox_root(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    """取得邮箱根目录：来自 --root 或 RSI_MAILBOX_ROOT，都没有时报参数错误。

    A mailbox root is never guessed: without one these commands would write next to the code.
    """
    root = args.root or os.environ.get("RSI_MAILBOX_ROOT")
    if not root:
        parser.error("mailbox root is required: pass --root <workdir>/.rsi/mailbox or set RSI_MAILBOX_ROOT")
    return root


def readmsg_main(argv: list[str] | None = None) -> int:
    """readmsg 命令入口：从指定角色邮箱读取未读消息并打印。做法：解析参数后据 --consume 选择 consume 或 peek；非 strict 模式先记录死信条数、读完再报告新增死信；遇到无效消息则输出错误 JSON 并返回 1。
    """
    parser = argparse.ArgumentParser(prog="readmsg.py")
    parser.add_argument("role", help="mailbox role, for example mainAgent")
    parser.add_argument("mode", nargs="?", default="nowait", choices=["nowait", "wait"])
    parser.add_argument("--timeout", type=float, help="wait timeout in seconds; default is unlimited")
    parser.add_argument("--poll-interval", type=float, default=0.1)
    parser.add_argument("--limit", type=int, help="maximum number of unread messages")
    parser.add_argument(
        "--consume",
        action="store_true",
        help="advance the cursor for the returned messages; default is peek so a crash cannot lose them",
    )
    parser.add_argument("--peek", action="store_true", help="deprecated alias; reading already peeks by default")
    parser.add_argument("--run-id", help="only return messages belonging to this run")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail on an invalid record instead of moving it to the dead-letter log",
    )
    _mailbox_args(parser)
    args = parser.parse_args(argv)
    mailbox = FileMailbox(
        _mailbox_root(parser, args), namespace=args.namespace, max_message_bytes=args.max_message_bytes
    )
    reader = mailbox.consume if args.consume else mailbox.peek
    on_invalid = "raise" if args.strict else "dead_letter"
    before = 0 if args.strict else len(mailbox.dead_letters(args.role))
    try:
        messages = reader(
            args.role,
            limit=args.limit,
            wait=args.mode == "wait",
            timeout=args.timeout,
            poll_interval=args.poll_interval,
            run_id=args.run_id,
            on_invalid=on_invalid,
        )
    except InvalidMessageError as error:
        print(json.dumps({
            "error": "invalid_message",
            "role": error.role,
            "message_id": error.message_id,
            "reason": error.reason,
            "record": error.record,
        }, ensure_ascii=False, indent=2))
        return 1
    if not args.strict:
        evicted = len(mailbox.dead_letters(args.role)) - before
        if evicted:
            print(
                json.dumps(
                    {
                        "evicted_invalid": evicted,
                        "dead_letter": str(mailbox.dead_letter_path(args.role)),
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
    _print(messages)
    return 0


def ackmsg_main(argv: list[str] | None = None) -> int:
    """ackmsg 命令入口：确认或拒绝指定角色邮箱中的一条消息。做法：先校验 --reject/--reason/--reject-head 与 message_id 的组合，再调用 reject 移入死信或调用 acknowledge 推进游标，最后打印结果 JSON。
    """
    parser = argparse.ArgumentParser(prog="ackmsg.py")
    parser.add_argument("role")
    parser.add_argument("message_id", nargs="?")
    parser.add_argument("--reject", action="store_true", help="move the message to dead_letter.jsonl")
    parser.add_argument("--reject-head", action="store_true", help="reject the oldest record even without a message_id")
    parser.add_argument("--reason", help="required with --reject")
    parser.add_argument("--handler", help="handler rejecting the message")
    _mailbox_args(parser)
    args = parser.parse_args(argv)
    if args.reject and not args.reason:
        parser.error("--reject requires --reason")
    if not args.reject and (args.reject_head or not args.message_id):
        parser.error("acknowledgement requires message_id")
    if args.reject and args.message_id is None and not args.reject_head:
        parser.error("--reject requires message_id or --reject-head")
    mailbox = FileMailbox(
        _mailbox_root(parser, args), namespace=args.namespace, max_message_bytes=args.max_message_bytes
    )
    if args.reject:
        dead_letter = mailbox.reject(args.role, args.message_id, args.reason, handler=args.handler)
        print(json.dumps({"rejected": True, "role": args.role, "dead_letter": dead_letter}, ensure_ascii=False))
    else:
        mailbox.acknowledge(args.role, args.message_id)
        print(json.dumps({"acknowledged": True, "role": args.role, "message_id": args.message_id}, ensure_ascii=False))
    return 0


def sendmsg_main(argv: list[str] | None = None) -> int:
    """sendmsg 命令入口：用 --context 或完整信封文件发送一条消息。做法：要求 context 与 file 二选一，context 模式构造 agent.message，file 模式解析信封并校验 --to 与收件人一致；最后经 MessageBus 投递，失败时打印回执与错误并返回 1。
    """
    parser = argparse.ArgumentParser(prog="sendmsg.py")
    parser.add_argument("--to", help="destination mailbox; required with --context")
    parser.add_argument("--from", dest="sender", default="user")
    parser.add_argument("--context", help="plain context wrapped in an agent.message envelope")
    parser.add_argument("--file", help="complete MessageEnvelope JSON file, or - for stdin")
    parser.add_argument("--run-id", default="global")
    parser.add_argument("--handlers", default=_default_handlers(), help="recipient-to-handler registry")
    _mailbox_args(parser)
    args = parser.parse_args(argv)
    if bool(args.context) == bool(args.file):
        parser.error("provide exactly one of --context or --file")
    if args.context:
        if not args.to:
            parser.error("--context requires --to")
        message = direct_message(to=args.to, context=args.context, sender=args.sender, run_id=args.run_id)
    else:
        raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        message = MessageEnvelope.from_dict(json.loads(raw))
        if args.to and args.to != message.recipient:
            parser.error("--to must match the envelope recipient; create a new envelope to route elsewhere")
    mailbox = FileMailbox(
        _mailbox_root(parser, args), namespace=args.namespace, max_message_bytes=args.max_message_bytes
    )
    bus = MessageBus(mailbox, config_file=args.handlers)
    try:
        receipt = bus.send(message)
    except DeliveryError as error:
        # Delivery is durable even when the non-resident handler fails.
        print(json.dumps({**error.receipt.to_dict(), "processed": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(receipt.to_dict(), ensure_ascii=False))
    return 0
