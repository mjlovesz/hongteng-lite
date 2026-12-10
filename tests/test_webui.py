"""只读观察台（`src/rsi/flow/ui`）：投影、配对、尾读、状态图、只读保证、HTTP 端到端。

这些测试盯的是观察台的**契约**，不是样式：
- 投影只转述账本字段（`verdict`/`decision`/`severity` 不重算），时间用账本里保存的 epoch；
- 交互链的五种结果说法与四条配对路径；配对不到就说"仍在等 / 不等了 / 迟到"，不猜；
- inbox 增量读只解析新增字节，末尾半行留到下一轮；
- 状态图的节点/边与状态类声明一致（`self_check()` 认可）；
- `ui` 包里没有写盘、没有 import 引擎的写路径（AST 扫描）；
- 起服务浏览全部 GET 路由之后，`<workdir>/.rsi/` 下每个文件的哈希与时间戳都不变。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from rsi.flow import phases, steps
from rsi.flow.engine import FlowEngine, workspace_roots
from rsi.flow.ui import charts, facts, graph, mdlite, pages, server, snapshot, view
from rsi.mailbox import FileMailbox

UI_DIR = Path(__file__).resolve().parents[1] / "src" / "rsi" / "flow" / "ui"


# ----------------------------------------------------------------------
# 造信封与账本
# ----------------------------------------------------------------------

RUN_ID = "rsi-test-0001"


def envelope(
    *,
    message_id: str,
    kind: str = "ACTION",
    message_type: str = "subagent.task",
    actor: str = "workflow",
    recipient: str = "mainAgent",
    created_at: str = "2026-12-10T01:00:00+00:00",
    task_id: str | None = None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
    payload: dict | None = None,
    status: str | None = None,
) -> dict:
    return {
        "protocol_version": "rsi.message.v1.0",
        "message_id": message_id,
        "kind": kind,
        "message_type": message_type,
        "payload_version": 1,
        "run_id": RUN_ID,
        "task_id": task_id,
        "session_id": None,
        "correlation_id": correlation_id,
        "causation_id": causation_id,
        "sequence": None,
        "state_version": 1,
        "actor": actor,
        "recipient": recipient,
        "created_at": created_at,
        "status": status,
        "payload": payload or {},
        "artifacts": [],
        "extensions": {},
    }


def state_fixture(**overrides) -> dict:
    state = {
        "run_id": RUN_ID,
        "status": "ACTIVE",
        "stage": "BASELINE",
        "round": 1,
        "state_version": 7,
        "task_seq": 3,
        "module_seq": 2,
        "roles": {
            "coordinator": "mainAgent",
            "optimizer": "SE",
            "baseline_executor": "BASELINE_EXEC",
            "eval_module": "eval",
        },
        "workdir": "C:/demo",
        "workspace_mode": "new",
        "contract": {"version": 1, "project": {"name": "demo"}},
        "pool": None,
        "experiments": {
            "exp0": {
                "exp_id": "exp0",
                "round": 0,
                "kind": "baseline",
                "title": "基线",
                "status": "running",
                "step": "probe",
                "cards": 2,
                "allocation": {"alloc_id": "alloc-1", "card_count": 2},
                "endpoint": "http://10.0.0.1:8000",
                "concurrencies": [1, 4],
                "verdict": "PASS",
                "decision": "ADOPT",
                "target_reached": False,
                "baseline_exp_id": None,
                "profiles": {"single": {}, "multi": {}},
                "exp_dir": "C:/demo/exp0_20261210_baseline",
                "error": None,
                "abort_reason": None,
                "final_status": None,
            }
        },
        "waits": {
            "task-1": {
                "id": "task-1",
                "kind": "agent",
                "message": "exp.baseline",
                "message_type": "subagent.task",
                "owner": "exp0",
                "on_reply": None,
                "state": "pending",
                "bound": True,
                "gating": True,
                "outer": False,
                "interruptible": True,
                "attempts": 1,
                "max_attempts": 3,
                "sent_at": 1000.0,
                "timeout_seconds": 1800.0,
                "deadline": 2800.0,
                "step": "BASELINE",
                "label": None,
                "cancel_sent": False,
                "sent": envelope(
                    message_id="msg-task-1",
                    task_id="task-1",
                    recipient="BASELINE_EXEC",
                    created_at="2026-12-10T01:00:00+00:00",
                ),
            },
            "rsi-test-0001:m1": {
                "id": "rsi-test-0001:m1",
                "kind": "module",
                "message": "eval.final",
                "message_type": "eval.final",
                "owner": "exp0",
                "state": "answered",
                "bound": True,
                "gating": True,
                "outer": False,
                "attempts": 1,
                "max_attempts": 3,
                "sent_at": 900.0,
                "deadline": 4500.0,
                "step": "final",
                "late_replies": 1,
            },
        },
        "experience_reviews": {},
        "incidents": [],
        "incident_acks": ["inc-2"],
        "failure_streaks": {"eval": 2},
        "message_responses": {"msg-a": []},
        "command_responses": {"k1": []},
        "spec_version": "abc123",
        "stop_reason": None,
        "end_status": None,
        "created_at": "2026-12-10T00:50:00+00:00",
        "updated_at": "2026-12-10T01:02:00+00:00",
        "main_exp": "exp0",
        "baseline": {"exp_id": "exp0", "status": "running", "target_reached": False},
    }
    state.update(overrides)
    return state


INCIDENTS = [
    {"incident_id": "inc-1", "occurred_at": "2026-12-10T01:01:00+00:00", "severity": "bypass",
     "source": "eval", "action": "degraded", "error": "指标没取到", "error_type": "ModuleWarning",
     "impact": "该步骤降级完成", "next": "无需操作", "stage": "BASELINE", "step": "final"},
    {"incident_id": "inc-2", "occurred_at": "2026-12-10T01:02:00+00:00", "severity": "fatal",
     "source": "workflow", "action": "run_failed", "error": "基线没起来", "error_type": "AgentTimeout",
     "impact": "后续实验无从对比", "next": "需人工介入", "stage": "BASELINE"},
]


# ----------------------------------------------------------------------
# 交互链配对
# ----------------------------------------------------------------------


class ChainPairingTests(unittest.TestCase):
    def _chain(self, messages: list[dict], state: dict | None = None, now: float = 1005.0) -> dict[str, dict]:
        rows = view.chain_items(state if state is not None else {"waits": {}}, messages, now=now)
        return {row["message_id"]: row for row in rows}

    def test_correlation_id_pairs_event_reply(self) -> None:
        request = envelope(message_id="m1", kind="COMMAND", message_type="eval.final", recipient="eval")
        reply = envelope(message_id="m2", kind="EVENT", message_type="eval.result", actor="eval",
                         recipient="workflow", correlation_id="m1", created_at="2026-12-10T01:00:07+00:00")
        rows = self._chain([request, reply])
        self.assertIn("已回", rows["m1"]["result"])
        self.assertEqual("ok", rows["m1"]["result_kind"])
        self.assertEqual("7s", rows["m1"]["duration_text"])
        self.assertEqual("m2", rows["m1"]["reply_message_id"])

    def test_call_id_pairs_module_reply(self) -> None:
        request = envelope(message_id="m1", kind="COMMAND", message_type="eval.prof",
                           payload={"call_id": RUN_ID + ":m1"})
        reply = envelope(message_id="m2", kind="EVENT", message_type="eval.result", payload={"call_id": RUN_ID + ":m1"})
        rows = self._chain([request, reply])
        self.assertIn("已回", rows["m1"]["result"])
        self.assertEqual("m1", rows["m2"]["request_message_id"])

    def test_causation_id_pairs_handler_outbound(self) -> None:
        request = envelope(message_id="m1", kind="COMMAND", message_type="experience.cite")
        reply = envelope(message_id="m2", kind="EVENT", message_type="experience.cited", causation_id="m1")
        rows = self._chain([request, reply])
        self.assertIn("已回", rows["m1"]["result"])

    def test_task_id_pairs_completion(self) -> None:
        request = envelope(message_id="m1", task_id="task-9")
        reply = envelope(message_id="m2", kind="COMPLETION", message_type="subagent.task",
                         task_id="task-9", status="succeeded", actor="mainAgent", recipient="workflow")
        rows = self._chain([request, reply])
        self.assertIn("已回", rows["m1"]["result"])
        self.assertEqual("ok", rows["m1"]["result_kind"])

    def test_failure_reply_is_marked_bad(self) -> None:
        request = envelope(message_id="m1", kind="COMMAND", message_type="eval.final")
        reply = envelope(message_id="m2", kind="EVENT", message_type="eval.final.failed", correlation_id="m1")
        rows = self._chain([request, reply])
        self.assertEqual("bad", rows["m1"]["result_kind"])
        self.assertIn("失败", rows["m1"]["result"])

    def test_pending_wait_reports_remaining(self) -> None:
        state = state_fixture()
        request = envelope(message_id="msg-task-1", task_id="task-1", recipient="BASELINE_EXEC",
                           created_at="2026-12-10T01:00:00+00:00")
        rows = self._chain([request], state=state, now=1005.0)
        self.assertEqual("wait", rows["msg-task-1"]["result_kind"])
        self.assertIn("仍在等", rows["msg-task-1"]["result"])
        self.assertIn("29m55s", rows["msg-task-1"]["result"])

    def test_cancelled_wait_without_reply(self) -> None:
        state = state_fixture(waits={"task-7": {"id": "task-7", "state": "cancelled", "attempts": 1,
                                                "max_attempts": 3, "deadline": 0.0, "gating": True}})
        request = envelope(message_id="m7", task_id="task-7")
        rows = self._chain([request], state=state)
        self.assertEqual("muted", rows["m7"]["result_kind"])
        self.assertIn("不等了", rows["m7"]["result"])

    def test_late_reply_after_wait_still_pairs(self) -> None:
        state = state_fixture()
        request = envelope(message_id="mq", kind="COMMAND", message_type="eval.final",
                           payload={"call_id": RUN_ID + ":m1"})
        reply = envelope(message_id="mr", kind="EVENT", message_type="eval.result",
                         payload={"call_id": RUN_ID + ":m1"})
        rows = self._chain([request, reply], state=state)
        self.assertIn("迟到", rows["mq"]["result"])
        self.assertEqual("late", rows["mq"]["result_kind"])

    def test_result_vocabulary_is_closed(self) -> None:
        messages = [
            envelope(message_id="m1"),
            envelope(message_id="m2", kind="EVENT", message_type="whatever"),
            envelope(message_id="m3", kind="COMMAND", message_type="run.stop", actor="webui"),
        ]
        rows = view.chain_items({}, messages, now=1000.0)
        self.assertTrue(all(row["result_kind"] in {"ok", "bad", "wait", "muted", "late"} for row in rows))

    def test_chain_rows_are_time_ordered_with_gaps(self) -> None:
        messages = [
            envelope(message_id="m2", created_at="2026-12-10T01:00:05+00:00"),
            envelope(message_id="m1", created_at="2026-12-10T01:00:00+00:00"),
        ]
        rows = view.chain_items({}, messages, now=1000.0)
        self.assertEqual(["m1", "m2"], [row["message_id"] for row in rows])
        self.assertEqual("5s", rows[1]["gap_text"])


# ----------------------------------------------------------------------
# 投影
# ----------------------------------------------------------------------


class ProjectionTests(unittest.TestCase):
    def test_run_head_uses_state_labels(self) -> None:
        head = view.run_head(state_fixture(), now=1000.0)
        self.assertEqual("基线测试中", head["stage_label"])
        self.assertEqual("demo", head["contract_id"])
        self.assertEqual(1, head["contract_version"])

    def test_stage_track_skips_select_workdir_when_workdir_known(self) -> None:
        rows = view.stage_track(state_fixture(), INCIDENTS, view.wait_rows(state_fixture()))
        by_name = {row["name"]: row for row in rows}
        self.assertTrue(by_name["SELECT_WORKDIR"]["skipped"])
        self.assertTrue(by_name["BASELINE"]["current"])
        # 当前阶段优先于事故/等待留下的痕迹（"现在在哪"比"什么时候来过"更重要）
        self.assertEqual("current", by_name["BASELINE"]["evidence"])

    def test_stage_track_without_workdir_keeps_select_workdir(self) -> None:
        state = state_fixture(workdir=None, stage="SELECT_WORKDIR")
        rows = view.stage_track(state, [], [])
        by_name = {row["name"]: row for row in rows}
        self.assertFalse(by_name["SELECT_WORKDIR"]["skipped"])
        self.assertTrue(by_name["SELECT_WORKDIR"]["current"])

    def test_visited_stages_accepts_waits_dict(self) -> None:
        # 账本里的 waits 是字典；早先版本直接迭代它、把键当成了等待记录（AttributeError）。
        state = state_fixture(stage="SE_REVIEW")
        marks = view.visited_stages(state, [], state["waits"])
        self.assertEqual("wait", marks["BASELINE"])
        self.assertEqual("current", marks["SE_REVIEW"])

    def test_wait_rows_overdue_flag(self) -> None:
        state = state_fixture()
        rows = view.wait_rows(state, now=3000.0)
        task = next(row for row in rows if row["id"] == "task-1")
        self.assertTrue(task["overdue"])
        self.assertTrue(task["remaining_text"].startswith("-"))
        answered = next(row for row in rows if row["id"] == RUN_ID + ":m1")
        self.assertFalse(answered["overdue"])
        self.assertEqual(1, answered["late_replies"])

    def test_wait_rows_sort_pending_first(self) -> None:
        rows = view.wait_rows(state_fixture(), now=1000.0)
        self.assertTrue(rows[0]["pending"])

    def test_experiment_rows_copy_verdict_without_recomputing(self) -> None:
        rows = view.experiment_rows(state_fixture())
        self.assertEqual("PASS", rows[0]["verdict"])
        self.assertEqual("ADOPT", rows[0]["decision"])
        self.assertEqual(2, rows[0]["card_count"])
        self.assertEqual(["multi", "single"], rows[0]["profiles"])

    def test_incident_rows_hide_acked_by_default(self) -> None:
        state = state_fixture()
        unacked = view.incident_rows(state, INCIDENTS)
        self.assertEqual(["inc-1"], [row["incident_id"] for row in unacked])
        everything = view.incident_rows(state, INCIDENTS, include_acked=True)
        self.assertEqual(2, len(everything))
        self.assertTrue(next(row for row in everything if row["incident_id"] == "inc-2")["acked"])

    def test_incident_groups_cover_three_severities(self) -> None:
        groups = view.incident_groups(state_fixture(), INCIDENTS)
        self.assertEqual(["fatal", "retryable", "bypass"], [group["severity"] for group in groups])
        self.assertEqual(1, groups[0]["total"])
        self.assertEqual(0, groups[0]["unacked"])  # inc-2 已确认
        self.assertEqual(1, groups[2]["unacked"])  # inc-1 未确认

    def test_run_kpis_counts_and_no_fake_numbers(self) -> None:
        kpis = view.run_kpis(state_fixture(), incidents=INCIDENTS, now=1000.0)
        by_key = {item["key"]: item for item in kpis}
        self.assertEqual("基线测试中", by_key["阶段"]["value"])
        self.assertEqual("exp0", by_key["当前最优"]["value"])
        self.assertEqual("1", by_key["未处理事故"]["value"])
        self.assertEqual("1", by_key["在途等待"]["value"])

    def test_state_size_reports_heavy_blocks_without_expanding(self) -> None:
        size = view.state_size(state_fixture())
        keys = {entry["key"] for entry in size["entries"]}
        self.assertEqual({"message_responses", "command_responses"}, keys)
        self.assertGreater(size["bytes"], 0)

    def test_status_kind_mapping(self) -> None:
        self.assertEqual("acc", view.status_kind("ACTIVE"))
        self.assertEqual("warn", view.status_kind("STOPPING"))
        self.assertEqual("bad", view.status_kind("FAILED"))
        self.assertEqual("dim", view.status_kind("whatever"))


# ----------------------------------------------------------------------
# 事实层
# ----------------------------------------------------------------------


class FactsTests(unittest.TestCase):
    def test_inbox_reader_is_incremental_and_tolerates_half_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "inbox.jsonl"
            first = json.dumps({"message_id": "m1"})
            second = json.dumps({"message_id": "m2"})
            path.write_text(first + "\n", encoding="utf-8")
            reader = facts.InboxReader()
            self.assertEqual(["m1"], [item["message_id"] for item in reader.read(path)])
            with path.open("a", encoding="utf-8") as handle:
                handle.write(second[:6])  # 半行
            self.assertEqual(1, len(reader.read(path)))
            with path.open("a", encoding="utf-8") as handle:
                handle.write(second[6:] + "\n")
            self.assertEqual(["m1", "m2"], [item["message_id"] for item in reader.read(path)])
            path.write_text(first + "\n", encoding="utf-8")  # 变短：重头再来
            self.assertEqual(["m1"], [item["message_id"] for item in reader.read(path)])

    def test_unread_count_uses_cursor_and_out_of_order_acks(self) -> None:
        messages = [{"message_id": "m1"}, {"message_id": "m2"}, {"message_id": "m3"}]
        self.assertEqual(2, view._unread_count(messages, {"position": 1, "acked": []}))
        self.assertEqual(1, view._unread_count(messages, {"position": 1, "acked": ["m3"]}))

    def test_workspace_fingerprint_changes_when_file_grows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = facts.Workspace.open(tmp)
            run_dir = workspace.runs_root / RUN_ID
            run_dir.mkdir(parents=True)
            (run_dir / "state.json").write_text("{}", encoding="utf-8")
            before = workspace.fingerprint(RUN_ID)
            (run_dir / "state.json").write_text('{"a": 1}', encoding="utf-8")
            after = workspace.fingerprint(RUN_ID)
            self.assertNotEqual(before, after)

    def test_open_rejects_missing_workdir(self) -> None:
        with self.assertRaises(facts.FactsError):
            facts.Workspace.open(Path(tempfile.gettempdir()) / "definitely-not-here-12345")


# ----------------------------------------------------------------------
# 状态图
# ----------------------------------------------------------------------


class GraphTests(unittest.TestCase):
    def test_run_nodes_match_declared_states(self) -> None:
        built = graph.build(graph.RUN)
        states = {node.name for node in built.nodes if not node.terminal}
        self.assertEqual(set(phases.RunMachine.states), states)
        self.assertEqual(set(phases.RunMachine.terminals), {node.name for node in built.nodes if node.terminal})

    def test_run_edges_match_declared_targets(self) -> None:
        built = graph.build(graph.RUN)
        expected = set()
        for name, cls in phases.RunMachine.states.items():
            for target in phases.RunMachine.exits(cls):
                expected.add((name, target))
        self.assertEqual(expected, {(edge.src, edge.dst) for edge in built.edges})

    def test_experiment_graph_has_pipeline_order(self) -> None:
        built = graph.build(graph.EXPERIMENT, current="final")
        order = [node.name for node in built.nodes if not node.terminal]
        self.assertEqual(
            ["applying", "queued", "polling", "prepare", "probe", "develop", "final",
             "compare", "prof_single", "prof_multi", "wrap_up", "release"],
            order,
        )
        self.assertEqual("final", built.current)

    def test_accepted_actions_come_from_overrides(self) -> None:
        built = graph.build(graph.RUN)
        experiments = built.node("EXPERIMENTS")
        self.assertIsNotNone(experiments)
        self.assertIn("experiment_finished", experiments.actions)
        # driver 的定时唤醒投给排队中的"实验"，不是投给 run 的阶段
        queued = graph.build(graph.EXPERIMENT).node("queued")
        self.assertIsNotNone(queued)
        self.assertIn("woken", queued.actions)
        # 收场状态什么都不接受：它只是"落终点前的最后一站"
        stopping = built.node("STOPPING")
        self.assertIsNotNone(stopping)
        self.assertEqual([], stopping.actions)

    def test_self_check_reports_no_problems(self) -> None:
        for kind in (graph.RUN, graph.EXPERIMENT):
            self.assertEqual([], graph.summary(graph.build(kind))["problems"])

    def test_svg_contains_current_and_all_nodes(self) -> None:
        built = graph.build(graph.RUN, current="SE_PLAN", visited=["ALIGN_CONTRACT"])
        markup = graph.svg(built)
        self.assertIn("<svg", markup)
        for node in built.nodes:
            self.assertIn(node.name, markup)
        self.assertIn("b02a44", markup)  # 当前状态用的红藤红


# ----------------------------------------------------------------------
# 只读保证
# ----------------------------------------------------------------------


class WriterFriendlyReadTests(unittest.TestCase):
    """读账本不能把句柄留在文件上（否则 workflow 的 `os.replace` 会 `WinError 5`）。

    `state.json` 是 `temp + os.replace` 写的；Windows 上 `os.replace` 无法覆盖正被打开的文件。
    观察台能做的就是把"句柄开着"的窗口压到最短：一次顺序读、立刻关，`json.loads` 在关掉之后跑。
    """

    @unittest.skipUnless(os.name == "nt", "Windows 才有的共享语义")
    def test_state_read_releases_the_file_before_replacing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = facts.Workspace.open(tmp)
            run_dir = workspace.runs_root / RUN_ID
            run_dir.mkdir(parents=True)
            path = run_dir / "state.json"
            path.write_text('{"run_id": "r1"}', encoding="utf-8")
            state, error = workspace.read_state(RUN_ID)
            self.assertIsNone(error)
            self.assertEqual("r1", state["run_id"])
            replacement = run_dir / "state.json.new"
            replacement.write_text('{"run_id": "r2", "round": 2}', encoding="utf-8")
            os.replace(replacement, path)  # 不该抛 PermissionError
            self.assertEqual("r2", workspace.read_state(RUN_ID)[0]["run_id"])

    def test_read_state_is_cached_until_the_file_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = facts.Workspace.open(tmp)
            run_dir = workspace.runs_root / RUN_ID
            run_dir.mkdir(parents=True)
            path = run_dir / "state.json"
            path.write_text('{"run_id": "r1"}', encoding="utf-8")
            first, _ = workspace.read_state(RUN_ID)
            second, _ = workspace.read_state(RUN_ID)
            self.assertIs(first, second)  # 没变就不重新解析（真实账本有 4 MB）
            path.write_text('{"run_id": "r1", "round": 7}', encoding="utf-8")
            third, _ = workspace.read_state(RUN_ID)
            self.assertEqual(7, third["round"])


# ----------------------------------------------------------------------
# 经验与人评
# ----------------------------------------------------------------------

EXPERIENCE_MD = """---
applies_when: 单机多 run 并行
not_applies_when: 整机独占
conclusion: "--privileged 容器能看到全部 davinci，必须显式 export ASCEND_RT_VISIBLE_DEVICES"
created_at: "2026-12-09T15:54:34+00:00"
evidence: 6173 实测：容器内 ls -l /dev/davinci* 仍列出 davinci0..15。
exp_id: exp0
experience_id: expdoc-exec-1
incomplete:
  - valid_until
