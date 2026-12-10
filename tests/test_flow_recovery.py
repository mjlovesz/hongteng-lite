"""A module dies in the middle of a run: the workflow must be told at once, fail only what depends
on it, and give the cards back.

The other flow tests hand replies to `FlowEngine.handle` themselves. This one drives a run the way
the msg core does: real mailboxes, the real worker loop (`handler_worker`), the real workflow
handler (`rsi.flow.handler:handle`), the real modules, the real driver patrol. Only no OS
processes: the test is the one that runs each worker, the way the bus and the driver start them.

Also here, because it is about real mail: eval handles its messages in parallel (one process per
message, as the repository's handlers.json says), so several experiments' final tests are being
measured at the same time without either waiting for a turn.
"""

import copy
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rsi import handler_worker  # noqa: E402
from rsi.flow import driver  # noqa: E402
from rsi.flow import eval as eval_module  # noqa: E402
from rsi.flow.engine import FlowEngine  # noqa: E402
from rsi.flow.eval import DEFAULT_EVAL_ENV, save_eval_env  # noqa: E402
from rsi.flow.resource import load_state  # noqa: E402
from rsi.incident import BYPASS, IncidentLog  # noqa: E402
from rsi.mailbox import FileMailbox  # noqa: E402
from rsi.messages import MessageEnvelope, MessageStatus  # noqa: E402
from rsi.post_send import MessageBus  # noqa: E402
from test_flow_machine import CONTRACT, ENDPOINT, card  # noqa: E402

# The limits of the repository's handlers.json: eval gets one attempt, the others five.
MODULES = {
    "resource": ("rsi.flow.resource:handle", 60.0, 5),
    "compare": ("rsi.flow.compare:handle", 60.0, 5),
    "experience": ("rsi.flow.experience:handle", 60.0, 5),
    "eval": ("rsi.flow.eval:handle", 3600.0, 1),
}
ACTIVE = "RSI_ACTIVE_RECIPIENTS"
# One round is the whole budget, so a review without further cards ends the run.
ONE_ROUND = {**CONTRACT, "execution": {**CONTRACT["execution"], "max_cycles": 1}}


def dying_on(message_type: str, real: Any) -> Any:
    """eval's handler, except that the worker dies whenever it is asked for `message_type`."""

    def handle(message: MessageEnvelope, context: Any) -> Any:
        if message.message_type == message_type:
            raise RuntimeError(f"the worker died 20 s into the {message_type}")
        return real(message, context)

    return handle


def start_in_process_workers(base: Path) -> Any:
    """Make the bus never start a worker as a process, for the workspace under `base`.

    It asks the environment for the mailboxes whose worker is already active, and this test is the
    workers: `settle` starts one for every mailbox that got mail (a parallel mailbox gets one per
    message, all of them run here). If a process were ever started anyway, that must not quietly
    become a slow test.
    """
    root = (base / ".rsi" / "mailbox").resolve()
    active = json.dumps(sorted(f"{root}::{name}" for name in ("workflow", *MODULES)))
    started = [
        mock.patch.dict(os.environ, {ACTIVE: active}),
        # A parallel mailbox is started by every send, whatever is running: the worker itself is
        # run in-process here, so there is nothing to start.
        mock.patch.object(MessageBus, "_start_process", lambda *args, **kwargs: None),
    ]
    for name in ("run", "Popen"):
        started.append(
            mock.patch(f"rsi.post_send.subprocess.{name}", side_effect=AssertionError("run the workers in-process"))
        )
    for patching in started:  # `patch.dict.start()` returns the environment, so keep the patchers
        patching.start()

    def stop() -> None:
        for patching in reversed(started):
            patching.stop()

    return stop


