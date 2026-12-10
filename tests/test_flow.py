import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from rsi.flow import eval as eval_module
from rsi.flow import judge
from rsi.flow.eval import (
    DEFAULT_EVAL_ENV,
    DEFAULT_PERF_METRIC_MAP,
    EvalError,
    collect_prof,
    ensure_experiment_layout,
    estimate_prof_steps,
    extract_measured,
    prof_step_plan,
    run_final,
    run_perf,
    save_eval_env,
)
from rsi.flow.experience import ExperienceStore
from rsi.handler import HandlerContext, ModuleFailure
from rsi.messages import MessageEnvelope, MessageKind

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


PROF_TOOLS = {
    "prof_start_cmd": "svc-prof start --steps {prof_steps} --out {prof_dir}",
    "prof_stop_cmd": "svc-prof stop --out {prof_dir}",
    "prof_parse_cmd": "msprof --import {prof_dir} --output {parse_dir}",
}


def _samples(output_dir: str) -> tuple[list[float], list[float]]:
    """ttft / tpot samples of one fake aiperf run, picked by the run's directory name."""
    if "warmup" in output_dir:
        return [5000.0], [500.0]
    if "run2" in output_dir:
        return [900.0], [45.0]
    return [1000.0, 1100.0], [50.0, 55.0]


