import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from rsi.mailbox import FileMailbox, InvalidMessageError, MailboxError, direct_message
from rsi.messages import MessageEnvelope, ProtocolError, default_registry


class MailboxTests(unittest.TestCase):
    def test_peek_consume_limit_and_deduplication(self):
        with tempfile.TemporaryDirectory() as temporary:
            mailbox = FileMailbox(Path(temporary) / "mailbox")
            first = direct_message(to="mainAgent", context="第一条")
            second = direct_message(to="mainAgent", context="第二条")
            self.assertTrue(mailbox.send(first))
            self.assertFalse(mailbox.send(first))
            self.assertTrue(mailbox.send(second))
            self.assertEqual(mailbox.unread_count("mainAgent"), 2)
            self.assertEqual([item.payload["context"] for item in mailbox.peek("mainAgent")], ["第一条", "第二条"])
            self.assertEqual([item.message_id for item in mailbox.peek("mainAgent", limit=1)], [first.message_id])
            self.assertEqual(mailbox.unread_count("mainAgent"), 2)
            consumed = mailbox.consume("mainAgent", limit=1)
            self.assertEqual([item.message_id for item in consumed], [first.message_id])
            self.assertEqual(mailbox.unread_count("mainAgent"), 1)
            self.assertEqual([item.message_id for item in mailbox.consume("mainAgent")], [second.message_id])
            self.assertEqual(mailbox.peek("mainAgent"), [])
            self.assertEqual(len(mailbox.history("mainAgent")), 2)

    def test_same_message_id_with_different_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            mailbox = FileMailbox(Path(temporary) / "mailbox")
            first = direct_message(to="worker", context="original")
            changed = MessageEnvelope.from_dict({**first.to_dict(), "payload": {"context": "changed"}})
            mailbox.send(first)
            with self.assertRaisesRegex(MailboxError, "different content"):
                mailbox.send(changed)

    def test_ack_reject_attempt_and_dead_letter(self):
        with tempfile.TemporaryDirectory() as temporary:
            mailbox = FileMailbox(Path(temporary) / "mailbox")
            first = direct_message(to="worker", context="坏消息")
            second = direct_message(to="worker", context="下一条")
            mailbox.send(first)
            mailbox.send(second)
            self.assertEqual(mailbox.record_attempt("worker", first.message_id), 1)
            self.assertEqual(mailbox.record_attempt("worker", first.message_id, error="invalid payload"), 2)
            dead_letter = mailbox.reject("worker", first.message_id, "invalid payload", handler="test.handler")
            self.assertEqual(dead_letter["attempt"], 2)
            self.assertEqual(dead_letter["handler"], "test.handler")
            self.assertEqual(mailbox.dead_letters("worker")[0]["message"]["message_id"], first.message_id)
            self.assertEqual([item.message_id for item in mailbox.peek("worker")], [second.message_id])
            mailbox.acknowledge("worker", second.message_id)
            mailbox.acknowledge("worker", second.message_id)
            self.assertEqual(mailbox.unread_count("worker"), 0)

    def test_invalid_record_is_dead_lettered_by_default_and_strict_mode_can_raise(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mailbox"
            mailbox = FileMailbox(root)
            role_dir = root / "worker"
            role_dir.mkdir(parents=True)
            invalid = {
                "protocol_version": "rsi.message.v2",
                "message_id": "bad-1",
                "kind": "DIRECT",
                "message_type": "agent.message",
                "payload_version": 1,
                "run_id": "run-1",
                "actor": "user",
                "recipient": "worker",
                "created_at": "2026-12-08T00:00:00+00:00",
                "payload": {"context": "bad"},
            }
            (role_dir / "inbox.jsonl").write_text(json.dumps(invalid) + "\n", encoding="utf-8")
            valid = direct_message(to="worker", context="下一条")
            mailbox.send(valid)

            with self.assertRaises(InvalidMessageError) as raised:
                mailbox.peek("worker", limit=1, on_invalid="raise")
            self.assertEqual(raised.exception.message_id, "bad-1")
            self.assertEqual(mailbox.unread_count("worker"), 2)

            self.assertEqual([item.message_id for item in mailbox.peek("worker", limit=1)], [valid.message_id])
            self.assertEqual(mailbox.dead_letters("worker")[0]["message"]["message_id"], "bad-1")
            self.assertEqual(mailbox.unread_count("worker"), 1)

    def test_corrupt_jsonl_line_does_not_block_the_mailbox(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mailbox"
            mailbox = FileMailbox(root)
            role_dir = root / "worker"
            role_dir.mkdir(parents=True)
            (role_dir / "inbox.jsonl").write_text("{not json}\n", encoding="utf-8")
            valid = direct_message(to="worker", context="下一条")
            mailbox.send(valid)
            self.assertEqual([item.message_id for item in mailbox.peek("worker")], [valid.message_id])
            self.assertEqual(mailbox.dead_letters("worker")[0]["raw"], "{not json}")

    def test_run_filter_and_cross_run_out_of_order_acknowledgement(self):
        with tempfile.TemporaryDirectory() as temporary:
            mailbox = FileMailbox(Path(temporary) / "mailbox")
            first_a = direct_message(to="worker", context="run-a-1", run_id="run-a")
            first_b = direct_message(to="worker", context="run-b-1", run_id="run-b")
            second_a = direct_message(to="worker", context="run-a-2", run_id="run-a")
            for message in (first_a, first_b, second_a):
                mailbox.send(message)

            self.assertEqual([item.message_id for item in mailbox.peek("worker", run_id="run-b")], [first_b.message_id])
            self.assertEqual(mailbox.unread_count("worker"), 3)

            mailbox.acknowledge("worker", first_b.message_id)
            self.assertEqual(mailbox.unread_count("worker"), 2)
            self.assertEqual([item.message_id for item in mailbox.peek("worker")], [first_a.message_id, second_a.message_id])

            with self.assertRaisesRegex(MailboxError, "same run"):
                mailbox.acknowledge("worker", second_a.message_id)
            mailbox.acknowledge("worker", first_a.message_id)
            mailbox.acknowledge("worker", second_a.message_id)
            self.assertEqual(mailbox.unread_count("worker"), 0)

    def test_legacy_cursor_without_offset_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mailbox"
            mailbox = FileMailbox(root)
            first = direct_message(to="worker", context="第一条")
            second = direct_message(to="worker", context="第二条")
            mailbox.send(first)
            mailbox.send(second)
            (root / "worker" / "read_cursor.json").write_text(json.dumps({"position": 1}), encoding="utf-8")
            self.assertEqual([item.message_id for item in mailbox.peek("worker")], [second.message_id])

    def test_dedup_index_is_rebuilt_when_missing_or_corrupt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mailbox"
            mailbox = FileMailbox(root)
            first = direct_message(to="worker", context="第一条")
            mailbox.send(first)

            shutil.rmtree(root / "worker" / "index")
            self.assertFalse(mailbox.send(first))
            self.assertEqual(mailbox.unread_count("worker"), 1)

            for path in (root / "worker" / "index").glob("*.jsonl"):
                path.write_text("{corrupt\n", encoding="utf-8")
            self.assertFalse(mailbox.send(first))
            self.assertEqual(mailbox.rebuild_index("worker"), 1)
            self.assertEqual(mailbox.unread_count("worker"), 1)

    def test_role_names_allow_unicode_and_reject_unsafe_names(self):
        with tempfile.TemporaryDirectory() as temporary:
            mailbox = FileMailbox(Path(temporary) / "mailbox")
            message = direct_message(to="任意.role-1", context="中文角色")
            mailbox.send(message)
            self.assertEqual(mailbox.peek("任意.role-1")[0].payload["context"], "中文角色")
            for unsafe in ["", "a/b", "a\\b", ".hidden", "trailing.", "CON", "a b", "a:b"]:
                with self.assertRaises(ProtocolError):
                    direct_message(to=unsafe, context="x")

    def test_envelope_requires_actor_and_recipient(self):
        for actor, recipient in [("", "worker"), ("user", "")]:
            with self.assertRaises(ProtocolError):
                MessageEnvelope(
                    kind="DIRECT",
                    message_type="agent.message",
                    run_id="run-1",
                    actor=actor,
                    recipient=recipient,
                    payload={"context": "x"},
                )
        broadcast = MessageEnvelope(
            kind="EVENT",
            message_type="run.event",
            run_id="run-1",
            actor="workflow",
            recipient="*",
            payload={"event_type": "run_created"},
        )
        self.assertEqual(broadcast.recipient, "*")

    def test_namespace_isolates_projects(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mailbox"
            first = FileMailbox(root, namespace="project-a")
            second = FileMailbox(root, namespace="project-b")
            first.send(direct_message(to="worker", context="A"))
            second.send(direct_message(to="worker", context="B"))
            self.assertEqual(first.unread_count("worker"), 1)
            self.assertEqual(second.unread_count("worker"), 1)
            self.assertEqual(first.peek("worker")[0].payload["context"], "A")
            self.assertEqual(second.peek("worker")[0].payload["context"], "B")

    def test_transport_accepts_unknown_payload_type_but_consumer_can_reject(self):
        with tempfile.TemporaryDirectory() as temporary:
            mailbox = FileMailbox(Path(temporary) / "mailbox")
            future = MessageEnvelope.action(
                run_id="run-1",
                message_type="future.interaction",
                payload={"new_field": True},
                state_version=1,
                actor="workflow",
                recipient="worker",
            )
            mailbox.send(future)
            self.assertEqual(mailbox.peek("worker")[0].message_type, "future.interaction")
            with self.assertRaisesRegex(ValueError, "no interaction strategy"):
                default_registry().validate(future)

    def test_message_size_limit_requires_artifact_reference(self):
        with tempfile.TemporaryDirectory() as temporary:
            mailbox = FileMailbox(Path(temporary) / "mailbox", max_message_bytes=256)
            with self.assertRaisesRegex(MailboxError, "artifact reference"):
                mailbox.send(direct_message(to="worker", context="x" * 1000))

    def test_wait_timeout_returns_empty_list(self):
        with tempfile.TemporaryDirectory() as temporary:
            mailbox = FileMailbox(Path(temporary) / "mailbox")
            started = __import__("time").monotonic()
            self.assertEqual(mailbox.peek("worker", wait=True, timeout=0.03, poll_interval=0.005), [])
            self.assertGreaterEqual(__import__("time").monotonic() - started, 0.02)

    def test_message_cli_context_stdin_and_recipient_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mailbox"
            project = Path(__file__).resolve().parents[1]
            sent = subprocess.run(
                [
                    sys.executable,
                    str(project / "sendmsg.py"),
                    "--to",
                    "mainAgent",
                    "--context",
                    "环境已变更",
                    "--root",
                    str(root),
                    "--handlers",
                    str(Path(temporary) / "missing-handlers.json"),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            message_id = json.loads(sent.stdout)["message_id"]
            read = subprocess.run(
                [
                    sys.executable,
                    str(project / "readmsg.py"),
                    "mainAgent",
                    "nowait",
                    "--root",
                    str(root),
                    "--limit",
                    "1",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            messages = json.loads(read.stdout)
            self.assertEqual(messages[0]["message_id"], message_id)
            self.assertEqual(messages[0]["payload"]["context"], "环境已变更")
            self.assertEqual(messages[0]["kind"], "DIRECT")

            envelope = direct_message(to="worker", context="stdin")
            piped = subprocess.run(
                [
                    sys.executable,
                    str(project / "sendmsg.py"),
                    "--file",
                    "-",
                    "--root",
                    str(root),
                    "--handlers",
                    str(Path(temporary) / "missing-handlers.json"),
                ],
                input=envelope.to_json(),
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(json.loads(piped.stdout)["to"], "worker")
            self.assertEqual(FileMailbox(root).unread_count("worker"), 1)

            mismatch = subprocess.run(
                [
                    sys.executable,
                    str(project / "sendmsg.py"),
                    "--file",
                    "-",
                    "--to",
                    "other",
                    "--root",
                    str(root),
                ],
                input=envelope.to_json(),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertEqual(FileMailbox(root).unread_count("other"), 0)

    def test_readmsg_peeks_by_default_and_supports_consume_run_filter_and_strict(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mailbox"
            project = Path(__file__).resolve().parents[1]
            mailbox = FileMailbox(root)
            first = direct_message(to="worker", context="run-a", run_id="run-a")
            second = direct_message(to="worker", context="run-b", run_id="run-b")
            mailbox.send(first)
            mailbox.send(second)

            def read(*extra: str):
                result = subprocess.run(
                    [sys.executable, str(project / "readmsg.py"), "worker", "nowait", "--root", str(root), *extra],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                return json.loads(result.stdout), result.stderr

            messages, _ = read()
            self.assertEqual([item["message_id"] for item in messages], [first.message_id, second.message_id])
            self.assertEqual(mailbox.unread_count("worker"), 2)

            filtered, _ = read("--run-id", "run-b")
            self.assertEqual([item["message_id"] for item in filtered], [second.message_id])

            consumed, _ = read("--consume", "--limit", "1")
            self.assertEqual([item["message_id"] for item in consumed], [first.message_id])
            self.assertEqual(mailbox.unread_count("worker"), 1)

            # Drain the rest so the corrupt record becomes the queue head.
            read("--consume")
            self.assertEqual(mailbox.unread_count("worker"), 0)
            role_dir = root / "worker"
            with (role_dir / "inbox.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
                handle.write("{broken\n")
            strict = subprocess.run(
                [sys.executable, str(project / "readmsg.py"), "worker", "nowait", "--root", str(root), "--strict"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(strict.returncode, 1)
            self.assertEqual(json.loads(strict.stdout)["error"], "invalid_message")

            tolerant = subprocess.run(
                [sys.executable, str(project / "readmsg.py"), "worker", "nowait", "--root", str(root)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(tolerant.returncode, 0, tolerant.stderr)
            self.assertEqual(json.loads(tolerant.stdout), [])
            self.assertEqual(json.loads(tolerant.stderr)["evicted_invalid"], 1)
            self.assertEqual(mailbox.unread_count("worker"), 0)

    def test_ackmsg_can_reject_to_dead_letter(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "mailbox"
            project = Path(__file__).resolve().parents[1]
            message = direct_message(to="worker", context="坏消息")
            FileMailbox(root).send(message)
            rejected = subprocess.run(
                [
                    sys.executable,
                    str(project / "ackmsg.py"),
                    "worker",
                    message.message_id,
                    "--reject",
                    "--reason",
                    "invalid payload",
                    "--handler",
                    "test",
                    "--root",
                    str(root),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertTrue(json.loads(rejected.stdout)["rejected"])
            self.assertEqual(FileMailbox(root).unread_count("worker"), 0)
            self.assertEqual(len(FileMailbox(root).dead_letters("worker")), 1)


if __name__ == "__main__":
    unittest.main()
