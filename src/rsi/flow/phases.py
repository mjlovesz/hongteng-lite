"""文件职责：run 的阶段机，管从工作目录到复盘各阶段的进入、回执与收场。

run 的阶段机：从确定工作目录到复盘，每个阶段一个类。

职责范围（只管"run 现在在哪个阶段、阶段之间怎么换"）：
- 管：8 个阶段（选工作目录 → 对齐契约 → 准备测试环境 → 基线 → 拉代码 → SE 规划 → 并行实验
  → SE 复盘）与收场（STOPPING）的进入动作与回执处理；基线结束、整轮实验结束时 run 去哪；
  收场——先进 STOPPING，等在途的实验收完、run 名下的任务回音，再落 STOPPED / FAILED；
  资源池的初始化与变更（变更在途时又来变更就先记下）；一批实验卡的登记。
- 不管：一个实验内部怎么走（experiment.py）；回执来了交给谁、一步失败算谁失败（engine.py）；
  放弃等待时怎么通知对方（waits.py）；经验治理（outer_loop.py）；任何具体工作。

怎么读：每个类就是一个阶段，看 `enter`（进入时发出它要等的那条请求）与 `on_reply`（回执来了
去哪）。串行阶段的 agent 任务失败或超时，整个 run 失败（`Phase` 的默认处理）：这一步不成，
后面都无从谈起。`ctx.end_run` 是结束 run 的唯一入口，谁先调用谁的结论算数。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

from ..incident import FATAL
from ..messages import ProtocolError, utc_now
from . import experiment, outer_loop, reporting, waits
from .contract import DEFAULT_CONTRACT, save_contract, validate_contract
from .experiment import TERMINAL_STATUSES
from .judge import summarize_view
from .machine import Aborted, Cancelled, Failed, Machine, State, TimedOut, check_or_raise

# run 的 status：没走到收场与终点时都是 ACTIVE，收场与终点沿用阶段名。
ACTIVE = "ACTIVE"
STOPPING = "STOPPING"
STOPPED = "STOPPED"
FAILED = "FAILED"
END_STAGES = (STOPPING, STOPPED, FAILED)


# ----------------------------------------------------------------------
# 基类
# ----------------------------------------------------------------------


class Phase(State):
    """run 的一个阶段：串行地等一条回执，到了就去下一个阶段。

    任何阶段都可能被叫停，或者因为这一步失败而结束：那都是去 STOPPING（`RunMachine.common_targets`）。
    """

    def on_failed(self, ctx: Any, message: Failed) -> str | None:
        """阶段任务失败时结束 run 并去收场。"""
        return self.end(ctx, FAILED, message.error)

    def on_timed_out(self, ctx: Any, message: TimedOut) -> str | None:
        """阶段任务超时时结束 run 并去收场。"""
        return self.end(ctx, FAILED, message.error)

    def end(self, ctx: Any, status: str, reason: str) -> str:
        """记下 run 的结论并去收场。

        run 在这个阶段有了结论：记下它，去收场。"""
        conclude(ctx, status, reason)
        return STOPPING

    def on_cancelled(self, ctx: Any, message: Cancelled) -> str | None:
        """任务被取消但 run 没停时留在本阶段重新下发。

        协调者取消了这一步的任务（run 没有停）：留在本阶段，重新下发。"""
        return self.name


# ----------------------------------------------------------------------
# 串行阶段
# ----------------------------------------------------------------------


class SelectWorkdir(Phase):
    """问人工作目录。只有拿不到工作目录的调用方才会走到这里（CLI 一律给 workdir）。"""

    name = "SELECT_WORKDIR"
    label = "确定工作目录"
    targets = frozenset({"ALIGN_CONTRACT"})

    def enter(self, ctx: Any) -> str | None:
        """向人发工作目录选择请求。"""
        ctx.send(
            "human.workspace.select",
            dict(
                interaction_kind="workspace.select",
                title="确定工作目录",
                questions=[
                    {"field": "mode", "label": "使用已有目录 (existing) 还是新建目录 (new)", "required": True},
                    {"field": "workdir", "label": "工作目录路径", "required": True},
                ],
                response_type="workspace.select.answer",
            ),
            task_id=f"{ctx.state['run_id']}-select-workdir",
        )
        return None

    def on_reply(self, ctx: Any, message: Any) -> str | None:
        """从答复里取出工作目录与模式记进 state，然后去对齐契约。做法：没答 mode 时按是否报了已有文件推断 existing 或 new，只记答案不探文件系统。"""
        # 看目录是主 Agent 的事（它有工具，也能把找到的内容告诉用户）；这里只检查答复合不合用。
        # 已有目录却不存在是硬错误；没答 mode 就按它报上来的文件清单推断，绝不在这里探文件系统。
        answers = message.payload
        state = ctx.state
        mode = str(answers.get("mode") or "").strip().lower()
        if not mode:
            mode = "existing" if answers.get("existing_files") else "new"
        state["workdir"] = str(answers["workdir"]).strip()
        state["workspace_mode"] = mode
        state["workspace_scan"] = {
            "existing_files": [str(item) for item in answers.get("existing_files") or []],
            "existing_contract": answers.get("existing_contract"),
        }
        return "ALIGN_CONTRACT"


class AlignContract(Phase):
    """SE 与人对齐立项信息，带回契约。"""

    name = "ALIGN_CONTRACT"
    label = "对齐立项信息"
    targets = frozenset({"EVAL_INIT"})

    def enter(self, ctx: Any) -> str | None:
        """向 SE 发对齐立项请求，带上模板与已有契约。"""
        state = ctx.state
        scan = state["workspace_scan"]
        ctx.send(
            "se.align_contract",
            dict(
                workdir=state["workdir"],
                workspace_mode=state["workspace_mode"],
                existing_files=scan.get("existing_files", []),
                existing_contract=scan.get("existing_contract"),
                existing_contract_error=scan.get("contract_error"),
                contract_template=DEFAULT_CONTRACT,
            ),
            task_id=f"{state['run_id']}-align-contract",
            session_id=f"{state['run_id']}-se-align",
        )
        return None

    def on_reply(self, ctx: Any, message: Any) -> str | None:
        """校验契约、存盘并记进 state，然后去准备测试环境。做法：validate_contract 失败抛 ProtocolError，成功则写 contract.yaml 并保存路径与内容。"""
        state = ctx.state
        try:
            validated = validate_contract(
                message.payload["contract"], default_project_name=Path(state["workdir"]).name
            )
        except ValueError as error:
            raise ProtocolError(str(error)) from error
        state["contract_path"] = str(save_contract(validated, Path(state["workdir"]) / "contract.yaml"))
        state["contract"] = validated
        return "EVAL_INIT"


class EvalInit(Phase):
    """准备测压环境，由 subAgent 直接存给 eval 模块。"""

    name = "EVAL_INIT"
    label = "准备测试环境"
    targets = frozenset({"BASELINE"})

    def enter(self, ctx: Any) -> str | None:
        """派 init_eval_env 任务准备测压环境。"""
        state = ctx.state
        roles = state["roles"]
        ctx.send(
            "eval_init.init_eval_env",
            dict(
                workdir=state["workdir"],
                contract=state["contract"],
                eval_mailbox=roles["eval_module"],
                experience_mailbox=roles["experience_module"],
                citation=outer_loop.CITATION_HINT,
            ),
            task_id=f"{state['run_id']}-eval-init",
            session_id=f"{state['run_id']}-eval-init",
        )
        return None

    def on_reply(self, ctx: Any, message: Any) -> str | None:
        """记下环境就绪标记与文件路径，然后去基线。"""
        state = ctx.state
        state["eval_env_ready"] = True
        state["eval_env_file"] = str(message.payload.get("eval_env_file") or "")
        return "BASELINE"


class Baseline(Phase):
    """基线（exp0）：先确保有卡池，再让基线实验走完整条步骤链。

    没有卡池时向 resource 模块要一次（`update_pool`）；回执由 `pool_updated` 接，它会在这时
    重新进入本阶段。基线自己的每一步在 `experiment.py`。
    """

    name = "BASELINE"
    label = "基线测试中"
    targets = frozenset({"PULL_CODE", "SE_PLAN"})

    def enter(self, ctx: Any) -> str | None:
        """卡池没好就先要卡池，好了就起基线。做法：pool 为空时只在没有在途更新请求的情况下发一次 resource.update，然后等回执；pool 已就绪就直接启动基线。"""
        state = ctx.state
        if state["pool"] is None:
            if not waits.pending(state, message="resource.update"):
                update_pool(ctx, (state["contract"].get("environment") or {}).get("machines"))
            return None  # 等卡池的回执
        start_baseline(ctx)
        return None

    def on_experiment_finished(self, ctx: Any, message: Any) -> str | None:
        """基线实验结束时按结果决定去拉代码、规划还是收场。"""
        return baseline_finished(ctx, ctx.state["experiments"][message.exp_id])


class PullCode(Phase):
    """把框架代码拉到本地并管起来（main 就是 exp0）。"""

    name = "PULL_CODE"
    label = "拉取框架代码"
    targets = frozenset({"SE_PLAN"})

    def enter(self, ctx: Any) -> str | None:
        """派 pull_code 任务按契约框架名拉代码到本地。"""
        state = ctx.state
        framework = str((state["contract"].get("engine") or {}).get("name") or "vllm")
        ctx.send(
            "code.pull_code",
            dict(
                workdir=state["workdir"],
                contract=state["contract"],
                framework=framework,
                target_dir=str(Path(state["workdir"]) / "code" / framework),
            ),
            task_id=f"{state['run_id']}-pull-code",
            session_id=f"{state['run_id']}-pull-code",
        )
        return None

    def on_reply(self, ctx: Any, message: Any) -> str | None:
        """记下代码仓信息，然后去 SE 规划。"""
        ctx.state["code_repo"] = dict(message.payload["code_repo"])
        return "SE_PLAN"


class SePlan(Phase):
    """SE 分析并出本轮实验卡。"""

    name = "SE_PLAN"
    label = "分析出卡中"
    targets = frozenset({"EXPERIMENTS"})

    def enter(self, ctx: Any) -> str | None:
        """派 plan_round 任务让 SE 出分析与本轮实验卡。做法：把契约、基线、main、历史与资源池一并交给 SE，本轮卡数与输出目录按契约和轮次算。"""
        state = ctx.state
        roles = state["roles"]
        round_number = int(state["round"])
        expected = experiments_per_round(state)
        ctx.send(
            "se.plan_round",
            dict(
                round=round_number,
                workdir=state["workdir"],
                contract=state["contract"],
                baseline=state["baseline"],
                current_main=state["main_exp"],
                code_repo=state.get("code_repo"),
                pool=state.get("pool"),
                previous_analysis_report=state.get("analysis_report"),
                history=experiment.history(state),
                experiments_per_round=expected,
                output_dir=str(Path(state["workdir"]) / "cycles" / f"round_{round_number}"),
                resource_mailbox=roles["resource_module"],
                experience_mailbox=roles["experience_module"],
                citation=outer_loop.CITATION_HINT,
                keep_agent_alive=True,
            ),
            task_id=f"{state['run_id']}-round-{round_number}-plan",
            session_id=se_session(state),
            objective=(
                f"第 {round_number} 轮规划：加载知识库；分析模型/prof/host→device，产出分析报告与 "
                f"{expected} 张实验卡（每张写清前因后果、预期收益、卡数、基线实验；所有卡卡数之和须超过"
                "资源池总卡数）。完成后保持实例不关闭。"
            ),
        )
        return None

    def on_reply(self, ctx: Any, message: Any) -> str | None:
        """记下分析报告、诊断与代码仓，然后按回来的卡登记一批实验。做法：有 code_repo 就更新，记下 analysis_report 与诊断，交给 schedule_batch 登记。"""
        output = message.payload
        state = ctx.state
        if isinstance(output.get("code_repo"), dict) and output["code_repo"]:
            state["code_repo"] = output["code_repo"]
        state["analysis_report"] = str(output["analysis_report"])
        record_diagnosis(state, output)
        outer_loop.se_cited(ctx, output)
        return schedule_batch(ctx, output["experiment_cards"], kind="cards")


class SeReview(Phase):
    """整轮结果交 SE：合入 main、处理冲突，给下一轮卡（或者宣告达标）。"""

    name = "SE_REVIEW"
    label = "复盘中"
    targets = frozenset({"EXPERIMENTS"})

    def enter(self, ctx: Any) -> str | None:
        """派 review_round 任务让 SE 复盘本轮。做法：把本轮批次结果、历史与引用报告交给 SE，要求它合入 main、解决冲突并出下一轮卡。"""
        state = ctx.state
        roles = state["roles"]
        round_number = int(state["round"])
        expected = experiments_per_round(state)
        batch = state["current_batch"] or {"kind": "cards", "exp_ids": []}
        ctx.send(
            "se.review_round",
            dict(
                round=round_number,
                workdir=state["workdir"],
                contract=state["contract"],
                code_repo=state.get("code_repo"),
                current_main=state["main_exp"],
                pool=state.get("pool"),
                batch=batch,
                results=[experiment.report_for_se(state, exp_id) for exp_id in batch["exp_ids"]],
                history=experiment.history(state),
                previous_analysis_report=state.get("analysis_report"),
                experiments_per_round=expected,
                output_dir=str(Path(state["workdir"]) / "cycles" / f"round_{round_number}"),
                experience_mailbox=roles["experience_module"],
                citation=outer_loop.CITATION_HINT,
                citation_report=outer_loop.citation_report(state),
                keep_agent_alive=True,
            ),
            task_id=f"{state['run_id']}-round-{round_number}-review-{int(state['task_seq'])}",
            session_id=se_session(state),
            objective=(
                f"第 {round_number} 轮复盘：本轮实验已全部结束。分析全部结果，判断并解决特性冲突，"
                "把该合入的合入 main，按需安排一次特性合并 exp，并给出下一轮实验卡"
                f"（默认 {expected} 张，卡数之和须超过资源池总卡数）。完成后保持实例不关闭。"
            ),
        )
        return None

    def on_reply(self, ctx: Any, message: Any) -> str | None:
        """按复盘结果决定达标收工、合入验证、下一轮实验还是结束。做法：达标就结束 run，有合并实验就登记一批 merge，轮数用完或没有下一轮卡也结束，其余情况轮次加一登记下一轮卡。"""
        output = message.payload
        state = ctx.state
        if isinstance(output.get("code_repo"), dict) and output["code_repo"]:
            state["code_repo"] = output["code_repo"]
        if output.get("analysis_report"):
            state["analysis_report"] = str(output["analysis_report"])
        state["last_review"] = {
            "round": int(state["round"]),
            "merged_exp_ids": list(output.get("merged_exp_ids") or []),
        }
        record_diagnosis(state, output)
        outer_loop.se_cited(ctx, output)

        # SE 已经把该合的合进 main：达标就在这里收工。
        if target_reached_by(state):
            return self.end(ctx, STOPPED, "target_reached")
        merge = output.get("merge_experiment")
        if isinstance(merge, dict) and merge:
            # 下一轮要建在 main 上，所以先验证一次合并后的 main。
            return schedule_batch(ctx, [merge], kind="merge")
        if int(state["round"]) >= int(state["contract"]["execution"]["max_cycles"]):
            return self.end(ctx, STOPPED, "max_cycles_reached")
        next_cards = output.get("next_cards")
        if not isinstance(next_cards, list) or not next_cards:
            return self.end(ctx, STOPPED, "no_more_experiments")
        state["round"] = int(state["round"]) + 1
        return schedule_batch(ctx, next_cards, kind="cards")


# ----------------------------------------------------------------------
# 并行阶段与收场
# ----------------------------------------------------------------------


class Experiments(Phase):
    """一批实验并行跑；每个实验走完自己的步骤链时来报一声，全部走到头就去复盘。"""

    name = "EXPERIMENTS"
    label = "并行实验中"
    targets = frozenset({"SE_REVIEW"})

    def enter(self, ctx: Any) -> str | None:
        """把这一批还停在 planned 的实验逐个启动。"""
        # 进入这一阶段＝把这一批还没起跑的实验放出去（每个实验从申请卡开始走自己的步骤链）。
        for exp in batch_experiments(ctx.state):
            if exp["status"] == "planned":
                experiment.launch(ctx, exp)
        return None

    def on_experiment_finished(self, ctx: Any, message: Any) -> str | None:
        """一个实验结束时更新 main 并检查这批是否全部结束。做法：被采纳的合并实验成为新的 main_exp，这批全部到达终态时返回 SE_REVIEW。"""
        state = ctx.state
        exp = state["experiments"][message.exp_id]
        if exp["kind"] == "merge" and exp.get("decision") == "ADOPT":
            # 合并后的 main 测过了：它成为后续实验的参照。
            state["main_exp"] = {
                "exp_id": exp["exp_id"],
                "exp_dir": exp.get("exp_dir"),
                "final_record": exp.get("final_record"),
                "summary": (exp.get("compare") or {}).get("candidate"),
                "profiles": exp.get("profiles") or {},
            }
        if all(item["status"] in TERMINAL_STATUSES for item in batch_experiments(state)):
            return "SE_REVIEW"
        return None


class Stopping(State):
    """收场中：人叫停、达标、轮数用完、失败，都先到这里。

    进入时把还在途的东西收掉：run 名下的等待放弃，在途的实验逐个中止（服务已经起来的先让
    subAgent 收尾再还卡，没起来的直接还卡）。然后什么都不发，只等它们回音；没有在途的了，
    由 `settle` 落到终点。
    """

    name = STOPPING
    label = "收场中"
    targets = frozenset({STOPPED, FAILED})

    def enter(self, ctx: Any) -> str | None:
        """放弃 run 名下的等待，再逐个中止在途实验。"""
        state = ctx.state
        waits.abandon_run_waits(ctx)
        for exp in list(experiment.live(state)):
            experiment.interrupt(ctx, exp, Aborted(str(state.get("stop_reason") or "stopped")))
        return None


class RunMachine(Machine):
    """整个 run 一台：记录就是 run 的 state，当前阶段存在 `stage`。"""

    states: ClassVar[dict[str, type[State]]] = {}
    key = "stage"
    initial = SelectWorkdir.name
    terminals = frozenset({STOPPED, FAILED})
    common_targets = frozenset({STOPPING})

    @property
    def owner(self) -> str:
        """返回 run 在等待登记里用的 owner 名。"""
        return waits.RUN

    def entered(self, ctx: Any) -> None:
        """换阶段时按阶段名推出对外 status。做法：终点阶段直接用阶段名，其余一律记 ACTIVE。"""
        # status 是给外面看的（driver、CLI）：只在换阶段时由阶段名推出来，不单独维护。
        stage = self.current
        self.record["status"] = stage if stage in END_STAGES else ACTIVE

    def finished(self, ctx: Any) -> None:
        """run 落到终点时做最后的收束。"""
        finalize(ctx)


RunMachine.states = {
    cls.name: cls
    for cls in (
        SelectWorkdir,
        AlignContract,
        EvalInit,
        Baseline,
        PullCode,
        SePlan,
        Experiments,
        SeReview,
        Stopping,
    )
}
check_or_raise(RunMachine)


# ----------------------------------------------------------------------
# 收场
# ----------------------------------------------------------------------


def conclude(ctx: Any, status: str, reason: str) -> bool:
    """记下 run 的结论，已进入收场的保持第一个结论。做法：stage 已在终点集合就直接返回 False，否则写入 end_status 与 stop_reason、清掉待发的卡池变更并返回 True。

    记下 run 的结论（STOPPED / FAILED 与原因）。

    已经在收场或已经结束的 run 保持第一个结论，不受后来的 stop / 失败影响。返回这次是不是新的结论。
    """
    state = ctx.state
    if state["stage"] in END_STAGES:
        return False
    state["end_status"] = status
    state["stop_reason"] = reason
    state["queued_pool_change"] = None
    return True


def begin_end(ctx: Any, status: str, reason: str) -> None:
    """在阶段之外结束 run，记结论并送进 STOPPING。做法：conclude 成功才把状态机跳到 STOPPING。

    run 要结束了，而此刻不在任何阶段的回执处理里（人叫停、不挂在阶段上的调用失败）：
    记下结论，把 run 放进 STOPPING。阶段自己的处理函数直接返回 STOPPING（见 `Phase.end`）。"""
    if conclude(ctx, status, reason):
        RunMachine(ctx.state).goto(ctx, STOPPING)


def settle(ctx: Any) -> None:
    """收场就绪时把 run 落到终点。做法：不在 STOPPING、还有在途实验或有等待在途就返回，否则跳到 end_status，缺省 STOPPED。

    STOPPING 之下：在途的实验都收完了、run 名下没有还在等回音的，就可以落终点。"""
    state = ctx.state
    machine = RunMachine(state)
    if machine.current != STOPPING or experiment.live(state) or waits.blocking(state):
        return
    machine.goto(ctx, str(state.get("end_status") or STOPPED))


def finalize(ctx: Any) -> None:
    """落到终点时通知协调者，失败的 run 再补一条事故。做法：发 control.stop，stage 是 FAILED 且还没有同样的 run_failed 事故时补报一条 FATAL。

    落到终点：通知协调者 run 结束了；失败的 run 另记一条事故——用户绝不该自己去发现这件事。"""
    state = ctx.state
    reason = state.get("stop_reason") or "stopped"
    state["stop_reason"] = reason
    ctx.send("control.stop", {"reason": reason})
    if state["stage"] != FAILED:
        return
    already = any(
        item.get("action") == "run_failed" and item.get("error") == reason for item in state.get("incidents", [])
    )
    if not already:
        reporting.incident(
            ctx,
            severity=FATAL,
            source="workflow",
            action="run_failed",
            error=str(reason),
            error_type="RunFailed",
            impact="项目已停止，没有可继续的阶段",
            next_step="需人工介入：处理原因后重新开始",
        )


# ----------------------------------------------------------------------
# 资源池
# ----------------------------------------------------------------------


def update_pool(ctx: Any, machines: Any, ports: Any = None) -> None:
    """向 resource 模块发一次卡池刷新请求。做法：按需带上端口，请求挂在 RUN 名下独立发出，回执交给 pool_updated。

    向 resource 模块要一次卡池刷新（按契约初始化，或者人通知的卡变更）。

    它不挂在阶段上：回执与失败统一由 `pool_updated` 接（engine 的 `RUN_CALLS`）。
    """
    fields: dict[str, Any] = {"workdir": ctx.state["workdir"], "machines": machines}
    if ports is not None:
        fields["ports"] = ports
    ctx.send("resource.update", fields, owner=waits.RUN, standalone=True, on_reply="pool_updated")


def pool_change(ctx: Any, machines: Any, ports: Any = None) -> None:
    """处理人通知的卡变更。做法：已有更新在途就先存进 queued_pool_change，否则立即 update_pool。

    人通知卡变了：卡池由 workflow 更新，不靠主 Agent。

    已经有一次更新在途时不丢掉这一次：先记下，等在途的回执到了再补发。
    """
    state = ctx.state
    if waits.pending(state, message="resource.update"):
        state["queued_pool_change"] = {"machines": machines, "ports": ports}
        return
    update_pool(ctx, machines, ports)


def pool_updated(ctx: Any, wait: dict[str, Any], message: Any) -> None:
    """处理 resource.update 的回执。做法：失败时报事故并让 run 失败，成功则交给 apply_pool。

    `resource.update` 的回执：记下卡池，或者——没成功——让 run 失败。"""
    if isinstance(message, Failed):
        reporting.incident(
            ctx,
            severity=FATAL,
            source=message.source,
            action="run_failed",
            error=message.error,
            error_type=message.error_type,
            impact="没有可用的卡池，任何实验都无法开始",
            next_step="需人工介入：确认机器、卡与端口后重发 resource.changed",
            message_type="resource.update",
            call_id=wait["id"],
            attempt=wait.get("attempts"),
            max_attempts=wait.get("max_attempts"),
        )
        ctx.end_run(FAILED, message.error)
        return
    apply_pool(ctx, message.payload)


def apply_pool(ctx: Any, payload: dict[str, Any]) -> None:
    """把新卡池写进 state，并处理被回收的卡与被拒的申请。做法：记下 machines 与 capacity，对 revoked 和 denied_requests 逐个打断对应实验，唤醒排队实验，基线在等卡池时重进 BASELINE，最后补发暂存的变更。"""
    state = ctx.state
    state["pool"] = {"machines": payload.get("machines"), "capacity": payload.get("capacity")}
    for item in payload.get("revoked") or []:
        # 分到的卡被回收了：这个实验就地收尾（停服务、还剩下的卡）。
        target = state["experiments"].get(str((item or {}).get("exp_id") or ""))
        if target is not None:
            experiment.interrupt(ctx, target, Aborted(f"cards_revoked: {(item or {}).get('lost_cards')}"))
    for item in payload.get("denied_requests") or []:
        # 排着的申请已经不可能满足：按失败收尾。
        target = state["experiments"].get(str((item or {}).get("exp_id") or ""))
        if target is not None and not target.get("final_status"):
            experiment.interrupt(ctx, target, Failed(f"resource_denied: {(item or {}).get('reason')}"))
    experiment.wake_queued(ctx, force=True, reason="pool_changed")
    machine = RunMachine(state)
    if state["status"] == ACTIVE and machine.current == Baseline.name and "exp0" not in state["experiments"]:
        machine.goto(ctx, Baseline.name)  # 基线一直在等这个卡池
    queued = state.get("queued_pool_change")
    if queued and state["status"] == ACTIVE:
        state["queued_pool_change"] = None
        update_pool(ctx, queued["machines"], queued.get("ports"))


# ----------------------------------------------------------------------
# 实验卡与基线
# ----------------------------------------------------------------------


def start_baseline(ctx: Any) -> None:
    """登记并启动 exp0 基线实验，已有就跳过。"""
    state = ctx.state
    if "exp0" in state["experiments"]:
        return
    exp = experiment.new_experiment(
        ctx,
        exp_id="exp0",
        kind="baseline",
        round_number=0,
        title="baseline",
        card=None,
        baseline_exp_id=None,
        cards=int(state["contract"]["execution"]["baseline_cards"]),
    )
    state["experiments"]["exp0"] = exp
    experiment.launch(ctx, exp)


def baseline_finished(ctx: Any, exp: dict[str, Any]) -> str | None:
    """基线成功结束时记下基线与 main，然后进入内环。做法：非 succeeded 直接返回，成功则把最终测试记录汇总进 baseline 与 main_exp，达标就收场，否则轮次置 1 并去拉代码或规划。

    基线成功走到了头：记下它、进内环。

    没成的基线走不到这里——失败当场 run 就进了收场（engine 的 `_baseline_decides`）。
    """
    state = ctx.state
    if exp["status"] != "succeeded":
        return None
    view = exp.get("final_record") or {}
    summary = summarize_view(view, ctx.policy())
    state["baseline"] = {
        "exp_id": "exp0",
        "exp_dir": exp.get("exp_dir"),
        "endpoint": exp.get("endpoint"),
        "device_count": (exp.get("allocation") or {}).get("card_count"),
        "summary": summary,
        "profiles": exp.get("profiles") or {},
        "final_record": view,
        "result_md": (exp.get("result") or {}).get("result_md"),
    }
    state["main_exp"] = {
        "exp_id": "exp0",
        "exp_dir": exp.get("exp_dir"),
        "final_record": view,
        "summary": summary,
        "profiles": exp.get("profiles") or {},
    }
    state["exp_counter"] = 1
    if exp.get("target_reached"):
        conclude(ctx, STOPPED, "target_reached")
        return STOPPING
    state["round"] = 1
    return "PULL_CODE" if not state.get("code_repo") else "SE_PLAN"


def schedule_batch(ctx: Any, cards: list[Any], *, kind: str) -> str:
    """登记一批实验并返回该去的阶段。做法：先把每张卡规范化，再按 exp_counter 分配 exp_id 建记录，最后写 current_batch 并返回 EXPERIMENTS。

    登记一批实验（先全部核对完再登记，不会登一半）；返回该去的阶段。"""
    state = ctx.state
    known = list(state["experiments"])
    prepared = [normalize_card(state, card, known) for card in cards]
    exp_ids: list[str] = []
    for card in prepared:
        exp_id = f"exp{int(state['exp_counter'])}"
        state["exp_counter"] = int(state["exp_counter"]) + 1
        state["experiments"][exp_id] = experiment.new_experiment(
            ctx,
            exp_id=exp_id,
            kind=kind,
            round_number=int(state["round"]),
            title=card["title"],
            card=card,
            baseline_exp_id=card["baseline_exp_id"],
            cards=card["cards"],
        )
        exp_ids.append(exp_id)
    state["current_batch"] = {"kind": kind, "exp_ids": exp_ids, "started_at": utc_now()}
    return Experiments.name


def normalize_card(state: dict[str, Any], card: Any, known: list[str]) -> dict[str, Any]:
    """校验并补全一张实验卡，返回规范化的卡。做法：逐项校验 title、cards、baseline_exp_id 与 may_affect_accuracy，缺理由或预期收益时只记进 incomplete_fields 不报错。"""
    if not isinstance(card, dict):
        raise ProtocolError("each experiment card must be an object")
    title = str(card.get("title") or "").strip()
    if not title:
        raise ProtocolError("each experiment card requires a title")
    raw_cards = card.get("cards")
    if isinstance(raw_cards, bool) or not isinstance(raw_cards, int) or raw_cards < 1:
        raise ProtocolError(f"experiment card {title!r} requires cards as a positive integer")
    baseline_exp_id = str(card.get("baseline_exp_id") or "").strip() or default_baseline(state)
    if baseline_exp_id not in known:
        raise ProtocolError(
            f"experiment card {title!r} references unknown baseline_exp_id {baseline_exp_id!r}"
        )
    may_affect = card.get("may_affect_accuracy", False)
    if not isinstance(may_affect, bool):
        raise ProtocolError(f"experiment card {title!r}: may_affect_accuracy must be boolean")

    normalized = dict(card)
    normalized.update(
        {
            "title": title,
            "cards": int(raw_cards),
            "baseline_exp_id": baseline_exp_id,
            "may_affect_accuracy": may_affect,
            "branch_from": str(card.get("branch_from") or "main").strip() or "main",
        }
    )
    incomplete = [field for field in ("rationale", "expected_gain") if not str(card.get(field) or "").strip()]
    if incomplete:
        # 随本轮结果报回给 SE，不让 run 失败。
        normalized["incomplete_fields"] = incomplete
    return normalized


def record_diagnosis(state: dict[str, Any], output: dict[str, Any]) -> None:
    """把一步回报里的诊断记进 state，供后续卡片的 diagnosis_id 引用。

    做法：取 diagnosis.diagnosis_id，没有就什么都不做；有就按 id 记下轮次、signature、diagnosis 与
    profile_refs（引擎要靠这份记录判断卡片引用的诊断是否存在）。"""
    diagnosis = output.get("diagnosis")
    if not isinstance(diagnosis, dict):
        return
    diagnosis_id = str(diagnosis.get("diagnosis_id") or "").strip()
    if not diagnosis_id:
        return
    state.setdefault("diagnoses", {})[diagnosis_id] = {
        "round": int(state.get("round") or 0),
        "signature": output.get("signature"),
        "diagnosis": diagnosis,
        "profile_refs": [str(item) for item in (output.get("profile_refs") or [])],
    }


# ----------------------------------------------------------------------
# 查询
# ----------------------------------------------------------------------

def batch_experiments(state: dict[str, Any]) -> list[dict[str, Any]]:
    """返回当前这一批的实验记录。"""
    batch = state["current_batch"] or {"exp_ids": []}
    return [state["experiments"][exp_id] for exp_id in batch["exp_ids"]]


def target_reached_by(state: dict[str, Any]) -> str | None:
    """找第一个被采纳且最差 QPS 已达标的实验。做法：遍历实验，只看 decision 为 ADOPT 的对比结果，其 candidate 的 min 达到契约的每卡 QPS 即返回实验 id。

    The first adopted experiment whose worst run already meets the target per-card QPS."""
    target = float(state["contract"]["target"]["qps_per_card"])
    for work in state["experiments"].values():
        compare = work.get("compare")
        if not isinstance(compare, dict) or compare.get("decision") != "ADOPT":
            continue
        worst = (compare.get("candidate") or {}).get("min")
        if isinstance(worst, (int, float)) and not isinstance(worst, bool) and float(worst) >= target:
            return str(work["exp_id"])
    return None


def experiments_per_round(state: dict[str, Any]) -> int:
    """返回契约规定的每轮实验卡数。"""
    return int(state["contract"]["execution"]["experiments_per_round"])


def se_session(state: dict[str, Any]) -> str:
    """返回内环共用的 SE session 名。"""
    # 整个内环只用一个 SE 实例：规划和每一轮复盘都是它。
    return f"{state['run_id']}-{state['roles']['optimizer'].lower()}"


def default_baseline(state: dict[str, Any]) -> str:
    """返回没有指定基线时的缺省基线实验 id。"""
    return str((state.get("main_exp") or {}).get("exp_id") or (state.get("baseline") or {}).get("exp_id") or "")
