"""自进化（`rsi.evolve`）：只读证据，出三类优化点与提案，绝不碰调优流程。

The meta layer reads L7 evidence and drafts proposals. Nothing here touches the tuning flow.

检查的四件事：
- 扫描能把卡时、判定分布、经验引用与结局算出来；
- 规则命中"连续无采纳 / 结论含糊 / 工具反复失败 / 经验被引用从不采纳"这几类；
- 历史重判能指出"宽松判 PASS、严格判不 PASS"的那些轮次；
- 提案是待评审的草稿，想动判定器的会被直接拒；CLI 四个子命令都只写 `evolve/`。
"""

import json
import tempfile
import unittest
from pathlib import Path

from rsi.evolve import cli, findings as findings_mod, layout, propose as propose_mod, read, rejudge, scan

T0 = "2026-12-01T00:00:00+00:00"


def _at(hours: float) -> str:
    """把"从 T0 起第几小时"变成 ISO 时间串（测试里手写证据用）。"""
    from datetime import datetime, timedelta, timezone

    base = datetime(2026, 12, 1, tzinfo=timezone.utc)
    return (base + timedelta(hours=hours)).isoformat(timespec="seconds")


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n", encoding="utf-8")


def build_workdir(root: Path) -> Path:
    """造一个工作目录：一个 run 的 L7 证据 + 判定记录 + 经验库，内容覆盖几条规则。"""
    run_dir = layout.runs_root(root) / "run-1"
    evidence = layout.evidence_root(run_dir)

    _write_jsonl(
        evidence / "run.jsonl",
        [{"event": "start", "run_id": "run-1", "workdir": str(root), "spec_version": "spec-abc", "at": T0}],
    )
    _write_jsonl(
        evidence / "version.jsonl",
        [
            {"kind": "workflow", "code": {"available": True, "commit": "deadbeefcafe", "dirty_lines": 0}, "at": T0},
            {"kind": "library", "revision": "librev-1", "entries": 4, "at": T0},
        ],
    )
    steps = [
        {"message_type": "subagent.task", "operation": "plan_round", "at": _at(1)},
        {"message_type": "eval.final", "exp_id": "exp1", "at": _at(1.2)},
        {"message_type": "eval.prof", "exp_id": "exp1", "label": "single", "at": _at(1.4)},
        {"message_type": "compare.run", "exp_id": "exp1", "at": _at(1.6)},
    ]
    for index, experience_id in enumerate(["exp-aaa", "exp-aaa", "exp-aaa", "exp-bbb"]):
        steps.append(
            {
                "message_type": "experience.cite",
                "exp_id": "exp1" if index < 3 else "exp2",
                "round": 1 if index < 3 else 2,
                "view": {"experience_ids": [experience_id], "decision": "REJECT"},
                "at": _at(2),
            }
        )
    _write_jsonl(evidence / "step.jsonl", steps)

    _write_jsonl(
        evidence / "reply.jsonl",
        [
            {"kind": "completion", "message_type": "completion", "actor": "eval", "ok": False, "at": _at(3), "latency_seconds": 5.0}
            for _ in range(6)
        ],
    )
    _write_jsonl(
        evidence / "cost.jsonl",
        [
            {"event": "granted", "exp_id": "exp1", "alloc_id": "a1", "card_count": 2, "at": _at(1)},
            {"event": "released", "exp_id": "exp1", "alloc_id": "a1", "card_count": 2, "at": _at(3)},
        ],
    )
    _write_jsonl(
        evidence / "outcome.jsonl",
        [
            {"exp_id": "exp1", "kind": "cards", "title": "first", "round": 1, "verdict": "INCONCLUSIVE",
             "decision": None, "reasons": ["IMPROVEMENT_NOT_STABLE"], "at": _at(2)},
            {"exp_id": "exp2", "kind": "cards", "title": "second", "round": 2, "verdict": "BLOCKED",
             "decision": None, "reasons": ["CANDIDATE_RECORD_INCOMPLETE"], "at": _at(5)},
            {"exp_id": "exp3", "kind": "cards", "title": "third", "round": 2, "verdict": "BLOCKED",
             "decision": None, "reasons": ["CANDIDATE_RECORD_INCOMPLETE"], "at": _at(5.2)},
        ],
    )
    _write_jsonl(
        evidence / "round.jsonl",
        [
            {"round": 1, "batch_id": "b1", "main_exp": "exp0", "cards": [{"exp_id": "exp1"}], "at": _at(1)},
            {"round": 2, "batch_id": "b2", "main_exp": "exp0", "cards": [{"exp_id": "exp2"}, {"exp_id": "exp3"}], "at": _at(5)},
            {"round": 3, "batch_id": "b3", "main_exp": "exp0", "cards": [], "at": _at(9)},
        ],
    )
    _write_jsonl(
        evidence / "transition.jsonl",
        [{"owner": "run", "from": "SE_PLAN", "to": "EXPERIMENTS", "by": "completion", "at": _at(1)}],
    )

    (run_dir / "state.json").write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "status": "ACTIVE",
                "stage": "SE_REVIEW",
                "round": 2,
                "spec_version": "spec-abc",
                "experiments": {
                    "exp1": {"kind": "cards", "title": "first", "round": 1, "verdict": "INCONCLUSIVE",
                             "allocation": {"alloc_id": "a1", "card_count": 2, "released_at": _at(3)}},
                    "exp2": {"kind": "cards", "title": "second", "round": 2, "verdict": "BLOCKED"},
                    "exp3": {"kind": "cards", "title": "third", "round": 2, "verdict": "BLOCKED"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    results = root / "compare_results"
    results.mkdir(parents=True, exist_ok=True)
    (results / "exp1_vs_exp0.json").write_text(
        json.dumps(
            {
                "exp_id": "exp1",
                "baseline_exp_id": "exp0",
                "verdict": "PASS",
                "decision": "ADOPT",
                "policy": {"max_cv": 0.05, "min_improvement_ratio": 0.03},
                # 三次跑互相矛盾（+4% / -4%）：宽松判说 PASS，配对上根本站不住。
                "candidate": {"values": [100.0, 104.0, 96.0], "median": 100.0, "min": 96.0, "max": 104.0, "cv": 0.04},
                "baseline": {"values": [100.0, 100.0, 100.0], "median": 100.0, "min": 100.0, "max": 100.0, "cv": 0.0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (results / "exp2_vs_exp0.json").write_text(
        json.dumps(
            {
                "exp_id": "exp2",
                "baseline_exp_id": "exp0",
                "verdict": "FAIL",
                "decision": "REJECT",
                "policy": {"max_cv": 0.05, "min_improvement_ratio": 0.03},
                "candidate": {"values": [96.0, 95.0, 97.0], "median": 96.0, "min": 95.0, "max": 97.0, "cv": 0.01},
                "baseline": {"values": [100.0, 100.5, 99.5], "median": 100.0, "min": 99.5, "max": 100.5, "cv": 0.005},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    for kind, experience_id in (("optimization", "exp-aaa"), ("optimization", "exp-bbb"),
                                ("execution", "exp-ccc"), ("execution", "exp-ddd")):
        folder = root / "experiences" / kind
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{experience_id}.md").write_text(f"# {experience_id}\n", encoding="utf-8")
    return root


class ScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = build_workdir(Path(self._temporary.name))
        self.snapshot = scan.build(self.root)

    def test_the_run_is_summarised_with_cost_and_verdicts(self):
        run = self.snapshot["runs"][0]
        self.assertEqual(run["run_id"], "run-1")
        self.assertEqual(run["steps"], len(read.read_jsonl(layout.evidence_root(Path(run["dir"])) / "step.jsonl")[0]))
        self.assertEqual(run["failures"], 6)
        self.assertEqual(run["failure_by_actor"], {"eval": 6})
        # 2 张卡 × 2 小时
        self.assertAlmostEqual(run["card_seconds"], 14400.0, places=1)
        self.assertEqual(self.snapshot["totals"]["verdicts"], {"BLOCKED": 2, "INCONCLUSIVE": 1})
        self.assertEqual(run["versions"]["workflow_commit"], "deadbeefcafe")
        self.assertEqual(run["versions"]["library_revision"], "librev-1")

    def test_experience_citations_are_joined_with_outcomes(self):
        experience = self.snapshot["experience"]
        cited = {item["experience_id"]: item for item in experience["cited"]}
        self.assertEqual(cited["exp-aaa"]["citations"], 3)
        self.assertEqual(cited["exp-aaa"]["adopt"], 0)
        self.assertEqual(cited["exp-bbb"]["citations"], 1)
        self.assertEqual(sorted(experience["uncited"]), ["exp-ccc", "exp-ddd"])

    def test_a_broken_line_does_not_break_the_read(self):
        path = layout.evidence_root(Path(self.snapshot["runs"][0]["dir"])) / "step.jsonl"
        with open(path, "a", encoding="utf-8") as handle:
            handle.write('{"message_type": "half-writ')
        records, bad = read.read_jsonl(path)
        self.assertTrue(records)
        self.assertEqual(bad, 1)


class FindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = build_workdir(Path(self._temporary.name))
        self.snapshot = scan.build(self.root)
        self.found = {item["finding_id"] for item in findings_mod.analyze(self.snapshot)}

    def test_the_expected_rules_fire(self):
        for finding_id in (
            "flow:no_adopt_rounds",
            "flow:inconclusive_heavy",
            "flow:module_failures",
            "flow:slow_rounds",
            "tool:tool_failures",
            "tool:blocked_verdicts",
            "experience:cited_never_adopted",
            "experience:reject_heavy",
            "experience:uncited_library",
            "experience:loose_pass_drift",
        ):
            self.assertIn(finding_id, self.found)

    def test_no_rule_fires_without_evidence(self):
        empty = {"generated_at": scan.now_iso(), "workdir": str(self.root), "runs": [], "totals": {}, "experience": {}, "noise": {}}
        self.assertEqual(findings_mod.analyze(empty), [])


class RejudgeTests(unittest.TestCase):
    def test_a_paired_interval_is_computed_from_the_recorded_runs(self):
        interval = rejudge.paired_interval([110.0, 109.0, 111.0], [100.0, 100.5, 99.5])
        self.assertEqual(interval["pairs"], 3)
        self.assertGreater(interval["median_ratio"], 0.08)
        self.assertGreater(interval["low"], 0.0)

    def test_strict_verdict_refuses_a_noisy_pass(self):
        computed = rejudge.strict_verdict(
            {
                "policy": {"max_cv": 0.05},
                "candidate": {"values": [100.0, 104.0, 96.0], "cv": 0.04},
                "baseline": {"values": [100.0, 100.0, 100.0], "cv": 0.0},
            }
        )
        self.assertEqual(computed["verdict"], "INCONCLUSIVE")
        self.assertTrue(computed["low_n"])

    def test_rejudge_counts_where_the_two_rules_disagree(self):
        results = [
            {"exp_id": "exp1", "verdict": "PASS",
             "policy": {"max_cv": 0.05},
             "candidate": {"values": [100.0, 104.0, 96.0], "cv": 0.04},
             "baseline": {"values": [100.0, 100.0, 100.0], "cv": 0.0}},
            {"exp_id": "exp2", "verdict": "FAIL",
             "policy": {"max_cv": 0.05},
             "candidate": {"values": [96.0, 95.0, 97.0], "cv": 0.01},
             "baseline": {"values": [100.0, 100.5, 99.5], "cv": 0.005}},
        ]
        summary = rejudge.rejudge(results)
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["loose_pass_only"], 1)
        self.assertEqual(summary["agree"], 1)


class ProposeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = build_workdir(Path(self._temporary.name))
        self.snapshot = scan.build(self.root)
        self.findings = findings_mod.analyze(self.snapshot)

    def test_one_proposal_per_bucket_and_always_trial_only(self):
        proposals = propose_mod.build(self.snapshot, self.findings)
        self.assertEqual([item["target"] for item in proposals], ["flow", "tool", "experience"])
        for item in proposals:
            self.assertEqual(item["promotion"], "trial_only")
            self.assertEqual(item["status"], "pending_review")
            self.assertTrue(item["rollback"])
            self.assertTrue(item["evidence_refs"])

    def test_a_proposal_that_wants_to_touch_the_judge_is_refused(self):
        findings = [
            {
                "finding_id": "flow:tamper",
                "bucket": "flow",
                "rule": "tamper",
                "severity": "high",
                "statement": "想把门槛放宽",
                "evidence": [],
                "suggested_action": "改 compare.py 的 min_qps_improvement_ratio",
                "expected_effect": "采纳更多",
            }
        ]
        self.assertEqual(propose_mod.build(self.snapshot, findings), [])

    def test_saving_twice_does_not_duplicate(self):
        proposals = propose_mod.build(self.snapshot, self.findings)
        first = propose_mod.save(self.root, proposals)
        second = propose_mod.save(self.root, proposals)
        self.assertEqual([path.name for path in first], [path.name for path in second])
        self.assertEqual(len(propose_mod.load_all(self.root)), len(proposals))


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = build_workdir(Path(self._temporary.name))

    def test_scan_report_and_propose_only_write_under_evolve(self):
        self.assertEqual(cli.main(["scan", "--workdir", str(self.root)]), 0)
        self.assertTrue(layout.runs_index_path(self.root).exists())
        self.assertTrue(layout.findings_path(self.root).exists())
        self.assertEqual(cli.main(["report", "--workdir", str(self.root), "--proposals"]), 0)
        reports = list(layout.reports_dir(self.root).glob("report-*.md"))
        self.assertEqual(len(reports), 1)
        text = reports[0].read_text(encoding="utf-8")
        self.assertIn("自进化扫描报告", text)
        self.assertIn("提案（待人评）", text)
        self.assertTrue(list(layout.proposals_dir(self.root).glob("*.json")))
        self.assertEqual(cli.main(["status", "--workdir", str(self.root)]), 0)

    def test_the_flow_state_is_left_untouched(self):
        run_dir = layout.runs_root(self.root) / "run-1"
        before = (run_dir / "state.json").read_text(encoding="utf-8")
        cli.main(["scan", "--workdir", str(self.root)])
        cli.main(["propose", "--workdir", str(self.root)])
        self.assertEqual((run_dir / "state.json").read_text(encoding="utf-8"), before)
        self.assertEqual(sorted(path.name for path in layout.evidence_root(run_dir).iterdir()),
                         sorted(["run.jsonl", "version.jsonl", "step.jsonl", "reply.jsonl", "cost.jsonl",
                                 "outcome.jsonl", "round.jsonl", "transition.jsonl"]))


class UiPageTests(unittest.TestCase):
    """观察台的两页：读账本与元层产物，不写任何东西。"""

    def setUp(self) -> None:
        import contextlib
        import io

        from rsi.flow.ui import facts, server

        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = build_workdir(Path(self._temporary.name))
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["scan", "--workdir", str(self.root)])
            cli.main(["report", "--workdir", str(self.root), "--proposals"])
        self.ctx = server.Context(workspace=facts.Workspace.open(self.root), run_id="run-1")

    def test_evidence_page_shows_steps_cost_versions_and_outcomes(self):
        from rsi.flow.ui import evolve_pages

        html = evolve_pages.evidence_page(self.ctx)
        self.assertIn("决策证据", html)
        self.assertIn("卡时", html)
        self.assertIn("experience.cite", html)
        self.assertIn("INCONCLUSIVE", html)
        self.assertIn("deadbeef", html)

    def test_evolve_page_shows_findings_proposals_and_the_report(self):
        from rsi.flow.ui import evolve_pages

        html = evolve_pages.evolve_page(self.ctx)
        self.assertIn("no_adopt_rounds", html)
        self.assertIn("evolve-flow", html)
        self.assertIn("自进化扫描报告", html)
        self.assertIn("trial_only", html)

    def test_a_run_without_evidence_says_so_instead_of_failing(self):
        from rsi.flow.ui import evolve_pages, facts, server

        ctx = server.Context(workspace=facts.Workspace.open(self.root), run_id="run-does-not-exist")
        html = evolve_pages.evidence_page(ctx)
        self.assertIn("这个 run 还没有证据", html)


if __name__ == "__main__":
    unittest.main()
