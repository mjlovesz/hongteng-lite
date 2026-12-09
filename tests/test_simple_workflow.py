import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from rsi.mailbox import FileMailbox
from rsi.messages import MessageEnvelope, MessageStatus

PROJECT = Path(__file__).resolve().parents[1]


class SimpleWorkflowTests(unittest.TestCase):
    def test_registered_simple_workflow_processes_alignment(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            mailbox_root = base / "mailbox"
            handlers = base / "handlers.json"
            handlers.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "handlers": {
                            "workflow": {
                                "entrypoint": "rsi.simple_workflow:handle",
                                "settings": {
                                    "state_root": str(base / "runs"),
                                    "knowledge_root": str(base / "knowledge"),
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            started = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "rsi.simple_workflow",
                    "--state-root",
                    str(base / "runs"),
                    "--knowledge-root",
                    str(base / "knowledge"),
                    "--mailbox",
                    str(mailbox_root),
                    "--handlers",
                    str(handlers),
                    "start",
                    "--run-id",
                    "simple-1",
                    "--contract",
                    str(PROJECT / "examples" / "simple_test" / "contract.yaml"),
                ],
                cwd=PROJECT,
                env={**os.environ, "PYTHONPATH": str(PROJECT / "src")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(started.returncode, 0, started.stderr)
            mailbox = FileMailbox(mailbox_root)
            alignment = mailbox.peek("mainAgent")[0]
            completion = MessageEnvelope.completion(
                alignment,
                actor="mainAgent",
                status=MessageStatus.SUCCEEDED,
                payload={"answers": {"confirmed": True, "contract_patch": {}}},
            )
            message_file = base / "completion.json"
            message_file.write_text(completion.to_json(), encoding="utf-8")
            sent = subprocess.run(
                [
                    sys.executable,
                    str(PROJECT / "sendmsg.py"),
                    "--file",
                    str(message_file),
                    "--root",
                    str(mailbox_root),
                    "--handlers",
                    str(handlers),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(sent.returncode, 0, sent.stderr)
            self.assertEqual(mailbox.unread_count("workflow"), 0)
            baseline = mailbox.history("mainAgent")[-1]
            self.assertEqual(baseline.message_type, "subagent.task")
            self.assertEqual(baseline.payload["operation"], "baseline")


if __name__ == "__main__":
    unittest.main()
