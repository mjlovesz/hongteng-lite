"""文件职责：统一发送入口与按收件人名注册的非常驻 handler 注册表——先落盘消息，再按注册决定是否拉起子进程处理。

Unified message bus and recipient-named non-resident handler registry."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .filelock import FileLock
from .mailbox import FileMailbox
from .messages import MessageEnvelope

_ACTIVE_RECIPIENTS = "RSI_ACTIVE_RECIPIENTS"


class PostSendError(RuntimeError):
    pass


class DeliveryError(PostSendError):
    def __init__(self, message: str, receipt: "DeliveryReceipt") -> None:
        """记下投递失败对应的回执，供调用方判断消息是否已落盘。"""
        super().__init__(message)
        self.receipt = receipt


@dataclass(frozen=True, slots=True)
class HandlerRegistration:
    entrypoint: str
    settings: dict[str, Any] = field(default_factory=dict)
    timeout: float = 300.0
    max_attempts: int = 5
    mode: str = "sync"
    parallel: bool = False
    """Whether this recipient's messages are handled in parallel: every message starts a worker
    of its own at once, instead of queueing behind the one before it. For a module whose work is
    self-contained per message (eval: one measurement of one experiment)."""


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    delivered: bool
    appended: bool
    recipient: str
    message_id: str
    triggered: bool = False
    handler: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """把投递回执转成字典。"""
        return {
            "delivered": self.delivered,
            "appended": self.appended,
            "to": self.recipient,
            "message_id": self.message_id,
            "triggered": self.triggered,
            "handler": self.handler,
            "reason": self.reason,
        }


class PostSendRegistry:
    """Exact recipient-name registry; unregistered recipients are external consumers."""

    def __init__(self) -> None:
        """初始化一张空的收件人注册表。"""
        self._handlers: dict[str, HandlerRegistration] = {}

    def register(self, recipient: str, registration: HandlerRegistration) -> None:
        """登记一个收件人的 handler，收件人名不能为空。"""
        if not recipient:
            raise ValueError("recipient must be non-empty")
        self._handlers[recipient] = registration

    def get(self, recipient: str) -> HandlerRegistration | None:
        """按收件人名取注册信息，没有则返回 None。"""
        return self._handlers.get(recipient)

    def items(self) -> dict[str, HandlerRegistration]:
        """返回全部注册信息的副本，按收件人名索引。

        Every registration by recipient name (used to hand the engine its deadlines)."""
        return dict(self._handlers)

    def __contains__(self, recipient: str) -> bool:
        """判断某个收件人是否已注册。"""
        return recipient in self._handlers

    @classmethod
    def from_file(cls, path: str | Path) -> "PostSendRegistry":
        """从一个 version 为 2 的 handlers.json 构造注册表，逐项校验字段。做法：文件不存在返回空表；否则校验版本与 handlers 结构，逐个收件人检查 entrypoint/settings/timeout/max_attempts/mode/parallel 并登记。"""
        config_file = Path(path)
        registry = cls()
        if not config_file.exists():
            return registry
        value = json.loads(config_file.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("version") != 2:
            raise PostSendError("handler config must be an object with version=2")
        handlers = value.get("handlers")
        if not isinstance(handlers, dict):
            raise PostSendError("handler config requires a handlers object")
        for recipient, item in handlers.items():
            if not isinstance(recipient, str) or not isinstance(item, dict):
                raise PostSendError("each handler must be an object keyed by recipient name")
            entrypoint = item.get("entrypoint")
            settings = item.get("settings", {})
            timeout = item.get("timeout", 300.0)
            max_attempts = item.get("max_attempts", 5)
            mode = item.get("mode", "sync")
            parallel = item.get("parallel", False)
            if not isinstance(entrypoint, str) or entrypoint.count(":") != 1:
                raise PostSendError(f"handler {recipient} requires entrypoint as package.module:function")
            if not isinstance(settings, dict):
                raise PostSendError(f"handler {recipient} settings must be an object")
            if not isinstance(timeout, (int, float)) or timeout <= 0:
                raise PostSendError(f"handler {recipient} timeout must be positive")
            if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
                raise PostSendError(f"handler {recipient} max_attempts must be a positive integer")
            if mode not in ("sync", "detached"):
                raise PostSendError(f"handler {recipient} mode must be sync or detached")
            if not isinstance(parallel, bool):
                raise PostSendError(f"handler {recipient} parallel must be a boolean")
            registry.register(
                recipient,
                HandlerRegistration(entrypoint, dict(settings), float(timeout), max_attempts, mode, parallel),
            )
        return registry


class MessageBus:
    """Single send facade: persist first, then trigger a registered Python handler."""

    def __init__(
        self,
        mailbox: FileMailbox,
        registry: PostSendRegistry | None = None,
        config_file: str | Path = "handlers.json",
        *,
        active_recipients: set[str] | None = None,
    ) -> None:
        """记住邮箱、注册表与配置文件，活跃收件人集合默认从环境变量读取。"""
        self.mailbox = mailbox
        self.registry = registry
        self.config_file = Path(config_file)
        self.active_recipients = set(active_recipients or _active_from_environment())
        self._detached: list[subprocess.Popen[bytes]] = []

    def _registration(self, recipient: str) -> HandlerRegistration | None:
        """取某个收件人的注册信息，注册表还没加载时先从配置文件加载。"""
        if self.registry is None:
            self.registry = PostSendRegistry.from_file(self.config_file)
        return self.registry.get(recipient)

    def send(self, message: MessageEnvelope) -> DeliveryReceipt:
        """发送一条消息：先落盘，再按注册决定是否触发 handler。做法：写入邮箱得到回执后取注册信息；未注册直接返回；串行收件人已有 worker 在跑时不再触发，其余情况调用 _trigger 拉起处理进程。"""
        appended = self.mailbox.send(message)
        receipt = DeliveryReceipt(True, appended, message.recipient, message.message_id)
        try:
            registration = self._registration(message.recipient)
        except PostSendError as error:
            raise DeliveryError(f"handler registry is invalid: {error}", receipt) from error
        if registration is None:
            return DeliveryReceipt(True, appended, message.recipient, message.message_id, reason="recipient_not_registered")
        active_key = _active_key(self.mailbox, message.recipient)
        # A parallel recipient has one worker per message, so "a worker of this mailbox is running"
        # says nothing about this message: every send starts one.
        if not registration.parallel and active_key in self.active_recipients:
            return DeliveryReceipt(
                True,
                appended,
                message.recipient,
                message.message_id,
                handler=registration.entrypoint,
                reason="recipient_worker_already_active",
            )
        self._trigger(registration, message.recipient, active_key, receipt)
        return DeliveryReceipt(
            True,
            appended,
            message.recipient,
            message.message_id,
            triggered=True,
            handler=registration.entrypoint,
            reason="detached" if registration.mode == "detached" else None,
        )

    def start_worker(self, recipient: str) -> bool:
        """不发送消息、直接为某个收件人拉起一个 worker 并立即返回。做法：取注册信息，未注册或串行邮箱已有活跃 worker 时返回 False，否则启动进程并返回 True。

        Start the handler of `recipient` without sending anything, and return at once.

        For a mailbox whose worker died with mail still in it: nothing but a new send to that
        recipient would ever start another one. False when there is no such handler, or when this
        process already stands in for its worker.
        """
        registration = self._registration(recipient)
        if registration is None:
            return False
        active_key = _active_key(self.mailbox, recipient)
        if not registration.parallel and active_key in self.active_recipients:
            return False
        self._start_process(recipient, active_key)
        return True

    def _trigger(
        self,
        registration: HandlerRegistration,
        recipient: str,
        active_key: str,
        receipt: DeliveryReceipt,
    ) -> None:
        """按注册方式触发 handler：并行或 detached 直接起进程，sync 则同步等待子进程结束。做法：parallel 或 detached 走 _start_process 立即返回；sync 用 subprocess.run 带超时执行，超时或非零退出码都抛 DeliveryError。"""
        if registration.parallel or registration.mode == "detached":
            # A parallel recipient never blocks the sender: one process per message, started now.
            self._start_process(recipient, active_key)
            return
        command, cwd, environment = self._launch(recipient, active_key)
        try:
            completed = subprocess.run(
                command,
                cwd=cwd,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=registration.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise DeliveryError(f"Python handler timed out for {recipient}: {registration.entrypoint}", receipt) from error
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()[-2000:]
            raise DeliveryError(
                f"Python handler failed for {recipient} with exit code {completed.returncode}: {detail}",
                receipt,
            )

    def _start_process(self, recipient: str, active_key: str) -> None:
        """拉起一个 worker 后立刻返回。

        Start a worker and come back at once: how a `detached` handler runs, and how a worker
        that died is started again."""
        command, cwd, environment = self._launch(recipient, active_key)
        self._spawn_detached(command, cwd, environment, recipient)

    def _launch(self, recipient: str, active_key: str) -> tuple[list[str], Path, dict[str, str]]:
        """拼出启动某个收件人 worker 的命令、工作目录与环境变量。

        The command line, directory and environment a worker of `recipient` is started with."""
        command = [
            sys.executable,
            "-m",
            "rsi.handler_worker",
            "--config",
            str(self.config_file.resolve()),
            "--mailbox-root",
            str(self.mailbox.root.resolve()),
            "--recipient",
            recipient,
            "--max-message-bytes",
            str(self.mailbox.max_message_bytes),
        ]
        environment = os.environ.copy()
        environment[_ACTIVE_RECIPIENTS] = json.dumps(sorted({*self.active_recipients, active_key}))
        source_root = str(Path(__file__).resolve().parent.parent)
        environment["PYTHONPATH"] = os.pathsep.join(filter(None, [source_root, environment.get("PYTHONPATH", "")]))
        return command, self.config_file.resolve().parent, environment

    def _spawn_detached(self, command: list[str], cwd: Path, environment: dict[str, str], recipient: str) -> None:
        """以脱离父进程的方式启动 handler，日志写进该邮箱目录下的 handler.log。做法：打开日志文件，Windows 用 DETACHED_PROCESS、其他平台用新会话启动进程，并把句柄留在 _detached 里。

        Start a long-running handler without blocking the sender.

        The mailbox stays durable: if the detached worker dies, its messages remain unread and
        `start_worker` starts another one (`worker_is_active` tells whether one is needed).
        """
        log_path = self.mailbox.root / recipient / "handler.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        options: dict[str, Any] = {}
        if os.name == "nt":
            options["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        else:
            options["start_new_session"] = True
        with log_path.open("a", encoding="utf-8") as log:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                **options,
            )
        self._detached.append(process)


def worker_lock(mailbox: FileMailbox, recipient: str) -> Path:
    """返回某个收件人 worker 持有的锁文件路径。

    The file a worker of `recipient` holds for as long as it works on that mailbox."""
    return mailbox.root / recipient / ".handler.lock"


def worker_is_active(mailbox: FileMailbox, recipient: str) -> bool:
    """判断此刻是否有 worker 占着某个收件人的邮箱锁。做法：以零超时尝试获取邮箱锁，拿不到说明有 worker 在，拿到就立刻释放并返回 False。

    Whether somebody is working on the mailbox of `recipient` right now.

    A worker holds the mailbox's lock from its first message to its last, and the OS takes that
    lock away when the process dies — so "the lock is taken" means "a worker is still on it".
    The OS may still report it as taken for a moment after a process was killed, so this answers
    "was a worker on it a moment ago" rather than a precise instant.
    """
    lock = FileLock(worker_lock(mailbox, recipient), timeout=0.0)
    try:
        lock.__enter__()
    except TimeoutError:
        return True
    lock.__exit__(None, None, None)
    return False


def _active_key(mailbox: FileMailbox, recipient: str) -> str:
    """生成由邮箱根目录与收件人组成的活跃键。"""
    return f"{mailbox.root.resolve()}::{recipient}"


def _active_from_environment() -> set[str]:
    """从环境变量读出已被占用的邮箱活跃键集合。"""
    try:
        value = json.loads(os.environ.get(_ACTIVE_RECIPIENTS, "[]"))
    except json.JSONDecodeError:
        return set()
    return {item for item in value if isinstance(item, str)} if isinstance(value, list) else set()
