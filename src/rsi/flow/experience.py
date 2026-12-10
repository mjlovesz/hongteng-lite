"""文件职责：按 kind 分目录存取经验 Markdown，并治理经验的评审、指标与共享库提升/回退。

Dedicated experience intake, governance & storage module (`experience`).

职责范围（只管经验的存取与治理，自己的数据自己存）：
- 管：接收任何角色发来的经验（三类 `kind`，按 kind 分目录存 Markdown，默认 `pending_review`）、
  按 kind / 轮次 / 状态查询、结构化字段与 `incomplete` 标记、检索 / 引用 / 误用事件、
  预处理评审包、四指标快照、人评裁决（accept / reject / retire / edit）、超时、
  向 hongteng 共享库提升与从共享库回退。
- 不管：经验是谁、在哪一步产生的，内容好坏；不参与流程状态机决策；不替外环做人评；
  **不改 skills**（流程改进类只存提案，落盘属三期）。

两个库（§20.5）：
- 项目经验库 `<workdir>/experiences/`：项目内立即可用，含未评条目。
- hongteng 共享库 `skills/knowledge/experience-library/`（由 `library_root` 指定）：只收 `accepted`。

三条硬边界（§20.1）：流程改进类不自动改 skills；**超时永不提升**；引用必须显式声明
（未声明的实验不计入任何指标）。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from .. import simpleyaml as yaml
from ..handler import HandlerContext, HandlerResult, ModuleFailure, PermanentMessageError
from ..messages import MessageEnvelope, new_id, utc_now
from ..filelock import FileLock
from .common import atomic_write, reply_envelope
from .experience_judge import (
    conflict_candidates,
    duplicate_candidates,
    experience_metrics,
    review_thresholds,
)

EXPERIENCES_DIRNAME = "experiences"
INDEX_FILENAME = ".source_index.json"
REVIEWS_FILENAME = ".reviews.json"
EVENTS_DIRNAME = ".events"
REVIEWS_DIRNAME = ".reviews"
RETRIEVALS_EVENT = "retrievals.jsonl"
CITATIONS_EVENT = "citations.jsonl"
MISUSES_EVENT = "misuses.jsonl"

# The three kinds of experience (DESIGN §20.2); anything else is rejected.
KINDS = ("process", "execution", "optimization")
STATUSES = ("pending_review", "project_accepted", "accepted", "rejected", "retired")
VALID_STATUSES = STATUSES  # kept for callers of the previous name
# Retrievable inside the project: unreviewed entries included, for all three kinds alike.
PROJECT_VISIBLE_STATUSES = ("pending_review", "project_accepted", "accepted")
# Not judged by a human yet (a timed-out entry is still unreviewed).
UNREVIEWED_STATUSES = ("pending_review", "project_accepted")
REVIEW_DECISIONS = ("accept", "reject", "retire", "edit", "skip")
# The structured experience card; a missing field is reported as `incomplete`, never invented.
STRUCTURED_FIELDS = (
    "conclusion",
    "reason",
    "evidence",
    "applies_when",
    "not_applies_when",
    "source",
    "owner",
    "valid_until",
)
_EDITABLE_FIELDS = ("title", "content", "tags", "metadata", *STRUCTURED_FIELDS)


class ExperienceStore:
    """按 kind 分开存放经验，并提供查询、评审与提升等治理操作。

    Stores, queries and governs experiences separated by kind.
    """

    def __init__(self, workdir: str | Path, *, library_root: str | Path | None = None) -> None:
        """初始化存储根目录（<workdir>/experiences，不存在则创建）并记下可选的共享库路径。"""
        self.workdir = Path(workdir)
        self.root = self.workdir / EXPERIENCES_DIRNAME
        self.root.mkdir(parents=True, exist_ok=True)
        # The shared hongteng library; without it an accepted entry simply stays project-only.
        self.library_root = Path(library_root) if library_root else None

    def unreadable_files(self) -> list[str]:
        """列出存在但解析失败的经验文件，供 handler 上报“有文件损坏”。

        Experience files that exist but cannot be parsed.

        Every query skips these silently, which would make a broken entry look like it was
        never written. The handler reports them so the user knows something is damaged.
        """
        broken: list[str] = []
        if not self.root.exists():
            return broken
        for folder in sorted(self.root.iterdir()):
            if not folder.is_dir():
                continue
            for file in sorted(folder.glob("*.md")):
                try:
                    self._load(file)
                except (ValueError, OSError):
                    broken.append(str(file))
        return broken

    # ------------------------------------------------------------------
    # Intake
    # ------------------------------------------------------------------

    def submit(
        self,
        *,
        kind: str,
        title: str,
        content: str,
        source_role: str,
        run_id: str | None = None,
        cycle: int = 0,
        exp_id: str | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        source_message_id: str | None = None,
        conclusion: str | None = None,
        reason: str | None = None,
        evidence: Any = None,
        applies_when: str | None = None,
        not_applies_when: str | None = None,
        source: str | None = None,
        owner: str | None = None,
        valid_until: str | None = None,
    ) -> dict[str, Any]:
        """接收并校验一条新经验，落盘为 Markdown 且状态置为 pending_review。

        做法：先校验 kind/title/content/source_role 并按来源消息去重，再组装记录、计算 incomplete、保存文件并更新来源索引。

        Accept a new experience entry and persist it as Markdown with status=pending_review.
        """
        normalized_kind = str(kind or "").strip().lower()
        if normalized_kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("title must be a non-empty string")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string")
        if not isinstance(source_role, str) or not source_role.strip():
            raise ValueError("source_role must be a non-empty string")

        if source_message_id:
            existing = self.find_by_source_message(source_message_id)
            if existing is not None:
                return existing

        record: dict[str, Any] = {
            "experience_id": new_id("expdoc"),
            "kind": normalized_kind,
            "title": title.strip(),
            "source_role": source_role.strip(),
            "run_id": run_id or "",
            "cycle": int(cycle),
            "exp_id": exp_id or "",
            "tags": [str(tag) for tag in (tags or [])],
            "status": "pending_review",
            "project_visible": True,
            "shared_status": "project_only",
            "created_at": utc_now(),
            "source_message_id": source_message_id or "",
            "metadata": dict(metadata or {}),
            "conclusion": conclusion or "",
            "reason": reason or "",
            "evidence": evidence if evidence is not None else "",
            "applies_when": applies_when or "",
            "not_applies_when": not_applies_when or "",
            "source": source or "",
            "owner": owner or "",
            "valid_until": valid_until or "",
            "revision": 0,
            "reviewer": "",
            "reviewed_at": "",
            "review_id": "",
            "review_expired": False,
            "promotion": {"status": "not_promoted", "reason": "pending_review"},
            "content": content.strip(),
        }
        record["incomplete"] = self._incomplete_fields(record)
        path = self._save(record)
        record["file_path"] = str(path)
        if source_message_id:
            self._index_put(source_message_id, record["experience_id"], normalized_kind)
        return record

    def find_by_source_message(self, source_message_id: str) -> dict[str, Any] | None:
        """按来源消息 id 从索引查经验，索引未命中或文件失效时退化为全盘扫描。

        Look up an experience by its originating message id via the index file.
        """
        entry = self._index_read().get(source_message_id)
        if entry:
            path = self.root / str(entry.get("kind") or "") / f"{entry.get('experience_id')}.md"
            if path.exists():
                try:
                    return self._load(path)
                except ValueError:
                    pass
        return self._scan_for_source_message(source_message_id)

    def rebuild_index(self) -> dict[str, str]:
        """扫描全部经验 Markdown，重建“来源消息 id → 经验”索引文件。

        做法：遍历各 kind 目录加载文件、取 source_message_id 建立映射，解析失败的文件计入 skipped。

        Rebuild the source-message index from the stored Markdown files.
        """
        mapping: dict[str, dict[str, str]] = {}
        skipped: list[str] = []
        for folder in sorted(self.root.iterdir()):
            if not folder.is_dir():
                continue
            for file in sorted(folder.glob("*.md")):
                try:
                    item = self._load(file)
                except ValueError:
                    skipped.append(str(file))
                    continue
                source_id = str(item.get("source_message_id") or "")
                if source_id:
                    mapping[source_id] = {"experience_id": item["experience_id"], "kind": item["kind"]}
        with FileLock(self._index_lock_path()):
            atomic_write(self._index_path(), json.dumps(mapping, ensure_ascii=False, indent=2, sort_keys=True))
        return {"indexed": str(len(mapping)), "skipped": str(len(skipped))}

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def get(self, experience_id: str) -> dict[str, Any]:
        """按经验 id 在各 kind 目录中找到文件并加载，找不到时抛 FileNotFoundError。"""
        path = self._find_file(experience_id)
        if path is None:
            raise FileNotFoundError(f"experience not found: {experience_id}")
        return self._load(path)

    def list(
        self,
        *,
        kind: str | None = None,
        cycle: int | None = None,
        statuses: tuple[str, ...] | list[str] | None = None,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        """按 kind、轮次和状态查询经验，默认只返回项目可见条目（含未评审的）。

        做法：先定下允许的状态集与要扫的目录，逐个加载并按轮次、状态过滤，再给非 accepted 条目打上 unreviewed 标记并排序（已评审在前）。

        Query stored experiences; used by agents for recall and by the outer loop for review.

        By default only project-visible entries are returned (unreviewed ones included, for all
        three kinds): `rejected` and `retired` stay out of retrieval. Reviewed entries come
        first, unreviewed ones after them and carry `unreviewed: true`.
        """
        if statuses is not None:
            allowed: set[str] | None = {str(item) for item in statuses}
        elif include_hidden:
            allowed = None
        else:
            allowed = set(PROJECT_VISIBLE_STATUSES)
        dirs = [self.root / str(kind).strip().lower()] if kind else [p for p in sorted(self.root.iterdir()) if p.is_dir()]
        results: list[dict[str, Any]] = []
        for folder in dirs:
            if not folder.exists():
                continue
            for file in sorted(folder.glob("*.md")):
                try:
                    item = self._load(file)
                except ValueError:
                    continue
                if cycle is not None and int(item.get("cycle", -1)) != int(cycle):
                    continue
                if allowed is not None and item.get("status") not in allowed:
                    continue
                results.append(item)
        for item in results:
            item["unreviewed"] = item.get("status") != "accepted"
        results.sort(key=lambda item: (1 if item["unreviewed"] else 0, str(item.get("created_at") or "")))
        return results

    def outer_loop_inbox(self, *, cycle: int | None = None) -> list[dict[str, Any]]:
        """返回所有尚未经人评的条目（含评审超时的），供外环评审收件箱使用。

        Every entry a human has not judged yet (timed-out ones included).
        """
        return self.list(cycle=cycle, statuses=UNREVIEWED_STATUSES)

    def list_library(self) -> list[dict[str, Any]]:
        """列出共享库中状态为 accepted 的经验条目，未配置或共享库不存在时返回空列表。

        Entries currently promoted to the shared library (only `accepted` ones count).
        """
        if self.library_root is None or not self.library_root.exists():
            return []
        items: list[dict[str, Any]] = []
        for folder in sorted(self.library_root.iterdir()):
            if not folder.is_dir():
                continue
            for file in sorted(folder.glob("*.md")):
                try:
                    item = self._load(file)
                except ValueError:
                    continue
                if item.get("status") == "accepted":
                    items.append(item)
        return items

    # ------------------------------------------------------------------
    # Events: retrievals (hit rate), citations (adoption / recurrence), misuse
    # ------------------------------------------------------------------

    def record_retrieval(
        self,
        *,
        hit_ids: list[str],
        actor: str = "",
        run_id: str = "",
        kind: str | None = None,
        cycle: int | None = None,
        statuses: list[str] | None = None,
    ) -> dict[str, Any]:
        """记下一次 experience.list 检索事件：问了什么条件、命中了哪些经验 id。

        Remember one `experience.list` call: what was asked and what came back.
        """
        event = {
            "event_id": new_id("retr"),
            "at": utc_now(),
            "actor": actor,
            "run_id": run_id,
            "kind": kind or "",
            "cycle": cycle,
            "statuses": list(statuses) if statuses else None,
            "hit_ids": [str(item) for item in hit_ids],
        }
        self._append_event(RETRIEVALS_EVENT, event)
        return event

    def cite(
        self,
        *,
        run_id: str,
        exp_id: str,
        role: str,
        experience_ids: list[str],
        decision: str | None = None,
        failure_tags: list[str] | None = None,
        source_message_id: str | None = None,
    ) -> dict[str, Any]:
        """登记某次实验实际引用了哪些经验（检索不等于引用），同一来源消息或同一 run/exp/role 只记一次。

        做法：先按 dedupe_key 在已有引用事件中查重并直接返回旧事件，未命中才追加新的引用事件。

        Register that a run actually used these experiences (retrieval is not citation).

        Idempotent: the same source message, or the same run/exp/role triple when there is no
        message id, is recorded once.
        """
        ids = [str(item) for item in experience_ids if str(item).strip()]
        dedupe_key = source_message_id or f"{run_id}:{exp_id}:{role}"
        for existing in self.citations():
            if existing.get("dedupe_key") == dedupe_key:
                return {**existing, "duplicate": True}
        event = {
            "event_id": new_id("cite"),
            "at": utc_now(),
            "dedupe_key": dedupe_key,
            "source_message_id": source_message_id or "",
            "run_id": run_id,
            "exp_id": exp_id,
            "role": role,
            "experience_ids": ids,
            "declared": bool(ids),
            "decision": str(decision).strip().upper() if decision else None,
            "failure_tags": [str(tag) for tag in (failure_tags or [])],
        }
        self._append_event(CITATIONS_EVENT, event)
        return event

    def misuse(
        self,
        *,
        experience_id: str,
        reason: str,
        reporter: str = "",
        run_id: str = "",
        exp_id: str = "",
        source_message_id: str | None = None,
    ) -> dict[str, Any]:
        """把一条经验标记为误导或不适用，是误用率的唯一来源。

        做法：校验 reason 非空且经验确实存在，按 dedupe_key 查重后追加一条误用事件。

        Flag an experience as misleading or inapplicable (the only source of the misuse rate).
        """
        if not str(reason or "").strip():
            raise ValueError("misuse requires a non-empty reason")
        self.get(experience_id)  # must exist
        dedupe_key = source_message_id or f"{experience_id}:{run_id}:{exp_id}:{reporter}"
        for existing in self.misuses():
            if existing.get("dedupe_key") == dedupe_key:
                return {**existing, "duplicate": True}
        event = {
            "event_id": new_id("misuse"),
            "at": utc_now(),
            "dedupe_key": dedupe_key,
            "source_message_id": source_message_id or "",
            "experience_id": experience_id,
            "reason": str(reason).strip(),
            "reporter": reporter,
            "run_id": run_id,
            "exp_id": exp_id,
        }
        self._append_event(MISUSES_EVENT, event)
        return event

    def retrievals(self) -> list[dict[str, Any]]:
        """读取全部检索事件。"""
        return self._read_events(RETRIEVALS_EVENT)

    def citations(self) -> list[dict[str, Any]]:
        """读取全部引用事件。"""
        return self._read_events(CITATIONS_EVENT)

    def misuses(self) -> list[dict[str, Any]]:
        """读取全部误用事件。"""
        return self._read_events(MISUSES_EVENT)

    # ------------------------------------------------------------------
    # Metrics and preprocessing
    # ------------------------------------------------------------------

    def metrics(
        self,
        *,
        now: str | None = None,
        contract: dict[str, Any] | None = None,
        thresholds: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """给出四指标（逐条目与按 kind）、过期情况与退休建议的快照。

        做法：取出全部条目和三套事件列表，交给 experience_metrics 计算，门槛缺省时取契约 review 段。

        Snapshot of the four metrics (per entry and per kind), expiry and retirement advice.
        """
        entries = self.list(include_hidden=True)
        return experience_metrics(
            entries,
            self.retrievals(),
            self.citations(),
            self.misuses(),
            now=now,
            contract=contract,
            thresholds=thresholds or (review_thresholds(contract) if contract else None),
        )

    def preprocess(
        self,
        *,
        scope: str = "all",
        new_ids: list[str] | None = None,
        contract: dict[str, Any] | None = None,
        thresholds: dict[str, Any] | None = None,
        now: str | None = None,
        trigger: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """为所有未评审条目生成人评评审包：结构化检查、重复/冲突候选、指标与退休建议。

        做法：分别取未评审、已接受和全部条目，算出指标与重复/冲突候选，再逐条组装条目详情与汇总统计。

        Build the review package for every unreviewed entry.

        Structured check, duplicate and conflict candidates, the four metrics and retirement
        suggestions. Nothing is invented: a missing structured field is reported as
        `incomplete`, and a conflict is a *candidate* for the human to rule on.
        """
        unreviewed = self.list(statuses=UNREVIEWED_STATUSES)
        accepted = self.list(statuses=("accepted",))
        everything = self.list(include_hidden=True)
        retrievals, citations, misuses = self.retrievals(), self.citations(), self.misuses()
        limits = thresholds or review_thresholds(contract)
        snapshot = experience_metrics(
            everything,
            retrievals,
            citations,
            misuses,
            now=now,
            contract=contract,
            thresholds=limits,
        )
        duplicates = duplicate_candidates(unreviewed)
        conflicts = conflict_candidates(unreviewed, accepted)
        suggestions = {item["experience_id"]: item for item in snapshot["retire_suggestions"]}
        new = {str(item) for item in (new_ids or [])}

        entries: list[dict[str, Any]] = []
        for item in unreviewed:
            experience_id = str(item["experience_id"])
            entries.append(
                {
                    "experience_id": experience_id,
                    "kind": item["kind"],
                    "title": item["title"],
                    "status": item["status"],
                    "unreviewed": True,
                    "new": experience_id in new,
                    "source_role": item.get("source_role"),
                    "run_id": item.get("run_id"),
                    "exp_id": item.get("exp_id"),
                    "tags": item.get("tags") or [],
                    "created_at": item.get("created_at"),
                    "content": item.get("content"),
                    "structured": {field: item.get(field) for field in STRUCTURED_FIELDS},
                    "incomplete": item.get("incomplete") or [],
                    "duplicates": [
                        pair["ids"][0] if pair["ids"][1] == experience_id else pair["ids"][1]
                        for pair in duplicates
                        if experience_id in pair["ids"]
                    ],
                    "conflicts": [
                        {"existing_id": conflict["existing_id"], "reason": conflict["reason"]}
                        for conflict in conflicts
                        if conflict["new_id"] == experience_id
                    ],
                    "metrics": snapshot["by_entry"].get(experience_id),
                    "retire_suggestion": suggestions.get(experience_id),
                }
            )

        by_kind: dict[str, int] = {}
        for item in entries:
            by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
        return {
            "generated_at": now or utc_now(),
            "scope": scope,
            "trigger": trigger or {},
            "thresholds": limits,
            "entries": entries,
            "summary": {
                "total": len(entries),
                "by_kind": by_kind,
                "incomplete": sum(1 for item in entries if item["incomplete"]),
                "duplicate_pairs": len(duplicates),
                "conflict_candidates": len(conflicts),
                "retire_suggestions": len(suggestions),
            },
            "duplicates": duplicates,
            "conflicts": conflicts,
            "retire_suggestions": list(suggestions.values()),
            "metrics": {
                "by_kind": snapshot["by_kind"],
                "totals": snapshot["totals"],
                "declarations": snapshot["declarations"],
            },
            "library": {
                "root": str(self.library_root) if self.library_root else None,
                "shared_entries": len(self.list_library()),
            },
        }

    def save_review_package(self, package: dict[str, Any]) -> Path:
        """把完整评审包写到 experiences/.reviews/<review_id>.json，让信箱载荷保持精简。

        Persist a full review package next to the experiences (mailbox payloads stay small).
        """
        review_id = str(package.get("review_id") or new_id("review"))
        target = self.root / REVIEWS_DIRNAME / f"{review_id}.json"
        return atomic_write(target, json.dumps(package, ensure_ascii=False, indent=2, sort_keys=True))

    # ------------------------------------------------------------------
    # Human review: decisions, promotion to the shared library, rollback
    # ------------------------------------------------------------------

    def review(
        self,
        experience_ids: list[str],
        *,
        decision: str,
        reviewer: str = "user",
        review_id: str | None = None,
        patch: dict[str, Any] | None = None,
        library_root: str | Path | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """执行人评裁决 accept / reject / retire / edit，并同步共享库副本的写入或撤回。

        做法：校验 decision、按 review_id+decision 幂等查重，然后逐条套用裁决、保存记录并汇总提升/撤回/跳过情况。

        Apply a human verdict: accept / reject / retire / edit.

        - `accept`  -> accepted, promoted to the hongteng library (when one is configured).
        - `reject`  -> rejected, dropped from project retrieval (rollback), withdrawn from the library.
        - `retire`  -> retired, archived (never deleted) and out of retrieval.
        - `edit`    -> patched, back to pending_review for a fresh human verdict.

        Idempotent on `review_id + decision`: a repeated submission does not migrate twice.
        """
        normalized = str(decision or "").strip().lower()
        if normalized not in REVIEW_DECISIONS:
            raise ValueError(f"decision must be one of {', '.join(REVIEW_DECISIONS)}")
        if not experience_ids:
            raise ValueError("review requires a non-empty experience_ids list")
        review_id = str(review_id or new_id("review"))
        key = f"{review_id}:{normalized}"
        cached = self._reviews_read().get(key)
        if cached is not None:
            return {**cached, "duplicate": True}

        library = Path(library_root) if library_root else self.library_root
        updated: list[dict[str, Any]] = []
        promoted: list[str] = []
        withdrawn: list[str] = []
        promotion_skipped: list[dict[str, str]] = []
        for experience_id in experience_ids:
            record = self.get(str(experience_id))
            outcome = self._apply_decision(record, normalized, reviewer, review_id, patch, library, note)
            if outcome["promoted"]:
                promoted.append(record["experience_id"])
            if outcome["withdrawn"]:
                withdrawn.append(record["experience_id"])
            if outcome["promotion_skipped"]:
                promotion_skipped.append({"experience_id": record["experience_id"], "reason": outcome["promotion_skipped"]})
            path = self._save(record)
            record["file_path"] = str(path)
            updated.append(record)

        result = {
            "review_id": review_id,
            "decision": normalized,
            "reviewer": reviewer,
            "note": note,
            "updated": updated,
            "promoted": promoted,
            "withdrawn": withdrawn,
            "promotion_skipped": promotion_skipped,
        }
        self._reviews_put(key, result)
        return result

    def set_review_status(
        self,
        experience_ids: list[str],
        *,
        decision: str,
        reviewer: str = "user",
    ) -> list[dict[str, Any]]:
        """兼容旧调用的薄包装：只跑 review 并返回更新后的条目列表。

        Back-compatible wrapper around `review` for the plain accept / reject verdicts.
        """
        return self.review(experience_ids, decision=decision, reviewer=reviewer)["updated"]

    def expire_reviews(
        self,
        experience_ids: list[str] | None = None,
        *,
        auto_project_accept: bool = True,
        review_id: str | None = None,
    ) -> dict[str, Any]:
        """处理人评窗口超时：条目留在项目内继续可用，且绝不提升到共享库。

        做法：取指定（默认全部 pending_review）条目，按需改为 project_accepted，置 review_expired 并把提升状态清成未提升。

        The human review window ran out: the entries stay usable inside the project.

        A timeout **never** promotes anything to the shared library — that is a hard rule and
        does not depend on `auto_project_accept`. With `auto_project_accept` the entry becomes
        `project_accepted`; without it, it stays `pending_review` and is only flagged.
        """
        targets = [str(item) for item in (experience_ids or [])]
        if not targets:
            targets = [str(item["experience_id"]) for item in self.list(statuses=("pending_review",))]
        expired: list[dict[str, Any]] = []
        for experience_id in targets:
            try:
                record = self.get(experience_id)
            except FileNotFoundError:
                continue
            if record.get("status") != "pending_review":
                continue  # already decided (or already expired): nothing to do
            if auto_project_accept:
                record["status"] = "project_accepted"
            record["project_visible"] = True
            record["shared_status"] = "project_only"
            record["review_expired"] = True
            record["review_expired_at"] = utc_now()
            record["expired_review_id"] = str(review_id or "")
            record["promotion"] = {"status": "not_promoted", "reason": "review_timeout"}
            path = self._save(record)
            record["file_path"] = str(path)
            expired.append(
                {
                    "experience_id": record["experience_id"],
                    "status": record["status"],
                    "project_visible": True,
                    "shared_status": record["shared_status"],
                }
            )
        return {
            "expired": expired,
            "auto_project_accept": bool(auto_project_accept),
            "review_id": str(review_id or ""),
            "note": "a timeout keeps entries usable in the project and never promotes them",
        }

    # ------------------------------------------------------------------
    # Internals: decisions
    # ------------------------------------------------------------------

    def _apply_decision(
        self,
        record: dict[str, Any],
        decision: str,
        reviewer: str,
        review_id: str,
        patch: dict[str, Any] | None,
        library: Path | None,
        note: str,
    ) -> dict[str, Any]:
        """把单条裁决应用到记录上，返回是否提升或撤回了共享库副本。

        做法：edit 校验并套用补丁后回到 pending_review；accept 写共享库副本并标记 promoted；reject/retire 置状态并同步共享副本。
        """
        now = utc_now()
        outcome = {"promoted": False, "withdrawn": False, "promotion_skipped": ""}

        if decision == "edit":
            if not isinstance(patch, dict) or not patch:
                raise ValueError("edit requires a non-empty patch object")
            unknown = [key for key in patch if key not in _EDITABLE_FIELDS]
            if unknown:
                raise ValueError(f"edit patch has unsupported fields: {', '.join(sorted(unknown))}")
            for field, value in patch.items():
                record[field] = value
            record["revision"] = int(record.get("revision") or 0) + 1
            record["incomplete"] = self._incomplete_fields(record)
            record["status"] = "pending_review"
            record["project_visible"] = True
            record["shared_status"] = "project_only"
            record["review_expired"] = False
            record["last_edited_by"] = reviewer
            record["last_edited_at"] = now
            outcome["withdrawn"] = self._sync_library(record, library)
            record["promotion"] = {"status": "not_promoted", "reason": "edited_pending_review"}
            return outcome

        record["reviewer"] = reviewer
        record["reviewed_at"] = now
        record["review_id"] = review_id
        record["review_note"] = note
        if decision == "skip":
            # 人主动跳过 = 走"超时"那条路：项目内可检索可复用，但共享库永不生效。
            # 与超时一样，这一条是写死的，不受 `review.auto_project_accept` 影响。
            record["status"] = "project_accepted"
            record["project_visible"] = True
            record["shared_status"] = "project_only"
            record["review_expired"] = True
            record["review_expired_at"] = now
            record["expired_review_id"] = review_id
            outcome["withdrawn"] = self._sync_library(record, library)
            record["promotion"] = {"status": "not_promoted", "reason": "review_skipped"}
            return outcome
        if decision == "accept":
            record["status"] = "accepted"
            record["project_visible"] = True
            record["review_expired"] = False
            if library is None:
                record["shared_status"] = "project_only"
                record["promotion"] = {"status": "not_promoted", "reason": "library_root_not_configured"}
                outcome["promotion_skipped"] = "library_root_not_configured"
                return outcome
            path = self._write_library_copy(record, library)
            record["shared_status"] = "shared"
            record["promotion"] = {"status": "promoted", "path": str(path), "at": now}
            outcome["promoted"] = True
            # A process experience only carries a skills patch proposal; applying it is phase 3.
            if record["kind"] == "process":
                record["patch_pending"] = bool((record.get("metadata") or {}).get("skills_patch"))
            return outcome

        record["status"] = "retired" if decision == "retire" else "rejected"
        record["project_visible"] = False
        record["shared_status"] = "project_only"
        if decision == "retire":
            record["retired_at"] = now
        outcome["withdrawn"] = self._sync_library(record, library)
        record["promotion"] = {"status": "not_promoted", "reason": record["status"]}
        return outcome

    def _write_library_copy(self, record: dict[str, Any], library: Path) -> Path:
        """把记录渲染后写入共享库的 <kind>/<experience_id>.md，并返回该路径。"""
        folder = library / str(record["kind"])
        folder.mkdir(parents=True, exist_ok=True)
        return atomic_write(folder / f"{record['experience_id']}.md", self._render(record))

    def _sync_library(self, record: dict[str, Any], library: Path | None) -> bool:
        """后续裁决时同步覆盖已提升的共享库副本（从不删除），返回是否真的更新了副本。

        做法：仅当记录处于 promoted 且记录里的副本路径存在时，用最新记录渲染覆盖该文件。

        Keep the shared copy consistent with a later verdict; nothing is ever deleted.
        """
        promotion = record.get("promotion") or {}
        if library is None or promotion.get("status") != "promoted" or not promotion.get("path"):
            return False
        path = Path(str(promotion["path"]))
        if not path.exists():
            return False
        atomic_write(path, self._render(record))
        return True

    # ------------------------------------------------------------------
    # Internals: persistence
    # ------------------------------------------------------------------

    def _incomplete_fields(self, record: dict[str, Any]) -> list[str]:
        """列出记录里缺失的结构化字段名（空字符串或无值都算缺失）。"""
        missing: list[str] = []
        for field in STRUCTURED_FIELDS:
            value = record.get(field)
            if isinstance(value, str):
                if not value.strip():
                    missing.append(field)
            elif not value:
                missing.append(field)
        return missing

    def _index_path(self) -> Path:
        """来源索引文件的路径（experiences/.source_index.json）。"""
        return self.root / INDEX_FILENAME

    def _index_lock_path(self) -> Path:
        """来源索引锁文件的独立路径。"""
        # The lock must live in its own file: on Windows `os.replace` cannot
        # overwrite a file that the lock handle still holds open.
        return self.root / f"{INDEX_FILENAME}.lock"

    def _index_read(self) -> dict[str, Any]:
        """读取来源索引 JSON，文件缺失、损坏或不是字典时返回空字典。"""
        path = self._index_path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _index_put(self, source_message_id: str, experience_id: str, kind: str) -> None:
        """在文件锁保护下把一条“来源消息 id → 经验”映射写入索引文件。"""
        with FileLock(self._index_lock_path()):
            mapping = self._index_read()
            mapping[source_message_id] = {"experience_id": experience_id, "kind": kind}
            atomic_write(self._index_path(), json.dumps(mapping, ensure_ascii=False, indent=2, sort_keys=True))

    def _scan_for_source_message(self, source_message_id: str) -> dict[str, Any] | None:
        """索引未命中时的兜底全盘扫描；找到匹配后顺手修补索引。

        Fallback full scan; also repairs the index when it was missing or stale.
        """
        for folder in sorted(self.root.iterdir()):
            if not folder.is_dir():
                continue
            for file in sorted(folder.glob("*.md")):
                try:
                    item = self._load(file)
                except ValueError:
                    continue
                if item.get("source_message_id") == source_message_id:
                    self._index_put(source_message_id, item["experience_id"], item["kind"])
                    return item
        return None

    def _reviews_path(self) -> Path:
        """人评结果缓存文件的路径（experiences/.reviews.json）。"""
        return self.root / REVIEWS_FILENAME

    def _reviews_lock_path(self) -> Path:
        """人评结果缓存锁文件的独立路径。"""
        return self.root / f"{REVIEWS_FILENAME}.lock"

    def _reviews_read(self) -> dict[str, Any]:
        """读取人评结果缓存 JSON，文件缺失、损坏或不是字典时返回空字典。"""
        path = self._reviews_path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _reviews_put(self, key: str, result: dict[str, Any]) -> None:
        """在文件锁保护下把一次裁决结果按 key 写入人评缓存。"""
        with FileLock(self._reviews_lock_path()):
            mapping = self._reviews_read()
            mapping[key] = result
            atomic_write(self._reviews_path(), json.dumps(mapping, ensure_ascii=False, indent=2, sort_keys=True))

    def _events_dir(self) -> Path:
        """事件目录（experiences/.events）的路径。"""
        return self.root / EVENTS_DIRNAME

    def _append_event(self, name: str, event: dict[str, Any]) -> None:
        """在文件锁保护下把一条事件序列化成单行 JSON 追加进事件文件并刷盘。"""
        path = self._events_dir() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(path.parent / f"{name}.lock"):
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())

    def _read_events(self, name: str) -> list[dict[str, Any]]:
        """读取事件文件的全部 JSON 行，跳过空行与损坏的行（崩坏行不致命）。"""
        path = self._events_dir() / name
        if not path.exists():
            return []
        events: list[dict[str, Any]] = []
        with FileLock(path.parent / f"{name}.lock"):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                return []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue  # a torn line from a crash is skipped, never fatal
            if isinstance(item, dict):
                events.append(item)
        return events

    def _find_file(self, experience_id: str) -> Path | None:
        """按经验 id 在各 kind 目录里找对应的 Markdown 文件，找不到返回 None。"""
        for folder in self.root.iterdir():
            if not folder.is_dir():
                continue
            candidate = folder / f"{experience_id}.md"
            if candidate.exists():
                return candidate
        return None

    def _render(self, record: dict[str, Any]) -> str:
        """把记录渲染成带 YAML front matter 的 Markdown（content 与 file_path 不写进 front matter）。"""
        front = {key: value for key, value in record.items() if key not in {"content", "file_path"}}
        return f"---\n{yaml.safe_dump(front, allow_unicode=True, sort_keys=True)}---\n\n{record['content']}\n"

    def _save(self, record: dict[str, Any]) -> Path:
        """把记录写到 <kind>/<experience_id>.md（目录不存在则创建）并返回路径。"""
        folder = self.root / record["kind"]
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{record['experience_id']}.md"
        return atomic_write(target, self._render(record))

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        """解析一份经验 Markdown（front matter + 正文），并为旧条目补齐新字段。

        做法：校验并拆出 front matter 与正文，用 setdefault 补结构化字段、tags、评审与提升默认值，最后重算 incomplete。
        """
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n") or "\n---\n" not in text[4:]:
            raise ValueError(f"invalid experience markdown front matter: {path}")
        _, front, content = text.split("---", 2)
        record = yaml.safe_load(front) or {}
        if not isinstance(record, dict):
            raise ValueError(f"front matter must be a mapping: {path}")
        record["content"] = content.strip()
        record["file_path"] = str(path)
        # Entries written before the outer loop existed get the new fields filled in.
        for field in STRUCTURED_FIELDS:
            record.setdefault(field, "")
        record.setdefault("tags", [])
        record.setdefault("metadata", {})
        record.setdefault("revision", 0)
        record.setdefault("reviewer", "")
        record.setdefault("reviewed_at", "")
        record.setdefault("review_id", "")
        record.setdefault("review_expired", False)
        record.setdefault("shared_status", "shared" if record.get("status") == "accepted" else "project_only")
        record.setdefault("project_visible", record.get("status") in PROJECT_VISIBLE_STATUSES)
        record.setdefault("promotion", {"status": "not_promoted", "reason": "unknown"})
        record["incomplete"] = [field for field in STRUCTURED_FIELDS if not record.get(field)]
        return record


def submit_experience(workdir: str | Path, **kwargs: Any) -> dict[str, Any]:
    """便捷函数：新建 ExperienceStore 并提交一条经验。"""
    return ExperienceStore(workdir).submit(**kwargs)


# ----------------------------------------------------------------------
# Standard msg-core handler entrypoint (`rsi.flow.experience:handle`)
# ----------------------------------------------------------------------


def _library_root(payload: dict[str, Any], context: HandlerContext) -> Path | None:
    """确定共享库路径：请求载荷 > handler 设置 > 环境变量，相对路径基于配置文件目录解析。

    Where the shared hongteng library lives: payload > handler settings > environment.
    """
    raw = (
        payload.get("library_root")
        or context.settings.get("experience_library")
        or os.environ.get("RSI_EXPERIENCE_LIBRARY")
    )
    if not raw:
        return None
    path = Path(str(raw))
    return path if path.is_absolute() else (context.config_file.parent / path).resolve()


def _slim(record: dict[str, Any]) -> dict[str, Any]:
    """把经验记录裁成回复用的精简字段视图。"""
    return {
        "experience_id": record["experience_id"],
        "kind": record["kind"],
        "status": record["status"],
        "unreviewed": record.get("status") != "accepted",
        "project_visible": record.get("project_visible"),
        "shared_status": record.get("shared_status"),
        "promotion": record.get("promotion"),
        "reviewer": record.get("reviewer"),
        "reviewed_at": record.get("reviewed_at"),
    }


def handle(message: MessageEnvelope, context: HandlerContext) -> HandlerResult:
    """experience 信箱的标准 msg handler，按 message_type 分发到提交、检索、评审等操作。

    做法：先按 workdir 建 store，按 message_type 分支处理并组装回复载荷，最后附上“文件损坏/人评已过但未提升”等告警再回包。

    Standard msg handler for the `experience` mailbox (`handlers.json` -> `rsi.flow.experience:handle`).

    Accepted message_types:
      - `experience.submit`:          store one experience (idempotent by source message_id)
      - `experience.list`:            query experiences (project-visible by default; logs a retrieval)
      - `experience.preprocess`:      review package for every unreviewed entry
      - `experience.cite`:            register the experiences a run actually used
      - `experience.misuse`:          flag an experience as misleading
      - `experience.review`:          human verdict accept / reject / retire / edit
      - `experience.review.timeout`:  the review window ran out (never promotes)
      - `experience.metrics`:         snapshot of the four metrics
    """
    payload = message.payload
    workdir_raw = str(payload.get("workdir") or "").strip()
    if not workdir_raw:
        raise PermanentMessageError("experience payload requires non-empty workdir")
    store = ExperienceStore(workdir_raw, library_root=_library_root(payload, context))
    msg_type = message.message_type

    try:
        if msg_type == "experience.submit":
            record = store.submit(
                kind=str(payload.get("kind") or ""),
                title=str(payload.get("title") or ""),
                content=str(payload.get("content") or ""),
                source_role=str(payload.get("source_role") or message.actor),
                run_id=str(payload.get("run_id") or message.run_id),
                cycle=int(payload.get("cycle", 0)),
                exp_id=str(payload.get("exp_id") or ""),
                tags=payload.get("tags") if isinstance(payload.get("tags"), list) else [],
                metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
                source_message_id=message.message_id,
                conclusion=payload.get("conclusion"),
                reason=payload.get("reason"),
                evidence=payload.get("evidence"),
                applies_when=payload.get("applies_when"),
                not_applies_when=payload.get("not_applies_when"),
                source=payload.get("source"),
                owner=payload.get("owner"),
                valid_until=payload.get("valid_until"),
            )
            reply_type = "experience.saved"
            reply_payload: dict[str, Any] = {
                "experience_id": record["experience_id"],
                "kind": record["kind"],
                "status": record["status"],
                "incomplete": record["incomplete"],
                "file_path": record["file_path"],
            }
        elif msg_type == "experience.list":
            statuses = payload.get("statuses")
            kind = payload.get("kind")
            cycle = payload.get("cycle")
            items = store.list(
                kind=kind,
                cycle=cycle,
                statuses=statuses if isinstance(statuses, list) else None,
                include_hidden=bool(payload.get("include_hidden", False)),
            )
            store.record_retrieval(
                hit_ids=[item["experience_id"] for item in items],
                actor=message.actor,
                run_id=message.run_id,
                kind=str(kind) if kind else None,
                cycle=int(cycle) if cycle is not None else None,
                statuses=statuses if isinstance(statuses, list) else None,
            )
            reply_type = "experience.listed"
            reply_payload = {"count": len(items), "experiences": items}
        elif msg_type == "experience.preprocess":
            contract = payload.get("contract") if isinstance(payload.get("contract"), dict) else None
            package = store.preprocess(
                scope=str(payload.get("scope") or "all"),
                new_ids=payload.get("new_ids") if isinstance(payload.get("new_ids"), list) else None,
                contract=contract,
                thresholds=payload.get("thresholds") if isinstance(payload.get("thresholds"), dict) else None,
                trigger=payload.get("trigger") if isinstance(payload.get("trigger"), dict) else None,
            )
            review_id = str(payload.get("review_id") or new_id("review"))
            package["review_id"] = review_id
            detail_path = store.save_review_package(package)
            reply_type = "experience.preprocessed"
            reply_payload = {
                "review_id": review_id,
                "generated_at": package["generated_at"],
                "scope": package["scope"],
                "trigger": package["trigger"],
                "summary": package["summary"],
                "entry_ids": [item["experience_id"] for item in package["entries"]],
                "retire_suggestions": package["retire_suggestions"],
                "duplicates": package["duplicates"],
                "conflicts": package["conflicts"],
                "metrics": package["metrics"],
                "library": package["library"],
                "detail_path": str(detail_path),
            }
        elif msg_type == "experience.cite":
            ids = payload.get("experience_ids")
            if not isinstance(ids, list):
                raise PermanentMessageError("experience.cite requires an experience_ids list (may be empty)")
            event = store.cite(
                run_id=str(payload.get("run_id") or message.run_id),
                exp_id=str(payload.get("exp_id") or ""),
                role=str(payload.get("role") or message.actor),
                experience_ids=[str(item) for item in ids],
                decision=payload.get("decision"),
                failure_tags=payload.get("failure_tags") if isinstance(payload.get("failure_tags"), list) else [],
                source_message_id=message.message_id,
            )
            reply_type = "experience.cited"
            reply_payload = {"event_id": event["event_id"], "declared": event["declared"], "duplicate": bool(event.get("duplicate"))}
        elif msg_type == "experience.misuse":
            event = store.misuse(
                experience_id=str(payload.get("experience_id") or ""),
                reason=str(payload.get("reason") or ""),
                reporter=str(payload.get("reporter") or message.actor),
                run_id=str(payload.get("run_id") or message.run_id),
                exp_id=str(payload.get("exp_id") or ""),
                source_message_id=message.message_id,
            )
            reply_type = "experience.misused"
            reply_payload = {"event_id": event["event_id"], "experience_id": event["experience_id"], "duplicate": bool(event.get("duplicate"))}
        elif msg_type == "experience.review":
            ids = payload.get("experience_ids")
            if not isinstance(ids, list) or not ids:
                raise PermanentMessageError("experience.review requires non-empty experience_ids list")
            result = store.review(
                [str(item) for item in ids],
                decision=str(payload.get("decision") or ""),
                reviewer=str(payload.get("reviewer") or message.actor),
                review_id=payload.get("review_id"),
                patch=payload.get("patch") if isinstance(payload.get("patch"), dict) else None,
                library_root=payload.get("library_root"),
                note=str(payload.get("note") or ""),
            )
            reply_type = "experience.reviewed"
            reply_payload = {
                "review_id": result["review_id"],
                "decision": result["decision"],
                "duplicate": bool(result.get("duplicate")),
                "updated": [_slim(item) for item in result["updated"]],
                "promoted": result["promoted"],
                "withdrawn": result["withdrawn"],
                "promotion_skipped": result["promotion_skipped"],
            }
        elif msg_type == "experience.review.timeout":
            ids = payload.get("experience_ids")
            result = store.expire_reviews(
                [str(item) for item in ids] if isinstance(ids, list) else None,
                auto_project_accept=bool(payload.get("auto_project_accept", True)),
                review_id=payload.get("review_id"),
            )
            reply_type = "experience.review.timed_out"
            reply_payload = result
        elif msg_type == "experience.metrics":
            contract = payload.get("contract") if isinstance(payload.get("contract"), dict) else None
            snapshot = store.metrics(
                now=payload.get("now"),
                contract=contract,
                thresholds=payload.get("thresholds") if isinstance(payload.get("thresholds"), dict) else None,
            )
            reply_type = "experience.metrics"
            reply_payload = snapshot
        else:
            raise PermanentMessageError(f"unsupported experience message_type: {msg_type}")
    except (ValueError, FileNotFoundError, OSError, TypeError) as error:
        raise ModuleFailure(f"{msg_type} failed: {error}") from error

    # Anything that was skipped or left undone has to be said out loud: a degraded answer
    # that looks like a clean one is how a missing entry or an unpromoted verdict goes unnoticed.
    warnings: list[str] = []
    if msg_type in {"experience.list", "experience.preprocess", "experience.metrics"}:
        broken = store.unreadable_files()
        if broken:
            warnings.append(f"{len(broken)} 个经验文件损坏、已被跳过：{', '.join(broken[:5])}")
    if msg_type == "experience.review":
        for item in reply_payload.get("promotion_skipped") or []:
            warnings.append(
                f"{item.get('experience_id')} 人评已通过但未进共享库：{item.get('reason') or 'unknown reason'}"
            )
    if warnings:
        reply_payload = {**reply_payload, "warnings": warnings}

    reply = reply_envelope(message, actor="experience", reply_type=reply_type, payload=reply_payload)
    return HandlerResult(outbound=[context.outbound(reply, f"0:{reply.recipient}:{reply.message_type}")])


# ----------------------------------------------------------------------
# CLI for EXEC / EVAL_INIT / SE / manual submission and review
# ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """命令行入口：提交、查询、重建索引、指标、预处理与人工评审经验。

    做法：用 argparse 定义全局参数与子命令，按 args.command 调用 store 对应方法并打印 JSON，未知命令返回 1。
    """
    parser = argparse.ArgumentParser(prog="python -m rsi.flow.experience")
    parser.add_argument("--workdir", required=True, help="project workdir")
    parser.add_argument("--library", help="shared hongteng experience library (default: $RSI_EXPERIENCE_LIBRARY)")
    sub = parser.add_subparsers(dest="command", required=True)

    submit_cmd = sub.add_parser("submit", help="record a new experience entry")
    submit_cmd.add_argument("--kind", required=True, help=f"experience kind: {', '.join(KINDS)}")
    submit_cmd.add_argument("--title", required=True)
    submit_cmd.add_argument("--content", help="experience body text")
    submit_cmd.add_argument("--content-file", help="read body text from file")
    submit_cmd.add_argument("--source", required=True, help="agent or role submitting this experience, e.g. EXEC")
    submit_cmd.add_argument("--run-id", default="")
    submit_cmd.add_argument("--cycle", type=int, default=0)
    submit_cmd.add_argument("--exp-id", default="")
    submit_cmd.add_argument("--tag", action="append", dest="tags", default=[])
    submit_cmd.add_argument("--conclusion")
    submit_cmd.add_argument("--reason")
    submit_cmd.add_argument("--evidence", action="append", dest="evidence", default=[])
    submit_cmd.add_argument("--applies-when")
    submit_cmd.add_argument("--not-applies-when")
    submit_cmd.add_argument("--origin", help="where it came from, e.g. run-1/exp3/RESULT.md")
    submit_cmd.add_argument("--owner")
    submit_cmd.add_argument("--valid-until", help="ISO date, e.g. 2027-01-01")

    list_cmd = sub.add_parser("list", help="list stored experiences")
    list_cmd.add_argument("--kind")
    list_cmd.add_argument("--cycle", type=int)
    list_cmd.add_argument("--status", action="append", dest="statuses")
    list_cmd.add_argument("--all", action="store_true", help="include rejected and retired entries")

    sub.add_parser("rebuild-index", help="rebuild the source_message_id lookup index")
    sub.add_parser("metrics", help="print the four metrics snapshot")
    sub.add_parser("preprocess", help="print the review package for every unreviewed entry")

    review_cmd = sub.add_parser("review", help="apply a human verdict")
    review_cmd.add_argument("--id", action="append", dest="experience_ids", required=True)
    review_cmd.add_argument("--decision", required=True, choices=REVIEW_DECISIONS)
    review_cmd.add_argument("--reviewer", default="user")
    review_cmd.add_argument("--review-id")
    review_cmd.add_argument("--note", default="")

    args = parser.parse_args(argv)
    store = ExperienceStore(args.workdir, library_root=args.library or os.environ.get("RSI_EXPERIENCE_LIBRARY"))

    if args.command == "rebuild-index":
        print(json.dumps(store.rebuild_index(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "submit":
        if bool(args.content) == bool(args.content_file):
            parser.error("provide exactly one of --content or --content-file")
        body = Path(args.content_file).read_text(encoding="utf-8") if args.content_file else args.content
        record = store.submit(
            kind=args.kind,
            title=args.title,
            content=body,
            source_role=args.source,
            run_id=args.run_id,
            cycle=args.cycle,
            exp_id=args.exp_id,
            tags=args.tags,
            conclusion=args.conclusion,
            reason=args.reason,
            evidence=args.evidence or None,
            applies_when=args.applies_when,
            not_applies_when=args.not_applies_when,
            source=args.origin,
            owner=args.owner,
            valid_until=args.valid_until,
        )
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0

    if args.command == "list":
        items = store.list(kind=args.kind, cycle=args.cycle, statuses=args.statuses, include_hidden=args.all)
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0

    if args.command == "metrics":
        print(json.dumps(store.metrics(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "preprocess":
        print(json.dumps(store.preprocess(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "review":
        result = store.review(
            args.experience_ids,
            decision=args.decision,
            reviewer=args.reviewer,
            review_id=args.review_id,
            note=args.note,
        )
        print(json.dumps({key: value for key, value in result.items() if key != "updated"}, ensure_ascii=False, indent=2))
        print(json.dumps([_slim(item) for item in result["updated"]], ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
