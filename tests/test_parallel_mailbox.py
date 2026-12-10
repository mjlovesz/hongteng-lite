"""A mailbox that handles its messages in parallel: every message starts a worker of its own.

Working through a mailbox one message at a time is what a *serial* mailboxes does. A `parallel`
one (eval: one measurement per message, nothing shared between them) starts a process per message:
the message is claimed, the process works on it alone, and the next message arriving starts the
next process. Nobody waits for a turn, and two measurements can be running at once.

Real processes here, because what has to hold is what one process sees of another: the claim lock.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from rsi.mailbox import FileMailbox, MailboxError, direct_message
from rsi.messages import MessageEnvelope
from rsi.post_send import MessageBus, PostSendError, PostSendRegistry

PROJECT = Path(__file__).resolve().parents[1]

PATIENT_HANDLER = '''
import time
from pathlib import Path

from rsi.handler import HandlerResult


def handle(message, context):
    room = Path(context.config_file).parent
    name = (message.payload or {}).get("context", "?")
    (room / f"started-{name}").write_text("yes", encoding="utf-8")
    deadline = time.monotonic() + 60
    while not (room / f"release-{name}").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return HandlerResult()
'''


def wait_for(condition, what: str) -> None:
    deadline = time.monotonic() + 60
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(what)
        time.sleep(0.02)


class ClaimTests(unittest.TestCase):
    """Which message belongs to which process: the mailbox alone decides, under its own lock."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.mailbox = FileMailbox(Path(self._temporary.name) / "mailbox")

    def send(self, name: str) -> MessageEnvelope:
        self.mailbox.send(direct_message(to="eval", context=name))
        return next(item for item in self.mailbox.history("eval") if (item.payload or {}).get("context") == name)

    def test_two_processes_take_two_messages_and_a_third_takes_nothing(self):
        first, second = self.send("first"), self.send("second")
        one, two = self.mailbox.claim_next("eval"), self.mailbox.claim_next("eval")
        self.assertEqual((one.message.message_id, two.message.message_id), (first.message_id, second.message_id))
        self.assertEqual((one.attempt, two.attempt), (1, 1))  # each message counts its own attempts
        self.assertIsNone(self.mailbox.claim_next("eval"))
        for claim in (one, two):
            claim.release()

    def test_a_claim_that_let_go_is_taken_again_with_the_next_attempt(self):
        message = self.send("only")
        claim = self.mailbox.claim_next("eval")
        self.assertEqual(claim.message.message_id, message.message_id)
        claim.release()  # the process died, or left the message for a retry: the lock is gone
        again = self.mailbox.claim_next("eval")
        self.assertEqual((again.message.message_id, again.attempt), (message.message_id, 2))
        again.release()

    def test_unclaimed_lists_the_messages_nobody_is_on(self):
        first, second = self.send("first"), self.send("second")
        claim = self.mailbox.claim_next("eval")
        self.assertEqual([item.message_id for item in self.mailbox.unclaimed("eval")], [second.message_id])
        claim.release()
        self.assertEqual([item.message_id for item in self.mailbox.unclaimed("eval")], [first.message_id, second.message_id])

    def test_acknowledging_out_of_order_needs_to_be_allowed(self):
        first, second = self.send("first"), self.send("second")
        with self.assertRaises(MailboxError):  # a serial mailbox would process them in order
            self.mailbox.acknowledge("eval", second.message_id)
        self.mailbox.acknowledge("eval", second.message_id, in_order=False)  # its measurement finished first
        self.assertEqual(self.mailbox.unread_count("eval"), 1)
        self.mailbox.acknowledge("eval", first.message_id, in_order=False)
        self.assertEqual(self.mailbox.unread_count("eval"), 0)
        self.assertEqual([item.message_id for item in self.mailbox.history("eval")], [first.message_id, second.message_id])


