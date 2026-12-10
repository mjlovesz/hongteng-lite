"""The workflow state machine (`src/rsi/flow`): every step is a class, driven end to end.

Each test starts a run and feeds it fake replies through `FlowEngine.handle`, the way the handler
worker does. What is checked along the way:
- every state sends exactly the message it waits for, and the wait belongs to that state;
- a stop / an abort winds experiments down once, and late replies stay quiet;
- one failed experiment fails only itself; a failed baseline fails the run after winding down;
- replies and requests that break their definition are refused;
- a pool change that arrives while an update is in flight is not lost; deadlines do fire;
- a module call that waits in a mailbox's queue is given its time when its turn comes;
- the patrol starts a new worker for a module whose worker died with mail still in it.
"""

import json
import tempfile
import time
import unittest
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from rsi.flow import driver, steps, waits
from rsi.flow.engine import Ctx, FlowEngine
from rsi.flow.experiment import ExperimentMachine
from rsi.flow.machine import IllegalMessage, IllegalTransition, Machine, State, Woken, self_check
from rsi.flow.phases import RunMachine
from rsi.mailbox import FileMailbox, direct_message
from rsi.messages import MessageEnvelope, MessageKind, MessageStatus, ProtocolError
from rsi.post_send import MessageBus

RUN = "run"
ENDPOINT = "http://node-1:8000"
CONTRACT = {
    "project": {"name": "demo", "code_path": "/tmp/demo"},
    "environment": {
        "servers": ["node-1"],
        "machines": [{"server": "node-1", "cards": ["card-0", "card-1"]}],
        "weights": "/models/demo",
        "image": "registry/demo:latest",
    },
    "constraints": {"ttft_ms": 100.0, "tpot_ms": 20.0, "percentile": "p50"},
    "target": {"qps_per_card": 100.0},
    "optimization": {"allowed_surfaces": ["launch", "engine"]},
    "execution": {"baseline_cards": 2, "experiments_per_round": 2, "max_cycles": 3},
}


def final_view(exp_id: str, qps: float = 50.0) -> dict:
    """`eval.final` 的回执（`eval.record_view` 的字段）。"""
    run = {"ok": True, "returncode": 0, "qps_per_card": qps, "ttft_ms": {"p50": 50.0}, "tpot_ms": {"p50": 10.0}}
    return {
        "exp_id": exp_id,
        "endpoint": ENDPOINT,
        "device_count": 2,
        "scenario": {"isl": 1024, "osl": 1024, "apc": 0.0},
        "concurrencies": [4],
        "complete": True,
        "problems": [],
        "points": [{"concurrency": 4, "runs": [dict(run), dict(run)]}],
        "accuracy": None,
        "record_file": f"/tmp/{exp_id}/result/record.json",
    }


def prof(concurrency: int) -> dict:
    return {"concurrency": concurrency, "prof_dir": "prof", "hostprof_dir": "hostprof", "parse_dir": "parse"}


def allocation(alloc_id: str) -> dict:
    return {"alloc_id": alloc_id, "card_count": 1, "state": "active"}


def card(title: str) -> dict:
    return {
        "title": title,
        "cards": 1,
        "rationale": "why",
        "expected_gain": "how much",
        "may_affect_accuracy": False,
        "baseline_exp_id": "exp0",
    }


def compare_reply(decision: str, worst: float = 60.0) -> dict:
    return {
        "verdict": "PASS" if decision == "ADOPT" else "FAIL",
        "decision": decision,
        "reasons": [],
        "candidate": {"min": worst},
        "baseline": {"min": 40.0},
        "target_reached": decision == "ADOPT" and worst >= CONTRACT["target"]["qps_per_card"],
        "result_file": "/tmp/compare.json",
    }


def reply_event(message: str, payload: dict) -> MessageEnvelope:
    """What a module sends back for the call `message`: the reply type declared in its definition."""
    return module_event(steps.definition(message).reply_type, payload)


def module_event(message_type: str, payload: dict) -> MessageEnvelope:
    return MessageEnvelope(
        kind=MessageKind.EVENT,
        message_type=message_type,
        run_id="run-1",
        actor=message_type.split(".", 1)[0],
        recipient="workflow",
        payload=payload,
    )


