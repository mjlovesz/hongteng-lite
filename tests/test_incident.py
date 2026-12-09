"""Every exception has to reach the user: three severities, one channel (DESIGN §22).

Covers the incident record itself, the engine's classification and retry deadline, the
worker's crash/dead-letter reporting, the driver's patrol, and the CLI view.
"""

import json
import tempfile
import unittest
from pathlib import Path

from rsi.flow.engine import FlowEngine
from rsi.incident import BYPASS, FATAL, RETRYABLE, Incident, IncidentLog, escalate, retry_delay
from rsi.messages import MessageEnvelope, MessageKind, MessageStatus

CONTRACT = {
    "project": {"name": "demo", "code_path": "/tmp/demo"},
    "environment": {
        "servers": ["node-1"],
        "machines": [{"server": "node-1", "cards": ["card-0", "card-1"]}],
        "weights": "/models/demo",
        "image": "registry/demo:latest",
    },
    "constraints": {"ttft_ms": 100.0, "tpot_ms": 20.0, "percentile": "p50"},
    "target": {"qps_per_card": 100.0},
    "optimization": {"allowed_surfaces": ["launch", "engine"]},
    "execution": {"baseline_cards": 2, "experiments_per_round": 1, "max_cycles": 1},
    "review": {"window_seconds": 60, "auto_project_accept": True, "min_citations": 1},
}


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


