"""Every exception has to reach the user: three severities, one channel (DESIGN §22).

Covers the incident record itself, the worker's crash/dead-letter reporting, the driver's
patrol, and the CLI view. How the workflow engine reports failures is covered by
`test_flow_machine.py`.
"""

import json
import tempfile
import unittest
from pathlib import Path

from rsi.incident import BYPASS, FATAL, RETRYABLE, Incident, IncidentLog, escalate, retry_delay
from rsi.messages import MessageEnvelope


class IncidentRecordTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)

    def tearDown(self):
        self._temporary.cleanup()

    def test_severity_is_validated(self):
        with self.assertRaises(ValueError):
            Incident(severity="whatever", source="eval", action="ignored", error="x")
        with self.assertRaises(ValueError):
            Incident(severity=BYPASS, source="", action="ignored", error="x")

    def test_log_is_append_only_and_survives_a_torn_line(self):
        log = IncidentLog(self.base / "incidents.jsonl")
        log.append(Incident(severity=BYPASS, source="eval", action="ignored", error="first"))
        log.append(Incident(severity=FATAL, source="workflow", action="run_failed", error="second"))
        with (self.base / "incidents.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        records = log.read()
        self.assertEqual([item["error"] for item in records], ["first", "second"])
        self.assertEqual(len(log.unhandled()), 2)

    def test_record_round_trips(self):
        original = Incident(
            severity=RETRYABLE, source="eval", action="retrying", error="timed out",
            error_type="ModuleTimeout", impact="still waiting", next_step="wait",
            run_id="run-1", exp_id="exp0", call_id="run-1:m1", attempt=2, max_attempts=3,
            detail={"k": "v"},
        )
        restored = Incident.from_dict(original.to_dict())
        self.assertEqual(restored.to_dict(), original.to_dict())
        self.assertIn("[retryable] eval", restored.summary())

    def test_a_source_that_keeps_failing_stops_being_skippable(self):
        self.assertEqual(escalate(BYPASS, 1), BYPASS)
        self.assertEqual(escalate(BYPASS, 2), BYPASS)
        self.assertEqual(escalate(BYPASS, 3), RETRYABLE)
        self.assertEqual(escalate(FATAL, 9), FATAL)

    def test_backoff_grows_and_is_capped(self):
        self.assertEqual(retry_delay(1), 2.0)
        self.assertEqual(retry_delay(2), 4.0)
        self.assertEqual(retry_delay(20), 60.0)


class WorkerReportTests(unittest.TestCase):
    """What the engine cannot see — crashes and dead letters — is recorded by the worker."""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.config = self.base / "handlers.json"
        self.config.write_text(json.dumps({
            "version": 2,
            "handlers": {
                # `compare` rejects a payload without `workdir`: a permanent, non-retryable error.
                "boom": {"entrypoint": "rsi.flow.compare:handle", "settings": {},
                         "timeout": 5, "max_attempts": 1, "mode": "sync"},
                "broken": {"entrypoint": "rsi.handler_worker:_missing", "settings": {},
                           "timeout": 5, "max_attempts": 1, "mode": "sync"},
            },
        }), encoding="utf-8")

    def tearDown(self):
        self._temporary.cleanup()

    def _worker_incidents(self) -> list[dict]:
        return IncidentLog(self.base / "mailbox" / "incidents.jsonl").read()

    def test_an_unloadable_entrypoint_is_recorded_as_fatal(self):
        from rsi import handler_worker

        code = handler_worker.main([
            "--config", str(self.config), "--mailbox-root", str(self.base / "mailbox"),
            "--recipient", "broken", "--max-message-bytes", "1048576",
        ])
        self.assertEqual(code, 2)
        records = self._worker_incidents()
        self.assertEqual(records[0]["severity"], FATAL)
        self.assertIn("could not be loaded", records[0]["error"])

    def test_an_unregistered_recipient_is_recorded(self):
        from rsi import handler_worker

        code = handler_worker.main([
            "--config", str(self.config), "--mailbox-root", str(self.base / "mailbox"),
            "--recipient", "nobody", "--max-message-bytes", "1048576",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(self._worker_incidents()[0]["severity"], FATAL)

    def test_a_dead_lettered_message_answers_its_requester(self):
        from rsi import handler_worker
        from rsi.mailbox import FileMailbox

        mailbox = FileMailbox(self.base / "mailbox")
        # Sent through the mailbox directly: the bus would trigger the worker right away.
        mailbox.send(MessageEnvelope.command(
            run_id="run-1", message_type="boom.do", payload={"call_id": "run-1:m1"},
            idempotency_key="k1", actor="workflow", recipient="boom",
        ))
        handler_worker.main([
            "--config", str(self.config), "--mailbox-root", str(self.base / "mailbox"),
            "--recipient", "boom", "--max-message-bytes", "1048576",
        ])
        replies = [m for m in mailbox.history("workflow") if m.message_type == "boom.do.failed"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0].payload["call_id"], "run-1:m1")
        self.assertEqual(replies[0].payload["error_type"], "PermanentMessageError")
        self.assertEqual(self._worker_incidents()[0]["action"], "dead_lettered")
        self.assertEqual(self._worker_incidents()[0]["severity"], BYPASS)


class DriverPatrolTests(unittest.TestCase):
    """The driver turns worker logs, dead letters and broken runs into messages."""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.mailbox_root = self.base / "mailbox"
        self.runs_root = self.base / "runs"
        self.runs_root.mkdir(parents=True)

    def tearDown(self):
        self._temporary.cleanup()

    def _bus(self):
        from rsi.mailbox import FileMailbox
        from rsi.post_send import MessageBus

        return MessageBus(FileMailbox(self.mailbox_root), config_file=self.base / "handlers.json")

    def _coordinator_messages(self) -> list[MessageEnvelope]:
        from rsi.mailbox import FileMailbox

        return [m for m in FileMailbox(self.mailbox_root).history("mainAgent")
                if m.message_type == "workflow.incident"]

    def test_worker_incidents_are_forwarded_once(self):
        from rsi.flow.driver import forward_worker_incidents

        log = IncidentLog(self.mailbox_root / "incidents.jsonl")
        log.append(Incident(severity=RETRYABLE, source="eval", action="retrying", error="worker crashed", run_id="run-1"))
        bus = self._bus()
        self.assertEqual(forward_worker_incidents(bus, self.mailbox_root, self.runs_root), 1)
        self.assertEqual(forward_worker_incidents(bus, self.mailbox_root, self.runs_root), 0)
        messages = self._coordinator_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].payload["error"], "worker crashed")

    def test_an_unreadable_run_state_is_reported(self):
        from rsi.flow.driver import report_broken_runs, unreadable_run_ids

        run_dir = self.runs_root / "run-broken"
        run_dir.mkdir()
        (run_dir / "state.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(unreadable_run_ids(self.runs_root), ["run-broken"])
        self.assertEqual(report_broken_runs(self._bus(), self.runs_root), 1)
        messages = self._coordinator_messages()
        self.assertEqual(messages[0].payload["severity"], FATAL)
        self.assertEqual(messages[0].payload["error_type"], "UnreadableState")

    def test_dead_letters_are_reported_once(self):
        from rsi.flow.driver import report_dead_letters
        from rsi.mailbox import FileMailbox

        mailbox = FileMailbox(self.mailbox_root)
        mailbox.send(MessageEnvelope.command(
            run_id="run-1", message_type="eval.final", payload={}, idempotency_key="k1",
            actor="workflow", recipient="eval",
        ))
        message_id = mailbox.peek("eval", limit=1)[0].message_id
        mailbox.reject("eval", message_id, "broken message")
        self.assertEqual(report_dead_letters(self._bus(), mailbox, self.runs_root), 1)
        self.assertEqual(report_dead_letters(self._bus(), mailbox, self.runs_root), 0)
        messages = self._coordinator_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].payload["action"], "dead_lettered")