kind: execution
owner: BASELINE_EXEC
project_visible: true
promotion:
  status: not_promoted
  reason: review_timeout
reason: --privileged 关闭了设备隔离，容器内编号与宿主一致。
review_expired: true
shared_status: project_only
status: project_accepted
tags:
  - docker
  - ascend
---

## 正文

实测：容器内 ls -l /dev/davinci* 仍列出 davinci0..15。
"""

EXPERIENCE_MD_2 = """---
applies_when: TP>1 且 b=1 decode
conclusion: 基线已默认 async_scheduling=True，再加 --async-scheduling 不改 TPOT。
created_at: "2026-12-09T18:32:20+00:00"
exp_id: exp4
experience_id: expdoc-opt-1
kind: optimization
status: pending_review
project_visible: true
shared_status: project_only
promotion:
  status: not_promoted
---

正文：三档对照，噪声内。
"""


def build_experience_tree(root: Path) -> None:
    base = root / "experiences"
    (base / "execution").mkdir(parents=True)
    (base / "optimization").mkdir(parents=True)
    (base / ".reviews").mkdir()
    (base / ".events").mkdir()
    (base / "execution" / "expdoc-exec-1.md").write_text(EXPERIENCE_MD, encoding="utf-8")
    (base / "optimization" / "expdoc-opt-1.md").write_text(EXPERIENCE_MD_2, encoding="utf-8")
    (base / ".reviews" / "review-1.json").write_text(
        json.dumps(
            {
                "review_id": "review-1",
                "scope": "experiment",
                "trigger": {"run_id": RUN_ID, "exp_id": "exp4", "round": 1, "source": "experiment"},
                "summary": {"total": 2, "by_kind": {"execution": 1, "optimization": 1}, "incomplete": 1},
                "metrics": {
                    "by_kind": {
                        "execution": {
                            "entries": 1,
                            "citations": 3,
                            "adoption_rate": 0.5,
                            "hit": {"hits": 2, "rate": 0.66},
                        }
                    }
                },
                "retire_suggestions": [],
                "conflicts": [],
                "duplicates": [],
                "library": {"root": "skills/knowledge/experience-library", "shared_entries": 0},
                "generated_at": "2026-12-10T01:00:00+00:00",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    citations = [
        {"at": "2026-12-09T16:03:27+00:00", "exp_id": "exp0", "role": "BASELINE_EXEC", "declared": True,
         "decision": "ADOPT", "experience_ids": ["expdoc-exec-1"]},
        {"at": "2026-12-09T17:03:27+00:00", "exp_id": "exp4", "role": "EXPERIMENTER_exp4", "declared": True,
         "decision": "REJECT", "experience_ids": ["expdoc-exec-1", "expdoc-opt-1"]},
    ]
    retrievals = [
        {"at": "2026-12-09T15:00:00+00:00", "actor": "SE", "kind": "optimization", "hit_ids": ["expdoc-opt-1"]},
        {"at": "2026-12-09T15:30:00+00:00", "actor": "EVAL_INIT", "kind": "execution", "hit_ids": []},
    ]
    (base / ".events" / "citations.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in citations) + "\n", encoding="utf-8"
    )
    (base / ".events" / "retrievals.jsonl").write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in retrievals) + "\n", encoding="utf-8"
    )


class ExperienceTests(unittest.TestCase):
    def test_front_matter_and_body_are_split(self) -> None:
        meta, body = facts.split_front_matter(EXPERIENCE_MD)
        self.assertEqual("expdoc-exec-1", meta["experience_id"])
        self.assertEqual(["valid_until"], meta["incomplete"])
        self.assertIn("正文", body)
        self.assertNotIn("applies_when", body)

    def test_front_matter_tolerates_plain_markdown(self) -> None:
        meta, body = facts.split_front_matter("# 只是一段 markdown\n")
        self.assertEqual({}, meta)
        self.assertIn("只是一段 markdown", body)

    def test_experience_rows_transcribe_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            build_experience_tree(Path(tmp))
            workspace = facts.Workspace.open(tmp)
            entries = workspace.experiences()
            self.assertEqual(2, len(entries))
            rows = view.experience_rows(entries, citations=workspace.experience_events("citations"), now=1000.0)
            by_id = {row["id"]: row for row in rows}
            self.assertEqual("执行经验", by_id["expdoc-exec-1"]["kind_label"])
            self.assertEqual("超时·项目内可用", by_id["expdoc-exec-1"]["status_label"])
            self.assertTrue(by_id["expdoc-exec-1"]["review_expired"])
            self.assertEqual(["valid_until"], by_id["expdoc-exec-1"]["incomplete"])
            self.assertEqual(2, by_id["expdoc-exec-1"]["citations"])
            self.assertEqual(["exp0", "exp4"], by_id["expdoc-exec-1"]["cited_by_exps"])
            self.assertEqual(1, by_id["expdoc-opt-1"]["citations"])
            self.assertEqual("待评", by_id["expdoc-opt-1"]["status_label"])
            self.assertIn("davinci", by_id["expdoc-exec-1"]["body"])

    def test_experience_summary_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            build_experience_tree(Path(tmp))
            workspace = facts.Workspace.open(tmp)
            rows = view.experience_rows(workspace.experiences(), citations=workspace.experience_events("citations"))
            summary = view.experience_summary(rows, retrievals=workspace.experience_events("retrievals"))
            self.assertEqual(2, summary["total"])
            self.assertEqual({"execution": 1, "optimization": 1}, summary["by_kind"])
            self.assertEqual(2, summary["unreviewed"])  # 一条超时、一条待评
            self.assertEqual(3, summary["citations"])
            self.assertEqual(2, summary["retrievals"])
            self.assertEqual(1, summary["retrieval_hits"])
            self.assertEqual(1, summary["incomplete"])

    def test_review_rows_merge_window_and_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            build_experience_tree(Path(tmp))
            workspace = facts.Workspace.open(tmp)
            windows = {"review-1": {"review_id": "review-1", "status": "open", "deadline": 500.0}}
            rows = view.review_rows(windows, workspace.review_packages(), now=400.0)
            row = rows[0]
            self.assertEqual("review-1", row["review_id"])
            self.assertEqual("进行中", row["status_label"])
            self.assertTrue(row["has_package"])
            self.assertEqual(2, row["entry_count"])
            self.assertIn("执行经验", row["metrics_text"])
            self.assertIn("1m40s", row["deadline_text"])

    def test_review_rows_flag_overdue(self) -> None:
        rows = view.review_rows({"review-x": {"status": "open", "deadline": 100.0}}, {}, now=400.0)
        self.assertTrue(rows[0]["overdue"])
        self.assertIn("前到期", rows[0]["deadline_text"])
        self.assertFalse(rows[0]["has_package"])

    def test_review_row_without_window_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            build_experience_tree(Path(tmp))
            rows = view.review_rows({}, facts.Workspace.open(tmp).review_packages(), now=400.0)
            self.assertEqual("无窗口（只剩评审包）", rows[0]["status_label"])
            self.assertEqual("—", rows[0]["deadline_text"])

    def test_event_rows_newest_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            build_experience_tree(Path(tmp))
            workspace = facts.Workspace.open(tmp)
            rows = view.event_rows(workspace.experience_events("citations"), limit=1)
            self.assertEqual(1, len(rows))
            self.assertEqual("exp4", rows[0]["exp_id"])

    def test_experience_text_is_readable_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            build_experience_tree(Path(tmp))
            workspace = facts.Workspace.open(tmp)
            rows = view.experience_rows(workspace.experiences(), citations=workspace.experience_events("citations"))
            row = next(item for item in rows if item["id"] == "expdoc-exec-1")
            text = view.experience_text(row)
            # 标题 + 结论 + 关键字段 + 分节 + 正文 + 出处，全部要在一段纯文本里能读出来
            for token in (
                "# 执行经验 · expdoc-exec-1",
                "结论：--privileged",
                "- 状态：超时·项目内可用（project_accepted）",
                "- 项目内检索：生效",
                "- hongteng 共享库：不生效（只在项目内）",
                "- 引用：2 次（exp0, exp4）",
                "- 缺字段：valid_until",
                "## 适用条件",
                "## 不适用条件",
                "## 证据",
                "## 正文",
                "来源文件：",
            ):
                self.assertIn(token, text, token)
            self.assertTrue(text.endswith("\n"))


class LiveRefreshTests(unittest.TestCase):
    """SSE 局部刷新不能把用户展开的详情收起来：折叠块必须带稳定的 `data-key`。"""

    def test_details_helper_emits_stable_key(self) -> None:
        markup = pages.details("标题", "<p>x</p>", key="wait:w1")
        self.assertIn('data-key="wait:w1"', markup)
        self.assertIn("<details", markup)

    def test_rendered_fragments_carry_keys(self) -> None:
        state = state_fixture()
        ctx = SimpleNamespace(
            state=state,
            waits=view.wait_rows(state),
            waiting=view.waiting_summary(state),
            experiments=view.experiment_rows(state),
            exp_selected=None,
            url=lambda key: f"/r/{RUN_ID}/{key}",
            exp_link=lambda exp_id: f"/r/{RUN_ID}/experiments?exp={exp_id}",
            doc_link=lambda doc: f"/r/{RUN_ID}/reports?doc={doc['id']}",
        )
        experiments_html = pages.frag_experiments(ctx)
        # 表格行可点：整行 data-href + 行内链接（无 JS 也能跳）
        self.assertIn(f'data-href="/r/{RUN_ID}/experiments?exp=exp0"', experiments_html)
        self.assertIn("点任意一行", experiments_html)
        self.assertNotIn("data-key=\"exp:", experiments_html)  # 旧的一排折叠卡已经去掉

    def test_static_js_preserves_open_state(self) -> None:
        source = (UI_DIR / "static" / "app.js").read_text(encoding="utf-8")
        for token in ("data-key", "openState", "remember(", "restore(", "document.hidden"):
            self.assertIn(token, source, token)


# ----------------------------------------------------------------------
# 人评裁决：三种决定的实际后果（engine 侧语义）+ 控制面投递
# ----------------------------------------------------------------------


class ReviewDecisionTests(unittest.TestCase):
    """通过 = 两边生效；不通过 = 两边都不生效；跳过 = 项目内生效、共享库永不生效。"""

    def _store(self, tmp: Path, library: Path | None = None):
        from rsi.flow import experience as experience_mod

        return experience_mod.ExperienceStore(tmp / "ws", library_root=library)

    def _entry(self, store) -> str:
        record = store.submit(
            kind="execution",
            title="测试条目",
            content="结论：测试用。",
            source_role="BASELINE_EXEC",
        )
        return str(record["experience_id"])

    def test_accept_takes_effect_in_project_and_shared_library(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "library"
            library.mkdir()
            store = self._store(Path(tmp), library)
            experience_id = self._entry(store)
            result = store.review([experience_id], decision="accept", reviewer="webui")
            self.assertEqual([experience_id], result["promoted"])
            record = store.get(experience_id)
            self.assertEqual("accepted", record["status"])
            self.assertEqual("shared", record["shared_status"])
            self.assertTrue(record["project_visible"])
            self.assertEqual([], result["withdrawn"])
            self.assertTrue(list(library.rglob("*.md")), "accept 必须往共享库写一份副本")

    def test_reject_takes_effect_nowhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "library"
            library.mkdir()
            store = self._store(Path(tmp), library)
            experience_id = self._entry(store)
            store.review([experience_id], decision="accept", reviewer="webui")
            result = store.review([experience_id], decision="reject", reviewer="webui")
            self.assertEqual([experience_id], result["withdrawn"])
            record = store.get(experience_id)
            self.assertEqual("rejected", record["status"])
            self.assertFalse(record["project_visible"])
            self.assertEqual("project_only", record["shared_status"])
            # 共享库里的副本"从不删除"，只把状态改成 rejected（可追溯）
            copies = list(library.rglob("*.md"))
            self.assertTrue(copies)
            self.assertIn("status: rejected", copies[0].read_text(encoding="utf-8"))

    def test_skip_keeps_the_project_and_never_promotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "library"
            library.mkdir()
            store = self._store(Path(tmp), library)
            experience_id = self._entry(store)
            result = store.review([experience_id], decision="skip", reviewer="webui")
            self.assertEqual([], result["promoted"])
            record = store.get(experience_id)
            self.assertEqual("project_accepted", record["status"])
            self.assertTrue(record["project_visible"])
            self.assertEqual("project_only", record["shared_status"])
            self.assertTrue(record["review_expired"])
            self.assertEqual("review_skipped", record["promotion"]["reason"])
            self.assertFalse(list(library.rglob("*.md")), "跳过永远不往共享库写副本")

    def test_skip_is_accepted_by_the_command_definition(self) -> None:
        violations = steps.review_decision_valid({"decision": "skip"}, {})
        self.assertEqual([], violations)
        self.assertTrue(steps.review_decision_valid({"decision": "nope"}, {}))


class ControlPlaneTests(unittest.TestCase):
    """控制面：POST 一条命令 → 落进 workflow 邮箱（和 CLI 同一条路径）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.workdir = Path(cls._tmp.name)
        runs_root, mailbox_root = workspace_roots(cls.workdir)
        runs_root.mkdir(parents=True, exist_ok=True)
        mailbox_root.mkdir(parents=True, exist_ok=True)
        engine = FlowEngine(runs_root=runs_root)
        state, outbound = engine.create_and_start(workdir=str(cls.workdir), run_id=RUN_ID + "-ctl")
        cls.run_id = state["run_id"]
        FileMailbox(mailbox_root).send(outbound[0])
        build_experience_tree(cls.workdir)
        build_reports_tree(cls.workdir)
        # 账本里放一个人评窗口（页面的按钮靠它出现）；测试里直接写文件是允许的
        state_path = runs_root / cls.run_id / "state.json"
        stored = json.loads(state_path.read_text(encoding="utf-8"))
        stored["experience_reviews"] = {
            "review-1": {
                "review_id": "review-1",
                "status": "open",
                "deadline": time.time() + 600,
                "exp_ids": ["expdoc-exec-1", "expdoc-opt-1"],
            }
        }
        # 一台实验（带实验卡）：实验页的详情与卡片靠它
        stored["experiments"] = {
            "exp0": {
                "exp_id": "exp0",
                "round": 0,
                "kind": "cards",
                "title": "静态内核",
                "status": "succeeded",
                "step": "done",
                "cards": 2,
                "allocation": {"alloc_id": "alloc-1", "card_count": 2},
                "endpoint": "http://127.0.0.1:31000",
                "decision": "ADOPT",
                "verdict": "PASS",
                "final_record": _record([(1, 0.05, 900.0, 15.0)]),
                "card": {
                    "title": "静态内核 / 超级内核",
                    "rationale": "设备侧内核融合层从未动过",
                    "expected_gain": "TPOT −3~8%",
                    "may_affect_accuracy": False,
                    "cards": 2,
                    "baseline_exp_id": "exp0",
                    "branch_from": "main",
                },
                "exp_dir": str(cls.workdir / "exp0_20261210_kernel"),
                "profiles": {"single": {}},
            }
        }
        (cls.workdir / "exp0_20261210_kernel").mkdir(exist_ok=True)
        # 基线那本：账本 baseline.result_md 指向 exp9 的 RESULT.md（报告页要标"基线"）
        stored["baseline"] = {
            "exp_id": "exp0",
            "result_md": str(cls.workdir / "exp9_20261209_topology" / "RESULT.md"),
        }
        # 立项契约：页面要把每条约定都摊开
        cls.contract_path = cls.workdir / "contract.yaml"
        cls.contract_path.write_text(
            "schema_version: 1\nproject:\n  name: demo\nscenario:\n  isl: 13824\n  osl: 750\n",
            encoding="utf-8",
        )
        stored["contract_path"] = str(cls.contract_path)
        stored["contract"] = {
            "schema_version": 1,
            "project": {"name": "demo", "code_path": "/workspace/demo"},
            "scenario": {"isl": 13824, "osl": 750, "average_prefix_cache": 0.4, "dataset": "xhs", "seed": 42},
            "constraints": {"percentile": "p50", "ttft_ms": 500, "tpot_ms": 10},
            "target": {"qps_per_card": 0.12},
            "optimization": {"allowed_surfaces": ["engine", "operator"], "allow_lossy": False,
                             "allow_spec_decode": True, "forbidden": ["换模型"]},
            "accuracy": {"enabled": False, "dataset": "gsm8k", "max_drop": 0.01},
            "environment": {
                "servers": ["127.0.0.1:6173"],
                "machines": [{"server": "127.0.0.1:6173", "cards": ["davinci8", "davinci9"]}],
                "weights": "/mnt/models/qwen4",
                "image": "quay.io/ascend/vllm-ascend@sha256:fd7cf649",
            },
            "engine": {"name": "vllm", "version": "v0.34.0",
                       "start_cmd": "vllm serve /mnt/models/qwen4 --tensor-parallel-size 2 --port <PORT>",
                       "config": {}},
            "evaluation": {"concurrencies": [1, 2, 4], "min_qps_improvement_ratio": 0.03, "max_cv": 0.05},
            "execution": {"max_cycles": 10, "experiments_per_round": 5, "baseline_cards": 2},
            "review": {"window_seconds": 1800, "auto_project_accept": True},
            "notes": "[人确认] scenario.isl=13824：按业务口径。[探测] 6173 前 4 卡已空。[沿用] project.name=demo。",
        }
        state_path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
        # 空注册表：命令只落盘、不触发任何 worker（测试不启动子进程）
        cls.handlers = cls.workdir / "handlers-empty.json"
        cls.handlers.write_text(json.dumps({"version": 2, "handlers": {}}), encoding="utf-8")
        cls.workspace = facts.Workspace.open(cls.workdir, handlers_file=cls.handlers)
        cls.read_only = server.UiServer(("127.0.0.1", 0), cls.workspace)
        cls.control = server.UiServer(("127.0.0.1", 0), cls.workspace, enable_control=True)
        cls.threads = []
        for httpd in (cls.read_only, cls.control):
            thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            thread.start()
            cls.threads.append(thread)

    @classmethod
    def tearDownClass(cls) -> None:
        for httpd in (cls.read_only, cls.control):
            httpd.shutdown()
            httpd.server_close()
        cls._tmp.cleanup()

    def post(self, base: int, body: dict, *, expect: int = 200) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{base}/api/command",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            self.assertEqual(expect, error.code)
            return error.code, json.loads(error.read().decode("utf-8"))

    def get(self, base: int, path: str) -> str:
        with urllib.request.urlopen(f"http://127.0.0.1:{base}{path}", timeout=10) as response:
            return response.read().decode("utf-8")

    def test_read_only_server_refuses(self) -> None:
        status, body = self.post(
            self.read_only.server_address[1],
            {"run_id": self.run_id, "message_type": "experience.review", "payload": {}, "confirm": True},
            expect=403,
        )
        self.assertEqual(403, status)
        self.assertEqual("forbidden", body["error"]["code"])

    def test_unknown_command_is_refused(self) -> None:
        base = self.control.server_address[1]
        status, body = self.post(
            base,
            {"run_id": self.run_id, "message_type": "resource.changed", "payload": {}, "confirm": True},
            expect=403,
        )
        self.assertEqual("forbidden", body["error"]["code"])

    def test_command_requires_confirm(self) -> None:
        status, _body = self.post(
            self.control.server_address[1],
            {"run_id": self.run_id, "message_type": "experience.review", "payload": {}},
            expect=400,
        )
        self.assertEqual(400, status)

    def test_payload_is_checked_against_the_definition(self) -> None:
        status, body = self.post(
            self.control.server_address[1],
            {
                "run_id": self.run_id,
                "message_type": "experience.review",
                "payload": {"experience_ids": ["expdoc-exec-1"], "decision": "maybe"},
                "confirm": True,
            },
            expect=400,
        )
        self.assertEqual(400, status)
        self.assertIn("decision", body["error"]["message"])

    def test_skip_command_lands_in_the_workflow_mailbox(self) -> None:
        base = self.control.server_address[1]
        status, body = self.post(
            base,
            {
                "run_id": self.run_id,
                "message_type": "experience.review",
                "payload": {
                    "experience_ids": ["expdoc-exec-1", "expdoc-opt-1"],
                    "decision": "skip",
                    "reviewer": "webui",
                    "review_id": "review-1",
                    "note": "decided in web ui",
                },
                "confirm": True,
            },
        )
        self.assertEqual(200, status)
        receipt = body["data"]["receipt"]
        self.assertTrue(receipt["delivered"])
        self.assertEqual("workflow", receipt["recipient"])
        inbox = self.workspace.read_inbox("workflow")
        delivered = [item for item in inbox if item.get("message_id") == receipt["message_id"]]
        self.assertEqual(1, len(delivered))
        message = delivered[0]
        self.assertEqual("COMMAND", message["kind"])
        self.assertEqual("experience.review", message["message_type"])
        self.assertEqual("skip", message["payload"]["decision"])
        self.assertEqual(["expdoc-exec-1", "expdoc-opt-1"], message["payload"]["experience_ids"])
        self.assertTrue(str(message["extensions"].get("idempotency_key", "")).startswith("webui:"))
        self.assertEqual("webui", message["actor"])

    def test_buttons_only_render_when_control_is_on(self) -> None:
        on_html = self.get(self.control.server_address[1], f"/r/{self.run_id}/experience")
        self.assertIn('data-decision="accept"', on_html)
        self.assertIn('data-ids="expdoc-exec-1,expdoc-opt-1"', on_html)
        off_html = self.get(self.read_only.server_address[1], f"/r/{self.run_id}/experience")
        self.assertNotIn('data-decision="accept"', off_html)
        self.assertIn("只读（--enable-control 才能裁决）", off_html)

    def test_copy_controls_and_plain_text(self) -> None:
        base = self.read_only.server_address[1]
        page = self.get(base, f"/r/{self.run_id}/experience")
        self.assertIn('data-copy="copy-expdoc-exec-1"', page)
        self.assertIn(f"/r/{self.run_id}/experience/expdoc-exec-1.txt", page)
        text = self.get(base, f"/r/{self.run_id}/experience/expdoc-exec-1.txt")
        self.assertIn("# 执行经验 · expdoc-exec-1", text)
        self.assertIn("- 项目内检索：生效", text)
        self.assertIn("## 正文", text)

    def test_plain_text_rejects_unknown_and_traversal_ids(self) -> None:
        base = self.read_only.server_address[1]
        with self.assertRaises(urllib.error.HTTPError) as missing:
            self.get(base, f"/r/{self.run_id}/experience/nope.txt")
        self.assertEqual(404, missing.exception.code)
        with self.assertRaises(urllib.error.HTTPError) as bad:
            self.get(base, f"/r/{self.run_id}/experience/%2e%2e.txt")
        self.assertEqual(400, bad.exception.code)

    def test_reports_page_renders_analysis_report(self) -> None:
        base = self.read_only.server_address[1]
        page = self.get(base, f"/r/{self.run_id}/reports")
        self.assertIn("第 2 轮复盘报告", page)
        self.assertIn("本轮结果总表", page)
        self.assertIn("cycles/round_2/analysis_report.md", page)
        # 选另一份文档
        other = self.get(base, f"/r/{self.run_id}/reports?doc=cycles/round_1/analysis_report.md")
        self.assertIn("第 1 轮分析报告", other)
        # 基线那本被标出来，并给出入口
        self.assertIn("基线有没有单独的分析报告", page)
        self.assertIn("baseline.result_md", page)
        self.assertIn("基线", page)

    def test_waits_and_chain_explain_each_other(self) -> None:
        """两页容易混：各自都要一句"和另一页的区别"，并互相链过去。"""
        base = self.read_only.server_address[1]
        waits = self.get(base, f"/r/{self.run_id}/waits")
        self.assertIn("和「交互链」的区别", waits)
        self.assertIn(f'href="/r/{self.run_id}/chain"', waits)
        chain = self.get(base, f"/r/{self.run_id}/chain")
        self.assertIn("和「等待簿」的区别", chain)
        self.assertIn(f'href="/r/{self.run_id}/waits"', chain)

    def test_waits_page_explains_itself(self) -> None:
        """等待簿不能只摆字段：要说明它是干什么的，并把在途那条用人话讲出来。"""
        base = self.read_only.server_address[1]
        page = self.get(base, f"/r/{self.run_id}/waits")
        self.assertIn("这一页看什么", page)
        self.assertIn("现在在等", page)
        # 人话摘要：谁在等 → 对方要做什么
        self.assertIn("对方要做什么", page)
        self.assertIn("等的是什么（对方要做什么）", page)
        # 术语表
        self.assertIn("这些词是什么意思", page)
        self.assertIn("卡流程", page)

    def test_contract_page_shows_every_agreement(self) -> None:
        base = self.read_only.server_address[1]
        page = self.get(base, f"/r/{self.run_id}/contract")
        for token in (
            "场景与口径", "isl", "13824", "延迟约束", "ttft_ms", "目标", "qps_per_card",
            "优化边界", "allowed_surfaces", "环境与机器", "davinci8", "引擎", "start_cmd",
            "评估口径", "min_qps_improvement_ratio", "运行控制", "max_cycles",
            "人评窗口", "window_seconds",
        ):
            self.assertIn(token, page, token)
        # 备注里的 [人确认] / [探测] / [沿用] 单独摊成表
        self.assertIn("立项备注", page)
        self.assertIn("人确认", page)
        self.assertIn("按业务口径", page)
        # 原文接口
        raw = self.get(base, f"/api/run/{self.run_id}/contract")
        self.assertIn("schema_version: 1", raw)
        self.assertIn("isl: 13824", raw)

    def test_report_raw_endpoint(self) -> None:
        base = self.read_only.server_address[1]
        text = self.get(base, f"/api/run/{self.run_id}/report?doc=cycles/round_2/analysis_report.md")
        self.assertIn("# 第 2 轮复盘报告", text)
        with self.assertRaises(urllib.error.HTTPError) as missing:
            self.get(base, f"/api/run/{self.run_id}/report?doc=contract.yaml")
        self.assertEqual(404, missing.exception.code)

    def test_experiment_detail_opens_below_the_table(self) -> None:
        base = self.read_only.server_address[1]
        page = self.get(base, f"/r/{self.run_id}/experiments")
        self.assertIn('id="frag-experiment-detail"', page)
        self.assertIn("详情 · exp0", page)
        self.assertIn("静态内核", page)          # 标题进表
        self.assertIn("实验卡", page)            # 详情里有卡
        self.assertIn('class="selected"', page)  # 当前选中的行
        detail = self.get(base, f"/r/{self.run_id}/frag/experiment-detail?exp=exp0")
        self.assertIn("设备侧内核融合层从未动过", detail)


