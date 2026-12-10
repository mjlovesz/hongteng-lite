"""Outer loop (DESIGN §20): experience governance, human review, metrics and retirement.

Covers the experience module (three kinds, structured card, two libraries, verdicts, timeout,
metrics). How the workflow wires up the outer loop is covered by `test_flow_machine.py`.
"""

import tempfile
import unittest
from pathlib import Path

from rsi.flow import experience_judge
from rsi.flow.experience import ExperienceStore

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


if __name__ == "__main__":
    unittest.main()


