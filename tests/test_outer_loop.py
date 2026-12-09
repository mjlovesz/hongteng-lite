"""Outer loop (DESIGN §20): experience governance, human review, metrics and retirement.

Covers the experience module (three kinds, structured card, two libraries, verdicts, timeout,
metrics) and the workflow engine wiring (citations, review request, timeout, no inner blocking).
"""

import tempfile
import unittest
from pathlib import Path

from rsi.flow import experience_judge, judge
from rsi.flow.engine import FlowEngine
from rsi.flow.experience import ExperienceStore
from rsi.messages import MessageEnvelope, MessageKind, MessageStatus, ProtocolError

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
    "execution": {"baseline_cards": 2, "experiments_per_round": 1, "max_cycles": 1},
    "review": {"window_seconds": 60, "auto_project_accept": True, "min_citations": 1},
}


def _final_view(qps: float = 150.0) -> dict:
    run = {
        "ok": True,
        "returncode": 0,
        "qps_per_card": qps,
        "ttft_ms": {"p50": 50.0},
        "tpot_ms": {"p50": 10.0},
    }
    return {
        "measured_runs": 2,
        "device_count": 2,
        "endpoint": "http://node-1:8000",
        "points": [{"concurrency": 4, "runs": [dict(run), dict(run)]}],
    }


class ExperienceStoreTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.library = self.base / "library"
        self.store = ExperienceStore(self.base / "workdir", library_root=self.library)

    def tearDown(self):
        self._temporary.cleanup()

    def _submit(self, **kwargs):
        defaults = {
            "kind": "execution",
            "title": "数据集要先软链到 /data",
            "content": "aiperf 找不到数据集时先软链",
            "source_role": "EXEC",
        }
        defaults.update(kwargs)
        return self.store.submit(**defaults)

    def test_kind_is_limited_to_the_three_kinds(self):
        for kind in ("process", "execution", "optimization"):
            self.assertEqual(self._submit(kind=kind)["kind"], kind)
        with self.assertRaises(ValueError):
            self._submit(kind="whatever")

    def test_missing_structured_fields_are_reported_never_invented(self):
        record = self._submit(conclusion="必须软链", reason="aiperf 只认 /data")
        self.assertIn("applies_when", record["incomplete"])
        self.assertIn("valid_until", record["incomplete"])
        self.assertNotIn("conclusion", record["incomplete"])
        self.assertEqual(record["conclusion"], "必须软链")

    def test_project_retrieval_includes_unreviewed_and_hides_rejected(self):
        pending = self._submit(title="未评经验", source_message_id="m1")
        accepted = self._submit(title="已评经验", source_message_id="m2")
        rejected = self._submit(title="被拒经验", source_message_id="m3")
        self.store.review([accepted["experience_id"]], decision="accept", review_id="r1")
        self.store.review([rejected["experience_id"]], decision="reject", review_id="r2")

        visible = self.store.list()
        ids = [item["experience_id"] for item in visible]
        self.assertIn(pending["experience_id"], ids)
        self.assertIn(accepted["experience_id"], ids)
        self.assertNotIn(rejected["experience_id"], ids)
        # Reviewed first, unreviewed flagged.
        self.assertEqual(ids[0], accepted["experience_id"])
        self.assertFalse(visible[0]["unreviewed"])
        self.assertTrue(visible[1]["unreviewed"])
        # Rejected stays on disk (rollback from retrieval, not deletion).
        self.assertEqual(self.store.get(rejected["experience_id"])["status"], "rejected")

    def test_accept_promotes_to_the_shared_library_and_reject_rolls_back(self):
        record = self._submit(source_message_id="m1")
        accepted = self.store.review([record["experience_id"]], decision="accept", review_id="rev-1")
        self.assertEqual(accepted["promoted"], [record["experience_id"]])
        self.assertEqual(self.store.get(record["experience_id"])["shared_status"], "shared")
        self.assertEqual(len(self.store.list_library()), 1)

        rejected = self.store.review([record["experience_id"]], decision="reject", review_id="rev-2")
        self.assertEqual(rejected["withdrawn"], [record["experience_id"]])
        current = self.store.get(record["experience_id"])
        self.assertEqual(current["status"], "rejected")
        self.assertFalse(current["project_visible"])
        self.assertEqual(self.store.list_library(), [])

    def test_retire_archives_without_deleting(self):
        record = self._submit(source_message_id="m1")
        self.store.review([record["experience_id"]], decision="retire", review_id="rev-1")
        current = self.store.get(record["experience_id"])
        self.assertEqual(current["status"], "retired")
        self.assertFalse(current["project_visible"])
        self.assertTrue(Path(current["file_path"]).exists())
        self.assertEqual(self.store.list(), [])

    def test_edit_goes_back_to_review(self):
        record = self._submit(source_message_id="m1")
        self.store.review([record["experience_id"]], decision="accept", review_id="rev-1")
        edited = self.store.review(
            [record["experience_id"]],
            decision="edit",
            review_id="rev-2",
            patch={"conclusion": "软链到 /data 或用 --dataset 绝对路径"},
        )
        current = edited["updated"][0]
        self.assertEqual(current["status"], "pending_review")
        self.assertEqual(current["revision"], 1)
        self.assertEqual(current["shared_status"], "project_only")
        with self.assertRaises(ValueError):
            self.store.review([record["experience_id"]], decision="edit", review_id="rev-3", patch={"status": "accepted"})

    def test_review_is_idempotent_per_review_id_and_decision(self):
        record = self._submit(source_message_id="m1")
        first = self.store.review([record["experience_id"]], decision="accept", review_id="rev-1")
        second = self.store.review([record["experience_id"]], decision="accept", review_id="rev-1")
        self.assertTrue(second.get("duplicate"))
        self.assertEqual(first["updated"][0]["experience_id"], second["updated"][0]["experience_id"])

    def test_timeout_keeps_project_usable_and_never_promotes(self):
        record = self._submit(source_message_id="m1")
        result = self.store.expire_reviews([record["experience_id"]], auto_project_accept=True, review_id="rev-1")
        self.assertEqual(len(result["expired"]), 1)
        current = self.store.get(record["experience_id"])
        self.assertEqual(current["status"], "project_accepted")
        self.assertTrue(current["project_visible"])
        self.assertEqual(current["shared_status"], "project_only")
        self.assertEqual(self.store.list_library(), [])
        self.assertIn(record["experience_id"], [item["experience_id"] for item in self.store.list()])
        # Idempotent: a second timeout changes nothing.
        self.assertEqual(self.store.expire_reviews([record["experience_id"]], review_id="rev-1")["expired"], [])

    def test_timeout_without_auto_accept_only_flags(self):
        record = self._submit(source_message_id="m1")
        self.store.expire_reviews([record["experience_id"]], auto_project_accept=False, review_id="rev-1")
        current = self.store.get(record["experience_id"])
        self.assertEqual(current["status"], "pending_review")
        self.assertTrue(current["review_expired"])
        self.assertEqual(current["shared_status"], "project_only")

    def test_citation_is_idempotent_and_declaration_is_tracked(self):
        first = self._submit(source_message_id="m1")
        self.store.cite(
            run_id="run-1",
            exp_id="exp1",
            role="EXPERIMENTER",
            experience_ids=[first["experience_id"]],
            decision="ADOPT",
            source_message_id="c1",
        )
        duplicate = self.store.cite(
            run_id="run-1",
            exp_id="exp1",
            role="EXPERIMENTER",
            experience_ids=[first["experience_id"]],
            decision="ADOPT",
            source_message_id="c1",
        )
        self.assertTrue(duplicate.get("duplicate"))
        self.store.cite(run_id="run-1", exp_id="exp2", role="EXPERIMENTER", experience_ids=[], source_message_id="c2")
        declarations = experience_judge.citation_declaration_stats(self.store.citations())
        self.assertEqual(declarations["declared"], 1)
        self.assertEqual(declarations["undeclared"], 1)
        self.assertEqual(declarations["undeclared_exp_ids"], ["exp2"])

    def test_metrics_cover_all_three_kinds(self):
        execution = self._submit(kind="execution", source_message_id="m1", tags=["dataset"])
        optimization = self._submit(kind="optimization", source_message_id="m2", title="batch 调大")
        self.store.record_retrieval(hit_ids=[execution["experience_id"], optimization["experience_id"]], actor="SE")
        self.store.record_retrieval(hit_ids=[], actor="SE")
        self.store.cite(
            run_id="run-1",
            exp_id="exp1",
            role="EXPERIMENTER",
            experience_ids=[execution["experience_id"], optimization["experience_id"]],
            decision="REJECT",
            failure_tags=["dataset"],
            source_message_id="c1",
        )
        self.store.misuse(experience_id=optimization["experience_id"], reason="误导", source_message_id="u1")

        snapshot = self.store.metrics()
        self.assertEqual(set(snapshot["by_kind"]), {"execution", "optimization"})
        entry = snapshot["by_entry"][execution["experience_id"]]
        self.assertEqual(entry["hit"]["rate"], 0.5)
        self.assertEqual(entry["adoption"]["rate"], 0.0)
        self.assertEqual(entry["recurrence"]["rate"], 1.0)  # cited, yet the pitfall happened again
        self.assertEqual(snapshot["by_entry"][optimization["experience_id"]]["misuse"]["misuses"], 1)
        # Misuse is explicit only: the rejected experiment does not count as misuse of the execution entry.
        self.assertEqual(entry["misuse"]["misuses"], 0)

    def test_preprocess_reports_incomplete_duplicates_conflicts_and_retirement(self):
        accepted = self._submit(
            kind="optimization",
            title="batch 调大",
            content="batch 调大提升吞吐",
            source_message_id="m1",
            conclusion="batch 越大越好",
            tags=["batch"],
        )
        self.store.review([accepted["experience_id"]], decision="accept", review_id="rev-1")
        self._submit(
            kind="optimization",
            title="batch 调大",
            content="batch 超过 8 会 OOM",
            source_message_id="m2",
            conclusion="batch 超过 8 会 OOM",
            tags=["batch"],
        )
        self._submit(kind="execution", title="数据集要先软链到 /data", source_message_id="m3")
        self._submit(kind="execution", title="数据集要先软链到 /data 目录", source_message_id="m4")

        package = self.store.preprocess(contract=CONTRACT)
        self.assertEqual(package["summary"]["total"], 3)
        self.assertEqual(package["summary"]["duplicate_pairs"], 1)
        self.assertEqual(package["summary"]["conflict_candidates"], 1)
        self.assertTrue(all(item["unreviewed"] for item in package["entries"]))
        self.assertTrue(any(item["incomplete"] for item in package["entries"]))
        conflict = package["conflicts"][0]
        self.assertEqual(conflict["detection"], "heuristic")
        self.assertEqual(conflict["existing_id"], accepted["experience_id"])


class EngineOuterLoopTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.now = 1_000.0
        self.engine = FlowEngine(runs_root=self.base / "runs", clock=lambda: self.now)
        self.workdir = self.base / "workdir"

    def tearDown(self):
        self._temporary.cleanup()

    # -- helpers -------------------------------------------------------

    def _state(self) -> dict:
        return self.engine.get_state("run-1")

    def _complete(self, state: dict, payload: dict) -> list[MessageEnvelope]:
        action = MessageEnvelope.from_dict(next(iter(state["pending_actions"].values())))
        completion = MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED, payload=payload)
        return self.engine.handle(completion)

    def _reply(self, state: dict, request_type: str, payload: dict, *, outer: bool = False) -> list[MessageEnvelope]:
        for token, tag in state["pending_modules"].items():
            request = MessageEnvelope.from_dict(tag["request"])
            if request.message_type == request_type and bool(tag.get("outer")) is outer:
                event = MessageEnvelope(
                    kind=MessageKind.EVENT,
                    message_type=f"{request_type}.reply",
                    run_id=state["run_id"],
                    actor=request.recipient,
                    recipient="workflow",
                    payload={**payload, "call_id": token},
                )
                return self.engine.handle(event)
        raise AssertionError(f"no pending {request_type} (outer={outer})")

    def _command(self, message_type: str, payload: dict, key: str) -> list[MessageEnvelope]:
        return self.engine.handle(
            MessageEnvelope.command(
                run_id="run-1",
                message_type=message_type,
                payload=payload,
                idempotency_key=key,
                actor="mainAgent",
                recipient="workflow",
            )
        )

    def _run_baseline_to_its_end(self, *, declare: bool = True) -> tuple[dict, list[MessageEnvelope]]:
        self.engine.create_and_start(run_id="run-1")
        self._complete(self._state(), {"answers": {"mode": "new", "workdir": str(self.workdir)}})
        self._complete(self._state(), {"output": {"contract": CONTRACT}})
        self._complete(self._state(), {"output": {"ready": True, "eval_env_file": "/tmp/eval_env.yaml"}})
        self._reply(self._state(), "resource.update", {"machines": CONTRACT["environment"]["machines"], "capacity": {"cards": 2}})
        self._reply(
            self._state(),
            "resource.apply",
            {"status": "granted", "allocation": {"alloc_id": "a1", "cards": ["card-0", "card-1"], "card_count": 2, "state": "active"}},
        )
        self._complete(self._state(), {"output": {"exp_id": "exp0", "exp_dir": str(self.workdir / "exp0")}})
        baseline_output = {"exp_id": "exp0", "endpoint": "http://node-1:8000", "concurrencies": [1, 4]}
        if declare:
            baseline_output["cited_experiences"] = ["expdoc-a"]
        self._complete(self._state(), {"output": baseline_output})
        self._reply(self._state(), "eval.final", _final_view())
        wrap_up = {"output": {"exp_id": "exp0", "result_md": "RESULT.md", "service_stopped": True,
                              "failure_tags": ["dataset"]}}
        if declare:
            wrap_up["output"]["cited_experiences"] = ["expdoc-a"]
        self._complete(self._state(), wrap_up)
        outbound = self._reply(self._state(), "resource.release", {})
        return self._state(), outbound

    # -- tests ---------------------------------------------------------

    def test_finishing_an_experiment_reports_citations_and_asks_for_a_review_package(self):
        state, outbound = self._run_baseline_to_its_end()
        types = [item.message_type for item in outbound]
        self.assertIn("experience.cite", types)
        self.assertIn("experience.preprocess", types)

        cite = next(item for item in outbound if item.message_type == "experience.cite")
        self.assertEqual(cite.recipient, state["roles"]["experience_module"])
        self.assertEqual(cite.payload["experience_ids"], ["expdoc-a"])
        self.assertTrue(cite.payload["declared"])
        self.assertEqual(cite.payload["failure_tags"], ["dataset"])

        # The outer calls are pending but never hold the run back: the baseline already ended.
        self.assertEqual(state["status"], "STOPPED")
        outer = [tag for tag in state["pending_modules"].values() if tag.get("outer")]
        self.assertEqual(len(outer), 2)

    def test_undeclared_citations_are_reported_not_invented(self):
        state, outbound = self._run_baseline_to_its_end(declare=False)
        cite = next(item for item in outbound if item.message_type == "experience.cite")
        self.assertEqual(cite.payload["experience_ids"], [])
        self.assertFalse(cite.payload["declared"])
        self.assertFalse(state["experiments"]["exp0"].get("citations_declared"))
        report = self.engine._citation_report(state)
        self.assertEqual(report["undeclared"], 1)
        self.assertEqual(report["undeclared_exp_ids"], ["exp0"])

    def test_review_package_reply_notifies_the_human_without_blocking(self):
        state, _ = self._run_baseline_to_its_end()
        outbound = self._reply(
            state,
            "experience.preprocess",
            {
                "review_id": "rev-1",
                "entry_ids": ["expdoc-a", "expdoc-b"],
                "summary": {"total": 2},
                "detail_path": "/tmp/rev-1.json",
                "trigger": {"exp_id": "exp0"},
            },
            outer=True,
        )
        event = next(item for item in outbound if item.message_type == "experience.review.requested")
        self.assertEqual(event.kind, MessageKind.EVENT)
        self.assertEqual(event.recipient, state["roles"]["coordinator"])
        self.assertEqual(event.payload["exp_ids"], ["expdoc-a", "expdoc-b"])
        self.assertEqual(event.payload["how_to_decide"]["command"], "experience.review")

        review = self._state()["experience_reviews"]["rev-1"]
        self.assertEqual(review["status"], "open")
        self.assertEqual(review["deadline"], self.now + 60)

    def test_review_window_timeout_keeps_entries_project_only(self):
        state, _ = self._run_baseline_to_its_end()
        self._reply(
            state,
            "experience.preprocess",
            {"review_id": "rev-1", "entry_ids": ["expdoc-a"]},
            outer=True,
        )
        self.now += 61
        outbound = self._command("workflow.wake", {}, "wake-1")
        timeout = next(item for item in outbound if item.message_type == "experience.review.timeout")
        self.assertEqual(timeout.payload["experience_ids"], ["expdoc-a"])
        self.assertTrue(timeout.payload["auto_project_accept"])
        self.assertTrue(any(item.message_type == "experience.review.timed_out" for item in outbound))
        self.assertEqual(self._state()["experience_reviews"]["rev-1"]["status"], "timed_out")

        # A second wake does not send the timeout again.
        again = self._command("workflow.wake", {}, "wake-2")
        self.assertFalse(any(item.message_type == "experience.review.timeout" for item in again))

    def test_human_verdict_is_forwarded_and_closes_the_review(self):
        state, _ = self._run_baseline_to_its_end()
        self._reply(
            state,
            "experience.preprocess",
            {"review_id": "rev-1", "entry_ids": ["expdoc-a"]},
            outer=True,
        )
        outbound = self._command(
            "experience.review",
            {"review_id": "rev-1", "decision": "accept", "experience_ids": ["expdoc-a"]},
            "decide-1",
        )
        forwarded = next(item for item in outbound if item.message_type == "experience.review")
        self.assertEqual(forwarded.recipient, state["roles"]["experience_module"])
        self.assertEqual(forwarded.payload["decision"], "accept")
        review = self._state()["experience_reviews"]["rev-1"]
        self.assertEqual(review["status"], "resolved")

    def test_human_can_ask_for_every_unreviewed_experience(self):
        self._run_baseline_to_its_end()
        outbound = self._command("experience.review.request", {}, "ask-1")
        request = next(item for item in outbound if item.message_type == "experience.preprocess")
        self.assertEqual(request.payload["scope"], "all")
        self.assertEqual(request.payload["trigger"]["source"], "human")

    def test_driver_knocks_when_the_review_window_expires_even_after_the_run_ended(self):
        from rsi.flow.driver import review_due_run_ids

        state, _ = self._run_baseline_to_its_end()
        self._reply(
            state,
            "experience.preprocess",
            {"review_id": "rev-1", "entry_ids": ["expdoc-a"]},
            outer=True,
        )
        runs_root = self.base / "runs"
        self.assertEqual(state["status"], "STOPPED")
        self.assertEqual(review_due_run_ids(runs_root, now=self.now), [])
        self.assertEqual(review_due_run_ids(runs_root, now=self.now + 61), ["run-1"])

    def test_review_command_validates_its_payload(self):
        self._run_baseline_to_its_end()
        with self.assertRaises(Exception):
            self._command("experience.review", {"decision": "accept", "experience_ids": []}, "bad-1")
        with self.assertRaises(Exception):
            self._command("experience.review", {"decision": "maybe", "experience_ids": ["x"]}, "bad-2")


