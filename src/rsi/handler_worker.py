"""文件职责：为一个收件人邮箱运行一次 handler worker——认领消息、执行 handler、把结果落回邮箱并记录 worker 自己的事故。

One-shot worker for recipient-named Python message handlers.

Started by `post_send` for every send (once per message for a `parallel` recipient). A serial
mailbox gets one worker at a time, which drains the mailbox in order under the mailbox lock; a
parallel one gets a worker per message, each claiming its own message and starting on it at once.

《管》: 对某个邮箱执行 handler、把结果落回邮箱（ack / 重试 / 死信）、写 worker 自己的事故记录。
《不管》: 回执内容怎么判、消息该不该重发、流程走到哪一步——这些是 workflow（"回执必须有人接"）
和模块的事。
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import traceback
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

from .handler import HandlerContext, HandlerResult, ModuleFailure, PermanentMessageError, stable_message_id
from .incident import BYPASS, FATAL, RETRYABLE, Incident, IncidentLog
from .mailbox import FileMailbox
from .messages import MessageEnvelope, MessageKind
from .post_send import MessageBus, PostSendRegistry, worker_lock
from .filelock import FileLock


def _load_entrypoint(entrypoint: str) -> Callable[..., HandlerResult]:
    """把 package.module:function 形式的入口字符串导入成可调用对象。"""
    module_name, function_name = entrypoint.split(":", 1)
    function = getattr(importlib.import_module(module_name), function_name)
    if not callable(function):
        raise TypeError(f"handler entrypoint is not callable: {entrypoint}")
    return function


def _failure_envelope(source: MessageEnvelope, error: Any, error_type: str | None = None) -> MessageEnvelope:
    """构造一条 failed 事件，告诉请求方这次调用失败了、不必再等回执。做法：从异常取类型与文本，带上原消息的 call_id，把来源的 actor 与 recipient 对调后组装事件。

    Tell the requester its call failed, so it never waits for a reply that will not come."""
    if isinstance(error, BaseException):
        error_type = error_type or type(error).__name__
        error = str(error)
    payload: dict[str, Any] = {"error": str(error), "error_type": error_type or "Error"}
    token = source.payload.get("call_id") if isinstance(source.payload, dict) else None
    if isinstance(token, str) and token:
        payload["call_id"] = token
    return MessageEnvelope(
        kind=MessageKind.EVENT,
        message_type=f"{source.message_type}.failed",
        run_id=source.run_id,
        task_id=source.task_id,
        session_id=source.session_id,
        correlation_id=source.message_id,
        causation_id=source.message_id,
        actor=source.recipient,
        recipient=source.actor,
        payload=payload,
    )


def _record(
    mailbox: FileMailbox,
    *,
    severity: str,
    source: str,
    action: str,
    error: str,
    error_type: str,
    impact: str,
    next_step: str,
    message: MessageEnvelope | None = None,
    attempt: int | None = None,
    max_attempts: int | None = None,
    detail: dict[str, Any] | None = None,
) -> Incident:
    """写一条 engine 看不到的事故，例如崩溃、死信、启动失败。

    Write what the engine cannot see: crashes, dead letters, startup failures.

    A module failure is *not* recorded here — it is answered to the requester, and the
    requester (the engine) decides what it means and tells the user itself.
    """
    return IncidentLog(mailbox.root / "incidents.jsonl").append(
        Incident(
            severity=severity,  # type: ignore[arg-type]
            source=source,
            action=action,
            error=error,
            error_type=error_type,
            impact=impact,
            next_step=next_step,
            run_id=message.run_id if message else None,
            message_type=message.message_type if message else None,
            call_id=str(message.payload.get("call_id") or "") or None if message else None,
            attempt=attempt,
            max_attempts=max_attempts,
            detail=dict(detail or {}),
        )
    )


def _validated_outbound(source: MessageEnvelope, outbound: list[MessageEnvelope]) -> None:
    """校验 handler 产出的消息都由 HandlerContext.outbound 生成、关联原消息且 message_id 可重放。做法：逐条检查 handler_key、causation_id 与稳定 message_id，任一不符就抛 RuntimeError。"""
    for message in outbound:
        key = message.extensions.get("handler_key")
        if not isinstance(key, str) or not key:
            raise RuntimeError("outbound messages must be created with HandlerContext.outbound")
        if message.causation_id != source.message_id:
            raise RuntimeError("outbound causation_id must reference the source message")
        if message.message_id != stable_message_id(source.message_id, key):
            raise RuntimeError("outbound message_id is not replay-stable")


def _error(message: str, **details: Any) -> None:
    """往 stderr 打一行 JSON 错误。"""
    print(json.dumps({"error": message, **details}, ensure_ascii=False), file=sys.stderr)


def _default_runs_root(mailbox_root: str | Path) -> Path:
    """由邮箱目录推出默认的 runs 根目录，即邮箱父目录下的 flow_runs。

    `<workdir>/.rsi/flow_runs` for a mailbox at `<workdir>/.rsi/mailbox`.

    The roots are normally exported by `python -m rsi.flow`; this keeps a worker started by any
    other sender from falling back to a state directory next to the code.
    """
    return Path(mailbox_root).resolve().parent / "flow_runs"


def main(argv: list[str] | None = None) -> int:
    """worker 命令行入口：解析参数后跑一次处理，未捕获异常时记事故并返回退出码 3。做法：设置默认 runs_root、构造邮箱并调用 _run；任何异常都尽力写一条 worker_crashed 事故，打印错误后返回 3。"""
    parser = argparse.ArgumentParser(prog="python -m rsi.handler_worker")
    parser.add_argument("--config", required=True)
    parser.add_argument("--mailbox-root", required=True)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--max-message-bytes", type=int, required=True)
    args = parser.parse_args(argv)

    os.environ.setdefault("RSI_FLOW_RUNS_ROOT", str(_default_runs_root(args.mailbox_root)))
    config_file = Path(args.config).resolve()
    mailbox = FileMailbox(args.mailbox_root, max_message_bytes=args.max_message_bytes)
    try:
        return _run(args, config_file, mailbox)
    except Exception as error:  # noqa: BLE001 - a crashed worker must still leave a trace
        # The worker died before or between messages: the mailbox keeps the message, but
        # nobody would ever know why it is not moving. Say so, then fail loudly.
        try:
            _record(
                mailbox,
                severity=RETRYABLE,
                source=args.recipient,
                action="worker_crashed",
                error=f"{type(error).__name__}: {error}",
                error_type=type(error).__name__,
                impact="该模块的这条消息没有被处理，仍在邮箱里等待",
                next_step="无需操作，下次触发会重试；反复出现请查 handler.log",
                detail={"traceback": traceback.format_exc()[-4000:]},
            )
        except OSError:
            pass
        _error("worker crashed", recipient=args.recipient, detail=f"{type(error).__name__}: {error}")
        return 3


def _run(args: argparse.Namespace, config_file: Path, mailbox: FileMailbox) -> int:
    """校验收件人注册并加载 handler，再按串行或并行方式处理邮箱。做法：从注册表取注册信息，未注册或 entrypoint 导入失败都记致命事故并返回 2；成功后按 parallel 选择 _claim_messages 或 _serial_messages，最后打印处理结果。"""
    registry = PostSendRegistry.from_file(config_file)
    registration = registry.get(args.recipient)
    if registration is None:
        _record(
            mailbox,
            severity=FATAL,
            source=args.recipient,
            action="rejected",
            error=f"recipient {args.recipient} is not registered in {config_file.name}",
            error_type="UnregisteredRecipient",
            impact="发给这个邮箱的消息永远不会被处理",
            next_step="需人工介入：检查 handlers.json 里的注册名",
        )
        _error("recipient is not registered", recipient=args.recipient)
        return 2
    try:
        handler = _load_entrypoint(registration.entrypoint)
    except Exception as error:  # noqa: BLE001 - import errors are the most common startup failure
        _record(
            mailbox,
            severity=FATAL,
            source=args.recipient,
            action="rejected",
            error=f"handler {registration.entrypoint} could not be loaded: {type(error).__name__}: {error}",
            error_type=type(error).__name__,
            impact="这个模块每次启动都会失败，消息会一直堆在邮箱里",
            next_step="需人工介入：修正 entrypoint 或其依赖",
        )
        _error("handler entrypoint could not be loaded", recipient=args.recipient, detail=str(error))
        return 2
    bus = MessageBus(mailbox, registry, config_file)
    processed: list[dict[str, Any]] = []
    # Two ways to work a mailbox. Serial: one worker holds the mailbox while it drains it in order.
    # Parallel: one process per message, each taking its own message and starting on it at once.
    if registration.parallel:
        code = _claim_messages(args.recipient, config_file, mailbox, bus, registration, handler, processed)
    else:
        code = _serial_messages(args.recipient, config_file, mailbox, bus, registration, handler, processed)
    print(json.dumps({"processed": processed, "remaining": mailbox.unread_count(args.recipient)}, ensure_ascii=False))
    return code


def _serial_messages(
    recipient: str,
    config_file: Path,
    mailbox: FileMailbox,
    bus: MessageBus,
    registration: Any,
    handler: Callable[..., HandlerResult],
    processed: list[dict[str, Any]],
) -> int:
    """串行处理邮箱：独占邮箱锁，按顺序逐条处理消息，遇重试就停下。做法：先取邮箱锁，等不到说明已有 worker 在处理就直接返回 0；再循环取一条消息、记一次尝试，超过上限就收尾成死信，否则执行 handler，结果是 retry 时返回 1。

    A mailbox worked through one message at a time, in order, by one worker at a time."""
    with ExitStack() as held:
        try:
            held.enter_context(FileLock(worker_lock(mailbox, recipient), timeout=registration.timeout))
        except TimeoutError:
            # The worker already on this mailbox was still busy when the wait ran out. That is not a
            # crash: the mail stays, and that worker takes it once it is done with what is ahead.
            print(json.dumps({"busy": recipient, "remaining": mailbox.unread_count(recipient)}, ensure_ascii=False))
            return 0
        while True:
            # Invalid records are dead-lettered by the mailbox so one bad record
            # can never block the queue head.
            pending = mailbox.peek(recipient, limit=1, on_invalid="dead_letter")
            if not pending:
                return 0
            message = pending[0]
            attempt = mailbox.record_attempt(recipient, message.message_id)
            if attempt > registration.max_attempts:
                processed.append(_settle_exhausted(mailbox, bus, recipient, message, registration, attempt, in_order=True))
                continue
            outcome, entry = _handle_one(
                mailbox, bus, recipient, config_file, registration, handler, message, attempt, in_order=True
            )
            processed.append(entry)
            if outcome == "retry":
                return 1


def _claim_messages(
    recipient: str,
    config_file: Path,
    mailbox: FileMailbox,
    bus: MessageBus,
    registration: Any,
    handler: Callable[..., HandlerResult],
    processed: list[dict[str, Any]],
) -> int:
    """并行处理邮箱：每个进程认领一条没人处理的消息各自执行。做法：循环 claim_next 认领消息，超次数的收尾成死信，否则执行 handler，最后释放认领；遇到 retry 就放回消息并返回 1。

    A mailbox that handles its messages in parallel: every message starts a worker of its own.

    Each process takes the first message nobody is on (its own lock keeps the others off it) and
    works on it alone; a message arriving starts another process. Nothing waits for a turn.
    """
    while True:
        claim = mailbox.claim_next(recipient)
        if claim is None:
            return 0
        message = claim.message
        try:
            if claim.attempt > registration.max_attempts:
                # The process that took this one died without answering; retrying is over.
                processed.append(
                    _settle_exhausted(mailbox, bus, recipient, message, registration, claim.attempt, in_order=False)
                )
                continue
            outcome, entry = _handle_one(
                mailbox, bus, recipient, config_file, registration, handler, message, claim.attempt, in_order=False
            )
            processed.append(entry)
        finally:
            claim.release()
        if outcome == "retry":
            mailbox.release_claim(recipient, message.message_id)  # left where it is, to be retried
            return 1


def _handle_one(
    mailbox: FileMailbox,
    bus: MessageBus,
    recipient: str,
    config_file: Path,
    registration: Any,
    handler: Callable[..., HandlerResult],
    message: MessageEnvelope,
    attempt: int,
    *,
    in_order: bool,
) -> tuple[str, dict[str, Any]]:
    """对一条消息执行 handler 并把结果结算进邮箱，返回 ack/reject/retry 与处理记录。做法：构造 HandlerContext 调 handler，按 ModuleFailure、PermanentMessageError、其他异常以及 handler 自己要求的 reject/retry 分别结算，其他异常在次数用完时拒收、否则留着重试。

    Run the handler on one message and settle it in the mailbox.

    Returns `("ack" | "reject" | "retry", entry)`; `retry` means the message stays where it is,
    with attempts left, for the next trigger. Whether the mailbox may be acknowledged out of order
    is the caller's business (`in_order`).
    """
    context = HandlerContext(
        bus=bus,
        mailbox=mailbox,
        recipient=recipient,
        source=message,
        settings=dict(registration.settings),
        config_file=config_file,
        attempt=attempt,
    )
    try:
        result = handler(message, context)
        if not isinstance(result, HandlerResult):
            raise TypeError("handler must return HandlerResult")
        _validated_outbound(message, result.outbound)
        for outbound in result.outbound:
            bus.send(outbound)
    except ModuleFailure as error:
        # The request was fine; the attempt failed. Answer the requester instead of
        # dead-lettering, otherwise it waits forever for a reply that never comes.
        reply = _failure_envelope(message, str(error), type(error).__name__)
        bus.send(context.outbound(reply, f"failure:{reply.recipient}:{reply.message_type}"))
        mailbox.acknowledge(recipient, message.message_id, in_order=in_order)
        return "ack", {
            "message_id": message.message_id,
            "disposition": "failed",
            "error": str(error),
            "outbound": [reply.message_id],
        }
    except PermanentMessageError as error:
        # The message itself is broken, but somebody may still be waiting for a reply.
        _answer_failure(mailbox, bus, message, str(error), type(error).__name__, registration, attempt, in_order=in_order)
        mailbox.reject(recipient, message.message_id, str(error), handler=registration.entrypoint, in_order=in_order)
        return "reject", {"message_id": message.message_id, "disposition": "reject"}
    except Exception as error:  # handler failure leaves the message retryable
        if _answer_last_attempt(
            mailbox,
            bus,
            recipient,
            message,
            registration,
            attempt,
            f"{type(error).__name__}: {error}",
            in_order=in_order,
        ):
            return "reject", {"message_id": message.message_id, "disposition": "reject", "reason": "max_attempts"}
        mailbox.record_error(recipient, message.message_id, f"{type(error).__name__}: {error}")
        _record(
            mailbox,
            severity=RETRYABLE,
            source=recipient,
            action="retrying",
            error=f"{type(error).__name__}: {error}",
            error_type=type(error).__name__,
            impact="这条消息处理失败，仍在邮箱里等待重试",
            next_step="无需操作；下次这个邮箱收到消息时重试，重试次数用完会通知请求方",
            message=message,
            attempt=attempt,
            max_attempts=registration.max_attempts,
        )
        _error("handler failed", recipient=recipient, message_id=message.message_id, attempt=attempt, detail=f"{type(error).__name__}: {error}")
        return "retry", {"message_id": message.message_id, "disposition": "retry"}

    if result.disposition == "reject":
        reason = result.reason or "handler rejected message"
        _answer_failure(mailbox, bus, message, reason, "HandlerRejected", registration, attempt, in_order=in_order)
        mailbox.reject(recipient, message.message_id, reason, handler=registration.entrypoint, in_order=in_order)
        return "reject", {"message_id": message.message_id, "disposition": "reject"}
    if result.disposition == "retry":
        reason = result.reason or "handler requested retry"
        if _answer_last_attempt(mailbox, bus, recipient, message, registration, attempt, reason, in_order=in_order):
            return "reject", {"message_id": message.message_id, "disposition": "reject", "reason": "max_attempts"}
        mailbox.record_error(recipient, message.message_id, reason)
        _record(
            mailbox,
            severity=RETRYABLE,
            source=recipient,
            action="retrying",
            error=reason,
            error_type="HandlerRetry",
            impact="这条消息处理失败，仍在邮箱里等待重试",
            next_step="无需操作；下次这个邮箱收到消息时重试，重试次数用完会通知请求方",
            message=message,
            attempt=attempt,
            max_attempts=registration.max_attempts,
        )
        _error("handler requested retry", recipient=recipient, message_id=message.message_id, attempt=attempt, detail=result.reason)
        return "retry", {"message_id": message.message_id, "disposition": "retry"}
    mailbox.acknowledge(recipient, message.message_id, in_order=in_order)
    return "ack", {"message_id": message.message_id, "disposition": "ack", "outbound": [item.message_id for item in result.outbound]}


def _settle_exhausted(
    mailbox: FileMailbox,
    bus: MessageBus,
    recipient: str,
    message: MessageEnvelope,
    registration: Any,
    attempt: int,
    *,
    in_order: bool,
) -> dict[str, Any]:
    """worker 在这条消息上耗尽尝试次数：通知请求方并把它移进死信。

    A worker died on this message and spent its attempts without answering.

    Retrying is over: tell the requester, so it stops waiting, and say why.
    """
    reason = f"exceeded max_attempts={registration.max_attempts}"
    _answer_failure(mailbox, bus, message, reason, "MaxAttemptsExceeded", registration, attempt, in_order=in_order)
    mailbox.reject(recipient, message.message_id, reason, handler=registration.entrypoint, in_order=in_order)
    return {"message_id": message.message_id, "disposition": "reject", "reason": "max_attempts"}


def _answer_last_attempt(
    mailbox: FileMailbox,
    bus: MessageBus,
    recipient: str,
    message: MessageEnvelope,
    registration: Any,
    attempt: int,
    cause: str,
    *,
    in_order: bool = True,
) -> bool:
    """在最后一次尝试失败时当场结算这条消息，避免错误原因丢失。做法：尝试次数没到上限返回 False；到上限就回一条带原因的失败回执并拒收，返回 True。

    The handler failed on an attempt that no retry is allowed after: settle the message now.

    Such a message used to be left in the mailbox and was only answered when some later message
    happened to wake this mailbox — by then the real error was lost ("exceeded max_attempts").
    Answer now, while the cause is known, and move on to the next message: every message counts
    its own attempts, so nothing of this one rubs off on the ones behind it.

    Returns False when attempts are left: the message then stays where it is, to be retried.
    """
    if attempt < registration.max_attempts:
        return False
    reason = f"exceeded max_attempts={registration.max_attempts}: {cause}"
    _answer_failure(
        mailbox, bus, message, reason, "MaxAttemptsExceeded", registration, attempt, in_order=in_order
    )
    mailbox.reject(recipient, message.message_id, reason, handler=registration.entrypoint, in_order=in_order)
    return True


def _answer_failure(
    mailbox: FileMailbox,
    bus: MessageBus,
    message: MessageEnvelope,
    reason: str,
    error_type: str,
    registration: Any,
    attempt: int,
    *,
    in_order: bool = True,
) -> None:
    """消息进死信前先回一条失败回执，别让请求方一直等。做法：尽力发送失败事件并判断这是否是一条带 call_id 的调用，只有 MaxAttemptsExceeded 且没能告知一个带 call_id 的调用者时才记 fatal，其余记 bypass，然后写入事故日志。

    A dead-lettered message produces no reply at all — so answer before rejecting.

    Whoever sent it is waiting for something that will never arrive; without this the
    caller hangs and the user sees a stalled run instead of a failure.

    The requester is told first. How serious the failure then is, is for the requester to say:
    a request that carries a `call_id` is answered to a caller that waits for it and judges it
    (the workflow: one failed experiment is not a dead run), so the record made here stays
    informational. FATAL is for when nobody could be told. A reply to a call carries the same
    `call_id` but is nobody's request: for a reply the old rule stands.
    """
    try:
        bus.send(_failure_envelope(message, reason, error_type))
        answered = True
    except Exception as error:  # noqa: BLE001
        answered = False
        _error("could not answer the requester", recipient=message.recipient, detail=str(error))
    is_call = (
        message.kind == MessageKind.COMMAND and isinstance(message.payload, dict) and bool(message.payload.get("call_id"))
    )
    fatal = error_type == "MaxAttemptsExceeded" and not (answered and is_call)
    try:
        _record(
            mailbox,
            severity=FATAL if fatal else BYPASS,
            source=message.recipient,
            action="dead_lettered",
            error=reason,
            error_type=error_type,
            impact="这条消息已进死信，不会再被处理",
            next_step="需人工介入：修好发送方或消息内容后重发" if fatal else "无需操作",
            message=message,
            attempt=attempt,
            max_attempts=registration.max_attempts,
        )
    except OSError:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