class Run:
    """One run driven by fake replies. `feed` is the only way anything reaches the engine."""

    def __init__(self, base: Path, *, with_workdir: bool = True, contract: dict = CONTRACT, **engine_options) -> None:
        self.base = base
        self.contract = contract
        self.now = 1000.0
        self.engine = FlowEngine(runs_root=base / "runs", clock=lambda: self.now, **engine_options)
        self.workdir = base / "workdir"
        self.workdir.mkdir()
        self.run_id = "run-1"
        self.emitted: list[MessageEnvelope] = []
        self.outbound: list[MessageEnvelope] = []
        self._commands = 0
        workdir = str(self.workdir) if with_workdir else None
        state, outbound = self.engine.create_and_start(run_id=self.run_id, workdir=workdir)
        self.feed_done(outbound)
        assert state["stage"] == ("ALIGN_CONTRACT" if with_workdir else "SELECT_WORKDIR"), state["stage"]

    # -- look --

    @property
    def state(self) -> dict:
        return self.engine.get_state(self.run_id)

    def exp(self, exp_id: str) -> dict:
        return self.state["experiments"][exp_id]

    def pending_messages(self, message: str, owner: str | None = None) -> list[dict]:
        """Every wait for `message` that is still pending."""
        return [
            wait
            for wait in self.state["waits"].values()
            if wait["state"] == "pending" and wait["message"] == message and (owner is None or wait["owner"] == owner)
        ]

    def wait_for(self, message: str, owner: str | None = None) -> dict:
        """The one pending wait for `message`."""
        found = self.pending_messages(message, owner)
        assert len(found) == 1, f"expected one pending {message}, got {[wait['id'] for wait in found]}"
        return found[0]

    def waits(self, message: str) -> list[dict]:
        """Every wait ever registered for `message`, in the order they were sent."""
        return [wait for wait in self.state["waits"].values() if wait["message"] == message]

    def assert_waiting(self, message: str, *, owner: str = RUN) -> dict:
        """The state that sent `message` is the one waiting for its reply."""
        wait = self.wait_for(message, owner)
        assert wait["bound"], wait
        where = self.state["stage"] if owner == RUN else self.exp(owner)["step"]
        assert wait["step"] == where, (wait["step"], where)
        return wait

    def sent(self, name: str) -> list[MessageEnvelope]:
        """What the last feed emitted, by definition name (a task is told apart by its operation)."""
        spec = steps.definition(name)
        return [
            item
            for item in self.outbound
            if item.message_type == spec.message_type
            and (spec.kind != steps.AGENT_TASK or (item.payload or {}).get("operation") == spec.operation)
        ]

    def emitted_total(self, message_type: str) -> int:
        return sum(1 for item in self.emitted if item.message_type == message_type)

    def incidents(self, action: str | None = None) -> list[dict]:
        return [item for item in self.state["incidents"] if action is None or item["action"] == action]

    # -- feed --

    def feed_done(self, outbound: list[MessageEnvelope]) -> None:
        self.outbound = outbound
        self.emitted.extend(outbound)

    def feed(self, envelope: MessageEnvelope) -> list[MessageEnvelope]:
        self.feed_done(self.engine.handle(envelope))
        return self.outbound

    def answer(self, output: dict, message: str, *, owner: str = RUN, key: str = "output", status=MessageStatus.SUCCEEDED) -> None:
        """A subAgent (or the human) answers the pending task `message`."""
        action = MessageEnvelope.from_dict(self.wait_for(message, owner)["sent"])
        self.feed(MessageEnvelope.completion(action, actor=action.recipient, status=status, payload={key: output}))

    def reply(self, message: str, payload: dict, *, owner: str | None = None) -> None:
        """A module answers the pending call `message`."""
        wait = self.wait_for(message, owner)
        self.feed(reply_event(message, {**payload, "call_id": wait["id"]}))

    def module_fails(self, message: str, *, owner: str | None = None, error: str = "boom") -> None:
        wait = self.wait_for(message, owner)
        self.feed(module_event(f"{message}.failed", {"error": error, "error_type": "ModuleFailure", "call_id": wait["id"]}))

    def command(self, message_type: str, payload: dict) -> None:
        self._commands += 1
        self.feed(
            MessageEnvelope.command(
                run_id=self.run_id,
                message_type=message_type,
                payload=payload,
                idempotency_key=f"{message_type}-{self._commands}",
                actor="mainAgent",
                recipient="workflow",
            )
        )

    def wake(self) -> None:
        self.command("workflow.wake", {})

    def stop(self) -> None:
        self.command("run.stop", {"reason": "human_stop"})

    # -- shortcuts to well-known points --

    def to_baseline_with_cards(self) -> None:
        """ALIGN_CONTRACT → exp0 has its cards and waits for `exp.prepare_experiment`."""
        self.assert_waiting("se.align_contract")
        self.answer({"contract": self.contract}, message="se.align_contract")
        self.assert_waiting("eval_init.init_eval_env")
        self.answer({"ready": True, "eval_env_file": "/tmp/eval_env.yaml"}, message="eval_init.init_eval_env")
        self.wait_for("resource.update")  # a run-level call: not bound to the phase
        self.reply("resource.update", {"machines": CONTRACT["environment"]["machines"], "capacity": 2})
        self.assert_waiting("resource.apply", owner="exp0")
        self.reply("resource.apply", {"status": "granted", "allocation": allocation("a0")}, owner="exp0")
        self.assert_waiting("exp.prepare_experiment", owner="exp0")

    def to_planning(self) -> None:
        """The baseline is done and SE is asked for this round's cards."""
        self.to_baseline_with_cards()
        self.drive("exp0", "final")
        self.reply("eval.final", final_view("exp0"), owner="exp0")
        self.reply("eval.prof", prof(1), owner="exp0")
        self.reply("eval.prof", prof(4), owner="exp0")
        self.answer(
            {"exp_id": "exp0", "result_md": "/tmp/RESULT.md", "service_stopped": True},
            message="exp.wrap_up",
            owner="exp0",
        )
        self.assert_waiting("resource.release", owner="exp0")
        self.reply("resource.release", {"released": [{"alloc_id": "a0"}]}, owner="exp0")
        self.assert_waiting("code.pull_code")
        self.answer({"code_repo": {"path": "/tmp/code/vllm"}}, message="code.pull_code")
        self.assert_waiting("se.plan_round")

    def to_experiments(self, *, second: str = "granted") -> None:
        """SE planned two cards: exp1 waits in `develop`; exp2 has its cards, or polls the queue."""
        self.to_planning()
        self.answer(
            {"analysis_report": "/tmp/analysis.md", "experiment_cards": [card("first"), card("second")]},
            message="se.plan_round",
        )
        self.assert_waiting("resource.apply", owner="exp1")
        self.reply("resource.apply", {"status": "granted", "allocation": allocation("a1")}, owner="exp1")
        self.assert_waiting("resource.apply", owner="exp2")
        if second == "granted":
            self.reply("resource.apply", {"status": "granted", "allocation": allocation("a2")}, owner="exp2")
            self.assert_waiting("exp.prepare_experiment", owner="exp2")
        else:
            # Queued: it has never polled, so the first poll goes out at once.
            self.reply("resource.apply", {"status": "queued", "request_id": "r2", "position": 1}, owner="exp2")
            self.assert_waiting("resource.query", owner="exp2")
        self.answer({"exp_id": "exp1", "exp_dir": str(self.workdir / "exp1")}, message="exp.prepare_experiment", owner="exp1")
        self.assert_waiting("exp.develop_experiment", owner="exp1")

    # The steps an experiment walks after `prepare` (the baseline's `probe` counts as `develop`),
    # and the message each one waits for.
    CHAIN = {
        "develop": "exp.develop_experiment",
        "final": "eval.final",
        "compare": "compare.run",
        "prof_single": "eval.prof",
        "prof_multi": "eval.prof",
        "wrap_up": "exp.wrap_up",
        "release": "resource.release",
    }

    def drive(self, exp_id: str, upto: str, *, decision: str = "REJECT", worst: float = 60.0) -> dict:
        """Walk one experiment from where it stands until it waits in step `upto`; return that wait."""
        if self.exp(exp_id)["step"] == "prepare":
            self.answer({"exp_id": exp_id, "exp_dir": str(self.workdir / exp_id)}, message="exp.prepare_experiment", owner=exp_id)
        if self.exp(exp_id)["step"] == "probe":
            self.answer({"exp_id": exp_id, "endpoint": ENDPOINT, "concurrencies": [1, 4]}, message="exp.baseline", owner=exp_id)
        elif self.exp(exp_id)["step"] == "develop":
            self.answer({"exp_id": exp_id, "endpoint": ENDPOINT}, message="exp.develop_experiment", owner=exp_id)
        moves = {
            "final": lambda: self.reply("eval.final", final_view(exp_id), owner=exp_id),
            "compare": lambda: self.reply("compare.run", compare_reply(decision, worst), owner=exp_id),
            "prof_single": lambda: self.reply("eval.prof", prof(1), owner=exp_id),
            "prof_multi": lambda: self.reply("eval.prof", prof(4), owner=exp_id),
            "wrap_up": lambda: self.answer(
                {"exp_id": exp_id, "result_md": f"/tmp/{exp_id}/RESULT.md", "service_stopped": True},
                message="exp.wrap_up",
                owner=exp_id,
            ),
        }
        while self.exp(exp_id)["step"] != upto:
            assert self.exp(exp_id)["step"] in moves, f"{exp_id} is in {self.exp(exp_id)['step']}, not on the way to {upto}"
            moves[self.exp(exp_id)["step"]]()
        return self.assert_waiting(self.CHAIN[upto], owner=exp_id)

    def finish(self, exp_id: str, *, decision: str = "REJECT", worst: float = 60.0) -> None:
        """One experiment from its current step all the way to `done`."""
        self.drive(exp_id, "release", decision=decision, worst=worst)
        self.reply("resource.release", {"released": [{"alloc_id": "a1"}]}, owner=exp_id)
        assert self.exp(exp_id)["step"] == "done", self.exp(exp_id)


class FlowTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)

    def run_(self, **engine_options) -> Run:
        return Run(self.base, **engine_options)


class GraphTests(unittest.TestCase):
    def test_both_machines_pass_the_import_time_self_check(self):
        self.assertEqual(self_check(RunMachine), [])
        self.assertEqual(self_check(ExperimentMachine), [])

    def test_the_self_check_catches_a_hole_in_the_graph(self):
        class Start(State):
            name = "start"
            label = "起点"

        class Orphan(State):
            name = "orphan"
            label = "走不到的状态"

        class Graph(Machine):
            states = {"start": Start, "orphan": Orphan}
            key = "step"
            initial = "start"

        self.assertEqual(self_check(Graph), ["Graph: 状态 orphan 从初始状态走不到"])

    def test_an_illegal_message_or_transition_is_an_error(self):
        class Jump(State):
            name = "jump"
            label = "跳"
            targets = frozenset({"nowhere"})

            def on_woken(self, ctx, message):
                return "nowhere"

        class Graph(Machine):
            states = {"jump": Jump}
            key = "step"
            initial = "jump"

            @property
            def owner(self):
                return "graph"

        ctx = SimpleNamespace(running=lambda machine: nullcontext())
        with self.assertRaises(IllegalTransition):
            Graph({"step": "jump"}).deliver(ctx, Woken(reason=""))

        # `develop` waits for its subAgent: a wake-up is not a message it takes.
        exp = {"exp_id": "exp9", "kind": "cards", "step": "develop"}
        with self.assertRaises(IllegalMessage):
            ExperimentMachine(exp).deliver(ctx, Woken(reason=""))