def _record(points: list[tuple[int, float, float, float]]) -> dict:
    """造一份"最终测试记录"：每个并发点 (c, qps/卡, ttft p50, tpot p50)。"""
    return {
        "device_count": 2,
        "complete": True,
        "points": [
            {
                "concurrency": c,
                "qps_per_card": {"median": q, "values": [q]},
                "runs": [{"ok": True, "ttft_ms": {"p50": ttft}, "tpot_ms": {"p50": tpot}}],
            }
            for c, q, ttft, tpot in points
        ],
    }


class DashboardTests(unittest.TestCase):
    """首页两张图与 KPI 卡：数字照抄账本，缺口留空，不补默认值。"""

    def _state(self) -> dict:
        state = state_fixture()
        state["experiments"] = {
            "exp0": {"exp_id": "exp0", "round": 0, "kind": "baseline", "status": "succeeded", "step": "done",
                     "final_record": _record([(1, 0.0286, 1162.0, 17.7)]), "decision": None, "verdict": None},
            "exp2": {"exp_id": "exp2", "round": 1, "kind": "cards", "status": "succeeded", "step": "done",
                     "final_record": _record([(1, 0.0407, 691.0, 15.3)]), "decision": "ADOPT", "verdict": "PASS"},
            "exp5": {"exp_id": "exp5", "round": 1, "kind": "cards", "status": "failed", "step": "done",
                     "final_record": None, "decision": None, "verdict": None},
            "exp12": {"exp_id": "exp12", "round": 3, "kind": "cards", "status": "succeeded", "step": "done",
                      "final_record": _record([(4, 0.0781, 996.0, 15.8)]), "decision": "ADOPT", "verdict": "PASS"},
        }
        state["main_exp"] = {"exp_id": "exp0", "final_record": _record([(1, 0.0286, 1162.0, 17.7)])}
        state["baseline"] = {"exp_id": "exp0", "final_record": _record([(1, 0.0286, 1162.0, 17.7)])}
        return state

    def test_metric_series_keeps_gaps_and_builds_envelope(self) -> None:
        series = view.metric_series(self._state())
        self.assertEqual(["exp0", "exp2", "exp5", "exp12"], series["labels"])
        self.assertEqual([0.0286, 0.0407, None, 0.0781], series["qps"])
        self.assertEqual(3, series["with_data"])
        # 包络只算采纳的实验：第一个采纳之前没有"历史最优"，所以是断点
        self.assertEqual([None, 0.0407, 0.0407, 0.0781], series["envelope"])
        # 颜色只表示判定：基线=base，采纳=best，失败=fail
        self.assertEqual(["base", "best", "fail", "best"], series["kinds"])

    def test_metric_board_falls_back_to_best_adopted_when_champion_is_baseline(self) -> None:
        cards = {card["key"]: card for card in view.metric_board(self._state())}
        self.assertEqual("0.0781", cards["qps"]["value"])
        self.assertEqual("exp12", cards["qps"]["current_exp"])
        self.assertEqual("+173.1%", cards["qps"]["delta"])
        self.assertTrue(cards["qps"]["delta_good"])
        self.assertIn("main_exp 指针仍是 exp0", cards["qps"]["source"])
        self.assertTrue(cards["ttft"]["delta_good"])  # 越低越好
        self.assertEqual(-14.3, round(float(cards["ttft"]["delta"].rstrip("%")), 1))

    def test_experiment_rows_separate_main_exp_from_best_adopted(self) -> None:
        rows = {row["exp_id"]: row for row in view.experiment_rows(self._state())}
        self.assertTrue(rows["exp0"]["champion"])       # 账本指针还在基线
        self.assertFalse(rows["exp0"]["best_adopted"])
        self.assertTrue(rows["exp12"]["best_adopted"])  # 采纳里 QPS 最高
        self.assertFalse(rows["exp12"]["champion"])
        self.assertTrue(rows["exp2"]["best_adopted"] is False)

    def test_metric_board_uses_champion_record_when_it_moved_on(self) -> None:
        state = self._state()
        state["main_exp"] = {"exp_id": "exp12", "final_record": _record([(4, 0.0781, 996.0, 15.8)])}
        cards = {card["key"]: card for card in view.metric_board(state)}
        self.assertEqual("exp12", cards["qps"]["current_exp"])
        self.assertEqual("账本 main_exp", cards["qps"]["source"])

    def test_charts_are_plain_svg(self) -> None:
        markup = charts.bar_line(
            [1.0, None, 3.0], labels=["a", "b", "c"], colors=["#4ade80", "#33384a", "#f87171"],
            line=[1.0, 1.0, 3.0], unit="qps", line_label="历史最优包络",
        )
        self.assertIn("<svg", markup)
        self.assertIn("未测", markup)  # 缺口就是缺口，图上写清楚
        self.assertIn("历史最优包络", markup)
        dual = charts.dual_line(
            [{"name": "TTFT", "values": [1.0, 2.0, 3.0], "axis": "left"},
             {"name": "TPOT", "values": [10.0, 11.0, 12.0], "axis": "right", "dashed": True}],
            labels=["a", "b", "c"],
        )
        self.assertEqual(2, dual.count("<path"))
        # 缺口段不画线（NaN 不能变成 0）
        gap = charts.dual_line([{"name": "X", "values": [1.0, None, 3.0], "axis": "left"}], labels=["a", "b", "c"])
        self.assertEqual(0, gap.count("<path"))

    def test_overview_renders_two_charts(self) -> None:
        ctx = SimpleNamespace(
            state=self._state(),
            run_id=RUN_ID,
            head=view.run_head(self._state()),
            metric_cards=view.metric_board(self._state()),
            series=view.metric_series(self._state()),
            waiting=view.waiting_summary(self._state()),
            waits=view.wait_rows(self._state()),
            track=view.stage_track(self._state(), [], view.wait_rows(self._state())),
            experiments=view.experiment_rows(self._state()),
            exp_selected=view.experiment_rows(self._state())[0],
            unacked_incidents=0,
            state_size=view.state_size(self._state()),
            groups=view.incident_groups(self._state(), []),
            streaks={},
            artifacts=[],
            workspace=SimpleNamespace(root=Path("C:/demo")),
            url=lambda key: f"/r/{RUN_ID}/{key}",
            exp_link=lambda exp_id: f"/r/{RUN_ID}/experiments?exp={exp_id}",
            doc_link=lambda doc: f"/r/{RUN_ID}/reports?doc={doc['id']}",
            runs=[],
            chain=lambda limit=300: [],
        )
        html = pages.overview(ctx)
        # 一张收益柱+包络，两张单指标折线（TTFT / TPOT 各一张，不再挤成双轴）
        self.assertEqual(3, html.count('<svg class="chart"'))
        self.assertIn("迭代寻优", html)
        self.assertIn("TTFT 趋势", html)
        self.assertIn("TPOT 趋势", html)
        # 首页不放"在等谁 / 最近发生了什么"（用户明确不要）
        self.assertNotIn("在等谁", html)
        self.assertNotIn("最近发生了什么", html)


