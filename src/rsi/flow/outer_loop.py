"""外环：经验治理与人评。它永远不阻塞内环。

职责范围（只管"实验结束后登记引用、请人评经验、到点收窗口"）：
- 管：实验结束时向 `experience` 登记这一步实际引用了哪些经验（`experience.cite`）、要一份
  评审包（`experience.preprocess`）；评审包回来后开或更新一个人评窗口并通知协调者；人评
  裁决与"看全部未评经验"两条命令的转交；人评窗口到期（条目只在项目内可用，永不提升）。
- 不管：经验怎么存、重复与冲突怎么判（experience 模块）；内环怎么走（状态类）。

这里的调用都是"不阻塞"的：回执没人等也不影响内环，run 收场也不等它们。它们不挂在任何
状态上，所以换阶段不会把它们取消掉。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..messages import ProtocolError, new_id, utc_now
from . import waits

DEFAULT_REVIEW_WINDOW_SECONDS = 1800.0

# Every agent task that may use experiences has to say which ones it actually used:
# a retrieval hit is not a citation, and undeclared experiments count for no metric.
CITATION_HINT = {
    "required": True,
    "field": "cited_experiences",
    "failure_tags_field": "failure_tags",
    "note": (
        "list the experience_ids you actually relied on (empty list when you used none); "
        "tag the pitfalls you hit this time with failure_tags, reusing the tags of the "
        "experience entries that were supposed to prevent them"
    ),
}


def _call(ctx: Any, name: str, *, on_reply: str | None = None, **fields: Any) -> Any:
    """一次外环调用：owner 是 run，不挂在状态上，不阻塞流程。"""
    return ctx.send(name, fields, owner=waits.RUN, standalone=True, gating=False, on_reply=on_reply)


def experiment_finished(ctx: Any, exp: dict[str, Any]) -> None:
    """一个实验走到了头：登记它的引用，然后要一份评审包。"""
    roles = ctx.state["roles"]
    role = roles["baseline_executor"] if exp["kind"] == "baseline" else roles["experimenter"]
    trigger = {
        "source": "experiment",
        "run_id": ctx.state["run_id"],
        "exp_id": exp["exp_id"],
        "round": int(exp.get("round") or 0),
        "kind": exp["kind"],
        "status": exp["status"],
    }
    _call(
        ctx,
        "experience.cite",
        workdir=ctx.state["workdir"],
        run_id=ctx.state["run_id"],
        exp_id=exp["exp_id"],
        role=role,
        round=int(exp.get("round") or 0),
        kind=exp["kind"],
        status=exp["status"],
        experience_ids=exp.get("cited_experiences") or [],
        declared=bool(exp.get("citations_declared")),
        decision=exp.get("decision"),
        failure_tags=exp.get("failure_tags") or [],
    )
    _call(
        ctx,
        "experience.preprocess",
        on_reply="review_package",
        workdir=ctx.state["workdir"],
        scope="experiment",
        contract=ctx.state["contract"],
        trigger=trigger,
    )


def se_cited(ctx: Any, output: dict[str, Any]) -> None:
    """SE 级引用（规划 / 复盘）：没有实验判定，只算一次引用。"""
    cited = output.get("cited_experiences")
    if not isinstance(cited, list):
        return
    _call(
        ctx,
        "experience.cite",
        workdir=ctx.state["workdir"],
        run_id=ctx.state["run_id"],
        exp_id="",
        role=ctx.state["roles"]["optimizer"],
        round=int(ctx.state["round"]),
        experience_ids=[str(item) for item in cited if str(item).strip()],
        declared=True,
        decision=None,
        failure_tags=[],
    )


def citation_report(state: dict[str, Any]) -> dict[str, Any]:
    """For the SE review: which experiments never declared the experiences they used."""
    terminal = [work for work in state["experiments"].values() if work["status"] in ("succeeded", "failed", "cancelled")]
    undeclared = [work["exp_id"] for work in terminal if not work.get("citations_declared")]
    return {
        "declared": sum(1 for work in terminal if work.get("citations_declared")),
        "undeclared": len(undeclared),
        "undeclared_exp_ids": undeclared,
    }


# ----------------------------------------------------------------------
# 人评窗口
# ----------------------------------------------------------------------


def _config(state: dict[str, Any]) -> dict[str, Any]:
    contract = state.get("contract")
    return ((contract.get("review") or {}) if isinstance(contract, dict) else {})


def _window(state: dict[str, Any]) -> float:
    try:
        return float(_config(state).get("window_seconds", DEFAULT_REVIEW_WINDOW_SECONDS))
    except (TypeError, ValueError):
        return DEFAULT_REVIEW_WINDOW_SECONDS


def _auto_project_accept(state: dict[str, Any]) -> bool:
    return bool(_config(state).get("auto_project_accept", True))


def _open_review(state: dict[str, Any]) -> dict[str, Any] | None:
    for review in (state.get("experience_reviews") or {}).values():
        if review.get("status") == "open":
            return review
    return None


def review_package(ctx: Any, wait: dict[str, Any], reply: Any) -> None:
    """`experience.preprocess` 的回执：有待评条目就开（或更新）一个人评窗口。"""
    payload = reply.payload
    entry_ids = [str(item) for item in (payload.get("entry_ids") or []) if str(item).strip()]
    if not entry_ids:
        return  # nothing unreviewed: no review request

    state = ctx.state
    review = _open_review(state)
    if review is None:
        window = _window(state)
        review = {
            "review_id": str(payload.get("review_id") or new_id("review")),
            "status": "open",
            "requested_at": utc_now(),
            "deadline": ctx.now() + window,
            "window_seconds": window,
            "exp_ids": [],
        }
        state.setdefault("experience_reviews", {})[review["review_id"]] = review
        event_type = "event.experience.review.requested"
    else:
        event_type = "event.experience.review.updated"
    for experience_id in entry_ids:
        if experience_id not in review["exp_ids"]:
            review["exp_ids"].append(experience_id)
    review["updated_at"] = utc_now()
    review["package"] = {
        "detail_path": payload.get("detail_path"),
        "summary": payload.get("summary"),
        "trigger": payload.get("trigger"),
    }
    deadline = datetime.fromtimestamp(float(review["deadline"]), tz=timezone.utc).isoformat()
    ctx.send(
        event_type,
        {
            "review_id": review["review_id"],
            "exp_ids": list(review["exp_ids"]),
            "window_seconds": review["window_seconds"],
            "deadline_at": deadline,
            "summary": payload.get("summary"),
            "retire_suggestions": payload.get("retire_suggestions"),
            "duplicates": payload.get("duplicates"),
            "conflicts": payload.get("conflicts"),
            "metrics": payload.get("metrics"),
            "library": payload.get("library"),
            "detail_path": payload.get("detail_path"),
            "trigger": payload.get("trigger"),
            "how_to_decide": {
                "to": state["roles"]["coordinator"],
                "command": "experience.review",
                "payload": {
                    "review_id": review["review_id"],
                    "decision": "accept | reject | retire | edit",
                    "experience_ids": review["exp_ids"],
                    "patch": "only for edit: the fields to change",
                },
            },
            "note": "A timeout keeps the entries usable inside the project and never promotes them to the shared library.",
        },
    )


def review_request(ctx: Any, command: Any) -> None:
    """人想看全部未评经验。"""
    if not ctx.state.get("workdir"):
        raise ProtocolError("experience.review.request requires a run that already has a workdir")
    _call(
        ctx,
        "experience.preprocess",
        on_reply="review_package",
        workdir=ctx.state["workdir"],
        scope="all",
        contract=ctx.state["contract"],
        trigger={"source": "human", "actor": command.actor, "run_id": ctx.state["run_id"]},
    )


def review_verdict(ctx: Any, command: Any) -> None:
    """人的裁决（经主 Agent）：转给 experience 模块去应用，并把这轮人评标为已决。"""
    state = ctx.state
    if not state.get("workdir"):
        raise ProtocolError("experience.review requires a run that already has a workdir")
    payload = command.payload
    review_id = str(payload.get("review_id") or "")
    _call(
        ctx,
        "experience.review",
        workdir=state["workdir"],
        experience_ids=[str(item) for item in payload["experience_ids"]],
        decision=str(payload["decision"]).strip().lower(),
        reviewer=str(payload.get("reviewer") or command.actor),
        review_id=review_id or None,
        patch=payload.get("patch") if isinstance(payload.get("patch"), dict) else None,
        note=str(payload.get("note") or ""),
    )
    review = (state.get("experience_reviews") or {}).get(review_id)
    if review is not None:
        review["status"] = "resolved"
        review["decision"] = str(payload["decision"]).strip().lower()
        review["resolved_at"] = utc_now()
        review["resolved_by"] = str(payload.get("reviewer") or command.actor)


def expire(ctx: Any) -> None:
    """到点的人评窗口：条目只在项目内可用，永不提升。"""
    state = ctx.state
    for review in list((state.get("experience_reviews") or {}).values()):
        if review.get("status") != "open" or ctx.now() < float(review.get("deadline") or 0.0):
            continue
        review["status"] = "timed_out"
        review["timed_out_at"] = utc_now()
        exp_ids = list(review.get("exp_ids") or [])
        accept = _auto_project_accept(state)
        _call(
            ctx,
            "experience.review.timeout",
            workdir=state["workdir"],
            review_id=review["review_id"],
            experience_ids=exp_ids,
            auto_project_accept=accept,
        )
        ctx.send(
            "event.experience.review.timed_out",
            {
                "review_id": review["review_id"],
                "exp_ids": exp_ids,
                "auto_project_accept": accept,
                "note": "usable inside the project; never promoted to the shared library",
            },
        )
