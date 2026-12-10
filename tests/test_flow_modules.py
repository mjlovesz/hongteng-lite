"""The message definitions against what the real modules send back.

`test_flow_machine` drives the workflow with hand-written replies. Here every call the workflow
makes to a module is executed by that module's real handler in-process (eval in dry-run mode, so no
benchmark runs), and the handler's real reply is what the workflow gets. The workflow refuses any
reply that breaks its definition, so a module and its definition drifting apart shows up here first.
"""

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rsi.flow import compare as compare_module  # noqa: E402
from rsi.flow import eval as eval_module  # noqa: E402
from rsi.flow import experience as experience_module  # noqa: E402
from rsi.flow import resource as resource_module  # noqa: E402
from rsi.flow.eval import DEFAULT_EVAL_ENV, save_eval_env  # noqa: E402
from rsi.flow.experience import submit_experience  # noqa: E402
from rsi.flow.resource import load_state  # noqa: E402
from rsi.handler import HandlerContext  # noqa: E402
from rsi.mailbox import FileMailbox  # noqa: E402
from rsi.messages import MessageEnvelope, MessageKind  # noqa: E402
from rsi.post_send import MessageBus  # noqa: E402
from test_flow_machine import CONTRACT, ENDPOINT, Run, card  # noqa: E402

MODULES = {
    "eval": eval_module,
    "resource": resource_module,
    "compare": compare_module,
    "experience": experience_module,
}

# Dry run measures nothing: eval says so for every run, and compare can only judge BLOCKED.
QUIET = ("spec_rejected", "work_failed", "run_failed", "task_timeout", "service_not_stopped")


def wants(title: str, cards: int) -> dict:
    return {**card(title), "cards": cards}


def one_round(execution: dict | None = None, **sections: dict) -> dict:
    """The usual contract, but one round is the whole budget (plus whatever else the test needs)."""
    return {**CONTRACT, "execution": {**CONTRACT["execution"], "max_cycles": 1, **(execution or {})}, **sections}