class MailedRun:
    """One run, everything reaching it through the mailboxes."""

    def __init__(self, base: Path, *, resume: bool = False) -> None:
        self.base = base
        self.workdir = base / "workdir"
        self.mailbox = FileMailbox(base / ".rsi" / "mailbox")
        self.runs_root = base / ".rsi" / "flow_runs"
        self.config = base / "handlers.json"
        handlers: dict[str, dict[str, Any]] = {
            "workflow": {
                "entrypoint": "rsi.flow.handler:handle",
                "settings": {"runs_root": str(self.runs_root), "eval_dry_run": True},
                "timeout": 300,
                "max_attempts": 5,
                "mode": "sync",
            }
        }
        for name, (entrypoint, timeout, attempts) in MODULES.items():
            handlers[name] = {"entrypoint": entrypoint, "settings": {}, "timeout": timeout, "max_attempts": attempts}
        handlers["eval"]["timeout"] = MODULES["eval"][1]
        # The repository's own handlers.json: eval handles its messages in parallel, one per process.
        handlers["eval"]["parallel"] = True
        self.config.write_text(json.dumps({"version": 2, "handlers": handlers}), encoding="utf-8")
        # What each mailbox already holds. A worker is started for a mailbox only when more arrives.
        self._seen: dict[str, int] = {name: 0 for name in ("workflow", *MODULES)}
        if resume:  # a workspace that was walked to somewhere: pick up where it left off
            self._seen = {name: self.mailbox.unread_count(name) for name in self._seen}
            return
        self.workdir.mkdir(parents=True)
        # eval refuses to work without a saved environment (dry run never executes the commands).
        eval_env = copy.deepcopy(DEFAULT_EVAL_ENV)
        eval_env["datasets"]["perf_dataset"] = "synthetic"
        eval_env["tools"].update(
            prof_start_cmd="svc-prof start --steps {prof_steps} --out {prof_dir}",
            prof_parse_cmd="msprof --import {prof_dir} --output {parse_dir}",
        )
        save_eval_env(eval_env, self.workdir)
        state, outbound = FlowEngine(runs_root=self.runs_root).create_and_start(run_id="run-1", workdir=str(self.workdir))
        assert state["stage"] == "ALIGN_CONTRACT", state["stage"]
        for message in outbound:
            self.deliver(message)

    # -- the parts the msg core and the driver play --

    def deliver(self, envelope: MessageEnvelope) -> None:
        """What any sender does: the message lands in the recipient's mailbox."""
        self.mailbox.send(envelope)

    def worker(self, recipient: str) -> None:
        """One worker over one mailbox; it drains everything that is waiting there."""
        seen, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(seen), redirect_stderr(errors):
            code = handler_worker.main(
                [
                    "--config", str(self.config),
                    "--mailbox-root", str(self.mailbox.root),
                    "--recipient", recipient,
                    "--max-message-bytes", "1048576",
                ]
            )
        assert code == 0, f"{recipient}'s worker exited with {code}: {errors.getvalue()}"
        self._seen[recipient] = self.mailbox.unread_count(recipient)

    def settle(self) -> None:
        """Deliver the mail the way the msg core does, until it stops.

        A worker for a mailbox is started by a message being sent to it — not by a message that is
        merely sitting there because its worker died (that is the patrol's job, see `patrol`). The
        workflow's worker is started by the driver's knock whenever something of its own came in.
        """
        for _ in range(100):
            started = [
                name for name in (*MODULES, "workflow") if self.mailbox.unread_count(name) > self._seen.get(name, 0)
            ]
            if not started:
                return
            for name in started:
                self.worker(name)
        raise AssertionError("the mail never stopped")

    def patrol(self) -> None:
        """One round of the driver, then whatever it started.

        The driver clears the environment for itself and starts workers as processes: the
        workflow's with its knock, a module's when the one it had died. Here both are run
        in-process, in the order the driver started them.
        """
        started: list[str] = []

        def knocked(bus: MessageBus, registration: Any, recipient: str, active_key: str, receipt: Any) -> None:
            started.append(recipient)

        def restarted(bus: MessageBus, recipient: str, active_key: str) -> None:
            started.append(recipient)

        with (
            mock.patch.dict(os.environ, {ACTIVE: os.environ[ACTIVE]}),
            mock.patch.object(MessageBus, "_trigger", knocked),
            mock.patch.object(MessageBus, "_start_process", restarted),
        ):
            driver.drive(mailbox_root=self.mailbox.root, handlers_file=self.config, runs_root=self.runs_root, once=True)
        for name in dict.fromkeys(started):
            self.worker(name)
        self.settle()

    def limit_eval(self, timeout: float) -> None:
        """Change eval's limit from now on.

        The workflow takes a module's limit from `handlers.json` for each call it makes, so only
        the calls made after this count.
        """
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["handlers"]["eval"]["timeout"] = timeout
        self.config.write_text(json.dumps(config), encoding="utf-8")

    # -- what a subAgent or the human does --

    def wait(self, message: str, owner: str = "run") -> dict:
        found = [
            wait
            for wait in self.state["waits"].values()
            if wait["state"] == "pending" and wait["message"] == message and wait["owner"] == owner
        ]
        assert len(found) == 1, f"expected one pending {message}, got {[wait['id'] for wait in found]}"
        return found[0]

    def answer(self, message: str, output: dict, *, owner: str = "run", settle: bool = True) -> None:
        """The task `message` is answered; the mail it causes is delivered."""
        action = MessageEnvelope.from_dict(self.wait(message, owner)["sent"])
        self.deliver(
            MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED, payload={"output": output})
        )
        if settle:
            self.settle()

    def kill_worker_on(self, wait: dict) -> MessageEnvelope:
        """The worker that picked this call up was killed: its attempt is on record, nobody answered.

        The message is looked up by `call_id`: the worker that sent it rewrote its id on the way out.
        eval's mailbox is a parallel one, so what the killed worker leaves is its claim record and an
        attempt — and its claim lock (an OS lock) went with the process, which is exactly what the
        patrol looks for. The worker this send started is the one that died, so it starts no other.
        """
        request = MessageEnvelope.from_dict(wait["sent"])
        stuck = next(
            item for item in self.mailbox.peek(request.recipient) if item.payload.get("call_id") == request.payload["call_id"]
        )
        claim = self.mailbox.claim_next(request.recipient)
        assert claim is not None and claim.message.message_id == stuck.message_id, "the stuck call is not next in line"
        claim.release()
        self._seen[stuck.recipient] = self.mailbox.unread_count(stuck.recipient)
        return stuck

    # -- looking --

    @property
    def state(self) -> dict:
        return FlowEngine(runs_root=self.runs_root).get_state("run-1")

    def exp(self, exp_id: str) -> dict:
        return self.state["experiments"][exp_id]

    def incidents(self, action: str | None = None) -> list[dict]:
        return [item for item in self.state["incidents"] if action is None or item["action"] == action]

    def worker_records(self, action: str) -> list[dict]:
        path = self.mailbox.root / "incidents.jsonl"
        return [item for item in IncidentLog(path).read() if item["action"] == action] if path.exists() else []

    # -- walking the run to where the experiments are measured --

    def to_baseline(self) -> None:
        """The baseline's service is up; its concurrency has been probed and it waits for the final test."""
        self.answer("se.align_contract", {"contract": ONE_ROUND})
        self.answer("eval_init.init_eval_env", {"ready": True, "eval_env_file": str(self.workdir / "eval_env.yaml")})
        self.answer("exp.prepare_experiment", {"exp_id": "exp0", "exp_dir": str(self.workdir / "exp0")}, owner="exp0")

    def to_planning(self) -> None:
        self.to_baseline()
        self.answer("exp.baseline", {"exp_id": "exp0", "endpoint": ENDPOINT, "concurrencies": [1, 4]}, owner="exp0")
        self.answer(
            "exp.wrap_up",
            {"exp_id": "exp0", "result_md": str(self.workdir / "exp0" / "RESULT.md"), "service_stopped": True},
            owner="exp0",
        )
        self.answer("code.pull_code", {"code_repo": {"path": str(self.workdir / "code" / "vllm")}})

    def plan_two(self) -> None:
        self.answer("se.plan_round", {"analysis_report": "/tmp/analysis.md", "experiment_cards": [card("first"), card("second")]})
        for exp_id in ("exp1", "exp2"):
            (self.workdir / exp_id).mkdir()
            self.answer("exp.prepare_experiment", {"exp_id": exp_id, "exp_dir": str(self.workdir / exp_id)}, owner=exp_id)

    def wrap_up(self, exp_id: str) -> None:
        self.answer(
            "exp.wrap_up",
            {"exp_id": exp_id, "result_md": str(self.workdir / exp_id / "RESULT.md"), "service_stopped": True},
            owner=exp_id,
        )

    def finish_run(self) -> None:
        self.answer("se.review_round", {"merged_exp_ids": [], "analysis_report": "/tmp/review.md"})


class RecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._kept = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._kept.cleanup)
        room = Path(cls._kept.name)
        # Walked up to "two experiments wait to be developed" once, at the path every test then uses
        # (the run's state holds absolute paths). Each test first restores the walked state from the
        # untouched copy.
        cls.base, cls.pristine = room / "live", room / "walked"
        stop = start_in_process_workers(cls.base)
        run = MailedRun(cls.base)
        run.to_planning()
        run.plan_two()
        stop()
        shutil.copytree(cls.base, cls.pristine)
        cls.addClassCleanup(start_in_process_workers(cls.base))

    def setUp(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)

    def resumed(self, **options: Any) -> MailedRun:
        """The walked run again: the baseline is measured, two experiments wait to be developed."""
        shutil.copytree(self.pristine, self.base)
        return MailedRun(self.base, resume=True, **options)

    def give_eval(self, timeout: float) -> MailedRun:
        """A copy of the walked run in which eval's calls are given `timeout` seconds."""
        run = self.resumed()
        run.limit_eval(timeout)
        return run

    def assert_no_card_left_behind(self, run: MailedRun) -> None:
        books = load_state(run.workdir)
        active = [item["alloc_id"] for item in books["allocations"].values() if item.get("state") == "active"]
        self.assertEqual((active, books["queue"]), ([], []))

    def test_an_eval_worker_that_dies_while_the_baseline_is_profiled_costs_only_the_profiles(self):
        # This is the case the whole file is about: eval has one attempt, the profile is its job.
        run = MailedRun(self.base)
        run.to_baseline()
        with mock.patch.object(eval_module, "handle", new=dying_on("eval.prof", eval_module.handle)):
            run.answer("exp.baseline", {"exp_id": "exp0", "endpoint": ENDPOINT, "concurrencies": [1, 4]}, owner="exp0")

        cause = "exceeded max_attempts=1: RuntimeError: the worker died 20 s into the eval.prof"
        exp0 = run.exp("exp0")
        self.assertEqual((exp0["step"], exp0["final_status"]), ("wrap_up", None))  # profiles are missing, the test is not
        self.assertEqual(exp0["profiles"]["single"]["error"], f"eval.prof_failed: {cause}")
        told = run.incidents("prof_failed")
        self.assertEqual([(item["severity"], item["error"]) for item in told], [("bypass", f"eval.prof_failed: {cause}")])
        mailboxes = ("workflow", *MODULES)
        self.assertEqual({name: run.mailbox.unread_count(name) for name in mailboxes}, dict.fromkeys(mailboxes, 0))
        self.assertEqual(len(run.mailbox.dead_letters("eval")), 1)
        self.assertEqual([item["severity"] for item in run.worker_records("dead_lettered")], [BYPASS])
        self.assertEqual([item for item in run.incidents() if item["severity"] == "fatal"], [])

        run.wrap_up("exp0")
        state = run.state
        self.assertEqual((state["status"], state["stage"]), ("ACTIVE", "PULL_CODE"))  # the run goes on
        self.assertEqual(state["experiments"]["exp0"]["status"], "succeeded")
        self.assert_no_card_left_behind(run)

    def test_an_eval_worker_that_dies_on_the_baseline_test_fails_the_run_at_once(self):
        run = MailedRun(self.base)
        run.to_baseline()
        with mock.patch.object(eval_module, "handle", new=dying_on("eval.final", eval_module.handle)):
            run.answer("exp.baseline", {"exp_id": "exp0", "endpoint": ENDPOINT, "concurrencies": [1, 4]}, owner="exp0")

        exp0 = run.exp("exp0")
        self.assertEqual((exp0["step"], exp0["final_status"]), ("wrap_up", "failed"))  # told at once, winding down
        self.assertEqual(
            exp0["error"], "eval.final_failed: exceeded max_attempts=1: RuntimeError: the worker died 20 s into the eval.final"
        )
        self.assertEqual([item["action"] for item in run.incidents() if item["severity"] == "fatal"], ["run_failed"])

        run.wrap_up("exp0")  # the service is stopped and the cards go back before the run is declared failed
        state = run.state
        self.assertEqual((state["status"], state["experiments"]["exp0"]["status"]), ("FAILED", "failed"))
        self.assertTrue(
            state["stop_reason"].startswith("baseline_failed: eval.final_failed: exceeded max_attempts=1"), state["stop_reason"]
        )
        self.assert_no_card_left_behind(run)

    def test_a_call_a_dead_worker_left_behind_fails_only_its_own_experiment(self):
        run = self.resumed()
        run.answer("exp.develop_experiment", {"exp_id": "exp1", "endpoint": ENDPOINT}, owner="exp1", settle=False)
        run.worker("workflow")  # exp1's final test is asked for, and nobody but the dead worker saw it
        stuck = run.kill_worker_on(run.wait("eval.final", "exp1"))

        run.answer("exp.develop_experiment", {"exp_id": "exp2", "endpoint": ENDPOINT}, owner="exp2")
        exp1, exp2 = run.exp("exp1"), run.exp("exp2")
        self.assertEqual(
            (exp1["step"], exp1["final_status"], exp1["error"]),
            ("wrap_up", "failed", "eval.final_failed: exceeded max_attempts=1"),
        )
        self.assertEqual((exp2["step"], exp2["verdict"]), ("wrap_up", "BLOCKED"))  # measured right behind it
        self.assertEqual(run.state["status"], "ACTIVE")
        self.assertEqual([item["exp_id"] for item in run.incidents("work_failed")], ["exp1"])
        self.assertEqual([item["severity"] for item in run.worker_records("dead_lettered")], [BYPASS])
        self.assertEqual([item["message"]["message_id"] for item in run.mailbox.dead_letters("eval")], [stuck.message_id])
        self.assertEqual(run.mailbox.unread_count("eval"), 0)  # hit once, then gone

        run.wrap_up("exp1")
        run.wrap_up("exp2")
        run.finish_run()
        self.assertEqual(run.state["status"], "STOPPED")
        self.assert_no_card_left_behind(run)

    def test_a_dead_worker_and_no_later_message_is_declared_when_the_deadline_passes(self):
        run = self.give_eval(0.3)  # a moment, so the test does not have to wait for the real limit
        run.answer("exp.develop_experiment", {"exp_id": "exp1", "endpoint": ENDPOINT}, owner="exp1", settle=False)
        run.worker("workflow")
        stuck = run.kill_worker_on(run.wait("eval.final", "exp1"))
        deadline = float(run.wait("eval.final", "exp1")["deadline"])
        run.limit_eval(MODULES["eval"][1])  # the calls that follow are real work and get the usual hour

        # Nobody writes to anybody until the deadline recorded on the wait has passed.
        while time.time() < deadline + 0.05:
            time.sleep(0.02)
        self.assertEqual(run.exp("exp1")["step"], "final")  # a deadline is only declared when the workflow runs
        run.patrol()  # the deadline passed and nobody else wrote: the workflow has to be the one to say so
        exp1 = run.exp("exp1")
        self.assertEqual((exp1["step"], exp1["final_status"]), ("wrap_up", "failed"))
        self.assertEqual(exp1["error"], "eval.final timed out after 1 attempts")
        self.assertEqual(run.state["status"], "ACTIVE")

        # The dead message is still at the head of eval's queue: the next call clears it, and is answered itself.
        run.answer("exp.develop_experiment", {"exp_id": "exp2", "endpoint": ENDPOINT}, owner="exp2")
        self.assertEqual((run.exp("exp2")["step"], run.mailbox.unread_count("eval")), ("wrap_up", 0))
        self.assertEqual(run.state["waits"][stuck.payload["call_id"]]["late_replies"], 1)  # its late failure is not news
        self.assertEqual([item["error"] for item in run.incidents("work_failed")], ["eval.final timed out after 1 attempts"])

    def test_a_worker_that_was_killed_is_replaced_by_the_patrol(self):
        # The case above is the fallback (should the patrol be down). Normally nobody waits for a deadline:
        # the worker that was killed left mail in the mailbox and holds no lock, so the patrol starts another.
        with mock.patch.object(driver, "STALLED_MAIL_SECONDS", 0.0):  # the patrol does not wait for the mail to look old
            run = self.resumed()
            run.answer("exp.develop_experiment", {"exp_id": "exp1", "endpoint": ENDPOINT}, owner="exp1", settle=False)
            run.worker("workflow")  # exp1's final test is asked for; the worker that took it was killed
            stuck = run.kill_worker_on(run.wait("eval.final", "exp1"))
            deadline = float(run.wait("eval.final", "exp1")["deadline"])
            self.assertGreater(deadline - time.time(), 3000.0)  # an hour away, by the book
            self.assertEqual(
                [(name, item.message_id) for name, item in driver.stalled_mailboxes(run.mailbox, run.config)],
                [("eval", stuck.message_id)],
            )

            run.patrol()  # nobody else writes to eval: the patrol itself is what starts a new worker
            exp1 = run.exp("exp1")
            self.assertEqual(
                (exp1["step"], exp1["final_status"], exp1["error"]),
                ("wrap_up", "failed", "eval.final_failed: exceeded max_attempts=1"),
            )
            self.assertLess(time.time(), deadline)  # said now, not when the deadline runs out
            self.assertEqual(run.mailbox.unread_count("eval"), 0)
            told = [item.payload for item in run.mailbox.history("mainAgent") if item.message_type == "workflow.incident"]
            # The user hears of it once, as something that needs no action (the rest is the run's own news).
            restarted = [item for item in told if item["action"] == "worker_restarted"]
            self.assertEqual(
                [(item["severity"], item["source"], item["run_id"]) for item in restarted], [("retryable", "eval", "run-1")]
            )
            self.assertTrue(restarted[0]["next"].startswith("无需操作"), restarted[0])
            self.assertEqual(run.state["status"], "ACTIVE")
            self.assertEqual([item for item in run.incidents() if item["severity"] == "fatal"], [])

            # The module is not broken: the next measurement is taken as usual.
            run.wrap_up("exp1")
            run.answer("exp.develop_experiment", {"exp_id": "exp2", "endpoint": ENDPOINT}, owner="exp2")
            self.assertEqual((run.exp("exp2")["step"], run.exp("exp2")["verdict"]), ("wrap_up", "BLOCKED"))

    def test_experiments_measured_in_parallel_each_get_their_own_time(self):
        run = self.resumed()
        run.limit_eval(120.0)
        for exp_id in ("exp1", "exp2"):
            run.answer("exp.develop_experiment", {"exp_id": exp_id, "endpoint": ENDPOINT}, owner=exp_id, settle=False)
            run.worker("workflow")  # the final test is asked for; eval's worker is started per message
        first, second = run.wait("eval.final", "exp1"), run.wait("eval.final", "exp2")
        self.assertEqual(run.mailbox.unread_count("eval"), 2)
        for wait in (first, second):
            # No turn to wait for: each call is given its own measurement time from when it was sent.
            self.assertEqual(wait["deadline"] - wait["sent_at"], 120.0)

        run.settle()  # both are measured (here one worker after the other, in a real deployment both at once)
        self.assertEqual([run.exp(exp_id)["step"] for exp_id in ("exp1", "exp2")], ["wrap_up", "wrap_up"])
        self.assertEqual(run.incidents("work_failed"), [])


if __name__ == "__main__":
    unittest.main()