class FlowTests(FlowTestCase):
    def test_a_full_run_reaches_the_target_and_stops(self):
        run = self.run_()
        run.to_experiments()
        run.finish("exp1", decision="ADOPT", worst=150.0)
        run.finish("exp2", decision="REJECT", worst=60.0)
        run.assert_waiting("se.review_round")
        review = run.sent("se.review_round")[0]
        self.assertEqual([item["decision"] for item in review.payload["inputs"]["results"]], ["ADOPT", "REJECT"])
        run.answer({"merged_exp_ids": ["exp1"], "analysis_report": "/tmp/review.md"}, message="se.review_round")

        state = run.state
        self.assertEqual((state["status"], state["stop_reason"]), ("STOPPED", "target_reached"))
        self.assertEqual([item.message_type for item in run.outbound], ["control.stop"])
        self.assertEqual([exp["status"] for exp in state["experiments"].values()], ["succeeded", "succeeded", "succeeded"])
        self.assertTrue(all(wait["state"] != "pending" for wait in state["waits"].values() if wait["gating"]))

    def test_a_queued_experiment_polls_when_woken_after_the_interval(self):
        run = self.run_()
        run.to_experiments(second="queued")
        run.reply("resource.query", {"status": "queued", "request_id": "r2", "position": 1}, owner="exp2")
        self.assertEqual(run.exp("exp2")["step"], "queued")

        run.wake()  # just polled: too early
        self.assertEqual(run.sent("resource.query"), [])
        run.now += 16.0
        run.wake()
        run.reply("resource.query", {"status": "granted", "allocation": allocation("a2")}, owner="exp2")
        run.assert_waiting("exp.prepare_experiment", owner="exp2")

    def test_an_aborted_experiment_winds_down_once_and_the_run_goes_on(self):
        run = self.run_()
        run.to_experiments()
        develop = run.assert_waiting("exp.develop_experiment", owner="exp1")
        run.command("experiments.abort", {"exp_ids": ["exp1"], "reason": "human_abort"})
        exp = run.exp("exp1")
        self.assertEqual((exp["step"], exp["final_status"], exp["abort_reason"]), ("release", "cancelled", "human_abort"))
        cancels = [item for item in run.outbound if item.message_type == "control.cancel"]
        self.assertEqual([item.task_id for item in cancels], [develop["id"]])
        self.assertEqual(len(run.sent("resource.release")), 1)

        # The subAgent confirms the cancel late: recorded, never an incident.
        action = MessageEnvelope.from_dict(develop["sent"])
        run.feed(MessageEnvelope.completion(action, actor="mainAgent", status=MessageStatus.CANCELLED, payload={"reason": "x"}))
        self.assertEqual(run.incidents(), [])
        self.assertEqual(run.state["waits"][develop["id"]]["late_replies"], 1)

        run.reply("resource.release", {"released": [{"alloc_id": "a1"}]}, owner="exp1")
        self.assertEqual((run.exp("exp1")["step"], run.exp("exp1")["status"]), ("done", "cancelled"))
        self.assertEqual(run.state["status"], "ACTIVE")
        self.assertEqual(run.exp("exp2")["step"], "prepare")

        with self.assertRaises(ProtocolError):
            run.command("experiments.abort", {"exp_ids": ["nope"]})

    def test_a_stop_during_wrap_up_does_not_issue_a_second_wrap_up(self):
        run = self.run_()
        run.to_experiments()
        run.drive("exp1", "wrap_up")
        late = run.drive("exp2", "final")
        run.stop()

        self.assertEqual(run.state["status"], "STOPPING")
        wrap_ups = run.sent("exp.wrap_up")
        self.assertEqual([item.payload["inputs"]["exp_id"] for item in wrap_ups], ["exp2"])
        self.assertTrue(wrap_ups[0].payload["inputs"]["aborted"])
        self.assertEqual(run.wait_for("exp.wrap_up", "exp1")["state"], "pending")  # the one in flight is kept

        # The measurement that was already running answers after the abort: recorded, not an incident.
        run.feed(reply_event("eval.final", {**final_view("exp2"), "call_id": late["id"]}))
        self.assertEqual(run.incidents(), [])
        self.assertEqual(run.state["waits"][late["id"]]["late_replies"], 1)

        for exp_id, alloc_id in (("exp1", "a1"), ("exp2", "a2")):
            run.answer(
                {"exp_id": exp_id, "result_md": f"/tmp/{exp_id}/RESULT.md", "service_stopped": True},
                message="exp.wrap_up",
                owner=exp_id,
            )
            run.reply("resource.release", {"released": [{"alloc_id": alloc_id}]}, owner=exp_id)
        self.assertEqual((run.state["status"], run.state["stop_reason"]), ("STOPPED", "human_stop"))
        self.assertEqual(run.emitted_total("control.stop"), 1)
        self.assertEqual(run.incidents(), [])

    def test_one_failed_experiment_fails_only_itself(self):
        run = self.run_()
        run.to_experiments()
        run.drive("exp1", "final")
        run.module_fails("eval.final", owner="exp1")
        self.assertEqual(run.exp("exp1")["step"], "wrap_up")
        self.assertEqual([item["severity"] for item in run.incidents("work_failed")], ["bypass"])
        self.assertIn("exp1 本轮没有结果", run.incidents("work_failed")[0]["impact"])

        run.drive("exp1", "release")
        run.reply("resource.release", {"released": [{"alloc_id": "a1"}]}, owner="exp1")
        self.assertEqual(run.exp("exp1")["status"], "failed")
        self.assertEqual(run.state["status"], "ACTIVE")
        self.assertEqual(run.exp("exp2")["step"], "prepare")
        # The outer loop was told about the finished experiment, and nothing waits on it.
        self.assertEqual(len(run.pending_messages("experience.cite")), 2)  # exp0 and exp1
        self.assertTrue(all(not wait["gating"] for wait in run.state["waits"].values() if wait["message"].startswith("experience.")))

    def test_a_failed_baseline_winds_down_before_the_run_is_declared_failed(self):
        run = self.run_()
        run.to_baseline_with_cards()
        run.drive("exp0", "final")
        run.module_fails("eval.final", owner="exp0")
        self.assertEqual(run.state["status"], "STOPPING")
        self.assertEqual(run.exp("exp0")["step"], "wrap_up")
        self.assertEqual(run.emitted_total("control.stop"), 0)
        self.assertEqual([item["severity"] for item in run.incidents("run_failed")], ["fatal"])

        run.drive("exp0", "release")
        run.reply("resource.release", {"released": [{"alloc_id": "a0"}]}, owner="exp0")
        self.assertEqual((run.state["status"], run.state["stage"]), ("FAILED", "FAILED"))
        self.assertIn("eval.final_failed", run.state["stop_reason"])
        self.assertEqual(run.emitted_total("control.stop"), 1)

        reason = run.state["stop_reason"]
        run.stop()  # a later stop does not overwrite the conclusion
        self.assertEqual((run.state["status"], run.state["stop_reason"]), ("FAILED", reason))
        self.assertEqual(run.emitted_total("control.stop"), 1)

    def test_an_answer_that_breaks_the_definition_is_sent_back_then_fails_the_step(self):
        run = self.run_()
        run.to_planning()
        task = run.assert_waiting("se.plan_round")
        version = run.state["state_version"]
        bad = {"analysis_report": "/tmp/analysis.md", "experiment_cards": [card("only one")]}

        run.answer(bad, message="se.plan_round")
        sent_back = run.sent("event.subagent.task.failed")
        self.assertEqual(len(sent_back), 1)
        self.assertEqual(sent_back[0].payload["task_id"], task["id"])
        self.assertEqual(run.state["waits"][task["id"]]["attempts"], 2)
        self.assertEqual(run.state["state_version"], version)  # the same task_id can answer again

        run.answer(bad, message="se.plan_round")
        self.assertEqual(len(run.sent("event.subagent.task.failed")), 1)
        run.answer(bad, message="se.plan_round")
        self.assertEqual(run.state["status"], "FAILED")
        self.assertEqual([item["action"] for item in run.incidents("spec_rejected")], ["spec_rejected"])

    def test_a_module_reply_that_breaks_the_definition_fails_the_step(self):
        run = self.run_()
        run.to_baseline_with_cards()
        run.drive("exp0", "final")
        run.reply("eval.final", {"exp_id": "exp0"}, owner="exp0")  # no scenario, no points
        self.assertEqual(run.exp("exp0")["step"], "wrap_up")
        self.assertEqual([item["action"] for item in run.incidents("spec_rejected")], ["spec_rejected"])

    def test_nobody_waiting_for_a_reply_is_an_error_but_a_late_reply_is_quiet(self):
        run = self.run_()
        run.to_experiments()
        late = run.drive("exp1", "final")
        run.command("experiments.abort", {"exp_ids": ["exp1"]})
        run.feed(reply_event("eval.final", {**final_view("exp1"), "call_id": late["id"]}))
        self.assertEqual(run.incidents(), [])
        self.assertEqual(run.state["waits"][late["id"]]["late_replies"], 1)

        with self.assertRaises(ProtocolError):
            run.feed(reply_event("eval.final", {**final_view("exp1"), "call_id": "run-1:m999"}))

    def test_a_pool_change_during_an_update_is_not_lost(self):
        run = self.run_()
        run.to_experiments()
        first = [{"server": "node-1", "cards": ["card-0", "card-1"]}]
        second = [{"server": "node-1", "cards": ["card-0"]}]
        run.command("resource.changed", {"machines": first})
        run.command("resource.changed", {"machines": second})
        self.assertEqual(len(run.pending_messages("resource.update")), 1)
        self.assertEqual(run.state["queued_pool_change"]["machines"], second)

        run.reply("resource.update", {"machines": first, "capacity": 2})
        again = run.wait_for("resource.update")
        request = MessageEnvelope.from_dict(again["sent"])
        self.assertEqual(request.payload["machines"], second)
        self.assertIsNone(run.state["queued_pool_change"])

        run.reply("resource.update", {"machines": second, "capacity": 1, "revoked": [{"exp_id": "exp2", "lost_cards": 1}]})
        self.assertEqual(run.state["pool"], {"machines": second, "capacity": 1})
        exp = run.exp("exp2")
        self.assertEqual((exp["step"], exp["final_status"], exp["abort_reason"]), ("release", "cancelled", "cards_revoked: 1"))

    def test_a_call_that_never_answers_is_retried_then_fails_the_step(self):
        run = self.run_(module_timeouts={"eval": 60.0}, module_max_attempts={"eval": 2})
        run.to_experiments()
        wait = run.drive("exp1", "final")
        run.now += 61.0
        run.wake()
        retry = run.sent("eval.final")[0]
        self.assertTrue(retry.extensions["idempotency_key"].endswith(":retry2"))
        self.assertEqual(retry.payload["call_id"], wait["id"])
        self.assertEqual(run.state["waits"][wait["id"]]["attempts"], 2)
        self.assertEqual([item["severity"] for item in run.incidents("retrying")], ["retryable"])

        run.now += 61.0
        run.wake()
        self.assertEqual(run.state["waits"][wait["id"]]["state"], "expired")
        self.assertEqual(run.exp("exp1")["step"], "wrap_up")
        self.assertEqual("eval.final timed out after 2 attempts" in run.incidents("work_failed")[0]["error"], True)
        self.assertEqual(run.state["status"], "ACTIVE")

    def test_an_agent_task_that_never_answers_fails_the_run(self):
        run = self.run_()
        run.to_planning()  # SE never answers
        run.now += 3601.0
        run.wake()
        self.assertEqual((run.state["status"], run.state["stage"]), ("FAILED", "FAILED"))
        self.assertEqual(run.emitted_total("control.stop"), 1)
        self.assertEqual([item["action"] for item in run.incidents("task_timeout")], ["task_timeout"])

    def test_the_outer_loop_is_told_but_never_holds_the_run_back(self):
        run = Run(self.base, contract={**CONTRACT, "review": {"window_seconds": 60}})
        run.to_experiments()
        self.assertTrue(all(not wait["gating"] for wait in run.state["waits"].values() if wait["message"].startswith("experience.")))
        run.module_fails("experience.preprocess")
        self.assertEqual(run.state["status"], "ACTIVE")
        self.assertEqual([item["action"] for item in run.incidents("ignored")], ["ignored"])

        run.command("experience.review.request", {})
        run.reply("experience.preprocess", {
            "review_id": "rv1", "summary": {}, "entry_ids": ["x1"], "retire_suggestions": [], "duplicates": [],
            "conflicts": [], "metrics": {}, "library": {}, "detail_path": "/tmp/x",
        })
        self.assertEqual([item.message_type for item in run.outbound], ["experience.review.requested"])
        run.now += 61.0
        run.wake()
        self.assertEqual(run.state["experience_reviews"]["rv1"]["status"], "timed_out")
        self.assertEqual(
            sorted(item.message_type for item in run.outbound if item.message_type.startswith("experience.")),
            ["experience.review.timed_out", "experience.review.timeout"],
        )
        self.assertEqual(run.state["status"], "ACTIVE")

    def test_a_reply_nobody_has_to_take_closes_the_call_without_touching_the_phase(self):
        run = Run(self.base)
        run.to_planning()  # the baseline's finish told the experience module: two outer calls are in flight
        cite = run.wait_for("experience.cite")
        self.assertEqual((cite["bound"], cite["on_reply"]), (False, None))
        run.reply("experience.cite", {"event_id": "e1", "declared": True, "duplicate": False})
        self.assertEqual(run.state["waits"][cite["id"]]["state"], "answered")
        # SE_PLAN is waiting for something else: the citation receipt is not mistaken for it.
        run.assert_waiting("se.plan_round")
        self.assertEqual((run.outbound, run.incidents()), ([], []))

    def test_without_a_workdir_the_run_asks_first(self):
        run = Run(self.base, with_workdir=False)
        run.assert_waiting("human.workspace.select")
        run.answer({"mode": "new", "workdir": str(run.workdir)}, message="human.workspace.select", key="answers")
        run.assert_waiting("se.align_contract")

    def test_nothing_is_sent_that_breaks_its_definition(self):
        run = self.run_()
        run.to_baseline_with_cards()
        ctx = Ctx(run.engine, run.state)
        with self.assertRaises(steps.MessageFormatError):  # a field the definition does not have
            ctx.send(
                "resource.apply",
                dict(workdir=str(run.workdir), requester="workflow", exp_id="exp0", purpose="p", cards=1, wait=True,
                     not_a_field=1),
                owner="exp0",
            )
        with self.assertRaises(steps.MessageFormatError):  # release takes exactly one of alloc_id / request_id
            ctx.send("resource.release", dict(workdir=str(run.workdir)), owner="exp0")
        with self.assertRaises(ProtocolError):  # off the phases, a run-level call has to say who takes the reply
            ctx.send("resource.query", dict(workdir=str(run.workdir), request_id="r1"))
        self.assertEqual(ctx.outbound, [])

    def test_the_driver_keeps_knocking_on_a_run_that_is_stopping(self):
        for run_id, status in (("run-active", "ACTIVE"), ("run-stopping", "STOPPING"), ("run-over", "STOPPED")):
            folder = self.base / "driver-runs" / run_id
            folder.mkdir(parents=True)
            (folder / "state.json").write_text('{"status": "%s"}' % status, encoding="utf-8")
        self.assertEqual(driver.active_run_ids(self.base / "driver-runs"), ["run-active", "run-stopping"])

    def test_the_driver_knocks_when_a_wait_has_run_out_of_time(self):
        run = self.run_(module_timeouts={"eval": 60.0}, module_max_attempts={"eval": 1})
        run.to_experiments()
        run.drive("exp1", "final")
        runs_root = run.engine.runs_root
        self.assertEqual(driver.overdue_run_ids(runs_root, now=run.now), [])
        run.now += 59.0
        self.assertEqual(driver.overdue_run_ids(runs_root, now=run.now), [])
        run.now += 1.0
        self.assertEqual(driver.overdue_run_ids(runs_root, now=run.now), ["run-1"])  # nothing else is due

        knock = run.base / "knock"
        driver.wake(MessageBus(FileMailbox(knock), config_file=run.base / "no-handlers.json"), run.run_id, "deadline")
        run.feed(FileMailbox(knock).consume("workflow")[0])
        self.assertEqual(run.exp("exp1")["step"], "wrap_up")  # declared: eval was given one attempt and used it
        self.assertEqual(driver.overdue_run_ids(runs_root, now=run.now), [])  # so the knocking stops

    def test_the_patrol_itself_makes_the_workflow_declare_an_expired_wait(self):
        run = self.run_(module_timeouts={"eval": 0.4}, module_max_attempts={"eval": 1})
        run.now = time.time()  # the patrol reads the wall clock
        run.to_experiments()
        run.drive("exp1", "final")
        time.sleep(0.5)
        knock = run.base / "knock"
        driver.drive(
            mailbox_root=knock, handlers_file=run.base / "no-handlers.json", runs_root=run.engine.runs_root, once=True
        )
        wakes = FileMailbox(knock).consume("workflow")
        self.assertEqual([item.payload["reason"] for item in wakes], ["deadline"])
        self.assertEqual(run.exp("exp1")["step"], "final")  # the knock only makes the workflow run
        run.now = time.time()
        run.feed(wakes[0])
        self.assertEqual(run.exp("exp1")["step"], "wrap_up")

    def test_a_question_to_a_human_never_runs_out_of_time(self):
        run = Run(self.base, with_workdir=False)
        run.assert_waiting("human.workspace.select")
        self.assertEqual(driver.overdue_run_ids(run.engine.runs_root, now=run.now + 10**6), [])

    def test_a_wait_cancelled_while_an_earlier_one_is_declared_is_not_touched_again(self):
        run = self.run_()
        run.to_planning()  # SE is thinking, and a pool update is in flight at the same time
        run.command("resource.changed", {"machines": [{"server": "node-1", "cards": ["card-0", "card-1"]}]})
        self.assertEqual(len(run.pending_messages("resource.update")), 1)
        sent_before = run.emitted_total("resource.update")
        run.now += 3601.0
        run.wake()  # both ran out of time: the plan task fails the run, which cancels the pool update
        self.assertEqual(run.state["status"], "FAILED")
        self.assertEqual(run.emitted_total("resource.update"), sent_before)  # a cancelled wait is not sent again
        self.assertEqual(run.pending_messages("resource.update"), [])

    # -- module calls wait in a mailbox one behind the other --

    def test_a_call_that_waits_behind_another_is_not_timed_out_before_its_turn(self):
        run = self.run_(module_timeouts={"eval": 60.0}, module_max_attempts={"eval": 1})
        run.to_experiments()
        first = run.drive("exp1", "final")
        second = run.drive("exp2", "final")  # both want their final test; eval measures one at a time
        sent_at = run.now
        self.assertEqual((first["deadline"] - sent_at, second["deadline"] - sent_at), (60.0, 120.0))

        run.now = sent_at + 100.0
        run.wake()
        self.assertEqual((run.exp("exp1")["step"], run.exp("exp1")["final_status"]), ("wrap_up", "failed"))  # had its time
        self.assertEqual(run.exp("exp2")["step"], "final")  # has not started yet: nothing to time out
        run.reply("eval.final", final_view("exp2"), owner="exp2")
        self.assertEqual(run.exp("exp2")["step"], "compare")  # measured and judged
        self.assertEqual([item["exp_id"] for item in run.incidents("work_failed")], ["exp1"])

    def test_a_call_moves_up_when_the_one_ahead_of_it_is_answered(self):
        run = self.run_(module_timeouts={"eval": 60.0}, module_max_attempts={"eval": 1})
        run.to_experiments()
        run.drive("exp1", "final")
        run.drive("exp2", "final")
        sent_at = run.now
        run.now = sent_at + 20.0
        run.reply("eval.final", final_view("exp1"), owner="exp1")  # the first measurement took 20 s
        deadline = run.wait_for("eval.final", "exp2")["deadline"]
        self.assertEqual(deadline, sent_at + 80.0)  # the second one starts now and gets its own 60 s

        run.now = deadline - 1.0
        run.wake()
        self.assertEqual(run.exp("exp2")["step"], "final")
        run.now = deadline + 1.0
        run.wake()
        self.assertEqual(
            (run.exp("exp2")["step"], run.exp("exp2")["error"]), ("wrap_up", "eval.final timed out after 1 attempts")
        )

    def test_a_resent_call_takes_its_place_at_the_back_of_the_queue(self):
        run = self.run_(module_timeouts={"eval": 60.0}, module_max_attempts={"eval": 2})
        run.to_experiments()
        run.drive("exp1", "final")
        run.drive("exp2", "final")
        sent_at, sent = run.now, run.emitted_total("eval.final")
        run.now = sent_at + 60.0
        run.wake()  # the first call has had its time and is sent again, behind the second
        self.assertEqual(run.emitted_total("eval.final"), sent + 1)
        resent = run.wait_for("eval.final", "exp1")
        self.assertEqual((resent["attempts"], resent["deadline"]), (2, sent_at + 180.0))
        self.assertEqual(run.wait_for("eval.final", "exp2")["deadline"], sent_at + 120.0)  # a resend is not a reply: nobody moved up

        run.now = sent_at + 70.0
        run.reply("eval.final", final_view("exp2"), owner="exp2")  # measured; the resent call is next in line
        self.assertEqual(run.wait_for("eval.final", "exp1")["deadline"], sent_at + 130.0)
        run.now = sent_at + 100.0
        run.reply("eval.final", final_view("exp1"), owner="exp1")
        self.assertEqual(run.exp("exp1")["step"], "compare")  # measured within its own time
        self.assertEqual(run.incidents("work_failed"), [])

    def test_a_parallel_mailbox_gives_every_call_its_own_time(self):
        # eval handles its messages in parallel: a call starts as soon as it arrives, so there is
        # no turn to wait for and no queue to count in the deadline.
        run = self.run_(module_timeouts={"eval": 60.0}, module_max_attempts={"eval": 1}, parallel_modules={"eval"})
        run.to_experiments()
        run.drive("exp1", "final")
        run.drive("exp2", "final")
        sent_at = run.now
        self.assertEqual(
            [run.wait_for("eval.final", exp_id)["deadline"] - sent_at for exp_id in ("exp1", "exp2")],
            [60.0, 60.0],
        )
        run.now = sent_at + 30.0
        run.reply("eval.final", final_view("exp2"), owner="exp2")  # its own measurement, finished first
        self.assertEqual(run.exp("exp2")["step"], "compare")
        self.assertEqual(run.exp("exp1")["step"], "final")  # still measuring its own


