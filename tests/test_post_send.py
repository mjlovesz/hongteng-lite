import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from rsi import handler_worker
from rsi.handler import HandlerResult
from rsi.incident import BYPASS, FATAL, RETRYABLE, IncidentLog
from rsi.mailbox import FileMailbox, direct_message
from rsi.messages import MessageEnvelope, MessageKind
from rsi.post_send import MessageBus, PostSendError, PostSendRegistry, worker_is_active
from rsi.state import FileRunRepository, RunStatus
from rsi.workflow import WorkflowEngine

PROJECT = Path(__file__).resolve().parents[1]

HANDLER_FIXTURE = '''
from rsi.handler import HandlerResult
from rsi.mailbox import direct_message


def handle(message, context):
    if context.recipient == "sink":
        if context.attempt == 1:
            return HandlerResult(disposition="retry", reason="first sink attempt")
        return HandlerResult()
    if context.recipient == "rejector":
        return HandlerResult(disposition="reject", reason="fixture rejection")
    if context.recipient == "quiet":
        return HandlerResult()
    if context.recipient == "alwaysRetry":
        return HandlerResult(disposition="retry", reason="always fails")
    outbound = direct_message(to="sink", context=message.payload["context"], sender=context.recipient)
    return HandlerResult(outbound=[context.outbound(outbound, "echo")])
'''