class ParallelWorkerTests(unittest.TestCase):
    """Two worker processes on one mailbox, at the same time."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        (self.base / "patient_handler.py").write_text(PATIENT_HANDLER, encoding="utf-8")
        self.mailbox = FileMailbox(self.base / "mailbox")
        self.config = self.base / "handlers.json"
        self.register(max_attempts=1)
        self.environment = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                filter(None, [str(PROJECT / "src"), str(self.base), os.environ.get("PYTHONPATH", "")])
            ),
        }
        self.workers: list[subprocess.Popen] = []
        self.addCleanup(self.stop_workers)

    def register(self, *, max_attempts: int) -> None:
        self.config.write_text(
            json.dumps(
                {
                    "version": 2,
                    "handlers": {
                        "eval": {
                            "entrypoint": "patient_handler:handle",
                            "timeout": 60,
                            "max_attempts": max_attempts,
                            "mode": "detached",
                            "parallel": True,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

    def start(self) -> "subprocess.Popen[bytes]":
        worker = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "rsi.handler_worker",
                "--config",
                str(self.config),
                "--mailbox-root",
                str(self.mailbox.root),
                "--recipient",
                "eval",
                "--max-message-bytes",
                "1048576",
            ],
            env=self.environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.workers.append(worker)
        return worker

    def stop_workers(self) -> None:
        for name in ("first", "second"):
            (self.base / f"release-{name}").write_text("yes", encoding="utf-8")  # never leave one holding
        for worker in self.workers:
            if worker.poll() is None:
                worker.kill()
            worker.communicate(timeout=30)

    def release(self, name: str) -> None:
        (self.base / f"release-{name}").write_text("yes", encoding="utf-8")

    def test_two_measurements_run_on_two_workers_at_the_same_time(self):
        self.mailbox.send(direct_message(to="eval", context="first"))
        self.mailbox.send(direct_message(to="eval", context="second"))
        first, second = self.start(), self.start()  # one process per message, started by its send

        wait_for(lambda: (self.base / "started-first").exists() and (self.base / "started-second").exists(),
                 "the two messages were not both being worked on")
        self.assertEqual(self.mailbox.unread_count("eval"), 2)  # neither is finished yet

        self.release("second")  # the second one finishes first: it is acknowledged out of order
        wait_for(lambda: self.mailbox.unread_count("eval") == 1, "the second message was not acknowledged")
        self.release("first")
        wait_for(lambda: self.mailbox.unread_count("eval") == 0, "the first message was not acknowledged")
        for worker in (first, second):
            _, errors = worker.communicate(timeout=60)
            self.assertEqual(worker.returncode, 0, errors)
        claims = self.mailbox.root / "eval" / "claims.json"
        self.assertEqual(json.loads(claims.read_text(encoding="utf-8"))["claims"], {})
        self.assertEqual(self.mailbox.dead_letters("eval"), [])

    def test_a_worker_that_dies_on_its_message_leaves_that_message_to_the_next_one(self):
        self.register(max_attempts=2)
        self.mailbox.send(direct_message(to="eval", context="first"))
        killed = self.start()
        wait_for(lambda: (self.base / "started-first").exists(), "the worker never started on the message")
        killed.kill()  # no handler result, no answer, and its claim lock went with it
        killed.wait(timeout=30)
        (self.base / "started-first").unlink()

        replacement = self.start()  # the next trigger takes the message over (attempt 2 of 2)
        wait_for(lambda: (self.base / "started-first").exists(), "the replacement never took the message over")
        self.release("first")
        wait_for(lambda: self.mailbox.unread_count("eval") == 0, "the message was never acknowledged")
        _, errors = replacement.communicate(timeout=60)
        self.assertEqual(replacement.returncode, 0, errors)

    def test_a_message_somebody_is_on_is_not_taken_by_a_second_worker(self):
        self.mailbox.send(direct_message(to="eval", context="first"))
        busy = self.start()
        wait_for(lambda: (self.base / "started-first").exists(), "the worker never started on the message")
        extra = self.start()  # a worker started for the same mailbox while the only message is taken
        out, errors = extra.communicate(timeout=60)
        self.assertEqual(extra.returncode, 0, errors)
        self.assertEqual(json.loads(out)["processed"], [])  # it found nothing to take
        self.release("first")
        wait_for(lambda: self.mailbox.unread_count("eval") == 0, "the message was never acknowledged")
        _, errors = busy.communicate(timeout=60)
        self.assertEqual(busy.returncode, 0, errors)


class ParallelSendTests(unittest.TestCase):
    """Every send to a parallel recipient starts its own worker, even while others are running."""

    def test_every_message_gets_a_worker_and_the_mailbox_is_not_deduped(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {
                            "eval": {"entrypoint": "fixture:handle", "timeout": 60, "mode": "detached", "parallel": True},
                            "compare": {"entrypoint": "fixture:handle", "timeout": 60, "mode": "detached"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            mailbox = FileMailbox(base / "mailbox")
            running = {f"{mailbox.root.resolve()}::{name}" for name in ("eval", "compare")}
            bus = MessageBus(mailbox, config_file=handlers, active_recipients=running)
            spawned: list[str] = []
            with mock.patch.object(bus, "_spawn_detached", lambda command, cwd, environment, recipient: spawned.append(recipient)):
                for name in ("eval", "eval"):
                    receipt = bus.send(direct_message(to=name, context="measure this"))
                    self.assertTrue(receipt.triggered)  # a worker of this mailbox running says nothing about this message
                receipt = bus.send(direct_message(to="compare", context="serial one"))
            self.assertFalse(receipt.triggered)  # a serial mailbox with a worker on it waits its turn
            self.assertEqual(receipt.reason, "recipient_worker_already_active")
            self.assertEqual(spawned, ["eval", "eval"])

    def test_parallel_must_be_a_boolean(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "handlers.json"
            config.write_text(
                json.dumps({"version": 2, "handlers": {"eval": {"entrypoint": "fixture:handle", "parallel": "yes"}}}),
                encoding="utf-8",
            )
            with self.assertRaises(PostSendError):
                PostSendRegistry.from_file(config)


if __name__ == "__main__":
    unittest.main()