class WorkspaceSelectTests(unittest.TestCase):
    """The engine validates the workdir answers; looking at the directory is the agent's job."""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.engine = FlowEngine(runs_root=self.base / "runs")
        self._runs = 0

    def tearDown(self):
        self._temporary.cleanup()

    def _answer(self, answers: dict) -> dict:
        self._runs += 1
        run_id = f"run-{self._runs}"
        self.engine.create_and_start(run_id=run_id)
        state = self.engine.get_state(run_id)
        action = MessageEnvelope.from_dict(next(iter(state["pending_actions"].values())))
        self.engine.handle(
            MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED, payload={"answers": answers})
        )
        return self.engine.get_state(run_id)

    def test_reported_scan_is_kept_as_is_and_never_reprobed(self):
        state = self._answer(
            {
                "mode": "existing",
                "workdir": str(self.base / "does-not-exist"),
                "existing_files": ["contract.yaml", "cycles"],
                "existing_contract": {"project": {"name": "demo"}},
            }
        )
        self.assertEqual(state["workspace_mode"], "existing")
        self.assertEqual(state["workspace_scan"]["existing_files"], ["contract.yaml", "cycles"])
        self.assertEqual(state["workspace_scan"]["existing_contract"], {"project": {"name": "demo"}})
        # The engine no longer touches the filesystem to check the agent's claim.
        self.assertFalse((self.base / "does-not-exist").exists())
        self.assertEqual(state["stage"], "ALIGN_CONTRACT")

    def test_new_workdir_is_not_created_by_the_engine(self):
        target = self.base / "brand-new"
        state = self._answer({"mode": "new", "workdir": str(target), "existing_files": []})
        self.assertEqual(state["workspace_mode"], "new")
        self.assertFalse(target.exists())  # the agent does mkdir -p, not the engine

    def test_missing_mode_follows_the_reported_listing(self):
        self.assertEqual(self._answer({"workdir": "/tmp/x", "existing_files": ["a"]})["workspace_mode"], "existing")
        self.assertEqual(self._answer({"workdir": "/tmp/y", "existing_files": []})["workspace_mode"], "new")

    def test_malformed_answers_are_rejected(self):
        with self.assertRaises(ProtocolError):
            self._answer({"mode": "existing", "workdir": ""})
        with self.assertRaises(ProtocolError):
            self._answer({"mode": "sideways", "workdir": "/tmp/x"})
        with self.assertRaises(ProtocolError):
            self._answer({"mode": "existing", "workdir": "/tmp/x", "existing_files": "not-a-list"})
        with self.assertRaises(ProtocolError):
            self._answer({"mode": "existing", "workdir": "/tmp/x", "existing_contract": "not-an-object"})


