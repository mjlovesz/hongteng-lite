import subprocess
import tempfile
import time
import unittest
from dataclasses import dataclass
from pathlib import Path

from rsi.knowledge import GitPublisher, KnowledgeStore
from rsi.messages import MessageEnvelope, MessageKind, MessageStatus
from rsi.state import FileRunRepository, InMemoryRunRepository, RunStatus, Stage
from rsi.workflow import WorkflowEngine


def contract(**overrides):
    value = {
        "scenario": {"isl": 1024, "osl": 128, "average_prefix_cache": 0.5},
        "constraints": {"ttft_p50_ms": 100, "tpot_p50_ms": 20},
        "target": {"qps": 110},
        "evaluation": {"min_qps_improvement_ratio": 0.03, "accuracy": {"max_drop_from_baseline": 0.01}},
        "execution": {"max_cycles": 1},
        "review": {"window_seconds": 0},
    }
    value.update(overrides)
    return value


@dataclass
class Scenario:
    candidate_qps_multiplier: float = 1.5
    candidate_ttft_multiplier: float = 1.0
    candidate_may_affect_accuracy: bool = False
    accuracy_score: float | None = 0.95


def metrics(qps_multiplier=1.0, ttft_multiplier=1.0, accuracy_score=0.95):
    runs = []
    for concurrency, qps, ttft in ((1, 20.0, 45.0), (4, 80.0, 80.0), (8, 140.0, 140.0)):
        runs.append(
            {
                "concurrency": concurrency,
                "qps": qps * qps_multiplier,
                "ttft_ms": [ttft * ttft_multiplier - 1, ttft * ttft_multiplier, ttft * ttft_multiplier + 1],
                "tpot_ms": [8.0, 9.0, 10.0],
            }
        )
    result = {
        "runs": runs,
        "profiles": {"single": "test://prof/single", "multi": "test://prof/multi"},
        "backend_state": {"generation": 0 if qps_multiplier == 1.0 else 1},
    }
    if accuracy_score is not None:
        result["accuracy"] = {"score": accuracy_score}
    return result


def output_for(action, scenario):
    operation = action.payload["operation"]
    if operation == "baseline":
        return metrics()
    if operation == "analyze":
        return {"summary": "analysis", "evidence_refs": []}
    if operation == "propose":
        return {
            "proposals": [
                {
                    "title": "candidate",
                    "priority": 10,
                    "may_affect_accuracy": scenario.candidate_may_affect_accuracy,
                    "changes": {},
                }
            ]
        }
    if operation == "develop":
        return {"summary": "developed", "diff_ref": "test://diff"}
    if operation == "evaluate":
        return metrics(
            scenario.candidate_qps_multiplier,
            scenario.candidate_ttft_multiplier,
            scenario.accuracy_score,
        )
    if operation == "summarize":
        status = action.payload["inputs"]["experiment"]["evaluation"]["status"]
        return {"execution_experience": "execution", "optimization_experience": f"optimization: {status}"}
    raise AssertionError(f"unexpected operation: {operation}")


def completion_for(action, scenario):
    if action.message_type == "user.interaction":
        kind = action.payload["interaction_kind"]
        answers = {"confirmed": True, "contract_patch": {}} if kind == "project.alignment" else {"decision": "accept"}
        return MessageEnvelope.completion(action, actor="tester", status=MessageStatus.SUCCEEDED, payload={"answers": answers})
    return MessageEnvelope.completion(
        action,
        actor=action.payload["role"],
        status=MessageStatus.SUCCEEDED,
        payload={"output": output_for(action, scenario)},
    )


def command(run_id, message_type, payload, key):
    return MessageEnvelope.command(
        run_id=run_id,
        message_type=message_type,
        payload=payload,
        idempotency_key=key,
        actor="tester",
        recipient="workflow",
    )


def alignment_completion(action):
    return MessageEnvelope.completion(
        action,
        actor="tester",
        status=MessageStatus.SUCCEEDED,
        payload={"answers": {"confirmed": True, "contract_patch": {}}},
    )


def single(messages):
    if len(messages) != 1:
        raise AssertionError(f"expected one outbound message, got {len(messages)}")
    return messages[0]


