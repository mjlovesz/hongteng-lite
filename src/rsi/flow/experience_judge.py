"""Pure experience-governance math for the RSI outer loop: no I/O, no mailbox, no run state.

职责范围（公共纯函数，谁都能调，不产生模块耦合）：
- 管：外环经验治理的指标——命中率、引用→采纳率、同类故障复发率、误用率、未声明引用统计、
  过期与适用条件失配判定、去重 / 冲突候选、退休建议；只吃传进来的事件列表，不读任何文件。
- 不管：不读写文件、不收发消息、不决定流程下一步怎么走（那是 workflow engine 的事）；
  门槛也不由这里定，由契约的持有者传进来。

性能与判定数学（QPS / 延迟 / 基线对比）在 `judge`；两者零共享代码，故分开放。
模块名用 `experience_judge` 而非 `experience_metrics`，避开与同名函数冲突。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "DEFAULT_REVIEW_THRESHOLDS",
    "adoption_stats",
    "citation_declaration_stats",
    "condition_mismatch",
    "conflict_candidates",
    "duplicate_candidates",
    "entry_metrics",
    "experience_metrics",
    "hit_rate",
    "is_expired",
    "misuse_stats",
    "recurrence_stats",
    "retire_suggestion",
    "review_thresholds",
    "similarity",
]


# ----------------------------------------------------------------------
# Outer loop: experience governance metrics (pure; events come in as lists)
# ----------------------------------------------------------------------

# Retirement thresholds live in the contract's `review` section; these are the fallbacks.
DEFAULT_REVIEW_THRESHOLDS: dict[str, Any] = {
    "min_citations": 3,
    "misuse_retire_threshold": 0.3,
    "adoption_retire_threshold": 0.2,
    "recurrence_retire_threshold": 0.5,
}

_DECISIONS = {"ADOPT", "REJECT"}
_TOKEN_WORD = re.compile(r"[a-z0-9_]+")
_TOKEN_CJK = re.compile(r"[\u4e00-\u9fff]")


def review_thresholds(contract: dict[str, Any] | None) -> dict[str, Any]:
    """Retirement thresholds from the contract's `review` section, defaults filled in."""
    review = (contract or {}).get("review") or {}
    limits = dict(DEFAULT_REVIEW_THRESHOLDS)
    if isinstance(review, dict):
        for key in DEFAULT_REVIEW_THRESHOLDS:
            if key in review:
                limits[key] = int(review[key]) if key == "min_citations" else float(review[key])
    return limits


def _ratio(numerator: int, denominator: int) -> float | None:
    """`numerator / denominator`, or None when there is nothing to divide by."""
    return None if denominator <= 0 else round(numerator / denominator, 6)


def _ids(event: dict[str, Any], key: str) -> set[str]:
    return {str(item) for item in (event.get(key) or []) if str(item).strip()}


def _cited(citations: list[dict[str, Any]], experience_id: str) -> list[dict[str, Any]]:
    return [item for item in citations if experience_id in _ids(item, "experience_ids")]


def _decision(citation: dict[str, Any]) -> str:
    return str(citation.get("decision") or "").strip().upper()


def hit_rate(retrievals: list[dict[str, Any]], ids: set[str]) -> dict[str, Any]:
    """How often a retrieval returned at least one of `ids` (an entry, or a whole kind)."""
    total = len(retrievals)
    hits = sum(1 for item in retrievals if ids & _ids(item, "hit_ids"))
    return {"retrievals": total, "hits": hits, "rate": _ratio(hits, total)}


def adoption_stats(citations: list[dict[str, Any]], experience_id: str) -> dict[str, Any]:
    """Citation -> adoption: cited and the experiment was ADOPT, over citations that got a verdict.

    Citations without a verdict (e.g. an SE-level citation) count as citations but stay out of
    the ratio — an experiment that never reached a decision says nothing about the experience.
    """
    cited = _cited(citations, experience_id)
    decided = [item for item in cited if _decision(item) in _DECISIONS]
    adopted = [item for item in decided if _decision(item) == "ADOPT"]
    return {
        "citations": len(cited),
        "decided": len(decided),
        "adopted": len(adopted),
        "rate": _ratio(len(adopted), len(decided)),
    }


