import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from rsi.flow import judge
from rsi.flow.engine import FlowEngine
from rsi.flow.eval import DEFAULT_EVAL_ENV, DEFAULT_PERF_METRIC_MAP, ensure_experiment_layout, extract_measured, run_perf
from rsi.flow.experience import ExperienceStore
from rsi.messages import MessageEnvelope, MessageKind, MessageStatus

CONTRACT = {
    "project": {"name": "demo", "code_path": "/tmp/demo"},
    "environment": {
        "servers": ["node-1"],
        "devices": ["card-0", "card-1"],
        "weights": "/models/demo",
        "image": "registry/demo:latest",
    },
    "constraints": {"ttft_ms": 100.0, "tpot_ms": 20.0, "percentile": "p50"},
    "target": {"qps_per_card": 100.0},
    "optimization": {"allowed_surfaces": ["launch", "engine"]},
}


def _complete(engine: FlowEngine, state: dict, payload: dict, *, status=MessageStatus.SUCCEEDED):
    action = MessageEnvelope.from_dict(state["pending_action"])
    completion = MessageEnvelope.completion(action, actor=action.recipient, status=status, payload=payload)
    return engine.handle(completion)


class JudgeTests(unittest.TestCase):
    def test_percentile_p50_and_p99(self):
        self.assertEqual(judge.percentile([3.0, 1.0, 2.0], "p50"), 2.0)
        self.assertEqual(judge.percentile(list(range(1, 101)), "p99"), 99.0)
        with self.assertRaises(ValueError):
            judge.percentile([], "p50")
        with self.assertRaises(ValueError):
            judge.percentile([1.0], "p95")

    def test_metric_value_accepts_samples_scalar_and_mapping(self):
        self.assertEqual(judge.metric_value([10.0, 20.0, 30.0], "p50"), 20.0)
        self.assertEqual(judge.metric_value(42.0, "p50"), 42.0)
        self.assertEqual(judge.metric_value({"p50": 12.5, "p99": 40.0}, "p50"), 12.5)
        self.assertEqual(judge.metric_value({"p50": 12.5, "p99": 40.0}, "p99"), 40.0)
        self.assertEqual(judge.metric_value({"avg": 7.0}, "p50"), 7.0)
        with self.assertRaises(ValueError):
            judge.metric_value(True, "p50")

    def test_qps_per_card_prefers_explicit_then_total_then_legacy(self):
        self.assertEqual(judge.qps_per_card({"qps_per_card": 12.0}, 4), 12.0)
        self.assertEqual(judge.qps_per_card({"qps_total": 40.0}, 4), 10.0)
        self.assertEqual(judge.qps_per_card({"qps": 40.0, "is_total_qps": True}, 4), 10.0)
        self.assertEqual(judge.qps_per_card({"qps": 40.0}, 4), 40.0)
        with self.assertRaises(KeyError):
            judge.qps_per_card({}, 4)

    def test_missing_profiles_reports_each_gap(self):
        self.assertEqual(judge.missing_profiles({"single": "a", "multi": "b"}), [])
        self.assertEqual(judge.missing_profiles({"single": "a"}), ["PROFILE_MULTI_MISSING"])
        self.assertEqual(judge.missing_profiles(None), ["PROFILES_MISSING"])

    def test_summarize_runs_reports_which_run_is_broken(self):
        summary = judge.summarize_runs([{"concurrency": 1}], CONTRACT)
        self.assertEqual(summary["status"], "INVALID")
        self.assertTrue(summary["reasons"][0].startswith("BENCHMARK_INCOMPLETE:run[0]"))

    def test_summarize_runs_rejects_missing_accuracy(self):
        runs = [{"concurrency": 4, "qps_per_card": 150.0, "ttft_ms": 50.0, "tpot_ms": 10.0}]
        contract = {**CONTRACT, "accuracy": {"enabled": True}}
        summary = judge.summarize_runs(runs, contract)
        self.assertEqual(summary["status"], "INVALID")
        self.assertEqual(summary["reasons"], ["ACCURACY_REQUIRED_BUT_MISSING"])

    def test_summarize_runs_marks_target_reached(self):
        runs = [{"concurrency": 4, "qps_per_card": 150.0, "ttft_ms": [50.0, 60.0], "tpot_ms": [10.0, 12.0]}]
        summary = judge.summarize_runs(runs, CONTRACT)
        self.assertEqual(summary["status"], "VALID")
        self.assertTrue(summary["target_reached"])
        self.assertEqual(summary["device_count"], 2)
        self.assertEqual(summary["best_concurrency"], 4)

    def test_summarize_runs_invalid_when_no_concurrency_meets_slo(self):
        runs = [{"concurrency": 4, "qps_per_card": 150.0, "ttft_ms": 500.0, "tpot_ms": 10.0}]
        summary = judge.summarize_runs(runs, CONTRACT)
        self.assertEqual(summary["status"], "INVALID")
        self.assertEqual(summary["reasons"], ["NO_CONCURRENCY_MEETS_SLO"])