REPORT_MD = """# 第 2 轮复盘报告

- 生成时间：2026-12-10 06:50
- 输入：`inputs.results`

## 1. 本轮结果总表

| exp | compare | 关键数字 |
|---|---|---|
| exp9 | **PASS → ADOPT** | 延迟 −13.1% |
| exp7 | FAIL | TPOT +13% |

```text
latency = 585.2 + 749 × 14.519
```

> 引用一句：超时只放行循环，不放行共享库。

<script>alert(1)</script>

[官网](https://example.com) 与 [坏链接](javascript:alert(1))
"""


def build_reports_tree(root: Path) -> None:
    (root / "cycles" / "round_1" / "cards").mkdir(parents=True, exist_ok=True)
    (root / "cycles" / "round_2" / "cards").mkdir(parents=True, exist_ok=True)
    (root / "cycles" / "round_2" / "prof").mkdir(parents=True, exist_ok=True)
    (root / "cycles" / "round_1" / "analysis_report.md").write_text("# 第 1 轮分析报告\n\n基准快照与差距。\n", encoding="utf-8")
    (root / "cycles" / "round_2" / "analysis_report.md").write_text(REPORT_MD, encoding="utf-8")
    (root / "cycles" / "round_2" / "prof" / "digest_exp9.md").write_text("# prof 摘要 · exp9\n\n六段耗时。\n", encoding="utf-8")
    (root / "cycles" / "round_2" / "cards" / "next_r3_02_graph_kernel.md").write_text(
        "# 卡 2 · 静态内核\n\n- baseline_exp_id: exp9\n", encoding="utf-8"
    )
    (root / "exp9_20261209_topology").mkdir(exist_ok=True)
    (root / "exp9_20261209_topology" / "RESULT.md").write_text("# exp9 RESULT\n\n结论：采纳。\n", encoding="utf-8")
    (root / "exp9_20261209_topology" / "ANALYSIS.md").write_text("# exp9 理论分析\n\n机制：少一次全量拷贝。\n", encoding="utf-8")
    (root / "exp9_20261209_topology" / "RCA.md").write_text("# exp9 根因分析\n\nRCA-1：并发点压在 host 侧。\n", encoding="utf-8")


