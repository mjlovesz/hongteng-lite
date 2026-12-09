import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from rsi.mailbox import FileMailbox, direct_message
from rsi.messages import MessageEnvelope
from rsi.post_send import PostSendError, PostSendRegistry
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

            self.assertEqual(send(mailbox_root, handlers, message_file, environment=environment).returncode, 1)
            self.assertEqual(FileMailbox(mailbox_root).unread_count("alwaysRetry"), 1)
            self.assertEqual(send(mailbox_root, handlers, message_file, environment=environment).returncode, 1)
            self.assertEqual(FileMailbox(mailbox_root).unread_count("alwaysRetry"), 1)

            final = send(mailbox_root, handlers, message_file, environment=environment)
            self.assertEqual(final.returncode, 0, final.stderr)
            mailbox = FileMailbox(mailbox_root)
            self.assertEqual(mailbox.unread_count("alwaysRetry"), 0)
            dead_letter = mailbox.dead_letters("alwaysRetry")[0]
            self.assertEqual(dead_letter["reason"], "exceeded max_attempts=2")
            self.assertEqual(dead_letter["message"]["message_id"], message.message_id)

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


if __name__ == "__main__":
    unittest.main()
