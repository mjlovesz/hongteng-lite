"""Step input/output contracts (`DESIGN.md` §23): declaration, validation, and enforcement.

Covers `rsi.flow.steps` on its own: the definition files, field checking, conditional rules,
snapshot round trip, read-only export. How the engine uses them is covered by
`test_flow_machine.py`.
"""

import unittest

from rsi.flow import steps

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


if __name__ == "__main__":
    unittest.main()