class EngineIncidentTests(unittest.TestCase):
    """The engine decides what an exception means and pushes it to the coordinator."""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.workdir = self.base / "workdir"
        self.workdir.mkdir()
        self.now = 1000.0
        self.engine = FlowEngine(
            runs_root=self.base / "runs",
            clock=lambda: self.now,
            module_timeouts={"eval": 60.0, "resource": 30.0, "experience": 30.0, "compare": 30.0},
            module_max_attempts={"eval": 2, "resource": 2, "experience": 2, "compare": 2},
        )
        self.engine.create_and_start(run_id="run-1")
        self._answer_select()
        self._answer({"output": {"contract": CONTRACT}})
        self._answer({"output": {"ready": True, "eval_env_file": str(self.workdir / "eval_env.yaml")}})
        self._reply_resource("resource.update")
        self._reply_resource("resource.apply")
        self._answer({"output": {"exp_id": "exp0", "exp_dir": str(self.workdir / "exp0")}})
        self._answer({"output": {"exp_id": "exp0", "endpoint": "http://node-1:8000", "concurrencies": [1, 4],
                                 "cited_experiences": [], "failure_tags": []}})

    def tearDown(self):
        self._temporary.cleanup()

    # -- helpers -------------------------------------------------------

    def _state(self) -> dict:
        return self.engine.get_state("run-1")

    def _incidents(self) -> list[dict]:
        return IncidentLog(self.base / "runs" / "run-1" / "incidents.jsonl").read()

    def _answer(self, payload: dict) -> list[MessageEnvelope]:
        action = MessageEnvelope.from_dict(next(iter(self._state()["pending_actions"].values())))
        return self.engine.handle(
            MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED, payload=payload)
        )

    def _answer_select(self) -> None:
        action = MessageEnvelope.from_dict(next(iter(self._state()["pending_actions"].values())))
        self.engine.handle(
            MessageEnvelope.completion(
                action, actor=action.recipient, status=MessageStatus.SUCCEEDED,
                payload={"answers": {"mode": "new", "workdir": str(self.workdir), "existing_files": [],
                                     "existing_contract": None}},
            )
        )

    def _request(self, message_type: str) -> tuple[str, MessageEnvelope]:
        for token, tag in self._state()["pending_modules"].items():
            request = MessageEnvelope.from_dict(tag["request"])
            if request.message_type == message_type:
                return token, request
        raise AssertionError(f"no pending {message_type}")

    def _reply_resource(self, message_type: str) -> None:
        from rsi.flow import resource as resource_module
        from rsi.handler import HandlerContext
        from rsi.mailbox import FileMailbox
        from rsi.post_send import MessageBus

        token, request = self._request(message_type)
        bus = MessageBus(self.base / "msg", config_file=self.base / "handlers.json")
        context = HandlerContext(bus=bus, mailbox=FileMailbox(self.base / "msg"), recipient=request.recipient,
                                 source=request, settings={}, config_file=self.base / "handlers.json", attempt=1)
        for message in resource_module.handle(request, context).outbound:
            self.engine.handle(message)

    def _fail(self, message_type: str, error: str, error_type: str = "ModuleFailure") -> list[MessageEnvelope]:
        token, request = self._request(message_type)
        return self.engine.handle(
            MessageEnvelope(
                kind=MessageKind.EVENT,
                message_type=f"{message_type}.failed",
                run_id="run-1",
                actor=request.recipient,
                recipient="workflow",
                payload={"call_id": token, "error": error, "error_type": error_type},
            )
        )

    def _write_state(self, state: dict) -> None:
        path = self.base / "runs" / "run-1" / "state.json"
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")

    def _inject_experiment(self, exp_id: str = "exp1") -> None:
        """Add a card experiment to the run, so an experiment-level failure can be exercised."""
        state = self._state()
        state["experiments"][exp_id] = {
            "exp_id": exp_id, "kind": "cards", "title": "t", "status": "running", "step": "final",
            "round": 1, "cards": 1, "baseline_exp_id": "exp0", "session_id": "s", "profiles": {},
            "cited_experiences": [], "failure_tags": [],
        }
        state["current_batch"] = {"exp_ids": [exp_id], "kind": "cards"}
        self._write_state(state)

    def _inject_call(self, message_type: str, *, mailbox: str = "eval", exp_id: str | None = None,
                     outer: bool = False) -> tuple[str, MessageEnvelope]:
        """Register a pending module call the engine did not make itself."""
        state = self._state()
        seq = int(state.get("module_seq", 0)) + 1
        state["module_seq"] = seq
        token = f"run-1:m{seq}"
        request = MessageEnvelope.command(
            run_id="run-1", message_type=message_type, payload={"call_id": token},
            idempotency_key=f"run-1:module:{seq}", actor="workflow", recipient=mailbox,
        )
        state["pending_modules"][token] = {
            "token": token, "request": request.to_dict(), "exp_id": exp_id,
            "step": "outer" if outer else "final", "label": None, "outer": outer,
            "attempts": 1, "sent_at": self.now, "deadline": self.now + 60.0,
        }
        self._write_state(state)
        return token, request

    def _fail_token(self, token: str, request: MessageEnvelope, error: str) -> list[MessageEnvelope]:
        return self.engine.handle(
            MessageEnvelope(
                kind=MessageKind.EVENT,
                message_type=f"{request.message_type}.failed",
                run_id="run-1",
                actor=request.recipient,
                recipient="workflow",
                payload={"call_id": token, "error": error, "error_type": "ModuleFailure"},
            )
        )

    def _incident_events(self, outbound: list[MessageEnvelope]) -> list[dict]:
        return [m.payload for m in outbound if m.message_type == "workflow.incident"]

    # -- classification ------------------------------------------------

    def test_a_failed_baseline_is_fatal_and_the_user_is_told(self):
        outbound = self._fail("eval.final", "aiperf: connection refused")
        events = self._incident_events(outbound)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["severity"], FATAL)
        self.assertEqual(events[0]["action"], "run_failed")
        self.assertEqual(events[0]["source"], "eval")
        self.assertIn("基线", events[0]["impact"])
        self.assertTrue(events[0]["next"].startswith("需人工介入"))
        self.assertEqual(self._state()["experiments"]["exp0"]["final_status"], "failed")
        self.assertEqual([item["severity"] for item in self._incidents()], [FATAL])
        # Once the work is wound down there is nothing to build on, so the run itself fails.
        self._answer({"output": {"exp_id": "exp0", "result_md": "RESULT.md", "service_stopped": True,
                                 "cited_experiences": [], "failure_tags": []}})
        self._reply_resource("resource.release")
        self.assertEqual(self._state()["status"], "FAILED")

    def test_a_failed_experiment_is_reported_but_does_not_stop_the_run(self):
        self._inject_experiment("exp1")
        token, request = self._inject_call("eval.final", exp_id="exp1")
        outbound = self._fail_token(token, request, "aiperf: connection refused")
        events = self._incident_events(outbound)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["severity"], BYPASS)
        self.assertEqual(events[0]["action"], "work_failed")
        self.assertEqual(events[0]["exp_id"], "exp1")
        self.assertIn("其余实验继续", events[0]["impact"])
        self.assertEqual(events[0]["next"], "无需操作；SE 复盘时会看到这次失败")
        state = self._state()
        self.assertEqual(state["experiments"]["exp1"]["final_status"], "failed")
        self.assertEqual(state["status"], "ACTIVE")  # one failed experiment never fails the run

    def test_an_outer_loop_failure_is_reported_instead_of_dropped(self):
        outbound = self._fail("eval.final", "aiperf: connection refused")
        self.assertTrue(self._incident_events(outbound))
        self._answer({"output": {"exp_id": "exp0", "result_md": "RESULT.md", "service_stopped": True,
                                 "cited_experiences": [], "failure_tags": []}})
        self._reply_resource("resource.release")
        state = self._state()
        outer = {t: v for t, v in state["pending_modules"].items() if v.get("outer")}
        self.assertTrue(outer)

        token = next(iter(outer))
        request = MessageEnvelope.from_dict(outer[token]["request"])
        outbound = self.engine.handle(
            MessageEnvelope(kind=MessageKind.EVENT, message_type=f"{request.message_type}.failed", run_id="run-1",
                            actor=request.recipient, recipient="workflow",
                            payload={"call_id": token, "error": "library not configured", "error_type": "ModuleFailure"})
        )
        events = self._incident_events(outbound)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["severity"], BYPASS)
        self.assertEqual(events[0]["action"], "ignored")
        self.assertEqual(events[0]["source"], "experience")
        self.assertIn("内环实验不受影响", events[0]["impact"])

    def test_repeated_bypasses_escalate_to_retryable(self):
        severities = []
        for _ in range(3):
            token, request = self._inject_call("experience.cite", mailbox="experience", outer=True)
            outbound = self._fail_token(token, request, "library not configured")
            severities.extend(item["severity"] for item in self._incident_events(outbound))
        # One skipped governance step is fine; three in a row is a pattern, not bad luck.
        self.assertEqual(severities, [BYPASS, BYPASS, RETRYABLE])
        self.assertEqual(self._state()["failure_streaks"]["experience"], 3)

    def test_a_successful_call_clears_the_streak(self):
        for _ in range(2):
            token, request = self._inject_call("experience.cite", mailbox="experience", outer=True)
            self._fail_token(token, request, "boom")
        token, request = self._inject_call("experience.cite", mailbox="experience", outer=True)
        self.engine.handle(
            MessageEnvelope(kind=MessageKind.EVENT, message_type="experience.cited", run_id="run-1",
                            actor="experience", recipient="workflow", payload={"call_id": token, "event_id": "e"})
        )
        self.assertNotIn("experience", self._state()["failure_streaks"])

    def test_a_missing_card_pool_is_fatal(self):
        # A fresh run that only initialises the pool, then the pool call fails.
        engine = FlowEngine(runs_root=self.base / "runs2", clock=lambda: self.now)
        engine.create_and_start(run_id="run-2")
        state = engine.get_state("run-2")
        action = MessageEnvelope.from_dict(next(iter(state["pending_actions"].values())))
        engine.handle(MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED,
                                                 payload={"answers": {"mode": "new", "workdir": str(self.workdir),
                                                                      "existing_files": [], "existing_contract": None}}))
        state = engine.get_state("run-2")
        action = MessageEnvelope.from_dict(next(iter(state["pending_actions"].values())))
        engine.handle(MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED,
                                                 payload={"output": {"contract": CONTRACT}}))
        state = engine.get_state("run-2")
        action = MessageEnvelope.from_dict(next(iter(state["pending_actions"].values())))
        engine.handle(MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED,
                                                 payload={"output": {"ready": True, "eval_env_file": "x"}}))
        state = engine.get_state("run-2")
        token, tag = next(iter(state["pending_modules"].items()))
        request = MessageEnvelope.from_dict(tag["request"])
        outbound = engine.handle(
            MessageEnvelope(kind=MessageKind.EVENT, message_type="resource.update.failed", run_id="run-2",
                            actor=request.recipient, recipient="workflow",
                            payload={"call_id": token, "error": "no such machine", "error_type": "ModuleFailure"})
        )
        events = self._incident_events(outbound)
        self.assertEqual(events[0]["severity"], FATAL)
        self.assertEqual(events[0]["action"], "run_failed")
        self.assertIn("卡池", events[0]["impact"])
        self.assertEqual(engine.get_state("run-2")["status"], "FAILED")

    def test_a_stray_reply_is_reported_not_swallowed(self):
        outbound = self.engine.handle(
            MessageEnvelope(kind=MessageKind.EVENT, message_type="eval.result", run_id="run-1",
                            actor="eval", recipient="workflow",
                            payload={"call_id": "run-1:m999", "complete": True})
        )
        events = self._incident_events(outbound)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["severity"], BYPASS)
        self.assertEqual(events[0]["error_type"], "UnmatchedReply")

    def test_module_warnings_become_bypass_incidents(self):
        token, _ = self._request("eval.final")
        outbound = self.engine.handle(
            MessageEnvelope(kind=MessageKind.EVENT, message_type="eval.result", run_id="run-1",
                            actor="eval", recipient="workflow",
                            payload={"call_id": token, "exp_id": "exp0", "complete": True, "points": [],
                                     "concurrencies": [1, 4], "scenario": {"isl": 1, "osl": 1, "apc": 0.0},
                                     "record_file": str(self.workdir / "aiperf" / "record.json"),
                                     "warnings": ["最终测试未完成：c4/final_c4_run1: metrics not extracted"]})
        )
        events = self._incident_events(outbound)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["severity"], BYPASS)
        self.assertEqual(events[0]["action"], "degraded")
        self.assertIn("metrics not extracted", events[0]["error"])

    # -- deadlines -----------------------------------------------------

    def test_a_call_that_never_answers_is_retried_and_reported(self):
        token, request = self._request("eval.final")
        self.now += 61.0  # past the eval deadline
        outbound = self.engine.handle(
            MessageEnvelope.command(run_id="run-1", message_type="workflow.wake", payload={"reason": "test"},
                                    idempotency_key="wake-1", actor="driver", recipient="workflow")
        )
        retries = [m for m in outbound if m.message_type == "eval.final"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0].payload["call_id"], token)  # same call, so a late reply still matches
        self.assertNotEqual(retries[0].message_id, request.message_id)  # but a new message, so it is delivered
        events = self._incident_events(outbound)
        self.assertEqual(events[0]["severity"], RETRYABLE)
        self.assertEqual(events[0]["action"], "retrying")
        self.assertEqual(events[0]["attempt"], 2)
        tag = self._state()["pending_modules"][token]
        self.assertEqual(tag["attempts"], 2)

    def test_a_call_that_keeps_timing_out_fails_with_its_real_impact(self):
        self.now += 61.0
        self.engine.handle(
            MessageEnvelope.command(run_id="run-1", message_type="workflow.wake", payload={"reason": "test"},
                                    idempotency_key="wake-1", actor="driver", recipient="workflow")
        )
        self.now += 61.0
        outbound = self.engine.handle(
            MessageEnvelope.command(run_id="run-1", message_type="workflow.wake", payload={"reason": "test"},
                                    idempotency_key="wake-2", actor="driver", recipient="workflow")
        )
        self.assertEqual(self._state()["pending_modules"], {})  # nothing left hanging
        events = self._incident_events(outbound)
        self.assertTrue(events)
        self.assertIn(events[0]["severity"], (FATAL, BYPASS))
        self.assertEqual(events[0]["error_type"], "ModuleTimeout")
        self.assertEqual(self._state()["experiments"]["exp0"]["final_status"], "failed")

    def test_a_late_reply_after_a_retry_still_lands(self):
        token, _ = self._request("eval.final")
        self.now += 61.0
        self.engine.handle(
            MessageEnvelope.command(run_id="run-1", message_type="workflow.wake", payload={"reason": "test"},
                                    idempotency_key="wake-1", actor="driver", recipient="workflow")
        )
        self.engine.handle(
            MessageEnvelope(kind=MessageKind.EVENT, message_type="eval.result", run_id="run-1",
                            actor="eval", recipient="workflow",
                            payload={"call_id": token, "complete": True, "points": [], "concurrencies": [1, 4]})
        )
        work = self._state()["experiments"]["exp0"]
        self.assertIsNotNone(work["final_record"])  # the original call_id still matches
        self.assertNotIn(token, self._state()["pending_modules"])

    # -- acknowledgement ----------------------------------------------

    def test_the_user_can_acknowledge_incidents(self):
        self._fail("eval.final", "boom")
        incident_id = self._incidents()[0]["incident_id"]
        self.engine.handle(
            MessageEnvelope.command(run_id="run-1", message_type="incident.ack",
                                    payload={"incident_ids": [incident_id]},
                                    idempotency_key="ack-1", actor="mainAgent", recipient="workflow")
        )
        self.assertIn(incident_id, self._state()["incident_acks"])

    def test_ack_requires_ids_or_all(self):
        with self.assertRaises(Exception):
            self.engine.handle(
                MessageEnvelope.command(run_id="run-1", message_type="incident.ack", payload={},
                                        idempotency_key="ack-bad", actor="mainAgent", recipient="workflow")
            )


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
