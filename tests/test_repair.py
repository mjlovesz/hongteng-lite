"""修复账本、修复分支与 `state.json` 修改接口（`rsi.flow.repair`）。

Covers the three things a stuck run needs recorded: the per-run journal (`repairs.jsonl`),
the per-run repair branch, and the guarded state interface. How the repair *decision* is made
(environment vs. hongteng) lives in the skill, not here — these tests only pin the mechanics:
append-only records, one branch per run, and a state write that is refused, recorded, or a no-op.
"""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from rsi.filelock import FileLock
from rsi.flow import repair
from rsi.flow.ui import facts, pages, server, view
from rsi.mailbox import FileMailbox
from rsi.post_send import worker_lock

RUN_ID = "rsi-demo-01"

STATE = {
    "run_id": RUN_ID,
    "status": "ACTIVE",
    "stage": "SE_REVIEW",
    "round": 2,
    "state_version": 7,
    "experiments": {"exp3": {"exp_id": "exp3", "step": "compare", "status": "running"}},
    "waits": {},
    "incident_acks": [],
}


def make_workspace(tmp: str) -> tuple[Path, Path, Path]:
    """搭一个最小工作区：一个 run 的 `state.json` + 空邮箱根。"""
    workdir = Path(tmp) / "ws"
    runs_root = workdir / ".rsi" / "flow_runs"
    mailbox_root = workdir / ".rsi" / "mailbox"
    run_dir = runs_root / RUN_ID
    run_dir.mkdir(parents=True)
    mailbox_root.mkdir(parents=True)
    (run_dir / "state.json").write_text(json.dumps(STATE, ensure_ascii=False), encoding="utf-8")
    return workdir, runs_root, mailbox_root


def run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr or result.stdout}")
    return result.stdout or ""


def make_repo(tmp: str) -> Path:
    """一个有初始提交的临时 git 仓库（不碰真仓库，也不依赖它的状态）。"""
    repo = Path(tmp) / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "init")
    return repo


class JournalTests(unittest.TestCase):
    def test_records_are_appended_with_stable_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _workdir, runs_root, _mailbox = make_workspace(tmp)
            first = repair.append_record(runs_root, RUN_ID, {"symptom": "卡在 compare", "blame": "hongteng"})
            second = repair.append_record(runs_root, RUN_ID, {"symptom": "worker 死了", "blame": "env"})
            self.assertEqual("R1", first["repair_id"])
            self.assertEqual("R2", second["repair_id"])
            self.assertEqual([RUN_ID, RUN_ID], [first["run_id"], second["run_id"]])
            self.assertTrue(first["at"])
            records = repair.read_journal(runs_root, RUN_ID)
            self.assertEqual(["R1", "R2"], [item["repair_id"] for item in records])

    def test_broken_line_is_skipped_not_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _workdir, runs_root, _mailbox = make_workspace(tmp)
            path = repair.journal_path(runs_root, RUN_ID)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                '{"repair_id": "R1", "symptom": "ok"}\nnot json\n{"repair_id": "R2"}\n',
                encoding="utf-8",
            )
            self.assertEqual(["R1", "R2"], [item["repair_id"] for item in repair.read_journal(runs_root, RUN_ID)])

    def test_missing_journal_is_an_empty_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _workdir, runs_root, _mailbox = make_workspace(tmp)
            self.assertEqual([], repair.read_journal(runs_root, "no-such-run"))

    def test_markdown_mentions_branch_and_commit(self) -> None:
        text = repair._render_markdown(
            [
                {
                    "repair_id": "R1",
                    "at": "2026-12-10T10:00:00Z",
                    "blame": "hongteng",
                    "level": "L2",
                    "status": "fixed",
                    "symptom": "compare 回执缺字段，实验永远卡在 compare",
                    "branch": "repair/rsi-demo-01",
                    "commit": "abc1234",
                }
            ],
            RUN_ID,
        )
        self.assertIn("repair/rsi-demo-01 @ abc1234", text)
        self.assertIn("代码", text)


class BranchTests(unittest.TestCase):
    def test_branch_name_is_sanitized(self) -> None:
        self.assertEqual("repair/rsi-demo-01", repair.branch_name("rsi-demo-01"))
        self.assertEqual("repair/a-b", repair.branch_name("a/b"))
        with self.assertRaises(repair.RepairError):
            repair.branch_name("///")

    def test_one_branch_per_run_is_created_once_and_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(tmp)
            first = repair.ensure_branch(repo, RUN_ID)
            self.assertTrue(first["created"])
            self.assertEqual("repair/rsi-demo-01", first["branch"])
            self.assertEqual("repair/rsi-demo-01", repair.current_branch(repo))
            # 切回主线再叫一次：同一个分支，不再新建
            run_git(repo, "switch", "-q", "master" if "master" in run_git(repo, "branch") else "main")
            second = repair.ensure_branch(repo, RUN_ID)
            self.assertFalse(second["created"])
            self.assertEqual(first["branch"], second["branch"])
            self.assertEqual(first["head"], second["head"])
            branches = [line.strip().lstrip("* ") for line in run_git(repo, "branch").splitlines()]
            self.assertEqual(1, len([item for item in branches if item.startswith("repair/")]))

    def test_complains_outside_a_git_work_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(repair.RepairError):
                repair.ensure_branch(Path(tmp), RUN_ID)


class StateInterfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workdir, self.runs_root, self.mailbox_root = make_workspace(self._tmp.name)

    def _state(self) -> dict:
        return json.loads((self.runs_root / RUN_ID / "state.json").read_text(encoding="utf-8"))

    def _change(self, *sets: tuple[str, str], **kwargs) -> dict:
        return repair.change_state(
            self.runs_root,
            self.mailbox_root,
            RUN_ID,
            list(sets),
            symptom=kwargs.pop("symptom", "compare 永远等不到回执"),
            blame=kwargs.pop("blame", "hongteng"),
            reason=kwargs.pop("reason", "phases 把回执类型配错了"),
            operator=kwargs.pop("operator", "mainAgent"),
            **kwargs,
        )

    def test_changes_a_nested_path_and_records_the_delta(self) -> None:
        result = self._change(("experiments.exp3.step", '"prof_single"'))
        self.assertEqual("prof_single", self._state()["experiments"]["exp3"]["step"])
        self.assertEqual([{"path": "experiments.exp3.step", "before": "compare", "after": "prof_single"}], result["changes"])
        records = repair.read_journal(self.runs_root, RUN_ID)
        self.assertEqual("L3", records[-1]["level"])
        self.assertEqual("hongteng", records[-1]["blame"])
        self.assertEqual(result["changes"], records[-1]["state_changes"])
        self.assertEqual("R1", records[-1]["repair_id"])

    def test_state_version_is_left_alone_by_default(self) -> None:
        self._change(("experiments.exp3.status", '"ready"'))
        self.assertEqual(7, self._state()["state_version"])

    def test_state_version_moves_only_when_asked(self) -> None:
        result = self._change(("experiments.exp3.status", '"ready"'), bump_state_version=True)
        self.assertEqual(8, self._state()["state_version"])
        self.assertTrue(any("stale" in item for item in result["warnings"]))

    def test_no_op_is_an_error_not_a_silent_write(self) -> None:
        with self.assertRaises(repair.RepairError):
            self._change(("experiments.exp3.step", '"compare"'))
        self.assertEqual(7, self._state()["state_version"])
        self.assertEqual([], repair.read_journal(self.runs_root, RUN_ID))

    def test_unknown_path_is_refused(self) -> None:
        with self.assertRaises(repair.RepairError) as caught:
            self._change(("experiments.exp9.step", '"done"'))
        self.assertIn("experiments.exp9", str(caught.exception))

    def test_bad_blame_is_refused(self) -> None:
        with self.assertRaises(repair.RepairError) as caught:
            self._change(("experiments.exp3.step", '"done"'), blame="nobody")
        self.assertIn("unknown blame", str(caught.exception))

    def test_refuses_while_workflow_is_mid_message(self) -> None:
        mailbox = FileMailbox(self.mailbox_root)
        held = FileLock(worker_lock(mailbox, repair.WORKFLOW_RECIPIENT))
        held.__enter__()
        try:
            with self.assertRaises(repair.RepairError) as caught:
                self._change(("experiments.exp3.step", '"done"'))
            self.assertIn("--force", str(caught.exception))
            # 显式闯过（--force）时照改，并把风险写进记录
            self._change(("experiments.exp3.step", '"done"'), force=True)
            self.assertEqual("done", self._state()["experiments"]["exp3"]["step"])
        finally:
            held.__exit__(None, None, None)

    def test_pending_waits_are_reported_as_a_warning(self) -> None:
        state = self._state()
        state["waits"] = {"task-9": {"id": "task-9", "owner": "run", "to": "SE", "message_type": "subagent.task", "state": "pending"}}
        (self.runs_root / RUN_ID / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        result = self._change(("stage", '"STOPPING"'))
        self.assertTrue(any("等待" in item for item in result["warnings"]))

    def test_extra_field_lands_but_missing_parent_does_not(self) -> None:
        self._change(("note", '"手工补一笔"'))
        self.assertEqual("手工补一笔", self._state()["note"])
        with self.assertRaises(repair.RepairError):
            self._change(("no_such_section.key", "1"))


class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workdir, self.runs_root, _mailbox = make_workspace(self._tmp.name)

    def _run(self, *args: str) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = repair.main(list(args))
        return code, buffer.getvalue()

    def test_add_then_list(self) -> None:
        code, out = self._run(
            "add", "--workdir", str(self.workdir), "--run-id", RUN_ID,
            "--symptom", "eval 回执一直不来", "--cause", "worker 被硬杀",
            "--action", "重拉 worker", "--verification", "重跑 through",
            "--level", "L1", "--stage", "BASELINE", "--incident-id", "inc-7",
            "--file", "src/rsi/flow/driver.py",
        )
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        record = payload["repair"]
        self.assertEqual("inc-7", record["where"]["incident_ids"][0])
        self.assertEqual("BASELINE", record["where"]["stage"])
        self.assertEqual(["src/rsi/flow/driver.py"], record["files"])

        code, out = self._run("list", "--workdir", str(self.workdir), "--run-id", RUN_ID)
        self.assertEqual(0, code)
        self.assertIn("eval 回执一直不来", out)

    def test_environment_problem_defaults_to_not_fixed(self) -> None:
        code, out = self._run(
            "add", "--workdir", str(self.workdir), "--run-id", RUN_ID,
            "--symptom", "NPU 卡被别的任务占了", "--blame", "env",
        )
        self.assertEqual(0, code)
        record = json.loads(out)["repair"]
        self.assertEqual("skipped", record["status"])
        self.assertEqual("env", record["blame"])
        self.assertEqual("L1", record["level"])  # 环境问题默认是运维级，不是代码级

    def test_code_problem_defaults_to_fixed_code_level(self) -> None:
        code, out = self._run(
            "add", "--workdir", str(self.workdir), "--run-id", RUN_ID, "--symptom", "回执类型配错"
        )
        self.assertEqual(0, code)
        record = json.loads(out)["repair"]
        self.assertEqual("fixed", record["status"])
        self.assertEqual("L2", record["level"])

    def test_state_with_bom_is_read_not_crashed(self) -> None:
        state_file = self.runs_root / RUN_ID / "state.json"
        state_file.write_text(json.dumps(STATE, ensure_ascii=False), encoding="utf-8-sig")
        code, out = self._run("state", "get", "--workdir", str(self.workdir), "--run-id", RUN_ID, "--path", "stage")
        self.assertEqual(0, code)
        self.assertEqual("SE_REVIEW", json.loads(out)["value"])

    def test_state_set_goes_through_the_journal(self) -> None:
        code, out = self._run(
            "state", "set", "--workdir", str(self.workdir), "--run-id", RUN_ID,
            "--set", "experiments.exp3.step=prof_single", "--set", "round=3",
            "--symptom", "compare 卡死，跳过去采 prof", "--blame", "hongteng",
            "--reason", "回执类型配置错误",
        )
        self.assertEqual(0, code)
        self.assertEqual(2, len(json.loads(out)["changes"]))
        state = json.loads((self.runs_root / RUN_ID / "state.json").read_text(encoding="utf-8"))
        self.assertEqual("prof_single", state["experiments"]["exp3"]["step"])
        self.assertEqual(3, state["round"])
        code, out = self._run("list", "--workdir", str(self.workdir), "--run-id", RUN_ID, "--format", "json")
        self.assertEqual("L3", json.loads(out)["repairs"][-1]["level"])

    def test_state_get_reports_only_the_requested_path(self) -> None:
        code, out = self._run(
            "state", "get", "--workdir", str(self.workdir), "--run-id", RUN_ID, "--path", "experiments.exp3.step"
        )
        self.assertEqual(0, code)
        self.assertEqual("compare", json.loads(out)["value"])

    def test_begin_points_at_this_run_branch(self) -> None:
        repo = make_repo(self._tmp.name)
        code, out = self._run(
            "begin", "--workdir", str(self.workdir), "--run-id", RUN_ID, "--repo", str(repo)
        )
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertEqual("repair/rsi-demo-01", payload["branch"])
        self.assertTrue(payload["journal"].endswith("repairs.jsonl"))

    def test_missing_workdir_is_reported_not_crashed(self) -> None:
        code, out = self._run("list", "--workdir", str(Path(self._tmp.name) / "nope"), "--run-id", RUN_ID)
        self.assertEqual(2, code)
        self.assertFalse(json.loads(out)["ok"])


class RepairViewTests(unittest.TestCase):
    def test_rows_copy_fields_and_newest_first(self) -> None:
        rows = view.repair_rows(
            [
                {"repair_id": "R1", "symptom": "旧", "branch": "repair/x", "commit": "111"},
                {"repair_id": "R2", "symptom": "新", "where": {"stage": "SE_REVIEW", "exp_id": "exp3"}},
            ]
        )
        self.assertEqual(["R2", "R1"], [row["repair_id"] for row in rows])
        self.assertEqual("SE_REVIEW / exp3", rows[0]["where_text"])
        self.assertEqual("repair/x @ 111", rows[1]["branch_text"])

    def test_summary_counts_by_blame_and_level(self) -> None:
        summary = view.repair_summary(
            view.repair_rows(
                [
                    {"repair_id": "R1", "blame": "hongteng", "level": "L2", "status": "fixed", "branch": "repair/x"},
                    {"repair_id": "R2", "blame": "env", "level": "L1", "status": "skipped"},
                    {"repair_id": "R3", "blame": "hongteng", "level": "L3", "status": "open", "branch": "repair/x"},
                ]
            )
        )
        self.assertEqual(3, summary["total"])
        self.assertEqual(1, summary["by_code"])
        self.assertEqual(1, summary["by_env"])
        self.assertEqual(1, summary["by_state"])
        self.assertEqual(1, summary["unfinished"])
        self.assertEqual(["repair/x"], summary["branches"])


class FactsReadTests(unittest.TestCase):
    """观察台的事实层只多读一份 `repairs.jsonl`：读得到就显示，没有就是空表。"""

    def test_workspace_reads_the_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _runs_root, _mailbox = make_workspace(tmp)
            self.assertEqual([], facts.Workspace.open(workdir).read_repairs(RUN_ID))
            run_dir = workdir / ".rsi" / "flow_runs" / RUN_ID
            lines = [
                json.dumps({"repair_id": "R1", "symptom": "卡住"}, ensure_ascii=False),
                json.dumps({"repair_id": "R2", "symptom": "再一处"}, ensure_ascii=False),
            ]
            (run_dir / "repairs.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            records = facts.Workspace.open(workdir).read_repairs(RUN_ID)
            self.assertEqual(["R1", "R2"], [item["repair_id"] for item in records])

    def test_context_exposes_repairs_to_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir, _runs_root, _mailbox = make_workspace(tmp)
            (workdir / ".rsi" / "flow_runs" / RUN_ID / "repairs.jsonl").write_text(
                json.dumps({"repair_id": "R1", "symptom": "卡住"}) + "\n", encoding="utf-8"
            )
            ctx = server.Context(workspace=facts.Workspace.open(workdir), run_id=RUN_ID)
            self.assertEqual(["R1"], [item["repair_id"] for item in ctx.repairs])


class IncidentsPageTests(unittest.TestCase):
    """事故页要能把「修了什么、在哪个分支」摆出来（数据源就是 `repairs.jsonl`）。"""

    def _ctx(self, repairs: list[dict]) -> SimpleNamespace:
        state = {"run_id": RUN_ID, "stage": "SE_REVIEW", "status": "ACTIVE", "round": 2, "state_version": 7,
                 "experiments": {}, "waits": {}, "incident_acks": []}
        return SimpleNamespace(
            state=state,
            run_id=RUN_ID,
            head=view.run_head(state),
            groups=view.incident_groups(state, []),
            streaks={},
            repairs=repairs,
            track=view.stage_track(state, [], view.wait_rows(state)),
            waiting=view.waiting_summary(state),
            unacked_incidents=0,
            state_size=view.state_size(state),
            workspace=SimpleNamespace(root=Path("C:/demo")),
            url=lambda key: f"/r/{RUN_ID}/{key}",
            runs=[],
            chain=lambda limit=300: [],
        )

    def test_page_shows_symptom_branch_and_commit(self) -> None:
        html = pages.incidents(
            self._ctx(
                [
                    {
                        "repair_id": "R1",
                        "at": "2026-12-10T10:00:00Z",
                        "blame": "hongteng",
                        "level": "L2",
                        "status": "fixed",
                        "symptom": "compare 回执缺 candidate，实验永远卡在 compare",
                        "cause": "phases 构造 compare.run 时漏传 candidate",
                        "action": "补字段并加断言",
                        "verification": "tests/test_flow_machine.py 全绿",
                        "branch": "repair/rsi-demo-01",
                        "commit": "abc1234",
                        "files": ["src/rsi/flow/phases.py"],
                    }
                ]
            )
        )
        self.assertIn("本 run 的修复记录", html)
        self.assertIn("compare 回执缺 candidate", html)
        self.assertIn("repair/rsi-demo-01 @ abc1234", html)
        self.assertIn("补字段并加断言", html)

    def test_page_says_so_when_nothing_is_recorded_and_when_env_is_not_fixed(self) -> None:
        empty = pages.incidents(self._ctx([]))
        self.assertIn("还没有修复记录", empty)
        env_only = pages.incidents(
            self._ctx([{"repair_id": "R1", "blame": "env", "level": "L1", "status": "skipped", "symptom": "卡被别人占了"}])
        )
        self.assertIn("判为环境问题不修 1 条", env_only)


if __name__ == "__main__":
    sys.exit(unittest.main())
