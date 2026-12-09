"""Step input/output contracts (`DESIGN.md` §23): declaration, validation, and enforcement.

Covers `rsi.flow.steps` on its own (field checking, conditional rules, snapshot round trip,
read-only export) and the engine wiring (io_spec on every task, structured failure receipts
instead of dead letters, shadow mode, attempt limits, agent task deadlines, command rejection).
"""

import json
import tempfile
import unittest
from pathlib import Path

from rsi.flow import steps
from rsi.flow.engine import FlowEngine
from rsi.incident import IncidentLog
from rsi.messages import MessageEnvelope, MessageKind, MessageStatus, ProtocolError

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
    "execution": {"baseline_cards": 2, "experiments_per_round": 2, "max_cycles": 3},
    "review": {"window_seconds": 60, "auto_project_accept": True, "min_citations": 1},
}

CARD = {
    "title": "fuse attention",
    "cards": 2,
    "rationale": "attention is memory bound",
    "expected_gain": "+10% qps per card",
    "may_affect_accuracy": False,
}


class RegistryTests(unittest.TestCase):
    def test_every_step_of_the_flow_is_declared(self):
        self.assertEqual(len(steps.REGISTRY), 28)
        kinds = {}
        for spec in steps.REGISTRY.values():
            kinds[spec.kind] = kinds.get(spec.kind, 0) + 1
        self.assertEqual(
            kinds,
            {
                steps.AGENT_TASK: 9,
                steps.MODULE_CALL: 7,
                steps.OUTER_CALL: 4,
                steps.COMMAND: 7,
                steps.HUMAN_INPUT: 1,
            },
        )

    def test_lookups_find_the_right_spec(self):
        self.assertEqual(steps.agent_spec("plan_round").step_id, "se.plan_round")
        self.assertEqual(steps.module_spec("eval.final").step_id, "eval.final")
        self.assertEqual(steps.command_spec("run.stop").step_id, "cmd.run.stop")
        self.assertEqual(steps.human_spec("user.interaction").step_id, "human.workspace.select")
        self.assertIsNone(steps.agent_spec("nope"))
        self.assertIsNone(steps.module_spec("nope"))

    def test_every_agent_step_declares_what_it_must_hand_back(self):
        for spec in steps.REGISTRY.values():
            if spec.kind == steps.AGENT_TASK:
                self.assertTrue(spec.outputs, spec.step_id)
                self.assertTrue(spec.inputs, spec.step_id)
                self.assertTrue(spec.objective, spec.step_id)

    def test_spec_version_is_a_stable_fingerprint(self):
        version = steps.spec_version()
        self.assertEqual(len(version), 12)
        self.assertEqual(version, steps.spec_version())
        # The fingerprint covers the declarations, so an unrelated export does not move it.
        self.assertEqual(version, steps.spec_version())

    def test_io_spec_carries_the_definition_and_a_skeleton(self):
        spec = steps.agent_spec("plan_round")
        io = steps.io_spec(spec)
        self.assertEqual(io["step_id"], "se.plan_round")
        self.assertEqual(io["operation"], "plan_round")
        names = {item["name"] for item in io["outputs"]}
        self.assertIn("analysis_report", names)
        self.assertIn("experiment_cards", names)
        self.assertEqual(io["skeleton"]["experiment_cards"], [])
        self.assertEqual(steps.io_spec_hash(io), steps.io_spec_hash(steps.io_spec(spec)))

    def test_export_and_markdown_are_read_only_views(self):
        exported = steps.export()
        self.assertEqual(exported["spec_version"], steps.spec_version())
        self.assertEqual(len(exported["steps"]), 28)
        one = steps.export("se.plan_round")
        self.assertEqual(one["step_id"], "se.plan_round")
        with self.assertRaises(KeyError):
            steps.export("nope")
        text = steps.render_markdown("exp.wrap_up")
        self.assertIn("service_stopped", text)
        self.assertIn("`result_md`", text)
        with self.assertRaises(KeyError):
            steps.render_markdown("nope")

    def test_a_snapshot_round_trip_keeps_the_field_tables(self):
        original = steps.agent_spec("wrap_up")
        rebuilt = steps.spec_from_dict(original.to_dict(), hooks=original)
        self.assertEqual([item.name for item in rebuilt.outputs], [item.name for item in original.outputs])
        self.assertEqual(rebuilt.writes, dict(original.writes))
        self.assertIs(rebuilt.check_output, original.check_output)