class MarkdownTests(unittest.TestCase):
    """报告渲染：结构要读得出来，裸 HTML 永远只是文字。"""

    def test_blocks_are_rendered(self) -> None:
        html = mdlite.render(REPORT_MD)
        self.assertIn("<h1>第 2 轮复盘报告</h1>", html)
        self.assertIn("<h2>1. 本轮结果总表</h2>", html)
        self.assertIn("<li>生成时间", html)
        self.assertIn("<table>", html)
        self.assertIn("<code>inputs.results</code>", html)
        self.assertIn("<pre><code>", html)
        self.assertIn("<blockquote>", html)
        self.assertIn("<strong>PASS → ADOPT</strong>", html)

    def test_raw_html_and_dangerous_links_are_not_executable(self) -> None:
        html = mdlite.render(REPORT_MD)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn('href="https://example.com"', html)
        # 非 http(s) 协议不变成链接，原样当文字留在正文里
        self.assertNotIn('href="javascript:', html)
        self.assertIn("[坏链接](javascript:alert(1))", html)

    def test_plain_text_preview_skips_markup(self) -> None:
        preview = mdlite.plain_text("# 标题\n\n| a | b |\n|---|---|\n正文第一句。\n")
        self.assertIn("正文第一句", preview)
        self.assertNotIn("#", preview)