class WiredRun(Run):
    """A run where modules are real: each call is served by its handler and the reply goes straight back."""

    def __init__(self, base: Path, **engine_options) -> None:
        self.replies: list[MessageEnvelope] = []
        super().__init__(base, eval_dry_run=True, **engine_options)
        # eval refuses to work without a saved environment; its default lacks a dataset and the
        # profiling command templates. Dry run never executes them, placeholders are enough.
        eval_env = copy.deepcopy(DEFAULT_EVAL_ENV)
        eval_env["datasets"]["perf_dataset"] = "synthetic"
        eval_env["tools"].update(
            prof_start_cmd="svc-prof start --steps {prof_steps} --out {prof_dir}",
            prof_parse_cmd="msprof --import {prof_dir} --output {parse_dir}",
        )
        save_eval_env(eval_env, self.workdir)

    def feed_done(self, outbound: list[MessageEnvelope]) -> None:
        super().feed_done(outbound)
        self._serve(outbound)

    def _serve(self, outbound: list[MessageEnvelope]) -> None:
        """Serve what the workflow just sent; whatever a reply makes it send is served the same way."""
        for message in outbound:
            module = MODULES.get(message.recipient)
            if module is None or message.kind != MessageKind.COMMAND:
                continue
            context = HandlerContext(
                bus=MessageBus(self.base / "msg", config_file=self.base / "handlers.json"),
                mailbox=FileMailbox(self.base / "msg"),
                recipient=message.recipient,
                source=message,
                settings={},
                config_file=self.base / "handlers.json",
                attempt=1,
            )
            replies = module.handle(message, context).outbound
            self.replies.extend(replies)
            for reply in replies:
                self._serve(self._handle(reply))

    def _handle(self, envelope: MessageEnvelope) -> list[MessageEnvelope]:
        outbound = self.engine.handle(envelope)
        self.emitted.extend(outbound)
        return outbound

    # -- walking the run (the agent side is still answered by hand) --

    def to_planning(self) -> None:
        """The baseline is measured and released on the real modules; SE is asked for this round's cards."""
        self.answer({"contract": self.contract}, message="se.align_contract")
        self.answer({"ready": True, "eval_env_file": str(self.workdir / "eval_env.yaml")}, message="eval_init.init_eval_env")
        # ^ the resource module built the pool and granted exp0 its two cards on its own
        self.answer({"exp_id": "exp0", "exp_dir": str(self.workdir / "exp0")}, message="exp.prepare_experiment", owner="exp0")
        self.answer({"exp_id": "exp0", "endpoint": ENDPOINT, "concurrencies": [1, 4]}, message="exp.baseline", owner="exp0")
        # ^ eval ran the final test (dry run) and both profiles
        self.wrap_up("exp0")
        self.assert_waiting("code.pull_code")
        self.answer({"code_repo": {"path": str(self.workdir / "code" / "vllm")}}, message="code.pull_code")
        self.assert_waiting("se.plan_round")

    def plan(self, *cards: dict) -> None:
        self.answer({"analysis_report": "/tmp/analysis.md", "experiment_cards": list(cards)}, message="se.plan_round")

    def prepare(self, exp_id: str) -> None:
        (self.workdir / exp_id).mkdir()
        self.answer({"exp_id": exp_id, "exp_dir": str(self.workdir / exp_id)}, message="exp.prepare_experiment", owner=exp_id)

    def develop(self, exp_id: str) -> None:
        """Through prepare and develop: eval measured it, compare judged it, it waits in wrap_up."""
        self.prepare(exp_id)
        self.answer({"exp_id": exp_id, "endpoint": ENDPOINT}, message="exp.develop_experiment", owner=exp_id)
        self.assert_waiting("exp.wrap_up", owner=exp_id)

    def wrap_up(self, exp_id: str) -> None:
        self.assert_waiting("exp.wrap_up", owner=exp_id)
        self.answer(
            {"exp_id": exp_id, "result_md": str(self.workdir / exp_id / "RESULT.md"), "service_stopped": True},
            message="exp.wrap_up",
            owner=exp_id,
        )


class RealModulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)

    def assert_module_calls_closed(self, run: WiredRun) -> None:
        """Every real reply was accepted: no call ended as a failure, timed out or was abandoned."""
        unclosed = [wait for wait in run.state["waits"].values() if wait["kind"] == "module" and wait["state"] != "answered"]
        self.assertEqual(unclosed, [])
        for action in QUIET:
            self.assertEqual(run.incidents(action), [], action)

    def assert_no_card_left_behind(self, run: WiredRun) -> None:
        """The resource module's own books: no allocation still active, nothing left in the queue."""
        books = load_state(run.workdir)
        active = [item["alloc_id"] for item in books["allocations"].values() if item.get("state") == "active"]
        self.assertEqual((active, books["queue"]), ([], []))

    def test_a_whole_round_on_the_real_modules(self):
        run = WiredRun(self.base, contract=one_round())
        self.assertEqual(len(run.replies), 0)  # the run starts by asking SE, not a module

        run.to_planning()
        run.plan(card("first"), card("second"))
        for exp_id in ("exp1", "exp2"):
            run.develop(exp_id)
            run.wrap_up(exp_id)
        run.assert_waiting("se.review_round")
        run.answer({"merged_exp_ids": [], "analysis_report": "/tmp/review.md"}, message="se.review_round")

        state = run.state
        self.assertEqual((state["status"], state["stop_reason"]), ("STOPPED", "max_cycles_reached"))
        self.assertEqual([exp["status"] for exp in state["experiments"].values()], ["succeeded"] * 3)
        self.assertTrue(run.replies)
        self.assert_module_calls_closed(run)
        self.assertEqual(run.exp("exp1")["verdict"], "BLOCKED")
        self.assertIsNone(run.exp("exp1")["compare"]["candidate"])  # BLOCKED: no candidate statistics
        self.assert_no_card_left_behind(run)

    def test_a_queued_experiment_gets_its_cards_when_the_pool_frees_up(self):
        run = WiredRun(self.base, contract=one_round())
        run.to_planning()
        run.plan(wants("first", 2), card("second"))  # the first takes both cards; the second waits
        run.assert_waiting("exp.prepare_experiment", owner="exp1")
        self.assertEqual((run.exp("exp2")["step"], run.exp("exp2")["queue_position"]), ("queued", 1))

        run.now += run.engine.poll_interval
        run.wake()  # the driver's periodic knock: the module is asked again and still says queued
        self.assertEqual((run.exp("exp2")["step"], run.exp("exp2")["poll_count"]), ("queued", 2))

        run.develop("exp1")  # measured while the second one waits
        run.wrap_up("exp1")  # its two cards go back: the queued one asks again at once and is granted
        run.assert_waiting("exp.prepare_experiment", owner="exp2")
        self.assertEqual(run.exp("exp2")["allocation"]["cards"], {"node-1": ["card-0"]})  # it asked for one card
        run.develop("exp2")
        run.wrap_up("exp2")
        run.answer({"merged_exp_ids": [], "analysis_report": "/tmp/review.md"}, message="se.review_round")

        self.assertEqual(run.state["status"], "STOPPED")
        self.assert_module_calls_closed(run)
        self.assert_no_card_left_behind(run)

    def test_a_denied_request_fails_only_that_experiment(self):
        run = WiredRun(self.base, contract=one_round())
        run.to_planning()
        run.plan(card("first"), wants("second", 3))  # three cards out of a two-card pool
        self.assertEqual(run.exp("exp2")["status"], "failed")
        self.assertTrue(run.exp("exp2")["error"].startswith("resource_denied: exceeds_capacity"), run.exp("exp2")["error"])
        self.assertEqual(run.incidents("work_failed"), [])  # nothing is reported: SE sees it in the round's results
        self.assertEqual(run.state["status"], "ACTIVE")

        run.develop("exp1")
        run.wrap_up("exp1")
        run.answer({"merged_exp_ids": [], "analysis_report": "/tmp/review.md"}, message="se.review_round")
        self.assertEqual((run.state["status"], run.exp("exp1")["status"]), ("STOPPED", "succeeded"))
        self.assert_module_calls_closed(run)
        self.assert_no_card_left_behind(run)

    def test_a_pool_change_revokes_and_denies_the_right_experiments(self):
        budget = one_round(execution={"experiments_per_round": 3})
        run = WiredRun(self.base, contract=budget)
        run.to_planning()
        run.plan(card("first"), card("second"), wants("third", 2))
        run.answer({"exp_id": "exp1", "exp_dir": str(run.workdir / "exp1")}, message="exp.prepare_experiment", owner="exp1")
        run.answer({"exp_id": "exp2", "exp_dir": str(run.workdir / "exp2")}, message="exp.prepare_experiment", owner="exp2")
        self.assertEqual(
            {exp_id: run.exp(exp_id)["allocation"]["cards"]["node-1"] for exp_id in ("exp1", "exp2")},
            {"exp1": ["card-0"], "exp2": ["card-1"]},
        )
        self.assertEqual(run.exp("exp3")["step"], "queued")

        run.command("resource.changed", {"machines": [{"server": "node-1", "cards": ["card-0"]}]})
        self.assertEqual(run.state["pool"], {"machines": [{"name": "node-1", "usable": 1}], "capacity": 1})
        self.assertTrue(run.exp("exp2")["error"].startswith("cards_revoked"), run.exp("exp2")["error"])
        self.assertEqual(run.exp("exp3")["error"], "resource_denied: exceeds_capacity")
        self.assertEqual(
            {exp_id: run.exp(exp_id)["status"] for exp_id in ("exp1", "exp2", "exp3")},
            {"exp1": "running", "exp2": "cancelled", "exp3": "failed"},
        )
        self.assertEqual(run.state["status"], "ACTIVE")
        # Only the experiment on the card that is still usable holds cards now.
        books = load_state(run.workdir)
        self.assertEqual([item["exp_id"] for item in books["allocations"].values() if item["state"] == "active"], ["exp1"])
        self.assertEqual(books["queue"], [])

        run.answer({"exp_id": "exp1", "endpoint": ENDPOINT}, message="exp.develop_experiment", owner="exp1")
        run.wrap_up("exp1")
        run.answer({"merged_exp_ids": [], "analysis_report": "/tmp/review.md"}, message="se.review_round")
        self.assertEqual(run.state["status"], "STOPPED")
        self.assert_module_calls_closed(run)
        self.assert_no_card_left_behind(run)

    def test_a_stop_withdraws_a_queued_request_and_returns_the_granted_cards(self):
        run = WiredRun(self.base)
        run.to_planning()
        run.plan(wants("first", 2), card("second"))
        self.assertEqual(run.exp("exp2")["step"], "queued")
        queued_request = run.exp("exp2")["request_id"]

        run.stop()
        self.assertEqual((run.state["status"], run.state["stop_reason"]), ("STOPPED", "human_stop"))
        self.assertEqual(
            {key: exp["status"] for key, exp in run.state["experiments"].items()},
            {"exp0": "succeeded", "exp1": "cancelled", "exp2": "cancelled"},
        )
        # exp1 gives its allocation back; exp2 has nothing to give back, so it withdraws its request instead.
        releases = [item.payload for item in run.emitted if item.message_type == "resource.release"]
        self.assertEqual(
            sorted("request_id" if "request_id" in item else "alloc_id" for item in releases),
            ["alloc_id", "alloc_id", "request_id"],
        )
        self.assertEqual([item["request_id"] for item in releases if "request_id" in item], [queued_request])
        self.assert_module_calls_closed(run)
        self.assert_no_card_left_behind(run)

    def test_the_review_window_opens_is_decided_and_times_out(self):
        run = WiredRun(self.base, contract=one_round(review={"window_seconds": 60}))
        first = submit_experience(
            run.workdir, kind="optimization", title="fp16 is enough", content="...", source_role="optimizer"
        )["experience_id"]
        run.to_planning()  # the baseline's finish asks for a review package: one entry is waiting
        requested = [item for item in run.emitted if item.message_type == "experience.review.requested"]
        self.assertEqual([item.payload["exp_ids"] for item in requested], [[first]])
        review_id = requested[0].payload["review_id"]

        run.command(
            "experience.review",
            {"review_id": review_id, "experience_ids": [first], "decision": "reject", "reviewer": "user"},
        )
        self.assertEqual(run.state["experience_reviews"][review_id]["status"], "resolved")
        self.assertEqual([wait["state"] for wait in run.waits("experience.review")], ["answered"])

        second = submit_experience(
            run.workdir, kind="execution", title="warm up first", content="...", source_role="executor"
        )["experience_id"]
        run.plan(card("first"), card("second"))
        run.develop("exp1")
        run.wrap_up("exp1")  # its finish asks for a package again: the second entry opens a new window
        windows = [review for review in run.state["experience_reviews"].values() if review["status"] == "open"]
        self.assertEqual([review["exp_ids"] for review in windows], [[second]])
        run.now += 61.0
        run.wake()  # the window ran out: the entries stay usable in the project, nothing is promoted
        self.assertEqual(run.state["experience_reviews"][windows[0]["review_id"]]["status"], "timed_out")
        self.assertEqual([wait["state"] for wait in run.waits("experience.review.timeout")], ["answered"])
        self.assertEqual(run.emitted_total("experience.review.timed_out"), 1)
        self.assertEqual(run.state["status"], "ACTIVE")

        run.stop()
        self.assertEqual(run.state["status"], "STOPPED")
        self.assert_module_calls_closed(run)
        self.assert_no_card_left_behind(run)


if __name__ == "__main__":
    unittest.main()