class EvalTests(unittest.TestCase):
    def test_layout_does_not_create_service_side_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = ensure_experiment_layout(Path(temporary) / "exp0")
            created = {item.name for item in root.iterdir()}
            self.assertEqual(created, {"aiperf", "prof", "hostprof", "parse", "result"})
            self.assertNotIn("cmd", created)
            self.assertNotIn("log", created)

    def test_extract_measured_uses_aggregate_metrics(self):
        measured = extract_measured(
            raw_metrics={
                "request_throughput": 200.0,
                "time_to_first_token": {"p50": 55.0, "p99": 90.0},
                "time_per_output_token": {"p50": 11.0, "p99": 19.0},
            },
            profile_file=Path("missing.jsonl"),
            concurrency=4,
            device_count=2,
            metric_map=DEFAULT_PERF_METRIC_MAP,
            latency_scale=1.0,
            raw_file="/tmp/metrics.json",
        )
        self.assertTrue(measured["extracted"])
        self.assertEqual(measured["qps_total"], 200.0)
        self.assertEqual(measured["qps_per_card"], 100.0)
        self.assertEqual(measured["ttft_source"], "aggregate")
        self.assertEqual(measured["ttft_ms"]["p50"], 55.0)

    def test_extract_measured_prefers_per_request_samples(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "profile_export.jsonl"
            profile.write_text(
                "\n".join(
                    json.dumps(record)
                    for record in (
                        {"time_to_first_token": 40.0, "time_per_output_token": 8.0},
                        {"time_to_first_token": 60.0, "time_per_output_token": 12.0},
                        {"time_to_first_token": 50.0, "time_per_output_token": 10.0},
                    )
                ),
                encoding="utf-8",
            )
            measured = extract_measured(
                raw_metrics={"request_throughput": 200.0},
                profile_file=profile,
                concurrency=4,
                device_count=2,
                metric_map=DEFAULT_PERF_METRIC_MAP,
                latency_scale=1.0,
                raw_file=None,
            )
            self.assertTrue(measured["extracted"])
            self.assertEqual(measured["ttft_source"], "samples")
            self.assertEqual(measured["ttft_ms"], [40.0, 60.0, 50.0])

    def test_extract_measured_reports_missing_metrics_without_inventing(self):
        measured = extract_measured(
            raw_metrics={},
            profile_file=Path("missing.jsonl"),
            concurrency=4,
            device_count=2,
            metric_map=DEFAULT_PERF_METRIC_MAP,
            latency_scale=1.0,
            raw_file=None,
        )
        self.assertFalse(measured["extracted"])
        self.assertIsNone(measured["qps_per_card"])
        self.assertIsNone(measured["ttft_ms"])
        self.assertIn("qps_total", measured["extract_error"])

    def test_run_perf_output_is_directly_consumable_by_judge(self):
        with tempfile.TemporaryDirectory() as temporary:
            exp_dir = Path(temporary) / "exp0"

            def runner(argv, cwd, env, timeout):
                out_dir = Path(argv[argv.index("--output-dir") + 1])
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "metrics.json").write_text(
                    json.dumps({"request_throughput": 240.0}), encoding="utf-8"
                )
                (out_dir / "profile_export.jsonl").write_text(
                    "\n".join(
                        json.dumps(record)
                        for record in (
                            {"time_to_first_token": 50.0, "time_per_output_token": 10.0},
                            {"time_to_first_token": 60.0, "time_per_output_token": 12.0},
                        )
                    ),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

            record = run_perf(
                endpoint="127.0.0.1:8000",
                concurrency=4,
                exp_dir=exp_dir,
                eval_env=DEFAULT_EVAL_ENV,
                device_count=2,
                runner=runner,
            )
            measured = record["measured"]
            self.assertTrue(measured["extracted"])
            self.assertTrue(Path(record["measured_file"]).exists())

            # The workflow consumes the measured block verbatim — no agent retyping.
            summary = judge.summarize_runs([measured], CONTRACT)
            self.assertEqual(summary["status"], "VALID")
            self.assertEqual(summary["best_qps_per_card"], 120.0)
            self.assertTrue(summary["target_reached"])


class ExperienceTests(unittest.TestCase):
    def test_submit_is_idempotent_through_index(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ExperienceStore(temporary)
            first = store.submit(
                kind="execution",
                title="环境准备",
                content="先拉镜像",
                source_role="EXEC",
                source_message_id="msg-1",
            )
            second = store.submit(
                kind="execution",
                title="环境准备",
                content="先拉镜像",
                source_role="EXEC",
                source_message_id="msg-1",
            )
            self.assertEqual(first["experience_id"], second["experience_id"])
            self.assertTrue((store.root / ".source_index.json").exists())

    def test_find_by_source_message_survives_index_loss(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ExperienceStore(temporary)
            created = store.submit(
                kind="optimization",
                title="调参",
                content="提高 batch",
                source_role="SE",
                source_message_id="msg-2",
            )
            (store.root / ".source_index.json").unlink()
            found = store.find_by_source_message("msg-2")
            self.assertIsNotNone(found)
            self.assertEqual(found["experience_id"], created["experience_id"])
            # The fallback scan repairs the index.
            self.assertTrue((store.root / ".source_index.json").exists())

    def test_corrupt_markdown_does_not_break_lookup_or_listing(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ExperienceStore(temporary)
            store.submit(
                kind="execution",
                title="ok",
                content="body",
                source_role="EXEC",
                source_message_id="msg-3",
            )
            (store.root / "execution" / "broken.md").write_text("no front matter", encoding="utf-8")
            self.assertEqual(len(store.list()), 1)
            self.assertIsNone(store.find_by_source_message("missing"))

    def test_rebuild_index_counts_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ExperienceStore(temporary)
            for index in range(3):
                store.submit(
                    kind="execution",
                    title=f"t{index}",
                    content="body",
                    source_role="EXEC",
                    source_message_id=f"msg-{index}",
                )
            (store.root / ".source_index.json").unlink()
            result = store.rebuild_index()
            self.assertEqual(result["indexed"], "3")
            self.assertEqual(result["skipped"], "0")

    def test_review_decision_updates_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = ExperienceStore(temporary)
            record = store.submit(
                kind="optimization",
                title="t",
                content="body",
                source_role="SE",
                source_message_id="msg-4",
            )
            updated = store.set_review_status([record["experience_id"]], decision="accept", reviewer="user")
            self.assertEqual(updated[0]["status"], "accepted")
            self.assertEqual(store.get(record["experience_id"])["reviewer"], "user")


class FlowEngineTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.engine = FlowEngine(runs_root=self.base / "runs")
        self.workdir = self.base / "workdir"

    def tearDown(self):
        self._temporary.cleanup()

    def _advance_to_baseline(self):
        state, outbound = self.engine.create_and_start(run_id="run-1")
        self.assertEqual(state["stage"], "SELECT_WORKDIR")
        self.assertEqual(outbound[0].message_type, "user.interaction")

        self.engine.handle(
            MessageEnvelope.completion(
                outbound[0],
                actor="mainAgent",
                status=MessageStatus.SUCCEEDED,
                payload={"answers": {"mode": "new", "workdir": str(self.workdir)}},
            )
        )
        state = self.engine.get_state("run-1")
        self.assertEqual(state["stage"], "ALIGN_CONTRACT")

        _complete(self.engine, state, {"output": {"contract": CONTRACT}})
        state = self.engine.get_state("run-1")
        self.assertEqual(state["stage"], "EVAL_INIT")

        _complete(self.engine, state, {"output": {"ready": True, "eval_env_file": "/tmp/eval_env.yaml"}})
        return self.engine.get_state("run-1")

    def test_module_mailboxes_come_from_roles_configuration(self):
        state, _ = self.engine.create_and_start(
            run_id="run-roles",
            eval_module="my-eval",
            experience_module="my-experience",
        )
        self.assertEqual(state["roles"]["eval_module"], "my-eval")
        self.assertEqual(state["roles"]["experience_module"], "my-experience")

    def test_full_serial_path_reaches_inner_analyze(self):
        state = self._advance_to_baseline()
        self.assertEqual(state["stage"], "BASELINE")

        action = MessageEnvelope.from_dict(state["pending_action"])
        self.assertEqual(action.payload["inputs"]["eval_mailbox"], "eval")
        self.assertEqual(action.payload["inputs"]["device_count"], 2)

        _complete(
            self.engine,
            state,
            {
                "output": {
                    "exp_dir": str(self.workdir / "exp0"),
                    "runs": [
                        {"concurrency": 4, "qps_per_card": 50.0, "ttft_ms": [50.0, 60.0], "tpot_ms": [10.0, 12.0]}
                    ],
                    "profiles": {"single": "prof/single", "multi": "prof/multi"},
                }
            },
        )
        state = self.engine.get_state("run-1")
        self.assertEqual(state["stage"], "INNER_ANALYZE")
        self.assertEqual(state["cycle"], 1)
        self.assertEqual(state["baseline"]["summary"]["status"], "VALID")
        self.assertFalse(state["baseline"]["summary"]["target_reached"])

    def test_baseline_reaching_target_stops_the_run(self):
        state = self._advance_to_baseline()
        _complete(
            self.engine,
            state,
            {
                "output": {
                    "exp_dir": str(self.workdir / "exp0"),
                    "runs": [{"concurrency": 8, "qps_per_card": 150.0, "ttft_ms": 50.0, "tpot_ms": 10.0}],
                    "profiles": {"single": "prof/single", "multi": "prof/multi"},
                }
            },
        )
        state = self.engine.get_state("run-1")
        self.assertEqual(state["status"], "STOPPED")
        self.assertEqual(state["stop_reason"], "target_reached")

    def test_incomplete_profiles_fail_the_run_with_reasons(self):
        state = self._advance_to_baseline()
        _complete(
            self.engine,
            state,
            {
                "output": {
                    "exp_dir": str(self.workdir / "exp0"),
                    "runs": [{"concurrency": 4, "qps_per_card": 50.0, "ttft_ms": 50.0, "tpot_ms": 10.0}],
                    "profiles": {"single": "prof/single"},
                }
            },
        )
        state = self.engine.get_state("run-1")
        self.assertEqual(state["status"], "FAILED")
        self.assertIn("PROFILE_MULTI_MISSING", state["stop_reason"])

    def test_duplicate_completion_replays_original_output(self):
        state, outbound = self.engine.create_and_start(run_id="run-replay")
        action = outbound[0]
        completion = MessageEnvelope.completion(
            action,
            actor="mainAgent",
            status=MessageStatus.SUCCEEDED,
            payload={"answers": {"mode": "new", "workdir": str(self.workdir)}},
        )
        first = self.engine.handle(completion)
        second = self.engine.handle(completion)
        self.assertEqual([m.message_id for m in first], [m.message_id for m in second])
        self.assertEqual(self.engine.get_state("run-replay")["stage"], "ALIGN_CONTRACT")

    def test_run_stop_cancels_a_running_subagent_task(self):
        state, outbound = self.engine.create_and_start(run_id="run-stop")
        self.engine.handle(
            MessageEnvelope.completion(
                outbound[0],
                actor="mainAgent",
                status=MessageStatus.SUCCEEDED,
                payload={"answers": {"mode": "new", "workdir": str(self.workdir)}},
            )
        )
        state = self.engine.get_state("run-stop")
        action = MessageEnvelope.from_dict(state["pending_action"])
        self.assertEqual(action.message_type, "subagent.task")

        self.engine.handle(
            MessageEnvelope(
                kind=MessageKind.EVENT,
                message_type="subagent.started",
                run_id="run-stop",
                task_id=action.task_id,
                correlation_id=action.message_id,
                actor="SE",
                recipient="workflow",
                payload={},
            )
        )
        stop = MessageEnvelope.command(
            run_id="run-stop",
            message_type="run.stop",
            payload={"reason": "human_stop"},
            idempotency_key="stop-1",
            actor="user",
            recipient="workflow",
        )
        outbound_stop = self.engine.handle(stop)
        self.assertEqual(outbound_stop[0].message_type, "control.cancel")
        state = self.engine.get_state("run-stop")
        self.assertEqual(state["status"], "STOPPING")
        self.assertEqual(state["task_status"], "CANCELLING")

    def test_run_stop_without_running_task_stops_immediately(self):
        self.engine.create_and_start(run_id="run-stop-idle")
        stop = MessageEnvelope.command(
            run_id="run-stop-idle",
            message_type="run.stop",
            payload={"reason": "human_stop"},
            idempotency_key="stop-2",
            actor="user",
            recipient="workflow",
        )
        outbound_stop = self.engine.handle(stop)
        self.assertEqual(outbound_stop[0].message_type, "control.stop")
        state = self.engine.get_state("run-stop-idle")
        self.assertEqual(state["status"], "STOPPED")
        self.assertEqual(state["stage"], "STOPPED")


if __name__ == "__main__":
    unittest.main()
