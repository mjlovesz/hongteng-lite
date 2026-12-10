"""L7 证据账本（`rsi.flow.evidence`）：引擎每步留痕，而留痕失败绝不影响流程。

The evidence ledger leaves a trace the meta layer can read, and never blocks the flow.

检查的四件事：
- run 起点写下流程代码版本、契约指纹、经验库修订；
- 每次处理都留下"进来的、出去的、迁移、成本、判定"；
- 拿到卡 / 还了卡各记一条（卡时靠它算）；
- 账本写不进去（目录是个文件、磁盘满）时只返回 False，不抛异常。
"""

import json
import tempfile
import unittest
from pathlib import Path

from rsi.flow import evidence
from test_flow_machine import FlowTestCase, allocation, prof


def lines(path: Path) -> list[dict]:
    """读一个 JSONL 证据流（测试用，坏行会让测试直接失败）。"""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def evidence_dir(run) -> Path:
    """一个 run 的证据目录。"""
    return run.base / "runs" / run.run_id / "evidence"


class LedgerUnitTests(unittest.TestCase):
    def test_a_broken_directory_never_raises(self):
        with tempfile.TemporaryDirectory() as name:
            blocker = Path(name) / "not-a-dir"
            blocker.write_text("x", encoding="utf-8")
            ledger = evidence.Ledger(blocker)
            self.assertFalse(ledger.append("step", {"run_id": "r"}))
            self.assertEqual(ledger.failed, 1)

    def test_payload_view_keeps_small_fields_and_clips_long_ones(self):
        view = evidence.payload_view({"exp_id": "exp1", "cards": 2, "title": "x" * 2000, "final_record": {"big": 1}})
        self.assertEqual(view["exp_id"], "exp1")
        self.assertEqual(view["cards"], 2)
        self.assertLess(len(view["title"]), 2000)
        self.assertNotIn("final_record", view)

    def test_digest_is_stable_across_key_order(self):
        self.assertEqual(evidence.digest({"a": 1, "b": [1, 2]}), evidence.digest({"b": [1, 2], "a": 1}))

    def test_snapshot_keeps_the_fields_the_diff_needs(self):
        state = {
            "stage": "SE_PLAN",
            "round": 2,
            "experiments": {"exp1": {"step": "final", "verdict": "PASS", "allocation": {"alloc_id": "a1", "card_count": 2}}},
        }
        snap = evidence.snapshot(state)
        self.assertEqual(snap["stage"], "SE_PLAN")
        self.assertEqual(snap["experiments"]["exp1"]["alloc_id"], "a1")
        self.assertEqual(snap["experiments"]["exp1"]["card_count"], 2)


class EvidenceRunTests(FlowTestCase):
    def test_run_start_records_version_and_contract_fingerprint(self):
        run = self.run_()
        root = evidence_dir(run)
        started = lines(root / "run.jsonl")[0]
        self.assertEqual(started["event"], "start")
        self.assertTrue(started["spec_version"])
        versions = lines(root / "version.jsonl")
        workflow = [item for item in versions if item["kind"] == "workflow"][0]
        self.assertEqual(workflow["code"]["path"], str(workflow["code"]["path"]))
        self.assertIn("available", workflow["code"])

    def test_a_completion_output_is_read_through_the_output_wrapper(self):
        """完成回执把结果包在 `output` 里；不拆这层，`cited_experiences` 永远留不下来。"""
        view = evidence.payload_view({"output": {"exp_id": "exp1", "cited_experiences": ["exp-aaa"]}})
        self.assertEqual(view["exp_id"], "exp1")
        self.assertEqual(view["cited_experiences"], ["exp-aaa"])

    def test_the_contract_fingerprint_is_recorded_when_it_arrives(self):
        """契约在 run 起点还不存在（对齐阶段才有），所以指纹必须在"被接受的那一刻"记。"""
        run = self.run_()
        run.to_baseline_with_cards()
        versions = lines(evidence_dir(run) / "version.jsonl")
        contracts = [item for item in versions if item["kind"] == "contract"]
        self.assertEqual(len(contracts), 1)
        self.assertTrue(contracts[0]["sha256"])
        self.assertIn("constraints", contracts[0]["keys"])
        self.assertEqual(contracts[0]["evaluation"]["min_qps_improvement_ratio"], 0.03)

    def test_every_handle_leaves_steps_replies_and_transitions(self):
        run = self.run_()
        run.to_baseline_with_cards()
        root = evidence_dir(run)
        steps = lines(root / "step.jsonl")
        replies = lines(root / "reply.jsonl")
        transitions = lines(root / "transition.jsonl")
        self.assertIn("subagent.task", {item["message_type"] for item in steps})
        self.assertIn("resource.apply", {item["message_type"] for item in steps})
        self.assertTrue(all(item["run_id"] == run.run_id for item in steps))
        self.assertTrue(any(item["ok"] for item in replies))
        self.assertTrue(all(item["sha256"] for item in replies))
        self.assertEqual({item["to"] for item in transitions if item["owner"] == "run"}, {"ALIGN_CONTRACT", "EVAL_INIT", "BASELINE"})

    def test_reply_latency_comes_from_the_wait_it_answers(self):
        run = self.run_()
        run.to_baseline_with_cards()
        root = evidence_dir(run)
        replies = [item for item in lines(root / "reply.jsonl") if item["latency_seconds"] is not None]
        self.assertTrue(replies)
        self.assertTrue(all(item["latency_seconds"] >= 0 for item in replies))

    def test_cards_are_recorded_when_granted_and_when_released(self):
        run = self.run_()
        run.to_planning()
        root = evidence_dir(run)
        costs = lines(root / "cost.jsonl")
        granted = [item for item in costs if item["event"] == "granted"]
        released = [item for item in costs if item["event"] == "released"]
        self.assertEqual([item["exp_id"] for item in granted], ["exp0"])
        self.assertEqual(granted[0]["card_count"], 1)
        self.assertEqual([item["alloc_id"] for item in released], ["a0"])

    def test_a_verdict_is_recorded_as_an_outcome(self):
        run = self.run_()
        run.to_experiments()
        run.finish("exp1", decision="ADOPT", worst=150.0)
        outcomes = lines(evidence_dir(run) / "outcome.jsonl")
        adopted = [item for item in outcomes if item["exp_id"] == "exp1"]
        self.assertEqual(adopted[-1]["decision"], "ADOPT")
        self.assertEqual(adopted[-1]["verdict"], "PASS")
        self.assertTrue(adopted[-1]["title"])

    def test_a_round_context_records_the_cards_of_that_round(self):
        run = self.run_()
        run.to_experiments()
        rounds = lines(evidence_dir(run) / "round.jsonl")
        carded = [item for item in rounds if item.get("cards")]
        self.assertTrue(carded)
        self.assertIn("exp1", {card["exp_id"] for card in carded[-1]["cards"]})
        self.assertTrue(carded[-1]["main_exp"])


if __name__ == "__main__":
    unittest.main()