def send(root, handlers, message_file, *, environment=None):
    return subprocess.run(
        [
            sys.executable,
            str(PROJECT / "sendmsg.py"),
            "--file",
            str(message_file),
            "--root",
            str(root),
            "--handlers",
            str(handlers),
        ],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


class PostSendTests(unittest.TestCase):
    def test_registered_recipient_runs_standard_handler_and_acknowledges(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            mailbox_root = base / "mailbox"
            run_root = base / "runs"
            engine = WorkflowEngine(FileRunRepository(run_root))
            state = engine.create_run()
            engine.start(state.run_id)
            command = MessageEnvelope.command(
                run_id=state.run_id,
                message_type="run.stop",
                payload={"reason": "post-send-test"},
                idempotency_key="post-send-stop",
                actor="user",
                recipient="workflow",
            )
            message_file = base / "command.json"
            message_file.write_text(command.to_json(), encoding="utf-8")
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {
                            "workflow": {
                                "entrypoint": "rsi.workflow_handler:handle",
                                "settings": {
                                    "runs_root": str(run_root),
                                    "knowledge_root": str(base / "knowledge"),
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            sent = send(mailbox_root, handlers, message_file)
            self.assertEqual(sent.returncode, 0, sent.stderr)
            result = json.loads(sent.stdout)
            self.assertTrue(result["delivered"])
            self.assertTrue(result["triggered"])
            self.assertEqual(result["handler"], "rsi.workflow_handler:handle")
            mailbox = FileMailbox(mailbox_root)
            self.assertEqual(mailbox.unread_count("workflow"), 0)
            self.assertEqual(engine.get_state(state.run_id).status, RunStatus.STOPPED)
            self.assertEqual(mailbox.history("mainAgent")[-1].message_type, "control.stop")

    def test_handler_failure_leaves_message_unacknowledged(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {"pythonWorker": {"entrypoint": "missing_rsi_test_module:handle"}},
                    }
                ),
                encoding="utf-8",
            )
            message = direct_message(to="pythonWorker", context="保留这条消息")
            message_file = base / "message.json"
            message_file.write_text(message.to_json(), encoding="utf-8")
            sent = send(base / "mailbox", handlers, message_file)
            self.assertEqual(sent.returncode, 1)
            result = json.loads(sent.stdout)
            self.assertTrue(result["delivered"])
            self.assertFalse(result["processed"])
            self.assertEqual(FileMailbox(base / "mailbox").unread_count("pythonWorker"), 1)

    def test_invalid_handler_registry_is_post_send_and_keeps_delivery(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            handlers = base / "handlers.json"
            handlers.write_text(json.dumps({"version": 1, "handlers": {}}), encoding="utf-8")
            message = direct_message(to="worker", context="仍然需要落盘")
            message_file = base / "message.json"
            message_file.write_text(message.to_json(), encoding="utf-8")
            sent = send(base / "mailbox", handlers, message_file)
            self.assertEqual(sent.returncode, 1)
            result = json.loads(sent.stdout)
            self.assertTrue(result["delivered"])
            self.assertFalse(result["processed"])
            self.assertEqual(FileMailbox(base / "mailbox").unread_count("worker"), 1)

    def test_unregistered_name_is_not_started(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            message = direct_message(to="pythonWorker", context="等待外部消费者")
            message_file = base / "message.json"
            message_file.write_text(message.to_json(), encoding="utf-8")
            sent = send(base / "mailbox", base / "missing-handlers.json", message_file)
            self.assertEqual(sent.returncode, 0, sent.stderr)
            result = json.loads(sent.stdout)
            self.assertFalse(result["triggered"])
            self.assertEqual(result["reason"], "recipient_not_registered")

    def test_retry_replays_stable_outbound_without_duplicate_delivery(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "fixture_handler.py").write_text(HANDLER_FIXTURE, encoding="utf-8")
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {
                            "source": {"entrypoint": "fixture_handler:handle"},
                            "sink": {"entrypoint": "fixture_handler:handle"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            message = direct_message(to="source", context="稳定输出")
            message_file = base / "message.json"
            message_file.write_text(message.to_json(), encoding="utf-8")
            environment = {**os.environ, "PYTHONPATH": str(base)}
            mailbox_root = base / "mailbox"

            first = send(mailbox_root, handlers, message_file, environment=environment)
            self.assertEqual(first.returncode, 1)
            mailbox = FileMailbox(mailbox_root)
            self.assertEqual(mailbox.unread_count("source"), 1)
            self.assertEqual(mailbox.unread_count("sink"), 1)
            first_outbound = mailbox.peek("sink")[0]

            second = send(mailbox_root, handlers, message_file, environment=environment)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(mailbox.unread_count("source"), 0)
            self.assertEqual(mailbox.unread_count("sink"), 0)
            self.assertEqual(len(mailbox.history("sink")), 1)
            self.assertEqual(mailbox.history("sink")[0].message_id, first_outbound.message_id)

    def test_worker_rejects_invalid_envelope_then_continues(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "fixture_handler.py").write_text(HANDLER_FIXTURE, encoding="utf-8")
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {"source": {"entrypoint": "fixture_handler:handle"}},
                    }
                ),
                encoding="utf-8",
            )
            mailbox_root = base / "mailbox"
            role_dir = mailbox_root / "source"
            role_dir.mkdir(parents=True)
            invalid = direct_message(to="source", context="bad").to_dict()
            invalid["protocol_version"] = "rsi.message.v2"
            (role_dir / "inbox.jsonl").write_text(json.dumps(invalid) + "\n", encoding="utf-8")
            message = direct_message(to="source", context="有效消息")
            message_file = base / "message.json"
            message_file.write_text(message.to_json(), encoding="utf-8")
            sent = send(
                mailbox_root,
                handlers,
                message_file,
                environment={**os.environ, "PYTHONPATH": str(base)},
            )
            self.assertEqual(sent.returncode, 0, sent.stderr)
            mailbox = FileMailbox(mailbox_root)
            self.assertEqual(mailbox.unread_count("source"), 0)
            self.assertEqual(mailbox.dead_letters("source")[0]["message"]["message_id"], invalid["message_id"])
            self.assertEqual(mailbox.unread_count("sink"), 1)

    def test_handler_can_reject_to_dead_letter(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "fixture_handler.py").write_text(HANDLER_FIXTURE, encoding="utf-8")
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {"rejector": {"entrypoint": "fixture_handler:handle"}},
                    }
                ),
                encoding="utf-8",
            )
            message = direct_message(to="rejector", context="永久失败")
            message_file = base / "message.json"
            message_file.write_text(message.to_json(), encoding="utf-8")
            sent = send(
                base / "mailbox",
                handlers,
                message_file,
                environment={**os.environ, "PYTHONPATH": str(base)},
            )
            self.assertEqual(sent.returncode, 0, sent.stderr)
            mailbox = FileMailbox(base / "mailbox")
            self.assertEqual(mailbox.unread_count("rejector"), 0)
            self.assertEqual(mailbox.dead_letters("rejector")[0]["reason"], "fixture rejection")

    def test_retry_is_bounded_by_max_attempts_and_moves_to_dead_letter(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "fixture_handler.py").write_text(HANDLER_FIXTURE, encoding="utf-8")
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {
                            "alwaysRetry": {"entrypoint": "fixture_handler:handle", "max_attempts": 2}
                        },
                    }
                ),
                encoding="utf-8",
            )
            message = direct_message(to="alwaysRetry", context="毒消息")
            message_file = base / "message.json"
            message_file.write_text(message.to_json(), encoding="utf-8")
            mailbox_root = base / "mailbox"
            environment = {**os.environ, "PYTHONPATH": str(base)}

            # An attempt that is not the last one leaves the message where it is, for the next trigger.
            self.assertEqual(send(mailbox_root, handlers, message_file, environment=environment).returncode, 1)
            self.assertEqual(FileMailbox(mailbox_root).unread_count("alwaysRetry"), 1)
            self.assertEqual(FileMailbox(mailbox_root).history("user"), [])  # the requester is not told yet

            # The last allowed attempt fails too: answered at once, while the cause is still known.
            final = send(mailbox_root, handlers, message_file, environment=environment)
            self.assertEqual(final.returncode, 0, final.stderr)
            mailbox = FileMailbox(mailbox_root)
            self.assertEqual(mailbox.unread_count("alwaysRetry"), 0)
            dead_letter = mailbox.dead_letters("alwaysRetry")[0]
            self.assertEqual(dead_letter["reason"], "exceeded max_attempts=2: always fails")
            self.assertEqual(dead_letter["message"]["message_id"], message.message_id)
            failure = [item for item in mailbox.history("user") if item.message_type == "agent.message.failed"]
            self.assertEqual(len(failure), 1)
            self.assertEqual(failure[0].payload["error"], "exceeded max_attempts=2: always fails")

    def test_detached_mode_does_not_block_the_sender(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "fixture_handler.py").write_text(HANDLER_FIXTURE, encoding="utf-8")
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {
                            "quiet": {"entrypoint": "fixture_handler:handle", "mode": "detached"}
                        },
                    }
                ),
                encoding="utf-8",
            )
            message = direct_message(to="quiet", context="长耗时任务")
            message_file = base / "message.json"
            message_file.write_text(message.to_json(), encoding="utf-8")
            mailbox_root = base / "mailbox"

            sent = send(
                mailbox_root,
                handlers,
                message_file,
                environment={**os.environ, "PYTHONPATH": str(base)},
            )
            self.assertEqual(sent.returncode, 0, sent.stderr)
            result = json.loads(sent.stdout)
            self.assertTrue(result["triggered"])
            self.assertEqual(result["reason"], "detached")

            mailbox = FileMailbox(mailbox_root)
            deadline = __import__("time").monotonic() + 20
            while mailbox.unread_count("quiet") > 0 and __import__("time").monotonic() < deadline:
                __import__("time").sleep(0.1)
            self.assertEqual(mailbox.unread_count("quiet"), 0)

            # The detached worker acks before it exits; wait for it to release
            # handler.log so TemporaryDirectory cleanup cannot race on Windows.
            log_path = mailbox_root / "quiet" / "handler.log"
            deadline = __import__("time").monotonic() + 20
            while __import__("time").monotonic() < deadline:
                try:
                    with log_path.open("a"):
                        break
                except OSError:
                    __import__("time").sleep(0.1)

    def test_registration_rejects_invalid_max_attempts_and_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            for invalid in [{"max_attempts": 0}, {"max_attempts": "many"}, {"mode": "async"}]:
                config = base / "handlers.json"
                config.write_text(
                    json.dumps(
                        {
                            "version": 2,
                            "handlers": {
                                "worker": {"entrypoint": "fixture_handler:handle", **invalid}
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                with self.assertRaises(PostSendError):
                    PostSendRegistry.from_file(config)


def _crashes_on_poison(calls: list[tuple[str, int]]) -> Callable[..., HandlerResult]:
    def handle(message: MessageEnvelope, context: Any) -> HandlerResult:
        calls.append((message.payload["what"], context.attempt))
        if message.payload["what"] == "poison":
            raise RuntimeError("handler died")
        return HandlerResult()

    return handle


def _asks_to_retry(message: MessageEnvelope, context: Any) -> HandlerResult:
    return HandlerResult(disposition="retry", reason="not yet")


def _accepts(message: MessageEnvelope, context: Any) -> HandlerResult:
    return HandlerResult()


class HandlerAttemptTests(unittest.TestCase):
    """A handler that fails. Every message counts its own attempts; the last one is answered at once.

    Before, a message whose handler had failed was left in the mailbox whatever attempts it had
    left, and was only answered when some later message happened to wake the mailbox — with
    `max_attempts=1` nothing could save it, yet the requester waited, and was told "exceeded
    max_attempts" instead of why.
    """

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.mailbox = FileMailbox(self.base / "mailbox")
        self.config = self.base / "handlers.json"
        self._sent = 0

    def register(self, recipient: str, max_attempts: int) -> None:
        self.config.write_text(
            json.dumps(
                {
                    "version": 2,
                    "handlers": {
                        recipient: {"entrypoint": "fixture:handle", "max_attempts": max_attempts, "mode": "sync"}
                    },
                }
            ),
            encoding="utf-8",
        )

    def send(
        self, what: str, *, call_id: str | None = "run-1:m1", recipient: str = "eval", kind: MessageKind = MessageKind.COMMAND
    ) -> MessageEnvelope:
        self._sent += 1
        payload: dict[str, Any] = {"what": what}
        if call_id:
            payload["call_id"] = call_id
        if kind == MessageKind.COMMAND:  # a call the workflow waits for
            message = MessageEnvelope.command(
                run_id="run-1",
                message_type="eval.prof",
                payload=payload,
                idempotency_key=f"k{self._sent}",
                actor="workflow",
                recipient=recipient,
            )
        else:  # a module's answer to a call
            message = MessageEnvelope(
                kind=kind, message_type="eval.result", run_id="run-1", actor="eval", recipient=recipient, payload=payload
            )
        self.mailbox.send(message)
        return message

    def run_worker(self, handler: Callable[..., HandlerResult], recipient: str = "eval") -> int:
        """One worker over a mailbox, the way the bus starts it — only in this process."""
        seen, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(handler_worker, "_load_entrypoint", return_value=handler),
            mock.patch.dict(os.environ),
            redirect_stdout(seen),
            redirect_stderr(errors),
        ):
            return handler_worker.main(
                [
                    "--config", str(self.config),
                    "--mailbox-root", str(self.mailbox.root),
                    "--recipient", recipient,
                    "--max-message-bytes", "1048576",
                ]
            )

    def failures(self) -> list[MessageEnvelope]:
        return [item for item in self.mailbox.history("workflow") if item.message_type.endswith(".failed")]

    def records(self, action: str) -> list[dict]:
        return [item for item in IncidentLog(self.mailbox.root / "incidents.jsonl").read() if item["action"] == action]

    def test_a_handler_that_fails_its_only_attempt_is_answered_at_once(self):
        self.register("eval", 1)
        message = self.send("poison")
        self.assertEqual(self.run_worker(_crashes_on_poison([])), 0)
        self.assertEqual(self.mailbox.unread_count("eval"), 0)  # nothing is left to trip over later
        failure = self.failures()
        self.assertEqual(len(failure), 1)
        self.assertEqual(failure[0].payload["call_id"], "run-1:m1")
        self.assertEqual(failure[0].payload["error_type"], "MaxAttemptsExceeded")
        self.assertEqual(failure[0].payload["error"], "exceeded max_attempts=1: RuntimeError: handler died")
        dead_letter = self.mailbox.dead_letters("eval")[0]
        self.assertEqual((dead_letter["message"]["message_id"], dead_letter["attempt"]), (message.message_id, 1))
        # The workflow is told and judges this itself (one failed experiment is not a dead run).
        self.assertEqual([item["severity"] for item in self.records("dead_lettered")], [BYPASS])

    def test_the_message_behind_it_counts_from_zero(self):
        self.register("eval", 1)
        self.send("poison", call_id="run-1:m5")
        self.send("good", call_id="run-1:m6")
        calls: list[tuple[str, int]] = []
        self.assertEqual(self.run_worker(_crashes_on_poison(calls)), 0)
        self.assertEqual(calls, [("poison", 1), ("good", 1)])
        self.assertEqual([item.payload["call_id"] for item in self.failures()], ["run-1:m5"])

    def test_attempts_that_are_left_keep_the_message_for_the_next_trigger(self):
        self.register("eval", 3)
        self.send("poison")
        calls: list[tuple[str, int]] = []
        for attempt in (1, 2):
            self.assertEqual(self.run_worker(_crashes_on_poison(calls)), 1)
            self.assertEqual(self.mailbox.unread_count("eval"), 1)
            self.assertEqual(self.failures(), [])
        self.assertEqual([item["severity"] for item in self.records("retrying")], [RETRYABLE, RETRYABLE])
        self.assertEqual(self.run_worker(_crashes_on_poison(calls)), 0)  # the third one is the last
        self.assertEqual([attempt for _, attempt in calls], [1, 2, 3])
        self.assertEqual(self.mailbox.unread_count("eval"), 0)
        self.assertEqual(len(self.failures()), 1)

    def test_a_retry_request_on_the_last_attempt_is_answered_at_once(self):
        self.register("eval", 2)
        self.send("poison")
        self.assertEqual(self.run_worker(_asks_to_retry), 1)
        self.assertEqual(self.run_worker(_asks_to_retry), 0)
        self.assertEqual(self.failures()[0].payload["error"], "exceeded max_attempts=2: not yet")
        self.assertEqual(self.mailbox.dead_letters("eval")[0]["reason"], "exceeded max_attempts=2: not yet")

    def test_a_call_a_worker_died_on_is_answered_once_and_is_not_recorded_as_fatal(self):
        self.register("eval", 1)
        # The worker was killed while handling this call: the attempt is on record, nobody answered.
        self.mailbox.record_attempt("eval", self.send("poison").message_id)
        self.send("good", call_id="run-1:m6")
        calls: list[tuple[str, int]] = []
        self.assertEqual(self.run_worker(_crashes_on_poison(calls)), 0)
        self.assertEqual(calls, [("good", 1)])  # the dead one is not retried; the next one starts at one
        self.assertEqual([item.payload["call_id"] for item in self.failures()], ["run-1:m1"])
        self.assertEqual(self.records("dead_lettered")[0]["severity"], BYPASS)

    def test_a_dead_letter_nobody_judges_is_still_recorded_as_fatal(self):
        self.register("eval", 1)
        self.mailbox.record_attempt("eval", self.send("poison", call_id=None).message_id)  # not a call
        self.assertEqual(self.run_worker(_crashes_on_poison([])), 0)
        self.assertEqual(self.records("dead_lettered")[0]["severity"], FATAL)

    def test_a_reply_to_a_call_is_nobody_s_request(self):
        # The same `call_id` on an answer to the workflow: the workflow itself is what is broken.
        self.register("workflow", 1)
        self.mailbox.record_attempt("workflow", self.send("ok", kind=MessageKind.EVENT, recipient="workflow").message_id)
        self.assertEqual(self.run_worker(_accepts, recipient="workflow"), 0)
        self.assertEqual(self.records("dead_lettered")[0]["severity"], FATAL)

    def test_a_worker_that_cannot_get_the_mailbox_in_time_leaves_without_alarm(self):
        self.register("eval", 1)
        self.send("poison")

        class HeldByAnotherWorker:
            def __init__(self, path: Any, timeout: float) -> None:
                pass

            def __enter__(self) -> Any:
                raise TimeoutError("could not acquire file lock")

            def __exit__(self, *exc: object) -> bool:
                return False

        with mock.patch.object(handler_worker, "FileLock", HeldByAnotherWorker):
            self.assertEqual(self.run_worker(_crashes_on_poison([])), 0)  # not a crash: the worker on the mailbox has it
        self.assertEqual(self.mailbox.unread_count("eval"), 1)  # the message stays where that worker will find it
        self.assertFalse((self.mailbox.root / "incidents.jsonl").exists())  # and nobody is told that something broke


# A handler that holds its mailbox until the test lets it go, and says when it has the message.
PATIENT_HANDLER = '''
import time
from pathlib import Path

from rsi.handler import HandlerResult


def handle(message, context):
    room = Path(context.config_file).parent
    (room / "started").write_text("yes", encoding="utf-8")
    deadline = time.monotonic() + 30
    while not (room / "release").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return HandlerResult()
'''


class WorkerLivenessTests(unittest.TestCase):
    """Who is on a mailbox. A worker holds the mailbox's lock while it works, so the lock says whether
    one is there — seen from another process, which is what the driver is.

    Real worker processes: this is about what one process sees of another.
    """

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        (self.base / "patient_handler.py").write_text(PATIENT_HANDLER, encoding="utf-8")
        self.mailbox = FileMailbox(self.base / "mailbox")
        self.config = self.base / "handlers.json"
        # One second of patience for a busy mailbox; the worker that holds it keeps it until released.
        self.config.write_text(
            json.dumps(
                {
                    "version": 2,
                    "handlers": {
                        "slow": {"entrypoint": "patient_handler:handle", "timeout": 1, "max_attempts": 1, "mode": "detached"}
                    },
                }
            ),
            encoding="utf-8",
        )
        self.environment = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(filter(None, [str(PROJECT / "src"), str(self.base), os.environ.get("PYTHONPATH", "")])),
        }

    def command(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            "rsi.handler_worker",
            "--config",
            str(self.config),
            "--mailbox-root",
            str(self.mailbox.root),
            "--recipient",
            "slow",
            "--max-message-bytes",
            "1048576",
        ]

    def start(self) -> "subprocess.Popen[bytes]":
        return subprocess.Popen(self.command(), env=self.environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def wait_until_at_work(self) -> None:
        deadline = time.monotonic() + 60
        while not (self.base / "started").exists():
            self.assertLess(time.monotonic(), deadline, "the worker never reached its handler")
            time.sleep(0.02)

    def let_go(self, worker: "subprocess.Popen[bytes]") -> None:
        (self.base / "release").write_text("yes", encoding="utf-8")
        worker.wait(timeout=60)

    def test_the_lock_of_a_mailbox_says_whether_a_worker_is_on_it(self):
        self.mailbox.send(direct_message(to="slow", context="take your time"))
        self.assertFalse(worker_is_active(self.mailbox, "slow"))
        worker = self.start()
        try:
            self.wait_until_at_work()
            self.assertTrue(worker_is_active(self.mailbox, "slow"))  # at work, seen from here
        finally:
            self.let_go(worker)
        self.assertEqual(worker.returncode, 0)
        self.assertFalse(worker_is_active(self.mailbox, "slow"))  # done and gone
        self.assertFalse(worker_is_active(self.mailbox, "never-written-to"))

    def test_a_worker_that_waits_in_vain_for_a_busy_mailbox_leaves_quietly(self):
        self.mailbox.send(direct_message(to="slow", context="take your time"))
        self.mailbox.send(direct_message(to="slow", context="me too"))
        worker = self.start()
        try:
            self.wait_until_at_work()
            latecomer = subprocess.run(self.command(), env=self.environment, capture_output=True, text=True, timeout=60, check=False)
        finally:
            self.let_go(worker)
        self.assertEqual((worker.returncode, latecomer.returncode), (0, 0), latecomer.stderr)
        self.assertEqual(json.loads(latecomer.stdout.strip().splitlines()[-1])["busy"], "slow")
        self.assertEqual(self.mailbox.unread_count("slow"), 0)  # the one that held the mailbox took both
        self.assertFalse((self.mailbox.root / "incidents.jsonl").exists())  # a busy mailbox is not a crash


class StartWorkerTests(unittest.TestCase):
    """A worker can be started for a mailbox that has mail but nobody to take it."""

    def test_a_worker_is_started_without_a_message_and_the_sender_does_not_wait(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {"eval": {"entrypoint": "fixture:handle", "timeout": 60, "mode": "sync"}},
                    }
                ),
                encoding="utf-8",
            )
            mailbox = FileMailbox(base / "mailbox")
            bus = MessageBus(mailbox, config_file=handlers, active_recipients=set())
            spawned: list[tuple[str, list[str], dict[str, str]]] = []
            with mock.patch.object(
                bus, "_spawn_detached", lambda command, cwd, environment, recipient: spawned.append((recipient, command, environment))
            ):
                self.assertTrue(bus.start_worker("eval"))  # started like a detached one, whatever its mode
                self.assertFalse(bus.start_worker("nobody"))  # nothing is registered under that name
            ((recipient, command, environment),) = spawned
            self.assertEqual(command[command.index("--recipient") + 1], "eval")
            # Its own replies must not start a second worker of the same mailbox.
            self.assertEqual(json.loads(environment["RSI_ACTIVE_RECIPIENTS"]), [f"{mailbox.root.resolve()}::eval"])
            self.assertEqual(mailbox.unread_count("eval"), 0)  # nothing was sent: only a worker was started

    def test_a_process_that_stands_in_for_the_worker_does_not_start_another(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps({"version": 2, "handlers": {"eval": {"entrypoint": "fixture:handle"}}}), encoding="utf-8"
            )
            mailbox = FileMailbox(base / "mailbox")
            bus = MessageBus(mailbox, config_file=handlers, active_recipients={f"{mailbox.root.resolve()}::eval"})
            with mock.patch.object(bus, "_spawn_detached", side_effect=AssertionError("a second worker on one mailbox")):
                self.assertFalse(bus.start_worker("eval"))


if __name__ == "__main__":
    unittest.main()