def recurrence_stats(citations: list[dict[str, Any]], entry: dict[str, Any]) -> dict[str, Any]:
    """Same-kind failure recurrence: cited, yet the run still hit a failure tagged like the entry.

    The main metric for `execution` experiences — an avoid-the-pitfall entry that was cited and
    the pit still happened did not do its job, whatever the optimization itself achieved.
    """
    experience_id = str(entry.get("experience_id") or "")
    tags = {str(tag).strip().lower() for tag in (entry.get("tags") or []) if str(tag).strip()}
    cited = _cited(citations, experience_id)
    recurred = [
        item
        for item in cited
        if tags & {str(tag).strip().lower() for tag in (item.get("failure_tags") or []) if str(tag).strip()}
    ]
    return {"citations": len(cited), "recurred": len(recurred), "rate": _ratio(len(recurred), len(cited))}


def misuse_stats(
    citations: list[dict[str, Any]], misuses: list[dict[str, Any]], experience_id: str
) -> dict[str, Any]:
    """Explicitly reported misuse over citations.

    Only `experience.misuse` counts. "Cited and the experiment failed" is *not* misuse: the
    optimization may simply have been ineffective (a weak signal, kept out of this number).
    """
    cited = len(_cited(citations, experience_id))
    count = sum(1 for item in misuses if str(item.get("experience_id") or "") == experience_id)
    return {"citations": cited, "misuses": count, "rate": _ratio(count, cited)}


def citation_declaration_stats(citations: list[dict[str, Any]]) -> dict[str, Any]:
    """How many citation events actually declared experiences (missing declarations are reported)."""
    undeclared = [str(item.get("exp_id") or item.get("run_id") or "") for item in citations if not _ids(item, "experience_ids")]
    return {
        "events": len(citations),
        "declared": len(citations) - len(undeclared),
        "undeclared": len(undeclared),
        "undeclared_exp_ids": undeclared,
    }


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_expired(entry: dict[str, Any], now: Any = None) -> bool:
    """True when the entry's `valid_until` has passed. An unparsable date is not "expired"."""
    deadline = _parse_time(entry.get("valid_until"))
    if deadline is None:
        return False
    moment = _parse_time(now) or datetime.now(timezone.utc)
    return moment > deadline


def condition_mismatch(entry: dict[str, Any], contract: dict[str, Any] | None) -> list[str]:
    """Structured applicability conditions that no longer match the contract.

    Only `metadata.conditions` is compared (engine / engine_version / scenario / hardware);
    the free-text `applies_when` is never parsed — a human reads that.
    """
    conditions = ((entry.get("metadata") or {}).get("conditions") or {})
    if not isinstance(conditions, dict) or not conditions or not isinstance(contract, dict):
        return []

    reasons: list[str] = []
    engine = contract.get("engine") or {}
    wanted_engine = str(conditions.get("engine") or "").strip().lower()
    if wanted_engine and wanted_engine != str(engine.get("name") or "").strip().lower():
        reasons.append("ENGINE_MISMATCH")
    wanted_version = str(conditions.get("engine_version") or "").strip()
    current_version = str(engine.get("version") or "").strip()
    if wanted_version and current_version and wanted_version != current_version:
        reasons.append("ENGINE_VERSION_MISMATCH")

    scenario = contract.get("scenario") or {}
    wanted_scenario = conditions.get("scenario")
    if isinstance(wanted_scenario, dict):
        for key in ("isl", "osl", "average_prefix_cache"):
            if key in wanted_scenario and key in scenario:
                try:
                    if float(wanted_scenario[key]) != float(scenario[key]):
                        reasons.append(f"SCENARIO_MISMATCH:{key}")
                except (TypeError, ValueError):
                    continue

    wanted_hardware = str(conditions.get("hardware") or "").strip().lower()
    if wanted_hardware:
        machines = (contract.get("environment") or {}).get("machines") or []
        text = " ".join(
            f"{machine.get('server', '')} {' '.join(str(card) for card in machine.get('cards') or [])}"
            for machine in machines
            if isinstance(machine, dict)
        ).lower()
        if text and wanted_hardware not in text:
            reasons.append("HARDWARE_MISMATCH")
    return reasons


