"""A run's state lives in its workspace, not next to the code.

`python -m rsi.flow start --workdir <ws>` puts the run ledger, the mailbox and everything the
driver keeps under `<ws>/.rsi/`. `handlers.json` stays in the repository and must not pin a state
root, and the message commands refuse to guess a mailbox root.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from rsi.flow import handler as flow_handler
from rsi.flow.engine import scan_workspace, workspace_roots
from rsi.handler_worker import _default_runs_root
from rsi.message_cli import readmsg_main

REPO_ROOT = Path(__file__).resolve().parents[1]


class WorkspaceRootTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="rsi-ws-"))
        self.workspace = self.base / "ws"
        self.workspace.mkdir()
        self._environ = dict(os.environ)
        for name in ("RSI_FLOW_RUNS_ROOT", "RSI_MAILBOX_ROOT", "RSI_HANDLERS_FILE"):
            os.environ.pop(name, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._environ)

    def _start(self, *extra: str) -> dict:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = flow_handler.main(["start", "--workdir", str(self.workspace), *extra])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_roots_are_derived_from_the_workspace(self):
        runs_root, mailbox_root = workspace_roots(self.workspace)
        self.assertEqual(runs_root, self.workspace.resolve() / ".rsi" / "flow_runs")
        self.assertEqual(mailbox_root, self.workspace.resolve() / ".rsi" / "mailbox")

    def test_start_keeps_everything_in_the_workspace(self):
        result = self._start("--run-id", "run-ws")

        self.assertEqual(result["stage"], "ALIGN_CONTRACT")
        self.assertEqual(result["workdir"], str(self.workspace.resolve()))
        self.assertEqual(result["workspace_mode"], "new")
        self.assertEqual(result["runs_root"], str(self.workspace.resolve() / ".rsi" / "flow_runs"))
        self.assertEqual(result["mailbox_root"], str(self.workspace.resolve() / ".rsi" / "mailbox"))

        state_path = self.workspace / ".rsi" / "flow_runs" / "run-ws" / "state.json"
        self.assertTrue(state_path.is_file())
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["stage"], "ALIGN_CONTRACT")
        self.assertEqual(state["workspace_scan"]["existing_files"], [])

        # The first task goes to the coordinator, who pulls up the optimizer; nobody is asked
        # for a directory.
        inbox = self.workspace / ".rsi" / "mailbox" / "mainAgent" / "inbox.jsonl"
        self.assertTrue(inbox.is_file())
        sent = [json.loads(line) for line in inbox.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual([item["message_type"] for item in sent], ["subagent.task"])
        self.assertEqual(sent[0]["payload"]["operation"], "align_contract")
        self.assertEqual(sent[0]["payload"]["inputs"]["workspace_mode"], "new")
        self.assertNotIn("workspace.select", inbox.read_text(encoding="utf-8"))

        # Nothing was written next to the code.
        self.assertFalse((REPO_ROOT / ".rsi").exists())

    def test_start_exports_the_roots_for_handler_workers(self):
        self._start("--run-id", "run-env")
        self.assertEqual(
            Path(os.environ["RSI_FLOW_RUNS_ROOT"]), self.workspace.resolve() / ".rsi" / "flow_runs"
        )
        self.assertEqual(Path(os.environ["RSI_MAILBOX_ROOT"]), self.workspace.resolve() / ".rsi" / "mailbox")

    def test_start_refuses_a_workspace_that_does_not_exist(self):
        with self.assertRaises(SystemExit) as caught:
            flow_handler.main(["start", "--workdir", str(self.base / "missing")])
        self.assertEqual(caught.exception.code, 2)

    def test_start_and_status_require_a_workspace(self):
        for argv in (["start"], ["status", "--run-id", "x"], ["drive"], ["incidents", "--run-id", "x"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as caught:
                flow_handler.main(argv)
            self.assertEqual(caught.exception.code, 2)

    def test_status_reads_the_state_of_that_workspace(self):
        self._start("--run-id", "run-status")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = flow_handler.main(["status", "--workdir", str(self.workspace), "--run-id", "run-status"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["run_id"], "run-status")


class ScanWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(tempfile.mkdtemp(prefix="rsi-scan-"))

    def test_empty_directory_is_new(self):
        scan = scan_workspace(self.workspace)
        self.assertEqual(scan["existing_files"], [])
        self.assertIsNone(scan["existing_contract"])
        self.assertNotIn("contract_error", scan)

    def test_existing_contract_is_read(self):
        (self.workspace / "contract.yaml").write_text("project:\n  name: demo\n", encoding="utf-8")
        (self.workspace / "cycles").mkdir()
        scan = scan_workspace(self.workspace)
        self.assertEqual(scan["existing_files"], ["contract.yaml", "cycles"])
        self.assertEqual(scan["existing_contract"]["project"]["name"], "demo")

    def test_own_state_directory_is_not_project_content(self):
        (self.workspace / ".rsi" / "mailbox").mkdir(parents=True)
        scan = scan_workspace(self.workspace)
        self.assertEqual(scan["existing_files"], [])

    def test_unreadable_contract_is_reported_not_guessed(self):
        (self.workspace / "contract.yaml").write_text("project:\n  name: [unclosed\n", encoding="utf-8")
        scan = scan_workspace(self.workspace)
        self.assertIsNone(scan["existing_contract"])
        self.assertIn("contract_error", scan)

    def test_missing_directory_is_an_error(self):
        with self.assertRaises(ValueError):
            scan_workspace(self.workspace / "nope")


class RootResolutionTests(unittest.TestCase):
    def setUp(self):
        self._environ = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._environ)

    def test_handlers_json_does_not_pin_a_state_root(self):
        registry = json.loads((REPO_ROOT / "handlers.json").read_text(encoding="utf-8"))
        self.assertNotIn("runs_root", registry["handlers"]["workflow"]["settings"])

    def test_environment_decides_when_settings_are_silent(self):
        os.environ["RSI_FLOW_RUNS_ROOT"] = str(Path("/tmp/ws/.rsi/flow_runs"))
        resolved = flow_handler._runs_root(REPO_ROOT / "handlers.json", {})
        self.assertEqual(resolved, Path("/tmp/ws/.rsi/flow_runs").resolve())

    def test_settings_still_win_over_the_environment(self):
        os.environ["RSI_FLOW_RUNS_ROOT"] = str(Path("/tmp/ws/.rsi/flow_runs"))
        resolved = flow_handler._runs_root(REPO_ROOT / "handlers.json", {"runs_root": "runs"})
        self.assertEqual(resolved, (REPO_ROOT / "runs").resolve())

    def test_worker_falls_back_to_the_sibling_of_its_mailbox(self):
        derived = _default_runs_root(Path("/tmp/ws/.rsi/mailbox"))
        self.assertEqual(derived, Path("/tmp/ws/.rsi/flow_runs").resolve())


class MessageCommandRootTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="rsi-cli-"))
        self.mailbox = self.base / ".rsi" / "mailbox"
        self._environ = dict(os.environ)
        os.environ.pop("RSI_MAILBOX_ROOT", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._environ)

    def test_readmsg_refuses_to_guess_a_mailbox_root(self):
        with self.assertRaises(SystemExit) as caught:
            readmsg_main(["worker"])
        self.assertEqual(caught.exception.code, 2)
        self.assertFalse((REPO_ROOT / ".rsi").exists())

    def test_readmsg_uses_the_environment_root(self):
        os.environ["RSI_MAILBOX_ROOT"] = str(self.mailbox)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = readmsg_main(["worker"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), [])
        self.assertTrue(self.mailbox.is_dir())


if __name__ == "__main__":
    unittest.main()