def run_workflow(root, scenario=None, run_contract=None, knowledge=None):
    scenario = scenario or Scenario()
    engine = WorkflowEngine(FileRunRepository(root / "runs"), knowledge=knowledge)
    state = engine.create_run(run_contract or contract())
    outbound = engine.start(state.run_id)
    for _ in range(100):
        if not outbound:
            outbound = engine.advance(state.run_id)
            if not outbound:
                if engine.get_state(state.run_id).status in {RunStatus.STOPPED, RunStatus.FAILED}:
                    break
                raise AssertionError("workflow is idle before reaching a terminal state")
        action = single(outbound)
        if action.message_type == "control.stop":
            break
        outbound = engine.handle(completion_for(action, scenario))
    else:
        raise AssertionError("workflow exceeded 100 input messages")
    return engine, state.run_id


class WorkflowTests(unittest.TestCase):
    def test_complete_message_sequence_promotes_baseline(self):
        with tempfile.TemporaryDirectory() as temporary:
            engine, run_id = run_workflow(Path(temporary))
            state = engine.get_state(run_id)
            self.assertEqual(state.stop_reason, "target_reached")
            self.assertEqual(len(state.context["baselines"]), 2)
            self.assertEqual(state.context["baselines"][0]["evaluation"]["best_qps"], 80)
            self.assertEqual(state.context["baselines"][1]["evaluation"]["best_qps"], 120)
            self.assertTrue(all(item["status"] == "pending_review" for item in state.context["experiences"]))
            self.assertFalse(hasattr(engine, "next"))
            self.assertFalse(hasattr(engine, "record_task_message"))

    def test_contract_roles_control_recipient_and_task_assignment(self):
        engine = WorkflowEngine(InMemoryRunRepository())
        custom = contract(roles={"coordinator": "router", "executor": "worker", "optimizer": "advisor"})
        state = engine.create_run(custom, "run-custom-roles")
        alignment = single(engine.start(state.run_id))
        self.assertEqual(alignment.recipient, "router")
        baseline = single(engine.handle(alignment_completion(alignment)))
        self.assertEqual(baseline.recipient, "router")
        self.assertEqual(baseline.payload["role"], "worker")

    def test_duplicate_completion_does_not_advance_twice(self):
        engine = WorkflowEngine(InMemoryRunRepository())
        state = engine.create_run(contract(), "run-duplicate")
        alignment = single(engine.start(state.run_id))
        completion = alignment_completion(alignment)
        baseline = single(engine.handle(completion))
        version = engine.get_state(state.run_id).state_version
        repeated = single(engine.handle(completion))
        self.assertEqual(repeated.message_id, baseline.message_id)
        self.assertEqual(engine.get_state(state.run_id).state_version, version)
        self.assertEqual(baseline.payload["operation"], "baseline")

    def test_handle_returns_multiple_outputs_and_replays_them(self):
        class MultiOutputEngine(WorkflowEngine):
            def _advance_state(self, state, *, emit_terminal):
                return [
                    MessageEnvelope.action(
                        run_id=state.run_id,
                        message_type="control.notify",
                        payload={"channel": channel},
                        state_version=state.state_version,
                        actor="workflow",
                        recipient=channel,
                    )
                    for channel in ("monitor", "mainAgent")
                ]

        engine = MultiOutputEngine(InMemoryRunRepository())
        state = engine.create_run(contract(), "run-multiple-outputs")
        first = engine.handle(command(state.run_id, "run.pause", {}, "pause-1"))
        duplicate = engine.handle(command(state.run_id, "run.pause", {}, "pause-1"))
        self.assertEqual([item.recipient for item in first], ["monitor", "mainAgent"])
        self.assertEqual([item.message_id for item in duplicate], [item.message_id for item in first])

    def test_idle_advance_does_not_resend_pending_action(self):
        engine = WorkflowEngine(InMemoryRunRepository())
        state = engine.create_run(contract(), "run-idle")
        action = single(engine.start(state.run_id))
        self.assertIsNotNone(action)
        self.assertEqual(engine.advance(state.run_id), [])

    def test_ineffective_proposal_keeps_baseline_but_creates_experience(self):
        with tempfile.TemporaryDirectory() as temporary:
            engine, run_id = run_workflow(Path(temporary), Scenario(candidate_qps_multiplier=1.0))
            state = engine.get_state(run_id)
            self.assertEqual(len(state.context["baselines"]), 1)
            experiment = state.context["experiments"][0]
            self.assertEqual(experiment["evaluation"]["status"], "INEFFECTIVE")
            self.assertEqual(experiment["baseline_before"], experiment["baseline_after"])
            self.assertEqual(len(state.context["experiences"]), 2)

    def test_accuracy_risk_without_accuracy_result_is_invalid(self):
        scenario = Scenario(candidate_may_affect_accuracy=True, accuracy_score=None)
        with tempfile.TemporaryDirectory() as temporary:
            engine, run_id = run_workflow(Path(temporary), scenario)
            result = engine.get_state(run_id).context["experiments"][0]["evaluation"]
            self.assertEqual(result["status"], "INVALID")
            self.assertIn("ACCURACY_REQUIRED_BUT_MISSING", result["reasons"])
            self.assertTrue(result["accuracy_required"])

    def test_human_stop_cancels_running_subagent(self):
        engine = WorkflowEngine(InMemoryRunRepository())
        state = engine.create_run(contract(), "run-stop")
        baseline = single(engine.handle(alignment_completion(single(engine.start(state.run_id)))))
        engine.handle(
            MessageEnvelope(
                kind=MessageKind.EVENT,
                message_type="subagent.started",
                run_id=state.run_id,
                task_id=baseline.task_id,
                session_id=baseline.session_id,
                correlation_id=baseline.message_id,
                actor="EXEC",
                recipient="workflow",
                payload={"role": "EXEC"},
            )
        )
        cancel = single(engine.handle(command(state.run_id, "run.stop", {"reason": "test stop"}, "stop-1")))
        self.assertEqual(cancel.message_type, "control.cancel")
        original = MessageEnvelope.from_dict(cancel.payload["original_action"])
        cancelled = MessageEnvelope.completion(original, actor="EXEC", status=MessageStatus.CANCELLED, payload={})
        stopped = single(engine.handle(cancelled))
        self.assertEqual(stopped.message_type, "control.stop")
        self.assertEqual(engine.get_state(state.run_id).stop_reason, "test stop")

    def test_pending_task_is_invalidated_when_environment_changes(self):
        engine = WorkflowEngine(InMemoryRunRepository())
        state = engine.create_run(contract(), "run-environment")
        old_action = single(engine.handle(alignment_completion(single(engine.start(state.run_id)))))
        new_action = single(
            engine.handle(
                command(state.run_id, "environment.change", {"patch": {"devices": ["gpu1", "gpu2"]}}, "environment-1")
            )
        )
        self.assertNotEqual(new_action.message_id, old_action.message_id)
        self.assertEqual(engine.get_state(state.run_id).contract["environment"]["devices"], ["gpu1", "gpu2"])

    def test_review_timeout_does_not_accept_experience(self):
        engine = WorkflowEngine(InMemoryRunRepository())
        state = engine.create_run(contract(review={"window_seconds": 0.03}), "run-review")
        action = single(engine.start(state.run_id))
        scenario = Scenario()
        for _ in range(100):
            if engine.get_state(state.run_id).stage == Stage.REVIEW:
                break
            action = single(engine.handle(completion_for(action, scenario)))
        self.assertEqual(action.payload["interaction_kind"], "review.experience")
        time.sleep(0.05)
        stopped = single(engine.advance(state.run_id))
        self.assertEqual(stopped.message_type, "control.stop")
        current = engine.get_state(state.run_id)
        self.assertEqual(current.status, RunStatus.STOPPED)
        self.assertTrue(all(item["status"] == "pending_review" for item in current.context["experiences"]))

    def test_git_gate_requires_human_acceptance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            knowledge = KnowledgeStore(root / "knowledge")
            engine, run_id = run_workflow(root, knowledge=knowledge)
            experience = engine.get_state(run_id).context["experiences"][0]
            repository = root / "shared.git"
            repository.mkdir()
            subprocess.run(["git", "init"], cwd=repository, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
            publisher = GitPublisher(knowledge, repository)
            with self.assertRaises(PermissionError):
                publisher.publish(experience["experience_id"])
            engine.handle(
                command(
                    run_id,
                    "review.submit",
                    {"decision": "accept", "experience_ids": [experience["experience_id"]], "reviewer": "tester"},
                    "review-after-run-1",
                )
            )
            self.assertTrue(publisher.publish(experience["experience_id"]).exists())

    def test_file_repository_recovers_final_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            engine, run_id = run_workflow(root)
            recovered = WorkflowEngine(FileRunRepository(root / "runs")).get_state(run_id)
            self.assertEqual(recovered.status, RunStatus.STOPPED)
            self.assertEqual(len(recovered.context["baselines"]), 2)
            self.assertTrue((root / "runs" / run_id / "state.json").exists())


if __name__ == "__main__":
    unittest.main()