if __name__ == "__main__":
    unittest.main()


class ModuleFailureTests(unittest.TestCase):
    """A module that understood the call but could not carry it out must answer, not vanish."""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.base = Path(self._temporary.name)
        self.workdir = self.base / "workdir"
        self.workdir.mkdir()
        self.engine = FlowEngine(runs_root=self.base / "runs")
        self.engine.create_and_start(run_id="run-1")
        self._answer_select()
        self._answer({"output": {"contract": CONTRACT}})
        self._answer({"output": {"ready": True, "eval_env_file": str(self.workdir / "eval_env.yaml")}})
        self._reply_resource("resource.update")
        self._reply_resource("resource.apply")
        self._answer({"output": {"exp_id": "exp0", "exp_dir": str(self.workdir / "exp0")}})
        self._answer({"output": {"exp_id": "exp0", "endpoint": "http://node-1:8000", "concurrencies": [1, 4],
                                 "cited_experiences": [], "failure_tags": []}})

    def tearDown(self):
        self._temporary.cleanup()

    # -- helpers -------------------------------------------------------

    def _state(self) -> dict:
        return self.engine.get_state("run-1")

    def _answer(self, payload: dict) -> list[MessageEnvelope]:
        state = self._state()
        action = MessageEnvelope.from_dict(next(iter(state["pending_actions"].values())))
        return self.engine.handle(
            MessageEnvelope.completion(action, actor=action.recipient, status=MessageStatus.SUCCEEDED, payload=payload)
        )

    def _answer_select(self) -> None:
        state = self._state()
        action = MessageEnvelope.from_dict(next(iter(state["pending_actions"].values())))
        self.engine.handle(
            MessageEnvelope.completion(
                action, actor=action.recipient, status=MessageStatus.SUCCEEDED,
                payload={"answers": {"mode": "new", "workdir": str(self.workdir), "existing_files": [], "existing_contract": None}},
            )
        )

    def _request(self, message_type: str) -> tuple[str, MessageEnvelope]:
        for token, tag in self._state()["pending_modules"].items():
            request = MessageEnvelope.from_dict(tag["request"])
            if request.message_type == message_type:
                return token, request
        raise AssertionError(f"no pending {message_type}")

    def _reply_resource(self, message_type: str) -> None:
        from rsi.flow import resource as resource_module
        from rsi.handler import HandlerContext
        from rsi.mailbox import FileMailbox
        from rsi.post_send import MessageBus

        token, request = self._request(message_type)
        bus = MessageBus(self.base / "msg", config_file=self.base / "handlers.json")
        context = HandlerContext(bus=bus, mailbox=FileMailbox(self.base / "msg"), recipient=request.recipient,
                                source=request, settings={}, config_file=self.base / "handlers.json", attempt=1)
        for message in resource_module.handle(request, context).outbound:
            self.engine.handle(message)

    def _fail(self, message_type: str, error: str) -> list[MessageEnvelope]:
        """Deliver what handler_worker sends when a module raises ModuleFailure."""
        token, request = self._request(message_type)
        return self.engine.handle(
            MessageEnvelope(
                kind=MessageKind.EVENT,
                message_type=f"{message_type}.failed",
                run_id="run-1",
                actor=request.recipient,
                recipient="workflow",
                payload={"call_id": token, "error": error, "error_type": "ModuleFailure"},
            )
        )

    # -- tests ---------------------------------------------------------

    def test_failed_measurement_never_leaves_the_run_waiting(self):
        self.assertEqual(self._state()["experiments"]["exp0"]["step"], "final")
        self._fail("eval.final", "aiperf: connection refused")
        state = self._state()
        work = state["experiments"]["exp0"]
        self.assertEqual(work["final_status"], "failed")
        self.assertIn("aiperf: connection refused", work["error"])
        self.assertEqual(state["pending_modules"], {})  # nothing left hanging
        self.assertEqual([a.payload.get("operation") for a in
                          [MessageEnvelope.from_dict(v) for v in state["pending_actions"].values()]], ["wrap_up"])

    def test_failed_experiment_winds_down_and_gives_the_cards_back(self):
        self._fail("eval.final", "aiperf: connection refused")
        self._answer({"output": {"exp_id": "exp0", "result_md": "RESULT.md", "service_stopped": True,
                                 "cited_experiences": [], "failure_tags": []}})
        self._reply_resource("resource.release")  # the cards go back before the work is done
        state = self._state()
        work = state["experiments"]["exp0"]
        self.assertEqual(work["status"], "failed")
        self.assertEqual((work.get("allocation") or {}).get("state"), "released")
        # A failed baseline cannot be built on, so the run itself fails — but it does not hang.
        self.assertEqual(state["status"], "FAILED")
        # Nothing inner is left waiting; only the outer loop may still be in flight.
        self.assertFalse([t for t, v in state["pending_modules"].items() if not v.get("outer")])

    def test_outer_loop_failure_never_holds_the_inner_loop_back(self):
        # Bring the work to its end so the outer loop is really called.
        self._fail("eval.final", "aiperf: connection refused")
        self._answer({"output": {"exp_id": "exp0", "result_md": "RESULT.md", "service_stopped": True,
                                 "cited_experiences": ["expdoc-a"], "failure_tags": []}})
        self._reply_resource("resource.release")
        state = self._state()
        outer = {t: v for t, v in state["pending_modules"].items() if v.get("outer")}
        self.assertTrue(outer, "the outer loop should have been called")
        self.assertEqual(state["status"], "FAILED")  # the baseline failed; the run is over

        before = state["experiments"]["exp0"]["status"]
        for token, tag in outer.items():
            request = MessageEnvelope.from_dict(tag["request"])
            self.engine.handle(
                MessageEnvelope(kind=MessageKind.EVENT, message_type=f"{request.message_type}.failed", run_id="run-1",
                                actor=request.recipient, recipient="workflow",
                                payload={"call_id": token, "error": "library not configured", "error_type": "ModuleFailure"})
            )
        after = self._state()
        self.assertEqual(after["status"], "FAILED")  # unchanged: governance never gates the run
        self.assertEqual(after["experiments"]["exp0"]["status"], before)
        self.assertFalse([t for t, v in after["pending_modules"].items() if not v.get("outer")])

    def test_worker_answers_a_module_failure_instead_of_dead_lettering(self):
        from rsi.handler import ModuleFailure
        from rsi.handler_worker import _failure_envelope

        request = MessageEnvelope.command(run_id="run-1", message_type="eval.final", payload={"call_id": "run-1:m3", "exp_id": "exp0"},
                                          idempotency_key="k", actor="workflow", recipient="eval")
        reply = _failure_envelope(request, ModuleFailure("aiperf: connection refused"))
        self.assertEqual(reply.kind, MessageKind.EVENT)
        self.assertEqual(reply.message_type, "eval.final.failed")
        self.assertEqual(reply.recipient, "workflow")
        self.assertEqual(reply.payload["call_id"], "run-1:m3")
        self.assertEqual(reply.payload["error"], "aiperf: connection refused")
        self.assertEqual(reply.causation_id, request.message_id)