class EvalMeasurementTests(unittest.TestCase):
    """Nothing is measured cold, and a prof is warmed up, switched on, windowed and parsed in that order."""

    @staticmethod
    def _env(**tools: Any) -> dict[str, Any]:
        env = copy.deepcopy(DEFAULT_EVAL_ENV)
        env["tools"].update(tools)
        env["datasets"]["perf_dataset"] = "synthetic"
        return env

    @staticmethod
    def _kind(argv: list[str]) -> str:
        """Which command of the sequence an argv is."""
        if "--output-dir" not in argv:
            return argv[1] if argv[0] == "svc-prof" else "parse"
        return "aiperf-warmup" if "warmup" in argv[argv.index("--output-dir") + 1] else "aiperf"

    @staticmethod
    def _runner(calls: list[list[str]], *, failing: tuple[str, ...] = (), parse_writes: bool = True) -> Any:
        """Stand in for aiperf and the service-side profiling commands, remembering the order they ran in."""

        def runner(argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None, timeout: float = 0, **_: Any):
            calls.append(list(argv))
            text = " ".join(argv)
            if any(marker in text for marker in failing):
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"{text} failed")
            if "--output-dir" in argv:
                out_dir = Path(argv[argv.index("--output-dir") + 1])
                out_dir.mkdir(parents=True, exist_ok=True)
                ttft, tpot = _samples(out_dir.name)
                (out_dir / "metrics.json").write_text(json.dumps({"request_throughput": 240.0}), encoding="utf-8")
                (out_dir / "profile_export.jsonl").write_text(
                    "\n".join(
                        json.dumps({"time_to_first_token": first, "time_per_output_token": per})
                        for first, per in zip(ttft, tpot)
                    ),
                    encoding="utf-8",
                )
            elif parse_writes and text.startswith("msprof"):
                parse_dir = Path(argv[argv.index("--output") + 1])
                for name in DEFAULT_EVAL_ENV["tools"]["prof_artifacts"]:
                    target = parse_dir / "ASCEND_PROFILER_OUTPUT" / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("parsed", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        return runner

    @staticmethod
    def _handle(message_type: str, payload: dict[str, Any]) -> Any:
        message = MessageEnvelope(
            message_type=message_type,
            kind=MessageKind.COMMAND,
            run_id="run-1",
            actor="BASELINE_EXEC",
            recipient="eval",
            payload=payload,
            extensions={"idempotency_key": f"test-{message_type}"},
        )
        context = HandlerContext(
            bus=None, mailbox=None, recipient="eval", source=message, settings={}, config_file=Path("handlers.json"), attempt=1
        )
        return eval_module.handle(message, context)

    def test_prof_steps_are_one_prefill_plus_the_decode_that_fills_the_window(self):
        self.assertEqual(estimate_prof_steps(1000, 50, window_ms=2000, fallback=21), 21)
        self.assertEqual(estimate_prof_steps(200, 50, window_ms=2000, fallback=21), 37)
        # A prefill slower than the window still leaves one decode step to look at.
        self.assertEqual(estimate_prof_steps(3000, 50, window_ms=2000, fallback=21), 2)
        self.assertEqual(estimate_prof_steps(None, 50, window_ms=2000, fallback=21), 21)

    def test_prof_steps_come_from_the_average_of_the_previous_final_test(self):
        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary) / "work"
            workdir.mkdir()
            exp_dir = Path(temporary) / "exp7_20261209_rate084_c8"
            run_final(
                workdir=workdir,
                exp_id="exp7",
                endpoint="127.0.0.1:8000",
                exp_dir=exp_dir,
                eval_env=self._env(),
                concurrencies=[1, 4],
                measured_runs=2,
                runner=self._runner([]),
            )
            plan = prof_step_plan(workdir=workdir, exp_dir=exp_dir, concurrency=1, window_ms=2000, fallback=21)
            # Run 1 averaged ttft 1050 / tpot 52.5 and run 2 averaged 900 / 45, so 975 / 48.75 over
            # both; the warm-up runs (ttft 5000) are not part of the average.
            self.assertEqual((plan["ttft_ms"], plan["tpot_ms"]), (975.0, 48.75))
            self.assertEqual(plan["prof_steps"], 22)
            self.assertEqual(plan["steps_source"], "final_record")
            self.assertEqual((plan["latency_exp_id"], plan["latency_concurrency"]), ("exp7", 1))
            self.assertEqual(plan["warnings"], [])

            # A concurrency that was never measured borrows the nearest point that was.
            nearest = prof_step_plan(workdir=workdir, exp_dir=exp_dir, concurrency=3, window_ms=2000, fallback=21)
            self.assertEqual((nearest["latency_concurrency"], nearest["prof_steps"]), (4, 22))

            # Given numbers win over the record, and a given step count wins over everything.
            given = prof_step_plan(workdir=workdir, exp_dir=exp_dir, concurrency=1, window_ms=2000, fallback=21, prof_steps=40)
            self.assertEqual((given["prof_steps"], given["steps_source"]), (40, "given"))
            with self.assertRaises(EvalError):
                prof_step_plan(workdir=workdir, exp_dir=exp_dir, concurrency=1, window_ms=2000, fallback=21, prof_steps=1)
            latencies = prof_step_plan(
                workdir=workdir, exp_dir=exp_dir, concurrency=1, window_ms=2000, fallback=21, ttft_ms=1000, tpot_ms=50
            )
            self.assertEqual((latencies["prof_steps"], latencies["steps_source"]), (21, "given"))

    def test_prof_without_previous_test_data_says_so_instead_of_inventing_an_estimate(self):
        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary) / "work"
            workdir.mkdir()
            plan = prof_step_plan(
                workdir=workdir, exp_dir=Path(temporary) / "exp9_never_tested", concurrency=1, window_ms=2000, fallback=21
            )
            self.assertEqual((plan["prof_steps"], plan["steps_source"]), (21, "default"))
            self.assertIsNone(plan["ttft_ms"])
            self.assertTrue(any("没有最终测试记录" in item for item in plan["warnings"]))

    def test_prof_is_warmed_up_switched_on_then_parsed_in_that_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            exp_dir = Path(temporary) / "exp0_20261209_baseline"
            calls: list[list[str]] = []
            record = collect_prof(
                endpoint="127.0.0.1:8000",
                concurrency=1,
                exp_dir=exp_dir,
                eval_env=self._env(**PROF_TOOLS),
                prof_steps=21,
                label="single",
                isl=1024,
                osl=128,
                runner=self._runner(calls),
            )
            self.assertEqual([self._kind(call) for call in calls], ["aiperf-warmup", "start", "aiperf", "stop", "parse"])
            # The profiler is told the window before any profiled request goes out.
            self.assertEqual(calls[1][calls[1].index("--steps") + 1], "21")
            self.assertEqual(calls[2][0], "aiperf")
            self.assertTrue(record["parse_ok"])
            self.assertNotIn("error", record)
            self.assertEqual(record["warnings"], [])
            self.assertTrue((exp_dir / "aiperf" / "single_c1_warmup1" / "metrics.json").exists())

    def test_prof_parse_that_produces_nothing_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            exp_dir = Path(temporary) / "exp0"
            record = collect_prof(
                endpoint="127.0.0.1:8000",
                concurrency=1,
                exp_dir=exp_dir,
                eval_env=self._env(**PROF_TOOLS),
                prof_steps=21,
                runner=self._runner([], parse_writes=False),
            )
            self.assertFalse(record["parse_ok"])
            self.assertNotIn("error", record)
            self.assertTrue(any("kernel_details.csv" in item for item in record["warnings"]))

    def test_prof_fails_when_it_cannot_be_switched_on_or_parsed(self):
        with tempfile.TemporaryDirectory() as temporary:
            exp_dir = Path(temporary) / "exp0"
            common = {"endpoint": "127.0.0.1:8000", "concurrency": 1, "exp_dir": exp_dir, "prof_steps": 21}
            calls: list[list[str]] = []

            # Without the templates nothing is warmed up or sent: there would be no profile to get.
            with self.assertRaises(EvalError):
                collect_prof(eval_env=self._env(), runner=self._runner(calls), **common)
            self.assertEqual(calls, [])

            calls.clear()
            record = collect_prof(eval_env=self._env(**PROF_TOOLS), runner=self._runner(calls, failing=("svc-prof start",)), **common)
            self.assertEqual([self._kind(call) for call in calls], ["aiperf-warmup", "start"])
            self.assertIn("error", record)

            # Requests that fail while profiling is on: profiling is still switched off, nothing is parsed.
            calls.clear()
            failing = (f"--output-dir {exp_dir / 'prof' / 'c1'}",)
            record = collect_prof(eval_env=self._env(**PROF_TOOLS), runner=self._runner(calls, failing=failing), **common)
            self.assertEqual([self._kind(call) for call in calls], ["aiperf-warmup", "start", "aiperf", "stop"])
            self.assertIn("error", record)
            self.assertIsNone(record["parse_ok"])

            calls.clear()
            record = collect_prof(eval_env=self._env(**PROF_TOOLS), runner=self._runner(calls, failing=("msprof",)), **common)
            self.assertEqual([self._kind(call) for call in calls], ["aiperf-warmup", "start", "aiperf", "stop", "parse"])
            self.assertIn("error", record)
            self.assertIsNone(record["parse_ok"])

    def test_eval_perf_warms_up_before_the_measured_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary) / "work"
            exp_dir = Path(temporary) / "exp0"
            save_eval_env(self._env(), workdir)
            payload = {"workdir": str(workdir), "endpoint": "127.0.0.1:8000", "exp_dir": str(exp_dir), "concurrency": 4}
            calls: list[list[str]] = []
            with mock.patch("subprocess.run", self._runner(calls)):
                reply = self._handle("eval.perf", payload).outbound[0].payload
            self.assertEqual([self._kind(call) for call in calls], ["aiperf-warmup", "aiperf"])
            self.assertTrue(reply["results"][0]["measured"]["extracted"])
            self.assertNotIn("warnings", reply)
            self.assertTrue((exp_dir / "aiperf" / "c4_warmup1" / "metrics.json").exists())

            # A caller cannot ask for a cold measurement.
            with mock.patch("subprocess.run", self._runner([])):
                with self.assertRaises(ModuleFailure):
                    self._handle("eval.perf", {**payload, "warmup_runs": 0})

    def test_failed_warmup_is_reported_next_to_the_measurement(self):
        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary) / "work"
            exp_dir = Path(temporary) / "exp0"
            save_eval_env(self._env(), workdir)
            payload = {"workdir": str(workdir), "endpoint": "127.0.0.1:8000", "exp_dir": str(exp_dir), "concurrency": 4}
            with mock.patch("subprocess.run", self._runner([], failing=("warmup",))):
                reply = self._handle("eval.perf", payload).outbound[0].payload
            self.assertTrue(reply["results"][0]["measured"]["extracted"])
            self.assertTrue(any("warmup1" in item for item in reply["warnings"]))

            with mock.patch("subprocess.run", self._runner([], failing=("warmup",))):
                reply = self._handle(
                    "eval.final", {**payload, "exp_id": "exp0", "concurrencies": [4], "measured_runs": 1}
                ).outbound[0].payload
            self.assertTrue(reply["complete"])
            self.assertTrue(any("warmup1" in item for item in reply["warnings"]))

    def test_final_test_refuses_to_measure_cold(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(EvalError):
                run_final(
                    workdir=Path(temporary),
                    exp_id="exp0",
                    endpoint="127.0.0.1:8000",
                    exp_dir=Path(temporary) / "exp0",
                    eval_env=self._env(),
                    concurrencies=[1],
                    warmup_runs=0,
                    runner=self._runner([]),
                )

    def test_eval_prof_handler_estimates_steps_from_the_experiment_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary) / "work"
            workdir.mkdir()
            exp_dir = Path(temporary) / "exp7_x"
            save_eval_env(self._env(**PROF_TOOLS), workdir)
            common = {"workdir": str(workdir), "endpoint": "127.0.0.1:8000", "exp_dir": str(exp_dir)}
            with mock.patch("subprocess.run", self._runner([])):
                self._handle("eval.final", {**common, "exp_id": "exp7", "concurrencies": [1, 4], "measured_runs": 2})
            calls: list[list[str]] = []
            with mock.patch("subprocess.run", self._runner(calls)):
                reply = self._handle("eval.prof", {**common, "concurrency": 4, "label": "multi"}).outbound[0].payload
            self.assertEqual([self._kind(call) for call in calls], ["aiperf-warmup", "start", "aiperf", "stop", "parse"])
            # The request already carries the experiment directory; that is how the record is found.
            self.assertEqual(reply["prof_steps"], 22)
            self.assertEqual((reply["steps_source"], reply["latency_exp_id"]), ("final_record", "exp7"))
            self.assertTrue(reply["parse_ok"])
            self.assertNotIn("warnings", reply)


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


if __name__ == "__main__":
    unittest.main()
