"""A module's worker is killed while it works — the process, not the handler.

Real processes this time, because what matters here is what one process sees of another: the lock
the killed worker held is gone with it, its mail is still in the mailbox, and the driver's patrol
starts a new worker that takes the mail from there.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rsi.flow import driver  # noqa: E402
from rsi.mailbox import FileMailbox, direct_message  # noqa: E402
from rsi.post_send import MessageBus, worker_is_active  # noqa: E402
from test_post_send import PATIENT_HANDLER  # noqa: E402

PROJECT = Path(__file__).resolve().parents[1]


class KilledWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        (self.base / "patient_handler.py").write_text(PATIENT_HANDLER, encoding="utf-8")
        self.mailbox = FileMailbox(self.base / "mailbox")
        self.handlers = self.base / "handlers.json"
        self.handlers.write_text(
            json.dumps(
                {
                    "version": 2,
                    "handlers": {
                        "eval": {"entrypoint": "patient_handler:handle", "timeout": 60, "max_attempts": 2, "mode": "detached"}
                    },
                }
            ),
            encoding="utf-8",
        )
        self.environment = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                filter(None, [str(PROJECT / "src"), str(self.base), os.environ.get("PYTHONPATH", "")])
            ),
        }

    def command(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            "rsi.handler_worker",
            "--config",
            str(self.handlers),
            "--mailbox-root",
            str(self.mailbox.root),
            "--recipient",
            "eval",
            "--max-message-bytes",
            "1048576",
        ]

    def wait_for(self, condition, what: str) -> None:
        deadline = time.monotonic() + 60
        while not condition():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.02)

    def test_the_patrol_starts_a_new_worker_that_finishes_the_mail_of_the_killed_one(self):
        self.mailbox.send(direct_message(to="eval", context="the measurement that was interrupted"))
        self.mailbox.send(direct_message(to="eval", context="the one behind it"))
        killed = subprocess.Popen(self.command(), env=self.environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        started = self.base / "started"
        self.wait_for(started.exists, "the worker never reached its handler")
        killed.kill()  # gone while it works: no handler result, no reply, no exit code
        killed.wait(timeout=30)
        started.unlink()
        self.assertEqual(self.mailbox.unread_count("eval"), 2)
        # The OS can take a moment to drop the lock of a process that was just terminated.
        self.wait_for(lambda: not worker_is_active(self.mailbox, "eval"), "its lock is still there")

        bus = MessageBus(self.mailbox, config_file=self.handlers, active_recipients=set())
        self.assertEqual(
            driver.restart_dead_workers(bus, self.mailbox, self.handlers, self.base / "runs", stale=0.0), ["eval"]
        )
        told = [item.payload for item in self.mailbox.history("mainAgent")]
        self.assertEqual([(item["action"], item["severity"], item["source"]) for item in told], [("worker_restarted", "retryable", "eval")])

        # The new worker takes the interrupted message up again (an attempt was left), then the one behind it.
        self.wait_for(started.exists, "the new worker never took the mail")
        (self.base / "release").write_text("yes", encoding="utf-8")
        idle = lambda: self.mailbox.unread_count("eval") == 0 and not worker_is_active(self.mailbox, "eval")
        self.wait_for(idle, "the new worker never finished the mailbox")
        for process in bus._detached:  # the ones the bus started: let them exit cleanly
            self.assertEqual(process.wait(timeout=60), 0)
        self.assertEqual(len(bus._detached), 1)
        self.assertFalse((self.mailbox.root / "incidents.jsonl").exists())  # nothing was recorded as a crash


if __name__ == "__main__":
    unittest.main()