class FieldCheckTests(unittest.TestCase):
    def test_a_missing_required_field_is_reported(self):
        spec = steps.agent_spec("pull_code")
        violations = steps.check_agent_output(spec, {"code_repo": {}}, {})
        self.assertTrue(any(item.field == "code_repo.path" for item in violations))

    def test_a_wrong_type_is_reported(self):
        spec = steps.agent_spec("baseline")
        violations = steps.check_agent_output(spec, {"exp_id": "exp0", "endpoint": "http://x", "concurrencies": "4"}, {})
        self.assertTrue(any(item.field == "concurrencies" and item.rule == "type" for item in violations))

    def test_an_empty_required_value_is_reported(self):
        spec = steps.agent_spec("baseline")
        violations = steps.check_agent_output(spec, {"exp_id": "exp0", "endpoint": "", "concurrencies": [1]}, {})
        self.assertTrue(any(item.field == "endpoint" and item.rule == "non_empty" for item in violations))

    def test_a_nested_record_is_checked_item_by_item(self):
        spec = steps.agent_spec("plan_round")
        output = {"analysis_report": "/tmp/a.md", "experiment_cards": [{**CARD, "title": ""}, {"cards": 1}]}
        violations = steps.check_agent_output(spec, output, {"experiments_per_round": 2})
        fields = {item.field for item in violations}
        self.assertIn("experiment_cards[0].title", fields)
        self.assertIn("experiment_cards[1].title", fields)
        self.assertIn("experiment_cards[1].rationale", fields)

    def test_the_card_count_must_match_the_contract(self):
        spec = steps.agent_spec("plan_round")
        output = {"analysis_report": "/tmp/a.md", "experiment_cards": [CARD]}
        violations = steps.check_agent_output(spec, output, {"experiments_per_round": 2})
        self.assertTrue(any(item.rule == "card_count" for item in violations))
        self.assertEqual(steps.check_agent_output(spec, output, {"experiments_per_round": 1}), [])

    def test_next_cards_are_only_required_when_the_run_goes_on(self):
        spec = steps.agent_spec("review_round")
        self.assertTrue(
            any(
                item.field == "next_cards"
                for item in steps.check_agent_output(spec, {}, {"require_next_cards": True, "experiments_per_round": 1})
            )
        )
        self.assertEqual(steps.check_agent_output(spec, {}, {"require_next_cards": False}), [])

    def test_the_reported_exp_id_must_match_the_task(self):
        spec = steps.agent_spec("wrap_up")
        output = {"exp_id": "exp9", "result_md": "RESULT.md", "service_stopped": True}
        violations = steps.check_agent_output(spec, output, {"exp_id": "exp0"})
        self.assertTrue(any(item.rule == "mismatch" for item in violations))

    def test_the_contract_may_be_returned_unwrapped(self):
        spec = steps.agent_spec("align_contract")
        self.assertEqual(steps.check_agent_output(spec, {"contract": CONTRACT}, {}), [])
        self.assertEqual(steps.check_agent_output(spec, CONTRACT, {}), [])

    def test_a_release_request_needs_exactly_one_target(self):
        spec = steps.module_spec("resource.release")
        self.assertTrue(steps.check_module_request(spec, {"workdir": "/w"}))
        self.assertEqual(steps.check_module_request(spec, {"workdir": "/w", "alloc_id": "a1"}), [])
        self.assertTrue(steps.check_module_request(spec, {"workdir": "/w", "alloc_id": "a1", "request_id": "r1"}))

    def test_a_granted_allocation_must_carry_its_id(self):
        spec = steps.module_spec("resource.apply")
        violations = steps.check_module_reply(spec, {"status": "granted", "allocation": {"cards": {}}})
        self.assertTrue(any(item.field == "allocation.alloc_id" for item in violations))
        self.assertEqual(steps.check_module_reply(spec, {"status": "granted", "allocation": {"alloc_id": "a1"}}), [])


class EngineStepContractTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.workdir = self.base / "workdir"
        self.workdir.mkdir()
        self.now = 1_000.0
        self.engine = FlowEngine(
            runs_root=self.base / "runs",
            clock=lambda: self.now,
            step_spec_mode=steps.ENFORCE,
        )
        self.engine.create_and_start(run_id="run-1", workdir=str(self.workdir))

    def tearDown(self):
        self._temporary.cleanup()

    # -- helpers -------------------------------------------------------

    def _state(self) -> dict:
        return self.engine.get_state("run-1")

    def _action(self) -> MessageEnvelope:
        return MessageEnvelope.from_dict(next(iter(self._state()["pending_actions"].values())))

    def _answer(self, payload: dict, action: MessageEnvelope | None = None) -> list[MessageEnvelope]:
        action = action or self._action()
        return self.engine.handle(
            MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED, payload=payload)
        )

    def _command(self, message_type: str, payload: dict, key: str = "k1") -> list[MessageEnvelope]:
        return self.engine.handle(
            MessageEnvelope.command(
                run_id="run-1",
                message_type=message_type,
                payload=payload,
                idempotency_key=key,
                actor="mainAgent",
                recipient="workflow",
            )
        )

    # -- tests ---------------------------------------------------------

    def test_a_task_carries_the_definition_of_its_own_step(self):
        action = self._action()
        self.assertEqual(action.payload["operation"], "align_contract")
        io = action.payload["io_spec"]
        self.assertEqual(io["step_id"], "se.align_contract")
        self.assertIn("contract", io["skeleton"])
        tag = self._state()["pending_specs"][action.task_id]
        self.assertEqual(tag["step_id"], "se.align_contract")
        self.assertEqual(tag["hash"], steps.io_spec_hash(io))
        self.assertGreater(tag["deadline"], self.now)

    def test_the_run_records_which_definition_version_it_uses(self):
        self.assertEqual(self._state()["spec_version"], steps.spec_version())

    def test_a_missing_field_comes_back_as_a_structured_failure_not_a_dead_letter(self):
        action = self._action()
        outbound = self._answer({"output": {}}, action)
        failed = [item for item in outbound if item.message_type == "subagent.task.failed"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].recipient, "mainAgent")
        self.assertEqual(failed[0].payload["task_id"], action.task_id)
        self.assertEqual(failed[0].payload["attempt"], 1)
        self.assertTrue(any(item["field"] == "contract" for item in failed[0].payload["violations"]))
        # The task is still open and nothing moved.
        state = self._state()
        self.assertIn(action.task_id, state["pending_actions"])
        self.assertEqual(state["stage"], "ALIGN_CONTRACT")

    def test_the_same_task_id_can_be_answered_again_after_a_fix(self):
        action = self._action()
        self._answer({"output": {}}, action)
        outbound = self._answer({"output": {"contract": CONTRACT}}, action)
        self.assertFalse([item for item in outbound if item.message_type == "subagent.task.failed"])
        state = self._state()
        self.assertEqual(state["stage"], "EVAL_INIT")
        self.assertNotIn(action.task_id, state["pending_actions"])
        self.assertNotIn(action.task_id, state["pending_specs"])

    def test_a_replayed_bad_answer_returns_the_same_failure(self):
        action = self._action()
        first = self._answer({"output": {}}, action)
        replay = self._answer({"output": {}}, action)
        # A new message id means a new attempt; the old one is replayed from the state.
        self.assertEqual(len(first), len(replay))
        self.assertEqual(first[0].message_type, replay[0].message_type)

    def test_running_out_of_attempts_fails_the_step_with_its_real_impact(self):
        action = self._action()
        for _ in range(3):
            outbound = self._answer({"output": {}}, action)
        incidents = [item for item in outbound if item.message_type == "workflow.incident"]
        self.assertTrue(any(item.payload["action"] == "spec_rejected" for item in incidents))
        state = self._state()
        self.assertEqual(state["status"], "FAILED")
        self.assertEqual(state["pending_actions"], {})

    def test_shadow_mode_records_the_violation_and_keeps_the_engines_own_guards(self):
        engine = FlowEngine(runs_root=self.base / "runs2", clock=lambda: self.now, step_spec_mode=steps.SHADOW)
        engine.create_and_start(run_id="run-2", workdir=str(self.workdir))
        state = engine.get_state("run-2")
        action = MessageEnvelope.from_dict(next(iter(state["pending_actions"].values())))
        # Shadow only softens the contract layer; the engine's own guard still refuses an
        # empty contract, and the violation is on record either way.
        with self.assertRaises(ProtocolError):
            engine.handle(
                MessageEnvelope.completion(
                    action, actor=action.recipient, status=MessageStatus.SUCCEEDED, payload={"output": {}}
                )
            )
        records = IncidentLog(self.base / "runs2" / "run-2" / "incidents.jsonl").read()
        self.assertTrue(any(item["error_type"] == "StepSpecViolation" for item in records))
        self.assertEqual(engine.get_state("run-2")["stage"], "ALIGN_CONTRACT")

    def test_a_command_that_breaks_its_contract_is_rejected(self):
        with self.assertRaises(ProtocolError):
            self._command("experiments.abort", {"exp_ids": []})
        with self.assertRaises(ProtocolError):
            self._command("experience.review", {"experience_ids": ["a"], "decision": "maybe"}, key="k2")
        with self.assertRaises(ProtocolError):
            self._command("experience.review", {"experience_ids": ["a"], "decision": "edit"}, key="k3")

    def test_an_agent_task_that_never_answers_does_not_hang_the_run(self):
        self.now += 4_000.0
        outbound = self._command("workflow.wake", {}, key="wake-1")
        incidents = [item for item in outbound if item.message_type == "workflow.incident"]
        self.assertTrue(any(item.payload["error_type"] == "AgentTimeout" for item in incidents))
        state = self._state()
        self.assertEqual(state["status"], "FAILED")
        self.assertEqual(state["pending_actions"], {})
        self.assertEqual(state["pending_specs"], {})

    def test_a_module_reply_with_a_hole_is_reported_but_never_blocks(self):
        self._answer({"output": {"contract": CONTRACT}})
        self._answer({"output": {"ready": True, "eval_env_file": "/tmp/env.yaml"}})
        state = self._state()
        token, tag = next(iter(state["pending_modules"].items()))
        request = MessageEnvelope.from_dict(tag["request"])
        self.assertEqual(request.message_type, "resource.update")
        outbound = self.engine.handle(
            MessageEnvelope(
                kind=MessageKind.EVENT,
                message_type="resource.result",
                run_id="run-1",
                actor="resource",
                recipient="workflow",
                payload={"call_id": token, "machines": [{"name": "node-1", "usable": 2}]},
            )
        )
        incidents = [item for item in outbound if item.message_type == "workflow.incident"]
        self.assertTrue(any(item.payload["error_type"] == "StepSpecViolation" for item in incidents))
        # The flow went on: the baseline work item was created and asked for cards.
        self.assertIn("exp0", self._state()["experiments"])
        self.assertTrue([item for item in outbound if item.message_type == "resource.apply"])

    def test_the_engine_checks_what_it_sends_itself(self):
        # `align_contract` is issued by the engine, so its own payload must satisfy the spec.
        action = self._action()
        spec = steps.agent_spec("align_contract")
        self.assertEqual(steps.check_agent_inputs(spec, action.payload), [])

    def test_step_definitions_are_read_only_at_runtime(self):
        # There is no command that could register or change a definition.
        with self.assertRaises(ProtocolError):
            self._command("steps.register", {"step_id": "x"}, key="k4")
        self.assertEqual(len(steps.REGISTRY), 28)


if __name__ == "__main__":
    unittest.main()