class QueueTests(unittest.TestCase):
    """A mailbox works through its mail one message at a time: a call's time starts when its turn comes."""

    @staticmethod
    def queued(state: dict, call_id: str, sequence: int, *, now: float = 100.0, timeout: float = 60.0) -> dict:
        wait = waits.new_wait(
            wait_id=call_id, kind=waits.MODULE, sent={}, now=now, timeout=timeout, max_attempts=1, recipient="eval", send_seq=sequence
        )
        wait["deadline"] = now + timeout * (waits.queued_ahead(state, wait) + 1)
        waits.add(state, wait)
        return wait

    def test_the_third_call_may_wait_for_two_whole_measurements(self):
        state: dict = {}
        for sequence in (1, 2, 3):
            self.queued(state, f"run-1:m{sequence}", sequence)
        self.assertEqual([wait["deadline"] for wait in state["waits"].values()], [160.0, 220.0, 280.0])

    def test_each_call_that_is_answered_moves_the_rest_up(self):
        state: dict = {}
        first = self.queued(state, "run-1:m1", 1)
        self.queued(state, "run-1:m2", 2)
        self.queued(state, "run-1:m3", 3)
        waits.moved_up(state, first, now=130.0)  # the first measurement took 30 s
        waits.finish(state, first, waits.ANSWERED)
        self.assertEqual([wait["deadline"] for wait in state["waits"].values()], [160.0, 190.0, 250.0])

    def test_a_deadline_is_only_ever_brought_forward(self):
        state: dict = {}
        self.queued(state, "run-1:m1", 1)
        second = self.queued(state, "run-1:m2", 2)
        third = self.queued(state, "run-1:m3", 3)
        waits.moved_up(state, second, now=400.0)  # nobody declared the first one's timeout: no time is added
        self.assertEqual(third["deadline"], 280.0)

    def test_only_calls_to_the_same_mailbox_count(self):
        state: dict = {}
        self.queued(state, "run-1:m1", 1)
        other = self.queued(state, "run-1:m2", 2)
        other["recipient"] = "compare"
        third = self.queued(state, "run-1:m3", 3)
        self.assertEqual(third["deadline"], 220.0)  # the compare call is in another queue
        waits.moved_up(state, other, now=110.0)
        self.assertEqual(third["deadline"], 220.0)