class FlowHandlerIncidentTests(unittest.TestCase):
    """A message the engine cannot process still has to reach the user."""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.config = self.base / "handlers.json"
        self.config.write_text(json.dumps({
            "version": 2,
            "handlers": {"workflow": {"entrypoint": "rsi.flow.handler:handle",
                                      "settings": {"runs_root": "runs"}, "timeout": 5,
                                      "max_attempts": 3, "mode": "sync"}},
        }), encoding="utf-8")

    def tearDown(self):
        self._temporary.cleanup()

    def _context(self, message: MessageEnvelope):
        from rsi.handler import HandlerContext
        from rsi.mailbox import FileMailbox
        from rsi.post_send import MessageBus

        mailbox = FileMailbox(self.base / "mailbox")
        return HandlerContext(bus=MessageBus(mailbox, config_file=self.config), mailbox=mailbox,
                              recipient="workflow", source=message, settings={"runs_root": "runs"},
                              config_file=self.config, attempt=1)

    def test_an_unknown_run_is_rejected_and_reported(self):
        from rsi.flow.handler import handle

        message = MessageEnvelope.command(run_id="nope", message_type="workflow.wake", payload={},
                                          idempotency_key="k", actor="driver", recipient="workflow")
        result = handle(message, self._context(message))
        self.assertEqual(result.disposition, "reject")
        self.assertEqual(len(result.outbound), 1)
        self.assertEqual(result.outbound[0].message_type, "workflow.incident")
        self.assertEqual(result.outbound[0].payload["severity"], FATAL)
        records = IncidentLog(self.base / "runs" / "nope" / "incidents.jsonl").read()
        self.assertEqual(records[0]["action"], "rejected")


if __name__ == "__main__":
    unittest.main()
