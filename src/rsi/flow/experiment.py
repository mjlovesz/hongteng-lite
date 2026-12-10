"""文件职责：实验的步骤机，管一个实验从申请卡到归还卡的十二个步骤与失败收尾。

实验的步骤机：基线和每个实验走同一条步骤链，每一步一个类。

职责范围（只管"一个实验从申请卡到归还卡怎么走"）：
- 管：实验记录长什么样；12 个步骤——申请卡 → 排队 → 查询 → 准备 → 探并发 / 开发 → 最终测试
  → 判定 → 采 prof → 收尾 → 还卡；一步失败、被取消、被中止、超时的时候怎么收尾；实验走到
  头时通知 run。
- 不管：卡怎么分（resource）、怎么测（eval）、怎么判（compare）、什么时候起哪个实验
  （phases.py）、超时之后算谁失败（engine.py）。

怎么读这张图：每个类就是一个状态，看三样——`enter`（进入时发出它要等的那条请求）、
`on_reply`（回执来了去哪）、`targets`（它能走到哪）。失败 / 取消 / 中止 / 超时四种消息每个
状态都接受，默认处理在 `ExperimentStep`：记下结论；服务已经起来的先去收尾（`wrap_up`，
让 subAgent 停服务、留记录），没起来的直接还卡（`release`）。

离开一个步骤，它发出的那条等待就被取消（`machine.py`），所以迟到的回执不会打到下一个
步骤上，也不会变成事故。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar

from ..messages import utc_now
from . import outer_loop, reporting
from .judge import best_prof_concurrency, summarize_view
from .machine import (
    DONE,
    MODULE_ACTOR,
    Aborted,
    Cancelled,
    Failed,
    Machine,
    Reply,
    State,
    TimedOut,
    Woken,
    check_or_raise,
)

TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
# 这些步骤里实验在排队，还没拿到卡。
QUEUING = ("queued", "polling")
_SLUG_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")

OBJECTIVE = {
    "prepare_experiment": (
        "按实验目录规范准备好实验目录与分支：先建目录（先 mkdir -p log），"
        "完整拷贝基线实验的 cmd/ 再改（基线无参考则不拷），在代码仓里拉独立分支（基线不拉分支）"
    ),
    "baseline": (
        "基线探并发：按契约在 cmd/ 下写基线启动脚本并启动被测服务，从 1 → 4 → 8 往上探到首次超约束，"
        "按契约可选测精度；把已测的全部并发点和 endpoint 回报（最终测试由 workflow 安排）"
    ),
    "wrap_up": (
        "实验收尾：把给到的最终测试与比较结果原样写进 RESULT.md（不下结论、不改数字），"
        "提交调优与执行经验，停掉被测服务"
    ),
}


def _slug(title: str) -> str:
    """把实验标题压成只含字母数字下划线短横线的小写短串，用作目录名后缀。"""
    slug = _SLUG_UNSAFE.sub("-", title).strip("-").lower()[:40]
    return slug or "exp"


def new_experiment(
    ctx: Any,
    *,
    exp_id: str,
    kind: str,
    round_number: int,
    title: str,
    card: dict[str, Any] | None,
    baseline_exp_id: str | None,
    cards: int,
) -> dict[str, Any]:
    """按参数构造一条还没开始走的实验记录。做法：由 run_id 与日期拼出建议目录，按类型定 session_id，其余字段都置初始值。

    一条新的实验记录。还没开始走，`launch` 之后才进入第一个步骤。"""
    run_id = ctx.state["run_id"]
    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    return {
        "exp_id": exp_id,
        "round": round_number,
        "kind": kind,
        "title": title,
        "card": card,
        "baseline_exp_id": baseline_exp_id,
        "cards": int(cards),
        "suggested_exp_dir": str(Path(ctx.state["workdir"]) / f"{exp_id}_{date_tag}_{_slug(title)}"),
        "session_id": f"{run_id}-baseline" if kind == "baseline" else f"{run_id}-{exp_id}",
        "status": "planned",
        "step": None,
        "started_at": None,
        "request_id": None,
        "queue_position": None,
        "poll_count": 0,
        "last_poll": 0.0,
        "allocation": None,
        "exp_dir": None,
        "branch": None,
        "worktree": None,
        "prepare_notes": None,
        "endpoint": None,
        "concurrencies": None,
        "extra_concurrencies": [],
        "accuracy": None,
        "accuracy_datasets": [],
        "final_record": None,
        "compare": None,
        "verdict": None,
        "decision": None,
        "profiles": {},
        "prof_concurrency": None,
        "result": None,
        "error": None,
        "abort_reason": None,
        "final_status": None,
        "target_reached": False,
        "created_at": utc_now(),
    }


def launch(ctx: Any, exp: dict[str, Any]) -> None:
    """让一条实验记录开始走，进入第一个步骤申请卡。

    让一条实验记录开始走：进入第一个步骤（申请卡）。"""
    ExperimentMachine(exp).start(ctx)


def deliver(ctx: Any, exp: dict[str, Any], message: Any) -> None:
    """把一条消息交给实验的状态机处理。"""
    ExperimentMachine(exp).deliver(ctx, message)


def interrupt(ctx: Any, exp: dict[str, Any], message: Any) -> None:
    """中途打断一个还在走的实验，已经走到头的不动。

    中途打断一个还在走的实验（中止、卡被回收、申请被拒）。已经走到头的不动。"""
    if exp["status"] in TERMINAL_STATUSES:
        return
    deliver(ctx, exp, message)


def live(state: dict[str, Any]) -> list[dict[str, Any]]:
    """列出还没走到终态的实验。

    还没走到头的实验。"""
    return [exp for exp in state["experiments"].values() if exp["status"] not in TERMINAL_STATUSES]


def wake_queued(ctx: Any, *, force: bool, reason: str = "") -> None:
    """唤醒还在排队的实验去查询排队状态。做法：遍历在途实验，只给停在 queued 步骤的投一条 Woken 消息。

    定时唤醒，或者卡池有了变化（别的实验还了卡、资源池更新）：排着队的实验各自决定要不要查。"""
    for exp in live(ctx.state):
        if exp.get("step") == "queued":
            deliver(ctx, exp, Woken(reason=reason, force=force))


def report_for_se(state: dict[str, Any], exp_id: str) -> dict[str, Any]:
    """给 SE 复盘用的实验全貌，去掉内部字段。

    给 SE 复盘看的实验全貌（去掉与复盘无关的内部字段）。"""
    exp = dict(state["experiments"][exp_id])
    for internal in ("session_id", "last_poll", "poll_count"):
        exp.pop(internal, None)
    return exp


def history(state: dict[str, Any]) -> list[dict[str, Any]]:
    """把每个实验压成一行摘要。

    每个实验一行：做过什么、结果如何。"""
    return [
        {
            "exp_id": exp["exp_id"],
            "round": exp["round"],
            "kind": exp["kind"],
            "title": exp["title"],
            "cards": exp["cards"],
            "baseline_exp_id": exp["baseline_exp_id"],
            "status": exp["status"],
            "verdict": exp.get("verdict"),
            "decision": exp.get("decision"),
        }
        for exp in state["experiments"].values()
    ]


# ----------------------------------------------------------------------
# 状态机与基类
# ----------------------------------------------------------------------


class ExperimentMachine(Machine):
    """一个实验一台：记录就是 `state["experiments"][exp_id]`，当前状态存在 `step`。"""

    states: ClassVar[dict[str, type[State]]] = {}
    key = "step"
    terminals = frozenset({DONE})

    @property
    def owner(self) -> str:
        """返回这台状态机所属的实验 id。"""
        return self.record["exp_id"]

    def entered(self, ctx: Any) -> None:
        """换步骤时按新步骤更新实验对外的 status。做法：排队类步骤记 queued，申请卡之外的步骤记 running，走到 DONE 则不动。"""
        step = self.record["step"]
        if step == DONE:
            return
        if step in QUEUING:
            self.record["status"] = "queued"
        elif step != Applying.name:
            self.record["status"] = "running"

    def finished(self, ctx: Any) -> None:
        """实验走到头时写入最终状态并通知 run。"""
        self.record["status"] = self.record.get("final_status") or "succeeded"
        ctx.experiment_finished(self.record)


def _collect_citations(exp: dict[str, Any], output: dict[str, Any]) -> None:
    """记住 agent 自报实际用了哪些经验、踩了哪些坑。做法：cited_experiences 是列表时去重合并并标记已声明引用，failure_tags 同样去重追加。

    记住这个 agent 说它实际用了哪些经验、踩了哪些坑（检索到不等于用上了）。"""
    cited = output.get("cited_experiences")
    if isinstance(cited, list):
        known = exp.setdefault("cited_experiences", [])
        for item in cited:
            text = str(item).strip()
            if text and text not in known:
                known.append(text)
        exp["citations_declared"] = True
    tags = output.get("failure_tags")
    if isinstance(tags, list):
        known_tags = exp.setdefault("failure_tags", [])
        for tag in tags:
            text = str(tag).strip()
            if text and text not in known_tags:
                known_tags.append(text)


def allocation_view(allocation: dict[str, Any] | None) -> dict[str, Any] | None:
    """把分卡结果裁成给 subAgent 看的字段子集。

    给 subAgent 看的分卡结果。"""
    if not allocation:
        return None
    return {
        "alloc_id": allocation.get("alloc_id"),
        "cards": allocation.get("cards"),
        "ports": allocation.get("ports"),
        "contiguous": allocation.get("contiguous"),
        "split": allocation.get("split"),
        "card_count": allocation.get("card_count"),
    }


def baseline_info(state: dict[str, Any], exp_id: str) -> dict[str, Any]:
    """汇总基线实验的目录、endpoint、卡数与结果供后续实验引用。"""
    exp = state["experiments"].get(exp_id) or {}
    return {
        "exp_id": exp_id,
        "exp_dir": exp.get("exp_dir"),
        "endpoint": exp.get("endpoint"),
        "device_count": (exp.get("allocation") or {}).get("card_count"),
        "final_record": exp.get("final_record"),
        "profiles": exp.get("profiles"),
        "status": exp.get("status"),
    }


def _store_profile(exp: dict[str, Any], payload: dict[str, Any], label: str) -> None:
    """把一次 prof 回执按 single 或 multi 标签存进实验的 profiles。"""
    exp.setdefault("profiles", {})[label] = {
        "concurrency": payload.get("concurrency"),
        "prof_dir": payload.get("prof_dir"),
        "hostprof_dir": payload.get("hostprof_dir"),
        "parse_dir": payload.get("parse_dir"),
    }


class ExperimentStep(State):
    """实验的一个步骤：进入时发出它要等的那条请求，然后等回执。

    失败 / 被取消 / 被中止 / 超时这四种消息每个步骤都接受，默认都走 `give_up`。
    """

    @property
    def exp(self) -> dict[str, Any]:
        """返回这个步骤所属的实验记录。"""
        return self.record

    @property
    def agent_role(self) -> str:
        """按实验类型选 subAgent 角色，基线归 baseline_executor，其余归 experimenter。

        基线的任务归 baseline_executor，其余归 experimenter（`state["roles"]` 里的键）。"""
        return "baseline_executor" if self.exp["kind"] == "baseline" else "experimenter"

    def task(self, ctx: Any, message: str, operation: str, objective: str, **inputs: Any) -> None:
        """派出这一步的 subAgent 任务。做法：用 run_id、exp_id 与 operation 拼 task_id，沿用实验的 session 与角色发出。

        派出这一步的 subAgent 任务。同一个实验的任务用同一个 session（同一个实例）。"""
        ctx.send(
            message,
            {
                "workdir": ctx.state["workdir"],
                "exp_id": self.exp["exp_id"],
                "kind": self.exp["kind"],
                **inputs,
            },
            task_id=f"{ctx.state['run_id']}-{self.exp['exp_id']}-{operation}",
            session_id=self.exp["session_id"],
            role_key=self.agent_role,
            objective=objective,
        )

    # --- 每个状态都接受的四种消息：默认记下结论、去收尾 ---

    def on_failed(self, ctx: Any, message: Failed) -> str | None:
        """收到失败消息时记下结论并去收尾。"""
        return self.give_up(ctx, message.error)

    def on_cancelled(self, ctx: Any, message: Cancelled) -> str | None:
        """收到取消消息时按取消记下结论并去收尾。"""
        return self.give_up(ctx, message.reason or "cancelled", status="cancelled")

    def on_aborted(self, ctx: Any, message: Aborted) -> str | None:
        """收到中止消息时按取消记下原因并去收尾。"""
        return self.give_up(ctx, message.reason, status="cancelled", reason=message.reason)

    def on_timed_out(self, ctx: Any, message: TimedOut) -> str | None:
        """收到超时消息时记下失败，agent 超时且服务已起就不再收尾直接还卡。"""
        # agent 到了期限也没回音：没人能替我们停服务，所以不再派收尾，直接还卡并告诉人。
        return self.give_up(ctx, message.error, agent_timeout=True)

    def give_up(
        self,
        ctx: Any,
        error: str,
        *,
        status: str = "failed",
        reason: str | None = None,
        agent_timeout: bool = False,
    ) -> str | None:
        """这一步做不下去了，记下结论并决定去哪收尾。做法：已有最终结论就不改，否则写入状态与错误，agent 超时有 endpoint 就直接还卡，其余交给 wind_down。

        这一步做不下去了：记下结论，去收尾。已经有结论的不改。"""
        if self.exp.get("final_status"):
            return None
        self.exp["final_status"] = status
        self.exp["error"] = error
        if reason:
            self.exp["abort_reason"] = reason
        if agent_timeout and self.exp.get("endpoint"):
            service_not_stopped(ctx, self.exp)
            return "release"
        return self.wind_down()

    def wind_down(self) -> str:
        """服务已经起来的去收尾，没起来的直接还卡。

        服务已经起来的先让 subAgent 收尾（停服务、留记录）；没起来的直接还卡。"""
        return "wrap_up" if self.exp.get("endpoint") else "release"


# ----------------------------------------------------------------------
# 十二个步骤
# ----------------------------------------------------------------------


def service_not_stopped(ctx: Any, exp: dict[str, Any]) -> None:
    """报告一条 agent 超时未回执、服务可能仍在运行的事故。

    agent 到了期限也没回音：没人能替我们停服务。卡照还，但必须告诉人。"""
    reporting.incident(
        ctx,
        severity="bypass",
        source="workflow",
        action="service_not_stopped",
        error=f"{exp['exp_id']} 的 agent 超时未回执，服务可能仍在运行",
        error_type="AgentTimeout",
        impact="卡已归还，但被测服务可能还占着端口",
        next_step="需要人确认并手动停掉服务",
        exp_id=exp["exp_id"],
        step=exp.get("step"),
    )


def _cards_answer(step: ExperimentStep, ctx: Any, payload: dict[str, Any]) -> str | None:
    """统一处理申请卡与查询排队的回执。做法：granted 去准备目录，queued 记下申请号与位置留在排队，其余按状态记失败或取消。

    `resource.apply` 与 `resource.query` 的回执处理相同：看 status。"""
    exp = step.exp
    status = str(payload.get("status") or "")
    if status == "granted":
        exp["allocation"] = dict(payload.get("allocation") or {})
        return "prepare"
    if status == "queued":
        exp["request_id"] = payload.get("request_id") or exp.get("request_id")
        exp["queue_position"] = payload.get("position")
        return "queued"
    error = f"resource_{status}: {payload.get('reason') or ''}".strip(": ")
    return step.give_up(ctx, error, status="cancelled" if status == "revoked" else "failed")


class Applying(ExperimentStep):
    """申请卡中。"""

    name = "applying"
    label = "申请卡中"
    targets = frozenset({"prepare", "queued", "release"})

    def enter(self, ctx: Any) -> str | None:
        """向 resource 模块发出要卡请求。"""
        ctx.send(
            "resource.apply",
            dict(
                workdir=ctx.state["workdir"],
                requester=MODULE_ACTOR,
                exp_id=self.exp["exp_id"],
                purpose=self.exp["title"] or self.exp["exp_id"],
                cards=int(self.exp["cards"]),
                wait=True,
            ),
        )
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """按申请卡回执决定去准备目录、继续排队还是收尾。"""
        return _cards_answer(self, ctx, message.payload)


class Queued(ExperimentStep):
    """排队中：等 driver 定时唤醒，或别的实验归还卡时被叫醒。"""

    name = "queued"
    label = "排队中"
    targets = frozenset({"polling", "release"})

    def on_woken(self, ctx: Any, message: Woken) -> str | None:
        """被唤醒时判断该不该去查询排队。做法：强制唤醒或到了轮询间隔才累加查询次数、记下时间并进入 polling，否则原地不动。"""
        if not (message.force or ctx.poll_due(self.exp)):
            return None
        self.exp["poll_count"] = int(self.exp.get("poll_count", 0)) + 1
        self.exp["last_poll"] = ctx.now()
        return "polling"


class Polling(ExperimentStep):
    """查排队。"""

    name = "polling"
    label = "查询排队中"
    targets = frozenset({"prepare", "queued", "release"})

    def enter(self, ctx: Any) -> str | None:
        """向 resource 模块查询排队申请的状态。"""
        ctx.send("resource.query", dict(workdir=ctx.state["workdir"], request_id=self.exp["request_id"]))
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """按查询回执决定去准备目录、继续排队还是收尾。"""
        return _cards_answer(self, ctx, message.payload)


class Prepare(ExperimentStep):
    """准备实验目录。"""

    name = "prepare"
    label = "准备实验目录"
    targets = frozenset({"probe", "develop", "release"})

    def enter(self, ctx: Any) -> str | None:
        """派 prepare_experiment 任务准备实验目录与分支。"""
        exp = self.exp
        self.task(
            ctx,
            "exp.prepare_experiment",
            "prepare_experiment",
            OBJECTIVE["prepare_experiment"],
            workdir=ctx.state["workdir"],
            exp_id=exp["exp_id"],
            kind=exp["kind"],
            title=exp["title"],
            card=exp.get("card"),
            baseline=baseline_info(ctx.state, exp["baseline_exp_id"]) if exp["baseline_exp_id"] else None,
            code_repo=None if exp["kind"] == "baseline" else ctx.state.get("code_repo"),
            suggested_exp_dir=exp["suggested_exp_dir"],
            allocation=allocation_view(exp.get("allocation")),
            keep_agent_alive=True,
            citation=outer_loop.CITATION_HINT,
        )
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """记下目录、分支与备注，再按实验类型去探并发或开发。做法：把 exp_dir、branch、worktree、notes 写回记录并收集引用，基线去 probe，其余去 develop。"""
        output = message.payload
        self.exp.update(
            {
                "exp_dir": output["exp_dir"],
                "branch": str(output.get("branch") or "").strip() or None,
                "worktree": str(output.get("worktree") or "").strip() or None,
                "prepare_notes": output.get("notes"),
            }
        )
        _collect_citations(self.exp, output)
        return "probe" if self.exp["kind"] == "baseline" else "develop"


class Probe(ExperimentStep):
    """基线探并发：subAgent 起服务、逐级探到首次超约束。"""

    name = "probe"
    label = "基线探并发中"
    targets = frozenset({"final", "release"})

    def enter(self, ctx: Any) -> str | None:
        """派 baseline 任务起服务并逐级探测并发点。"""
        exp = self.exp
        roles = ctx.state["roles"]
        self.task(
            ctx,
            "exp.baseline",
            "baseline",
            OBJECTIVE["baseline"],
            workdir=ctx.state["workdir"],
            exp_id=exp["exp_id"],
            kind=exp["kind"],
            contract=ctx.state["contract"],
            exp_dir=exp["exp_dir"],
            allocation=allocation_view(exp.get("allocation")),
            eval_mailbox=roles["eval_module"],
            experience_mailbox=roles["experience_module"],
            keep_agent_alive=True,
            citation=outer_loop.CITATION_HINT,
        )
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """记下 endpoint、并发点与精度结果后去最终测试。做法：并发点去重排序，精度数据集转成字符串列表，并收集引用。"""
        output = message.payload
        datasets = output.get("accuracy_datasets")
        self.exp.update(
            {
                "endpoint": output["endpoint"],
                "concurrencies": sorted({int(item) for item in output["concurrencies"]}),
                "accuracy": output.get("accuracy"),
                "accuracy_datasets": [str(item) for item in datasets] if isinstance(datasets, list) else [],
            }
        )
        _collect_citations(self.exp, output)
        return "final"


class Develop(ExperimentStep):
    """按实验卡开发调试。"""

    name = "develop"
    label = "开发调试中"
    targets = frozenset({"final", "release"})

    def enter(self, ctx: Any) -> str | None:
        """派 develop_experiment 任务按实验卡开发调试。"""
        exp = self.exp
        roles = ctx.state["roles"]
        self.task(
            ctx,
            "exp.develop_experiment",
            "develop_experiment",
            f"按实验卡开发「{exp['title']}」：在自己的分支上改代码，用分到的卡和端口起服务，调试到可交付后回报就绪",
            workdir=ctx.state["workdir"],
            exp_id=exp["exp_id"],
            kind=exp["kind"],
            contract=ctx.state["contract"],
            round=int(ctx.state["round"]),
            title=exp["title"],
            card=exp.get("card"),
            baseline=baseline_info(ctx.state, exp["baseline_exp_id"]),
            code_repo=ctx.state.get("code_repo"),
            exp_dir=exp["exp_dir"],
            branch=exp.get("branch"),
            worktree=exp.get("worktree"),
            allocation=allocation_view(exp.get("allocation")),
            eval_mailbox=roles["eval_module"],
            experience_mailbox=roles["experience_module"],
            keep_agent_alive=True,
            citation=outer_loop.CITATION_HINT,
        )
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """记下 endpoint 与额外并发点后去最终测试。做法：额外并发点去重排序，备注写回记录并收集引用。"""
        output = message.payload
        extra = output.get("extra_concurrencies")
        self.exp.update(
            {
                "endpoint": output["endpoint"],
                "extra_concurrencies": sorted({int(item) for item in extra}) if isinstance(extra, list) else [],
                "develop_notes": output.get("notes"),
            }
        )
        _collect_citations(self.exp, output)
        return "final"


class Final(ExperimentStep):
    """等最终测试。"""

    name = "final"
    label = "等待最终测试"
    targets = frozenset({"compare", "prof_single", "wrap_up", "release"})

    def enter(self, ctx: Any) -> str | None:
        """向 eval 模块发最终测试请求。做法：基线带契约场景与探出的并发点，普通实验带基线记录与本实验的额外并发点，dry run 时加标记。"""
        exp = self.exp
        request: dict[str, Any] = {
            "workdir": ctx.state["workdir"],
            "exp_id": exp["exp_id"],
            "endpoint": exp["endpoint"],
            "exp_dir": exp["exp_dir"],
            "device_count": (exp.get("allocation") or {}).get("card_count"),
        }
        if ctx.eval_dry_run:
            request["dry_run"] = True
        if exp["kind"] == "baseline":
            scenario = ctx.state["contract"]["scenario"]
            request.update(
                {
                    "concurrencies": list(exp["concurrencies"]),
                    "isl": scenario["isl"],
                    "osl": scenario["osl"],
                    "apc": scenario["average_prefix_cache"],
                    "dataset": scenario.get("dataset") or None,
                    "accuracy_datasets": exp.get("accuracy_datasets") or None,
                }
            )
        else:
            # Same concurrency points and scenario as the baseline record, so both sides measure alike.
            base = ctx.state["experiments"].get(str(exp["baseline_exp_id"])) or {}
            base_points = list(((base.get("final_record") or {}).get("concurrencies")) or [])
            request["sweep_from"] = exp["baseline_exp_id"]
            request["concurrencies"] = sorted(set(base_points) | set(exp.get("extra_concurrencies") or []))
        ctx.send("eval.final", request)
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """记下最终测试记录，再按是否达标决定采 prof、对比还是收尾。做法：基线用 summarize_view 判断达标，达标直接收尾，否则先采单并发 prof，普通实验去对比。"""
        exp = self.exp
        exp["final_record"] = {key: value for key, value in message.payload.items() if key not in ("operation", "call_id")}
        if exp["kind"] == "baseline":
            exp["target_reached"] = bool(summarize_view(exp["final_record"], ctx.policy())["target_reached"])
            # 基线已经达标就不必采 prof，直接收尾。
            return "wrap_up" if exp["target_reached"] else "prof_single"
        return "compare"


class Compare(ExperimentStep):
    """等基线对比。"""

    name = "compare"
    label = "等待基线对比"
    targets = frozenset({"prof_single", "wrap_up", "release"})

    def enter(self, ctx: Any) -> str | None:
        """向 compare 模块发对比请求。做法：取基线最终测试记录，缺失就记失败收尾，否则带上候选结果、基线结果与 policy 发出。"""
        exp = self.exp
        base = ctx.state["experiments"].get(str(exp["baseline_exp_id"])) or {}
        view = base.get("final_record")
        if not isinstance(view, dict) or not view:
            # 没有基线记录就无从对比：这一步失败，走收尾。
            return self.give_up(ctx, f"baseline_record_missing: {exp.get('baseline_exp_id')}")
        ctx.send(
            "compare.run",
            dict(
                workdir=ctx.state["workdir"],
                exp_id=exp["exp_id"],
                baseline_exp_id=exp["baseline_exp_id"],
                candidate=exp["final_record"],
                baseline=view,
                policy=ctx.policy(),
            ),
        )
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """记下对比结果与判定，采纳则去采 prof，否则收尾。"""
        payload = message.payload
        exp = self.exp
        exp["compare"] = {key: value for key, value in payload.items() if key != "call_id"}
        exp["verdict"] = payload.get("verdict")
        exp["decision"] = payload.get("decision")
        return "prof_single" if exp["decision"] == "ADOPT" else "wrap_up"


class ProfSingle(ExperimentStep):
    """等单并发 prof。"""

    name = "prof_single"
    label = "等待单并发 prof"
    targets = frozenset({"prof_multi", "wrap_up", "release"})

    def enter(self, ctx: Any) -> str | None:
        """按并发 1 发单并发 prof 请求。"""
        self._prof(ctx, 1, "single")
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """存下单并发 prof，选出代表并发点后去采多并发 prof。做法：用 best_prof_concurrency 从最终测试记录里挑并发点，缺省为 1，存进 prof_concurrency。"""
        _store_profile(self.exp, message.payload, "single")
        concurrency = best_prof_concurrency(self.exp.get("final_record") or {}, ctx.policy()) or 1
        self.exp["prof_concurrency"] = int(concurrency)
        return "prof_multi"

    # prof 只是诊断材料，不是性能判定依据（判定只认 eval.final / compare）。采不到 prof 不该
    # 让实验甚至整个 run 失败：记下错误、报一条 bypass 事故，实验照常去收尾。
    def _prof_failed(self, ctx: Any, error: str, label: str) -> str:
        """prof 失败或超时时只记错误与一条 bypass 事故，然后照常收尾。做法：错误按标签写进 profiles，报 prof_failed 事故，返回 wrap_up。"""
        exp = self.exp
        exp.setdefault("profiles", {})[label] = {
            "error": error,
            "concurrency": exp.get("prof_concurrency") or 1,
        }
        reporting.incident(
            ctx,
            severity="bypass",
            source="workflow",
            action="prof_failed",
            error=error,
            error_type="ProfFailed",
            impact="该实验没有 prof 产物（kernel_details / op_statistic / trace），性能判定仍以 eval.final 记录为准",
            next_step="无需操作；若要 prof 物料可稍后单独重跑 eval.prof",
            exp_id=exp.get("exp_id"),
            step=exp.get("step"),
        )
        return "wrap_up"

    def on_failed(self, ctx: Any, message: Failed) -> str | None:
        """单并发 prof 失败时按可跳过处理。"""
        return self._prof_failed(ctx, message.error or "eval.prof failed", "single")

    def on_timed_out(self, ctx: Any, message: TimedOut) -> str | None:
        """单并发 prof 超时时按可跳过处理。"""
        return self._prof_failed(ctx, message.error or "eval.prof timed out", "single")

    def _prof(self, ctx: Any, concurrency: int, label: str) -> None:
        """按给定并发与标签发 eval.prof 请求。做法：场景优先取最终测试记录里的 scenario，退回契约场景，dry run 时加标记。"""
        exp = self.exp
        scenario = (exp.get("final_record") or {}).get("scenario") or ctx.state["contract"]["scenario"]
        request: dict[str, Any] = {
            "workdir": ctx.state["workdir"],
            "endpoint": exp["endpoint"],
            "exp_dir": exp["exp_dir"],
            "concurrency": int(concurrency),
            "isl": scenario.get("isl"),
            "osl": scenario.get("osl"),
            "apc": scenario.get("apc"),
            "label": label,
        }
        if ctx.eval_dry_run:
            request["dry_run"] = True
        ctx.send("eval.prof", request, wait_label=label)


class ProfMulti(ProfSingle):
    """等多并发 prof。"""

    name = "prof_multi"
    label = "等待多并发 prof"
    targets = frozenset({"wrap_up", "release"})

    def enter(self, ctx: Any) -> str | None:
        """按选好的代表并发点发多并发 prof 请求。"""
        self._prof(ctx, int(self.exp.get("prof_concurrency") or 1), "multi")
        return None

    def on_failed(self, ctx: Any, message: Failed) -> str | None:
        """多并发 prof 失败时按可跳过处理。"""
        return self._prof_failed(ctx, message.error or "eval.prof failed", "multi")

    def on_timed_out(self, ctx: Any, message: TimedOut) -> str | None:
        """多并发 prof 超时时按可跳过处理。"""
        return self._prof_failed(ctx, message.error or "eval.prof timed out", "multi")

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """存下多并发 prof 后去收尾。"""
        _store_profile(self.exp, message.payload, "multi")
        return "wrap_up"


class WrapUp(ExperimentStep):
    """收尾：subAgent 写 RESULT.md、提交经验、停服务。"""

    name = "wrap_up"
    label = "收尾中"
    targets = frozenset({"release"})

    def enter(self, ctx: Any) -> str | None:
        """派 wrap_up 任务做收尾。做法：被中止的实验在目标里追加中止说明，把结果、对比、prof 等材料交给 subAgent 并让它跑完退出。"""
        exp = self.exp
        aborted = exp.get("final_status") == "cancelled"
        objective = OBJECTIVE["wrap_up"] + ("；本实验已被中止，写明中止原因与进度" if aborted else "")
        self.task(
            ctx,
            "exp.wrap_up",
            "wrap_up",
            objective,
            workdir=ctx.state["workdir"],
            exp_id=exp["exp_id"],
            kind=exp["kind"],
            title=exp["title"],
            exp_dir=exp["exp_dir"],
            endpoint=exp.get("endpoint"),
            branch=exp.get("branch"),
            worktree=exp.get("worktree"),
            allocation=allocation_view(exp.get("allocation")),
            final_record=exp.get("final_record"),
            compare=exp.get("compare"),
            profiles=exp.get("profiles") or {},
            aborted=aborted,
            abort_reason=exp.get("abort_reason"),
            error=exp.get("error"),
            experience_mailbox=ctx.state["roles"]["experience_module"],
            keep_agent_alive=False,
            citation=outer_loop.CITATION_HINT,
        )
        return None

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """记下收尾结果并去还卡。"""
        self.exp["result"] = message.payload
        _collect_citations(self.exp, message.payload)
        return "release"

    def on_failed(self, ctx: Any, message: Failed) -> str | None:
        """收尾失败也照样结束实验并去还卡。"""
        return self.close_as(message.error)

    def on_cancelled(self, ctx: Any, message: Cancelled) -> str | None:
        """收尾被取消也照样结束实验并去还卡。"""
        return self.close_as(message.reason or "cancelled", status="cancelled")

    def on_aborted(self, ctx: Any, message: Aborted) -> str | None:
        """收尾期间收到中止只记结论，不再重复派收尾。做法：没有最终结论时补记取消与原因，返回 None 让收尾继续跑。"""
        # 收尾本来就要停服务、留记录：它已经在跑，只记下结论，不再派一次。
        if not self.exp.get("final_status"):
            self.exp["final_status"] = "cancelled"
            self.exp["error"] = message.reason
            self.exp["abort_reason"] = message.reason
        return None

    def on_timed_out(self, ctx: Any, message: TimedOut) -> str | None:
        """收尾超时记一条服务可能未停的事故，然后结束实验去还卡。"""
        service_not_stopped(ctx, self.exp)
        return self.close_as(message.error)

    def close_as(self, error: str, *, status: str = "failed") -> str:
        """直接结束实验并去还卡，绝不再派一次收尾。"""
        # 收尾本身就是清理：它没做成也绝不能再派一次收尾，否则会一直转。
        self.exp["final_status"] = status
        self.exp["error"] = error
        return "release"


class Release(ExperimentStep):
    """归还卡；还在排队的，撤回申请。"""

    name = "release"
    label = "归还卡中"
    targets = frozenset({DONE})

    def enter(self, ctx: Any) -> str | None:
        """按手上是分到的卡还是排队申请发归还请求，没有可还的直接结束。做法：有 active 分卡按 alloc_id 还，只有 request_id 时撤回申请，两者都没有就返回 DONE。"""
        exp = self.exp
        allocation = exp.get("allocation") or {}
        if allocation.get("state") == "active":
            ctx.send("resource.release", dict(workdir=ctx.state["workdir"], alloc_id=allocation["alloc_id"]))
            return None
        if exp.get("request_id") and not allocation:
            # 还在排队：把申请撤回来就等于取消。
            ctx.send("resource.release", dict(workdir=ctx.state["workdir"], request_id=exp["request_id"]))
            return None
        return DONE  # 没有东西要还

    def on_reply(self, ctx: Any, message: Reply) -> str | None:
        """记下卡已归还，唤醒排队实验后结束实验。做法：把分卡标成 released、清掉 request_id，强制唤醒排队实验并返回 DONE。"""
        allocation = self.exp.get("allocation")
        if allocation:
            allocation["state"] = "released"
        self.exp["request_id"] = None
        # 卡还回去了：排着队的实验现在就可以去查，不用等到下一次定时唤醒。
        wake_queued(ctx, force=True, reason="cards_returned")
        return DONE

    def on_failed(self, ctx: Any, message: Failed) -> str | None:
        """归还失败也照样结束实验。"""
        return self.close_anyway(message.error)

    def on_timed_out(self, ctx: Any, message: TimedOut) -> str | None:
        """归还超时也照样结束实验。"""
        return self.close_anyway(message.error)

    def on_aborted(self, ctx: Any, message: Aborted) -> str | None:
        """归还期间收到中止不做处理，让它照常做完。"""
        return None  # 归还本来就是在收场：照常做完

    def close_anyway(self, error: str) -> str:
        """归还失败时补记最终失败状态并结束实验。

        归还这一步自己也失败了：实验照样结束，不能卡在这里不动。"""
        if not self.exp.get("final_status"):
            self.exp["final_status"] = "failed"
            self.exp["error"] = error
        return DONE


ExperimentMachine.states = {
    cls.name: cls
    for cls in (Applying, Queued, Polling, Prepare, Probe, Develop, Final, Compare, ProfSingle, ProfMulti, WrapUp, Release)
}
ExperimentMachine.initial = Applying.name
check_or_raise(ExperimentMachine)