class DeadWorkerTests(FlowTestCase):
    """A module worker that was killed leaves its mail waiting: the patrol starts another one."""

    def setUp(self) -> None:
        super().setUp()
        self.mailbox = FileMailbox(self.base / "mail")
        self.handlers = self.base / "handlers.json"
        self.handlers.write_text(
            json.dumps(
                {
                    "version": 2,
                    "handlers": {
                        "eval": {"entrypoint": "fixture:handle", "timeout": 3600, "max_attempts": 1, "mode": "detached"},
                        "compare": {"entrypoint": "fixture:handle", "timeout": 60, "max_attempts": 5},
                        "workflow": {"entrypoint": "fixture:handle", "timeout": 300, "max_attempts": 5},
                    },
                }
            ),
            encoding="utf-8",
        )
        self.now = time.time()
        self.left = 0
        self.started: list[str] = []
        patching = mock.patch.object(
            MessageBus, "_start_process", lambda bus, recipient, active_key: self.started.append(recipient)
        )
        patching.start()
        self.addCleanup(patching.stop)
        self.bus = MessageBus(self.mailbox, config_file=self.handlers, active_recipients=set())

    def leave(self, recipient: str, *, age: float) -> None:
        """A message that reached `recipient` `age` seconds ago and has not been taken since."""
        self.left += 1
        self.mailbox.send(
            replace(
                MessageEnvelope.command(
                    run_id="run-1",
                    message_type=f"{recipient}.final",
                    payload={"call_id": f"run-1:m{self.left}"},
                    idempotency_key=f"run-1:module:{self.left}",
                    actor="workflow",
                    recipient=recipient,
                ),
                created_at=datetime.fromtimestamp(self.now - age, tz=timezone.utc).isoformat(),
            )
        )

    def restart(self, *, now: float | None = None, memory: dict | None = None) -> list[str]:
        return driver.restart_dead_workers(
            self.bus,
            self.mailbox,
            self.handlers,
            self.base / "runs",
            now=self.now if now is None else now,
            memory=memory,
        )

    def told(self) -> list[dict]:
        return [item.payload for item in self.mailbox.history("mainAgent") if item.message_type == "workflow.incident"]

    def test_a_mailbox_whose_worker_died_gets_a_new_one_and_the_coordinator_is_told(self):
        self.leave("eval", age=100.0)
        self.assertEqual(self.restart(), ["eval"])
        self.assertEqual(self.started, ["eval"])
        self.assertEqual(
            [(item["action"], item["severity"], item["source"], item["run_id"]) for item in self.told()],
            [("worker_restarted", "retryable", "eval", "run-1")],
        )
        self.assertTrue(self.told()[0]["next"].startswith("无需操作"))
        self.assertFalse((self.mailbox.root / "compare").exists())  # a mailbox nobody wrote to is not even looked inside

    def test_mail_that_just_arrived_belongs_to_a_worker_that_is_still_starting(self):
        self.leave("eval", age=14.0)
        self.assertEqual(self.restart(), [])
        self.assertEqual((self.started, self.told()), ([], []))

    def test_a_mailbox_with_a_worker_on_it_is_left_alone(self):
        self.leave("eval", age=100.0)
        with mock.patch.object(driver, "worker_is_active", return_value=True):
            self.assertEqual(self.restart(), [])
        self.assertEqual(self.started, [])

    def test_the_same_mailbox_is_not_restarted_again_right_away(self):
        self.leave("eval", age=100.0)
        memory: dict = {}
        for later, expected in ((0.0, ["eval"]), (10.0, []), (59.0, []), (60.0, ["eval"])):
            self.assertEqual(self.restart(now=self.now + later, memory=memory), expected)
        self.assertEqual(self.started, ["eval", "eval"])

    def test_a_mailbox_whose_new_workers_change_nothing_is_given_up_on_once(self):
        # A module that cannot take one step (it does not start, or dies at once) is not helped by a
        # worker every minute, and must not become an incident every minute either — or ever, once
        # the run is over and its mail is still there.
        self.leave("eval", age=100.0)
        memory: dict = {}
        for round_ in range(6):
            self.assertEqual(self.restart(now=self.now + 60.0 * round_, memory=memory), ["eval"] if round_ < 3 else [])
        self.assertEqual(self.started, ["eval"] * 3)
        self.assertEqual(
            [(item["action"], item["severity"], item["attempt"]) for item in self.told()],
            [
                ("worker_restarted", "retryable", 1),
                ("worker_restarted", "retryable", 2),
                ("worker_restarted", "retryable", 3),
                ("worker_stalled", "fatal", 3),  # said once, then the patrol leaves it alone
            ],
        )

        # Somebody fixed the module and the mail moved on: the patrol watches that mailbox again.
        self.mailbox.acknowledge("eval", self.mailbox.peek("eval")[0].message_id)
        self.leave("eval", age=100.0)
        self.assertEqual(self.restart(now=self.now + 600.0, memory=memory), ["eval"])
        self.assertEqual(self.told()[-1]["action"], "worker_restarted")

    def test_the_workflow_mailbox_is_left_to_the_knock(self):
        self.leave("workflow", age=100.0)
        self.assertEqual(self.restart(), [])
        self.assertEqual(self.started, [])