def _tokens(text: Any) -> set[str]:
    """Word tokens plus CJK bigrams; enough to compare short titles and conclusions."""
    lowered = str(text or "").lower()
    tokens = set(_TOKEN_WORD.findall(lowered))
    chars = _TOKEN_CJK.findall(lowered)
    tokens.update(chars[i] + chars[i + 1] for i in range(len(chars) - 1))
    if len(chars) == 1:
        tokens.update(chars)
    return tokens


def similarity(left: Any, right: Any) -> float:
    """Jaccard similarity of the token sets of two texts (0.0 when either is empty)."""
    first, second = _tokens(left), _tokens(right)
    if not first or not second:
        return 0.0
    return round(len(first & second) / len(first | second), 6)


def _tag_overlap(left: dict[str, Any], right: dict[str, Any]) -> float:
    first = {str(tag).strip().lower() for tag in (left.get("tags") or []) if str(tag).strip()}
    second = {str(tag).strip().lower() for tag in (right.get("tags") or []) if str(tag).strip()}
    if not first or not second:
        return 0.0
    return round(len(first & second) / len(first | second), 6)


def _normalized(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def duplicate_candidates(entries: list[dict[str, Any]], *, threshold: float = 0.6) -> list[dict[str, Any]]:
    """Pairs that look like the same lesson: same kind, same applicability, similar title or tags.

    Purely a suggestion for the review package — merging is a human decision.
    """
    pairs: list[dict[str, Any]] = []
    for index, first in enumerate(entries):
        for second in entries[index + 1 :]:
            if first.get("kind") != second.get("kind"):
                continue
            first_when, second_when = _normalized(first.get("applies_when")), _normalized(second.get("applies_when"))
            if first_when and second_when and first_when != second_when:
                continue  # different applicability: both may legitimately stay
            title_similarity = similarity(first.get("title"), second.get("title"))
            tag_overlap = _tag_overlap(first, second)
            reason = ""
            if title_similarity >= threshold:
                reason = "TITLE_SIMILAR"
            elif tag_overlap >= 0.5 and title_similarity >= 0.3:
                reason = "TAGS_OVERLAP"
            if reason:
                pairs.append(
                    {
                        "ids": [str(first.get("experience_id")), str(second.get("experience_id"))],
                        "kind": first.get("kind"),
                        "reason": reason,
                        "title_similarity": title_similarity,
                        "tag_overlap": tag_overlap,
                    }
                )
    return pairs


def conflict_candidates(
    candidates: list[dict[str, Any]], accepted: list[dict[str, Any]], *, threshold: float = 0.5
) -> list[dict[str, Any]]:
    """Unreviewed entries on the same topic as an accepted one but with a different conclusion.

    `detection` is heuristic on purpose: whether two conclusions really contradict each other
    is not decided here. The pair is surfaced so the human review has to rule on it explicitly.
    """
    conflicts: list[dict[str, Any]] = []
    for candidate in candidates:
        new_conclusion = _normalized(candidate.get("conclusion"))
        if not new_conclusion:
            continue
        for existing in accepted:
            if candidate.get("kind") != existing.get("kind"):
                continue
            old_conclusion = _normalized(existing.get("conclusion"))
            if not old_conclusion or old_conclusion == new_conclusion:
                continue
            topic = max(similarity(candidate.get("title"), existing.get("title")), _tag_overlap(candidate, existing))
            if topic < threshold:
                continue
            if similarity(candidate.get("conclusion"), existing.get("conclusion")) >= threshold:
                continue  # same conclusion, different words: not a conflict
            conflicts.append(
                {
                    "new_id": str(candidate.get("experience_id")),
                    "existing_id": str(existing.get("experience_id")),
                    "kind": candidate.get("kind"),
                    "reason": "SAME_TOPIC_DIFFERENT_CONCLUSION",
                    "detection": "heuristic",
                    "topic_similarity": topic,
                    "note": "opposition is not verified; the human review must rule explicitly",
                }
            )
    return conflicts


def entry_metrics(
    entry: dict[str, Any],
    retrievals: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    misuses: list[dict[str, Any]],
    *,
    now: Any = None,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """All four metrics plus expiry for one entry."""
    experience_id = str(entry.get("experience_id") or "")
    return {
        "experience_id": experience_id,
        "kind": entry.get("kind"),
        "hit": hit_rate(retrievals, {experience_id}),
        "adoption": adoption_stats(citations, experience_id),
        "recurrence": recurrence_stats(citations, entry),
        "misuse": misuse_stats(citations, misuses, experience_id),
        "expired": is_expired(entry, now),
        "stale_conditions": condition_mismatch(entry, contract),
    }


def retire_suggestion(
    entry: dict[str, Any], stats: dict[str, Any], thresholds: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Whether to *suggest* retiring an entry; a human confirms, nothing is retired here.

    `optimization` leans on the adoption rate, `execution` on the recurrence rate (its adoption
    rate is polluted by whether the optimization itself worked), and any kind on explicit
    misuse, expiry and stale conditions.
    """
    limits = {**DEFAULT_REVIEW_THRESHOLDS, **(thresholds or {})}
    kind = str(entry.get("kind") or "")
    adoption = stats.get("adoption") or {}
    recurrence = stats.get("recurrence") or {}
    misuse = stats.get("misuse") or {}
    minimum = int(limits["min_citations"])

    reasons: list[str] = []
    if int(misuse.get("misuses") or 0) >= minimum and float(misuse.get("rate") or 0.0) >= float(
        limits["misuse_retire_threshold"]
    ):
        reasons.append("MISUSE_RATE_HIGH")
    if kind == "optimization" and int(adoption.get("decided") or 0) >= minimum:
        rate = adoption.get("rate")
        if rate is not None and float(rate) <= float(limits["adoption_retire_threshold"]):
            reasons.append("ADOPTION_RATE_LOW")
    if kind == "execution" and int(recurrence.get("citations") or 0) >= minimum:
        if float(recurrence.get("rate") or 0.0) >= float(limits["recurrence_retire_threshold"]):
            reasons.append("RECURRENCE_RATE_HIGH")
    if stats.get("expired"):
        reasons.append("EXPIRED")
    if stats.get("stale_conditions"):
        reasons.append("CONDITIONS_STALE")
    if not reasons:
        return None
    return {
        "experience_id": str(entry.get("experience_id") or ""),
        "kind": kind,
        "reasons": reasons,
        "action": "retire",
        "note": "advisory only: retirement is a human decision and archives rather than deletes",
    }


def experience_metrics(
    entries: list[dict[str, Any]],
    retrievals: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    misuses: list[dict[str, Any]],
    *,
    now: Any = None,
    contract: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Metric snapshot: per entry, per kind (all three kinds are measured alike) and totals."""
    by_entry: dict[str, Any] = {}
    for entry in entries:
        stats = entry_metrics(entry, retrievals, citations, misuses, now=now, contract=contract)
        by_entry[str(entry.get("experience_id") or "")] = stats

    by_kind: dict[str, Any] = {}
    for kind in sorted({str(entry.get("kind") or "") for entry in entries}):
        ids = {str(entry.get("experience_id") or "") for entry in entries if str(entry.get("kind") or "") == kind}
        cited = [item for item in citations if ids & _ids(item, "experience_ids")]
        decided = [item for item in cited if _decision(item) in _DECISIONS]
        adopted = [item for item in decided if _decision(item) == "ADOPT"]
        misuse_count = sum(1 for item in misuses if str(item.get("experience_id") or "") in ids)
        by_kind[kind] = {
            "entries": len(ids),
            "hit": hit_rate(retrievals, ids),
            "citations": len(cited),
            "decided": len(decided),
            "adopted": len(adopted),
            "adoption_rate": _ratio(len(adopted), len(decided)),
            "misuses": misuse_count,
            "misuse_rate": _ratio(misuse_count, len(cited)),
            "expired": sum(1 for item in by_entry.values() if item["kind"] == kind and item["expired"]),
        }

    suggestions = [
        suggestion
        for entry in entries
        if (suggestion := retire_suggestion(entry, by_entry[str(entry.get("experience_id") or "")], thresholds))
    ]
    return {
        "by_entry": by_entry,
        "by_kind": by_kind,
        "declarations": citation_declaration_stats(citations),
        "retire_suggestions": suggestions,
        "totals": {
            "entries": len(entries),
            "retrievals": len(retrievals),
            "citations": len(citations),
            "misuses": len(misuses),
        },
    }