class ReportTests(unittest.TestCase):
    def test_report_files_and_whitelist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_reports_tree(root)
            workspace = facts.Workspace.open(root)
            rows = workspace.report_files()
            kinds = {row["kind"] for row in rows}
            self.assertEqual({"report", "prof", "card", "theory", "rca", "result"}, kinds)
            self.assertEqual(7, len(rows))
            text = workspace.read_report("cycles/round_2/analysis_report.md")
            self.assertIn("第 2 轮复盘报告", text)
            # 实验自己的理论分析与根因分析也在白名单里（web 要能单独打开）
            self.assertIn("少一次全量拷贝", workspace.read_report("exp9_20261209_topology/ANALYSIS.md"))
            self.assertIn("RCA-1", workspace.read_report("exp9_20261209_topology/RCA.md"))
            # 只认扫出来的那几种模式：别的路径一律不读
            for bad in ("contract.yaml", "../outside.md", "cycles/round_2/analysis_report.txt"):
                with self.assertRaises(facts.FactsError):
                    workspace.read_report(bad)

    def test_report_rows_mark_the_ledger_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_reports_tree(root)
            workspace = facts.Workspace.open(root)
            rows_raw = workspace.report_files()
            for row in rows_raw:
                if row["kind"] in ("report", "prof"):
                    row["heading"] = view.first_heading(workspace.read_report(row["id"]))
            ledger = str(root / "cycles" / "round_2" / "analysis_report.md")
            baseline = str(root / "exp9_20261209_topology" / "RESULT.md")
            rows = view.report_rows(
                rows_raw, ledger_report=ledger, baseline_result=baseline, now=time.time()
            )
            current = [row for row in rows if row["current"]]
            self.assertEqual(1, len(current))
            self.assertEqual("cycles/round_2/analysis_report.md", current[0]["id"])
            self.assertEqual("第 2 轮复盘报告", current[0]["title"])  # 标题取文件里的一级标题
            self.assertEqual(1, len([row for row in rows if row["baseline"]]))
            self.assertEqual("prof", next(row for row in rows if row["kind"] == "prof")["kind"])
            first_round = next(row for row in rows if row["kind"] == "report" and row["round"] == 1)
            self.assertEqual("第 1 轮分析报告", first_round["title"])
            card = next(row for row in rows if row["kind"] == "card")
            self.assertIn("graph kernel", card["title"])