class ParallelMailboxPatrolTests(FlowTestCase):
    """A mailbox with one worker per message: "nobody is on this message" is decided per message."""

    def setUp(self) -> None:
        super().setUp()
        self.mailbox = FileMailbox(self.base / "mail")
        self.handlers = self.base / "handlers.json"
        self.handlers.write_text(
            json.dumps(
                {
                    "version": 2,
                    "handlers": {
                        "eval": {
                            "entrypoint": "fixture:handle",
                            "timeout": 3600,
                            "max_attempts": 1,
                            "mode": "detached",
                            "parallel": True,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.started: list[str] = []
        patching = mock.patch.object(
            MessageBus, "_start_process", lambda bus, recipient, active_key: self.started.append(recipient)
        )
        patching.start()
        self.addCleanup(patching.stop)
        self.bus = MessageBus(self.mailbox, config_file=self.handlers, active_recipients=set())

    def restart(self) -> list[str]:
        return driver.restart_dead_workers(self.bus, self.mailbox, self.handlers, self.base / "runs", stale=0.0)

    def test_a_message_somebody_is_working_on_is_not_started_again(self):
        self.mailbox.send(direct_message(to="eval", context="being measured"))
        claim = self.mailbox.claim_next("eval")  # a worker is on it
        self.assertEqual(driver.stalled_mailboxes(self.mailbox, self.handlers, stale=0.0), [])
        self.assertEqual(self.restart(), [])

        claim.release()  # that worker died: its claim lock went with it, the message has nobody
        self.assertEqual([name for name, _ in driver.stalled_mailboxes(self.mailbox, self.handlers, stale=0.0)], ["eval"])
        self.assertEqual(self.restart(), ["eval"])
        self.assertEqual(self.started, ["eval"])


if __name__ == "__main__":
    unittest.main()