class SnapshotTests(unittest.TestCase):
    """静态快照：一个 web 目录 + index.html，链接全是相对文件（可以 file:// 直接打开）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.workdir = Path(cls._tmp.name)
        runs_root, mailbox_root = workspace_roots(cls.workdir)
        runs_root.mkdir(parents=True, exist_ok=True)
        mailbox_root.mkdir(parents=True, exist_ok=True)
        engine = FlowEngine(runs_root=runs_root)
        state, outbound = engine.create_and_start(workdir=str(cls.workdir), run_id=RUN_ID + "-snap")
        cls.run_id = state["run_id"]
        FileMailbox(mailbox_root).send(outbound[0])
        build_experience_tree(cls.workdir)
        build_reports_tree(cls.workdir)
        state_path = runs_root / cls.run_id / "state.json"
        stored = json.loads(state_path.read_text(encoding="utf-8"))
        stored["experiments"] = {
            "exp0": {
                "exp_id": "exp0", "round": 0, "kind": "cards", "title": "静态内核",
                "status": "succeeded", "step": "done", "decision": "ADOPT", "verdict": "PASS",
                "final_record": _record([(1, 0.05, 900.0, 15.0)]),
                "card": {"title": "静态内核 / 超级内核", "rationale": "设备侧内核融合层从未动过"},
                "exp_dir": str(cls.workdir / "exp0_dir"),
            }
        }
        (cls.workdir / "exp0_dir").mkdir(exist_ok=True)
        state_path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
        cls.workspace = facts.Workspace.open(cls.workdir)
        cls.out = cls.workdir / "web"
        cls.result = snapshot.write_snapshot(cls.workspace, cls.run_id, cls.out)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_index_and_css_exist(self) -> None:
        index = self.out / "index.html"
        self.assertTrue(index.exists())
        self.assertTrue((self.out / "style.css").exists())
        html = index.read_text(encoding="utf-8")
        self.assertIn('href="style.css"', html)
        self.assertIn("调优驾驶舱", html)

    def test_links_are_relative_only(self) -> None:
        """快照里不许留任何要靠端口的链接（`/r/...`、`/api/...`、`/static/...`）。"""
        bad: list[str] = []
        for path in self.out.glob("*.html"):
            text = path.read_text(encoding="utf-8")
            for token in ('href="/r/', 'src="/static/', "/api/run/"):
                if token in text:
                    bad.append(f"{path.name}: {token}")
        self.assertEqual([], bad)
        html = (self.out / "index.html").read_text(encoding="utf-8")
        for token in ('href="contract.html"', 'href="experiments.html"', 'href="reports.html"'):
            self.assertIn(token, html)

    def test_no_sse_script_and_marked_as_snapshot(self) -> None:
        html = (self.out / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("<script src=", html)
        self.assertNotIn('id="live"', html)
        self.assertIn("快照", html)

    def test_per_exp_and_per_doc_pages(self) -> None:
        self.assertTrue(list(self.out.glob("experiments--*.html")))
        docs = list(self.out.glob("reports--*.html"))
        self.assertTrue(docs)
        exp_page = (self.out / "experiments--exp0.html").read_text(encoding="utf-8")
        self.assertIn("详情 · exp0", exp_page)
        doc_page = next(path for path in docs if "analysis_report" in path.name)
        self.assertIn("复盘报告", doc_page.read_text(encoding="utf-8"))

    def test_raw_files_written(self) -> None:
        raw = self.out / "raw"
        self.assertTrue((raw / "state.json").exists())
        self.assertTrue(list(raw.glob("report--*.txt")))
        self.assertTrue(list(raw.glob("experience--*.md")))
        self.assertIn("结论：", next(raw.glob("experience--*.md")).read_text(encoding="utf-8"))
        self.assertGreater(self.result["pages"], 12)

    def test_snapshot_key_tracks_stage_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root, mailbox_root = workspace_roots(Path(tmp))
            runs_root.mkdir(parents=True, exist_ok=True)
            mailbox_root.mkdir(parents=True, exist_ok=True)
            state, _outbound = FlowEngine(runs_root=runs_root).create_and_start(
                workdir=tmp, run_id=RUN_ID + "-key"
            )
            workspace = facts.Workspace.open(tmp)
            first = snapshot.snapshot_key(workspace, state["run_id"])
            path = runs_root / state["run_id"] / "state.json"
            stored = json.loads(path.read_text(encoding="utf-8"))
            stored["stage"] = "SE_REVIEW"
            path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
            self.assertNotEqual(first, snapshot.snapshot_key(workspace, state["run_id"]))

    def test_watch_writes_one_round(self) -> None:
        out = self.workdir / "web-watch"
        result = snapshot.watch_and_write(self.workspace, self.run_id, out, interval=1.0, rounds=1)
        self.assertEqual(1, result["rounds"])
        self.assertTrue((out / "index.html").exists())


class ReadOnlyTests(unittest.TestCase):
    FORBIDDEN_NAMES = {"atomic_write", "FlowEngine", "FileMailbox", "MessageBus", "handler_worker"}
    FORBIDDEN_TARGETS = {
        "os.replace",
        "os.remove",
        "os.unlink",
        "os.rename",
        "os.makedirs",
        "shutil.rmtree",
        "shutil.copy",
        "shutil.move",
        "Path.write_text",
        "Path.write_bytes",
        "Path.mkdir",
        "Path.unlink",
        "Path.rename",
    }

    @staticmethod
    def _chain_name(node: ast.AST) -> str:
        """把 `a.b.c(...)` 还原成 `a.b.c`，这样 `"x".replace(...)` 不会被当成 `os.replace`。"""
        parts: list[str] = []
        current: ast.AST = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
        return ".".join(reversed(parts))

    def test_ui_package_has_no_write_paths(self) -> None:
        problems: list[str] = []
        # `control.py` 是唯一允许发消息的地方；`snapshot.py` 是唯一允许写文件的地方
        # （只往快照输出目录写，绝不碰 .rsi/）——这两处单独看，其余模块必须干净。
        for path in sorted(UI_DIR.glob("*.py")):
            if path.name in ("control.py", "snapshot.py"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id in self.FORBIDDEN_NAMES:
                    problems.append(f"{path.name}: 引用了 {node.id}")
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name in self.FORBIDDEN_NAMES:
                            problems.append(f"{path.name}: 从 {node.module} 导入 {alias.name}")
                if isinstance(node, ast.Call):
                    target = self._chain_name(node.func)
                    if target in self.FORBIDDEN_TARGETS:
                        problems.append(f"{path.name}: 调用了 {target}()")
                    if target in ("open", "Path.open", "path.open") and len(node.args) >= 2:
                        mode = node.args[1]
                        if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and any(
                            flag in mode.value for flag in ("w", "a", "x", "+")
                        ):
                            problems.append(f"{path.name}: 以写模式 open()")
        self.assertEqual([], problems)

    def test_ui_has_no_control_endpoint_in_phase_one(self) -> None:
        source = (UI_DIR / "server.py").read_text(encoding="utf-8")
        # 发消息的入口只在 control.py 里出现；server 只负责路由
        self.assertNotIn("MessageBus(", source)
        self.assertNotIn("HandlerResult", source)
        self.assertIn("forbidden", source)
        control_source = (UI_DIR / "control.py").read_text(encoding="utf-8")
        self.assertIn("MessageBus(", control_source)
        self.assertIn("ALLOWED", control_source)
        self.assertNotIn("atomic_write", control_source)  # 它只投消息，不写文件
        # 快照会写文件，但只能写输出目录：里面不许出现 .rsi 或账本/邮箱路径
        snapshot_source = (UI_DIR / "snapshot.py").read_text(encoding="utf-8")
        self.assertIn("write_snapshot", snapshot_source)
        for forbidden in (".rsi", "mailbox_root", "read_cursor", "inbox.jsonl"):
            self.assertNotIn(forbidden, snapshot_source)


# ----------------------------------------------------------------------
# HTTP 端到端
# ----------------------------------------------------------------------


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.workdir = Path(cls._tmp.name)
        runs_root, mailbox_root = workspace_roots(cls.workdir)
        runs_root.mkdir(parents=True, exist_ok=True)
        mailbox_root.mkdir(parents=True, exist_ok=True)
        engine = FlowEngine(runs_root=runs_root)
        state, outbound = engine.create_and_start(workdir=str(cls.workdir), run_id=RUN_ID)
        cls.run_id = state["run_id"]
        # 直接把首条任务投进邮箱（不走 MessageBus：测试里不该触发任何 handler 子进程）
        FileMailbox(mailbox_root).send(outbound[0])
        cls.workspace = facts.Workspace.open(cls.workdir)
        cls.httpd = server.UiServer(("127.0.0.1", 0), cls.workspace)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._tmp.cleanup()

    # ---------------------------------------------------------------- 工具

    def get(self, path: str, *, expect: int = 200) -> tuple[int, str]:
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                body = response.read().decode("utf-8")
                self.assertEqual(expect, response.status, f"{path}")
                return response.status, body
        except urllib.error.HTTPError as error:
            self.assertEqual(expect, error.code, f"{path}")
            return error.code, error.read().decode("utf-8")

    def snapshot(self) -> dict[str, tuple[int, str]]:
        base = self.workdir / ".rsi"
        marks: dict[str, tuple[int, str]] = {}
        for path in sorted(base.rglob("*")):
            if path.is_file():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                marks[str(path.relative_to(base))] = (path.stat().st_size, digest)
        return marks

    # ---------------------------------------------------------------- 用例

    def test_every_page_renders(self) -> None:
        paths = [
            "/",
            "/steps",
            "/about",
            f"/r/{self.run_id}/",
            f"/r/{self.run_id}/chain",
            f"/r/{self.run_id}/state",
            f"/r/{self.run_id}/waits",
            f"/r/{self.run_id}/experiments",
            f"/r/{self.run_id}/experience",
            f"/r/{self.run_id}/incidents",
            f"/r/{self.run_id}/bus",
            f"/r/{self.run_id}/frag/summary",
            f"/r/{self.run_id}/frag/waits",
            f"/r/{self.run_id}/frag/chain",
            f"/r/{self.run_id}/frag/experience",
            f"/static/style.css",
            f"/static/app.js",
        ]
        for path in paths:
            status, body = self.get(path)
            self.assertTrue(body.strip(), f"{path} 返回空内容")

    def test_overview_shows_the_waiting_task(self) -> None:
        """首页只放结论与趋势；"在等谁"搬到等待簿页（用户明确不要在首页）。"""
        _status, body = self.get(f"/r/{self.run_id}/")
        self.assertNotIn("在等谁", body)
        _status, waits = self.get(f"/r/{self.run_id}/waits")
        self.assertIn("等待簿", waits)
        self.assertIn("se.align_contract", waits)
        self.assertIn("pending", waits)
        self.assertIn("阻塞", waits)

    def test_served_pages_link_the_static_css(self) -> None:
        """服务模式下样式表必须走 /static/（写成相对路径会 404，整页没样式）。"""
        _status, body = self.get(f"/r/{self.run_id}/")
        self.assertIn('href="/static/style.css"', body)
        self.assertNotIn('href="style.css"', body)
        status, _css = self.get("/static/style.css")
        self.assertEqual(200, status)

    def test_json_endpoints(self) -> None:
        for path in (
            "summary.json",
            "waits.json",
            "chain.json",
            "incidents.json",
            "experiments.json",
            "experiences.json",
            "bus.json",
        ):
            _status, body = self.get(f"/api/run/{self.run_id}/{path}")
            data = json.loads(body)
            self.assertTrue(data["ok"], path)
            self.assertIn("data", data, path)
        _status, body = self.get("/api/steps.json")
        self.assertEqual(len(steps.REGISTRY), len(json.loads(body)["data"]["steps"]))
        _status, body = self.get(f"/api/graph.json?kind=experiment")
        payload = json.loads(body)["data"]
        self.assertEqual(13, len(payload["nodes"]))
        self.assertTrue(payload["edges"])

    def test_missing_run_is_404_and_traversal_is_400(self) -> None:
        self.get("/r/nope/", expect=404)
        self.get(f"/api/run/{self.run_id}/dir?key=../../etc/passwd", expect=400)
        self.get(f"/api/run/{self.run_id}/dir?key=exp0:root", expect=400)
        self.get(f"/api/run/{self.run_id}/message/mainAgent/%2e%2e", expect=400)

    def test_raw_state_download_matches_disk(self) -> None:
        _status, body = self.get(f"/api/run/{self.run_id}/raw/state")
        on_disk = (self.workdir / ".rsi" / "flow_runs" / self.run_id / "state.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(on_disk), json.loads(body))

    def test_post_command_is_forbidden_in_phase_one(self) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/command",
            data=json.dumps({"run_id": self.run_id, "message_type": "run.stop"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        refused = False
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                refused = False
                self.assertEqual(403, response.status)
        except urllib.error.HTTPError as error:
            refused = error.code == 403
            payload = json.loads(error.read().decode("utf-8"))
            self.assertEqual("forbidden", payload["error"]["code"])
        self.assertTrue(refused, "一期不该接受命令")

    def test_browsing_does_not_touch_the_workspace(self) -> None:
        before = self.snapshot()
        for path in (
            f"/r/{self.run_id}/",
            f"/r/{self.run_id}/chain",
            f"/r/{self.run_id}/state",
            f"/r/{self.run_id}/waits",
            f"/r/{self.run_id}/bus",
            f"/api/run/{self.run_id}/summary.json",
            f"/api/run/{self.run_id}/raw/state",
        ):
            self.get(path)
        after = self.snapshot()
        self.assertEqual(before, after, "观察台浏览前后 .rsi/ 下的文件必须一模一样")

    def test_topics_changed_marks_state_and_mailbox_separately(self) -> None:
        before = {
            "C:/a/.rsi/flow_runs/r1/state.json": (1, 10),
            "C:/a/.rsi/mailbox/mainAgent/inbox.jsonl": (1, 20),
        }
        after = {
            "C:/a/.rsi/flow_runs/r1/state.json": (1, 11),
            "C:/a/.rsi/mailbox/mainAgent/inbox.jsonl": (1, 20),
        }
        # 账本变了：人评窗口的状态与期限也在这份账本里，所以经验块一起重画
        self.assertEqual(
            ["summary", "waits", "experiments", "incidents", "experience"],
            server._topics_changed(before, after),
        )
        after2 = {
            "C:/a/.rsi/flow_runs/r1/state.json": (1, 10),
            "C:/a/.rsi/mailbox/mainAgent/inbox.jsonl": (1, 21),
        }
        self.assertEqual(["chain", "bus", "summary"], server._topics_changed(before, after2))
        after3 = dict(before)
        after3["C:/a/experiences/execution/expdoc-1.md"] = (1, 99)
        self.assertEqual(["experience"], server._topics_changed(before, after3))
        after4 = dict(before)
        after4["C:/a/.rsi/mailbox/mainAgent/read_cursor.json"] = (1, 33)
        self.assertEqual(["bus"], server._topics_changed(before, after4))
        self.assertEqual([], server._topics_changed(before, before))


if __name__ == "__main__":
    unittest.main()
