"""文件职责：从扫描结果里按固定规则挑出优化点，分成三类（流程 / 工具 / 经验）。

Deterministic findings over the L7 evidence: flow, tools, experiences.

职责范围（只管"看出问题"，不管"怎么改"）：
- 管：一组可复算的规则（阈值写在本文件里，不藏在提示词里），每条命中的规则产出一条 finding：
  哪个桶、多严重、依据是哪几个 run/实验、建议动哪一类东西。
- 不管：改代码、改经验、发布。提案在 `propose.py`，落地永远是人工/另一个 agent。

一条硬规矩：**没有数据就不许编**。规则靠证据里真有的字段判断；字段缺就这条规则不响
（绝不"看起来像是…"）。命中的每条 finding 都指得回具体的 run / exp / 步骤。
"""

from __future__ import annotations

import statistics
from typing import Any

FLOW = "flow"
TOOL = "tool"
EXPERIENCE = "experience"

# 规则阈值（集中在这里，改它们 = 改判定口径，应当在人评时一起看）。
MIN_EXPERIMENTS = 3          # 少于此数不判"无采纳轮次"这类统计
NO_ADOPT_ROUNDS = 2          # 连续几轮没采纳算问题
INCONCLUSIVE_RATIO = 0.40    # 结论含糊占比
DOMINANT_REASON = 3          # 同一个失败理由出现几次算"主导原因"
MODULE_FAILURES = 3          # 同一模块执行失败几次算"反复"
BLOCKED_COUNT = 2            # BLOCKED 几次算测量链路有问题
CV_HIGH = 0.03               # 单侧 CV 中位数超过它就认为噪声偏高（契约门槛是 0.05）
CITED_MIN = 3                # 一条经验被引用几次才够判断有效性
REJECT_RATIO = 0.7           # 引用后失败占比过高
UNCITED_RATIO = 0.5          # 库里一半以上从没被引用


def analyze(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """跑全部规则，返回命中的优化点（按严重度与桶排序）。"""
    findings: list[dict[str, Any]] = []
    findings.extend(_flow_rules(snapshot))
    findings.extend(_tool_rules(snapshot))
    findings.extend(_experience_rules(snapshot))
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(findings, key=lambda item: (order.get(item["severity"], 3), item["finding_id"]))


def _finding(
    bucket: str,
    rule: str,
    severity: str,
    statement: str,
    *,
    evidence: list[dict[str, Any]],
    action: str,
    effect: str,
) -> dict[str, Any]:
    """一条优化点。"""
    return {
        "finding_id": f"{bucket}:{rule}",
        "bucket": bucket,
        "rule": rule,
        "severity": severity,
        "statement": statement,
        "evidence": evidence,
        "suggested_action": action,
        "expected_effect": effect,
    }


# ----------------------------------------------------------------------
# ① 流程：调优流程本身有没有问题（轮次、判定纪律、失败处理）
# ----------------------------------------------------------------------


def _flow_rules(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """流程类规则：连续无采纳、结论含糊、失败理由集中、往返过多、单轮太慢。"""
    out: list[dict[str, Any]] = []
    runs = snapshot.get("runs") or []
    totals = snapshot.get("totals") or {}
    experiments = int(totals.get("experiments") or 0)

    streak = _longest_no_adopt_streak(runs)
    if experiments >= MIN_EXPERIMENTS and streak["length"] >= NO_ADOPT_ROUNDS:
        out.append(
            _finding(
                FLOW,
                "no_adopt_rounds",
                "high",
                f"连续 {streak['length']} 轮没有任何实验被采纳（{streak['run_id']} 第 {streak['rounds']} 轮）",
                evidence=[{"run_id": streak["run_id"], "rounds": streak["rounds"], "exp_ids": streak["exp_ids"]}],
                action="先查诊断与对照：加同批对照哨兵（champion 同批重测），再决定是收窄搜索面还是补新知识",
                effect="把'没效果'与'测不准'分开，避免继续拿被污染的历史基线判候选",
            )
        )

    verdicts = totals.get("verdicts") or {}
    decided = sum(int(count) for count in verdicts.values())
    vague = int(verdicts.get("INCONCLUSIVE") or 0) + int(verdicts.get("BLOCKED") or 0)
    if decided >= MIN_EXPERIMENTS and vague / decided >= INCONCLUSIVE_RATIO:
        out.append(
            _finding(
                FLOW,
                "inconclusive_heavy",
                "medium",
                f"判定里 {vague}/{decided} 是 INCONCLUSIVE 或 BLOCKED（{vague / decided:.0%}），大部分轮次拿不到结论",
                evidence=[{"run_id": run.get("run_id"), "verdicts": run.get("verdicts")} for run in runs],
                action="核对 MDE 与样本量：要么每点加正式重复次数，要么把 min_effect 提到可分辨的区间",
                effect="把'证据不足'变成可预期的成本，而不是白跑一轮",
            )
        )

    reasons: dict[str, int] = {}
    holders: dict[str, list[str]] = {}
    for run in runs:
        for exp in run.get("experiments") or []:
            for reason in exp.get("reasons") or []:
                key = str(reason)
                reasons[key] = reasons.get(key, 0) + 1
                holders.setdefault(key, []).append(str(exp.get("exp_id")))
    dominant = [(key, count) for key, count in reasons.items() if count >= DOMINANT_REASON]
    if dominant:
        key, count = max(dominant, key=lambda item: item[1])
        out.append(
            _finding(
                FLOW,
                "dominant_reason",
                "medium",
                f"同一个失败理由反复出现：{key}（{count} 次）",
                evidence=[{"reason": key, "count": count, "exp_ids": holders.get(key, [])[:10]}],
                action="按这个理由回溯一轮诊断与实验卡，检查是搜索面太窄、还是门槛本身就够不到",
                effect="把最多的那类无结论轮次变成一次结构性判断",
            )
        )

    if int(totals.get("failures") or 0) >= MODULE_FAILURES * 2:
        out.append(
            _finding(
                FLOW,
                "module_failures",
                "medium",
                f"调用失败共 {totals.get('failures')} 次，流程往返被工具稳定性拖累",
                evidence=[
                    {"run_id": run.get("run_id"), "failure_by_actor": run.get("failure_by_actor")} for run in runs
                ],
                action="把反复失败的模块单列：先查它的入口、超时与重试配置，再谈流程优化",
                effect="减少同一轮里重试与超时占掉的墙钟",
            )
        )

    slow = _slow_rounds(runs)
    if slow:
        out.append(
            _finding(
                FLOW,
                "slow_rounds",
                "low",
                f"单轮墙钟中位数 {slow['median_hours']:.1f} 小时，超过 3 小时",
                evidence=slow["evidence"],
                action="看这一轮里测量占多少：并发点数、每点重复次数、prof 次数；能并行的模块是否真并行",
                effect="同样卡时下多试几个想法",
            )
        )
    return out


def _longest_no_adopt_streak(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """每个 run 内，按轮次看"连续几轮没有 ADOPT"，返回最长的一串。"""
    best = {"length": 0, "run_id": None, "rounds": [], "exp_ids": []}
    for run in runs:
        by_round: dict[int, list[dict[str, Any]]] = {}
        for exp in run.get("experiments") or []:
            round_number = exp.get("round")
            if isinstance(round_number, int):
                by_round.setdefault(round_number, []).append(exp)
        streak_rounds: list[int] = []
        streak_exps: list[str] = []
        for round_number in sorted(by_round):
            items = by_round[round_number]
            if not items:
                continue
            adopted = any(item.get("decision") == "ADOPT" for item in items)
            if adopted:
                if len(streak_rounds) > best["length"]:
                    best = {
                        "length": len(streak_rounds),
                        "run_id": run.get("run_id"),
                        "rounds": list(streak_rounds),
                        "exp_ids": list(streak_exps),
                    }
                streak_rounds, streak_exps = [], []
            else:
                streak_rounds.append(round_number)
                streak_exps.extend(str(item.get("exp_id")) for item in items)
        if len(streak_rounds) > best["length"]:
            best = {
                "length": len(streak_rounds),
                "run_id": run.get("run_id"),
                "rounds": list(streak_rounds),
                "exp_ids": list(streak_exps),
            }
    return best


def _slow_rounds(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """按"轮次上下文记录的时间差"估单轮墙钟；够 2 个样本才判。"""
    from . import read

    durations: list[float] = []
    evidence: list[dict[str, Any]] = []
    for run in runs:
        stamps = []
        for context in run.get("round_contexts") or []:
            moment = read.at(context.get("at"))
            if moment is not None:
                stamps.append((moment, context.get("round")))
        stamps.sort()
        for (left, round_a), (right, round_b) in zip(stamps, stamps[1:]):
            hours = (right - left).total_seconds() / 3600.0
            if hours <= 0:
                continue
            durations.append(hours)
            evidence.append({"run_id": run.get("run_id"), "from_round": round_a, "to_round": round_b, "hours": round(hours, 2)})
    if len(durations) < 2:
        return None
    middle = statistics.median(durations)
    if middle <= 3.0:
        return None
    return {"median_hours": middle, "evidence": evidence[:10]}


# ----------------------------------------------------------------------
# ② 工具：eval / prof / resource / compare 这些动手的东西有没有问题
# ----------------------------------------------------------------------


def _tool_rules(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """工具类规则：某模块反复失败、BLOCKED、指标取不到、prof 链路不稳、噪声偏高。"""
    out: list[dict[str, Any]] = []
    runs = snapshot.get("runs") or []

    actor_failures: dict[str, int] = {}
    for run in runs:
        for actor, count in (run.get("failure_by_actor") or {}).items():
            actor_failures[actor] = actor_failures.get(actor, 0) + int(count)
    hot = {actor: count for actor, count in actor_failures.items() if count >= MODULE_FAILURES}
    if hot:
        actor = max(hot, key=lambda name: hot[name])
        out.append(
            _finding(
                TOOL,
                "tool_failures",
                "high",
                f"模块 {actor} 执行失败 {hot[actor]} 次（看它自己的输入、超时与重试配置）",
                evidence=[{"actor": name, "failures": count} for name, count in sorted(hot.items())],
                action="先修工具本身：入口、依赖、超时与重试；工具不稳时流程再优也是白搭",
                effect="把每次失败从'实验白跑'变成'可定位的一次异常'",
            )
        )

    blocked = int((snapshot.get("totals") or {}).get("verdicts", {}).get("BLOCKED") or 0)
    if blocked >= BLOCKED_COUNT:
        out.append(
            _finding(
                TOOL,
                "blocked_verdicts",
                "medium",
                f"BLOCKED 判定 {blocked} 次：多数是回执字段缺失或测量链路断了",
                evidence=[{"run_id": run.get("run_id"), "verdicts": run.get("verdicts")} for run in runs],
                action="按 BLOCKED 的理由查 eval 回执与定义文件是否一致（缺 views / 缺 accuracy 分数）",
                effect="减少'数据不全'造成的无效轮次",
            )
        )

    errors = _failure_profile(runs)
    if errors["prof"] or _prof_ratio(runs) > 0.2:
        out.append(
            _finding(
                TOOL,
                "prof_failures",
                "low",
                f"prof 采集不稳（{errors['prof']} 个 run 里 prof 与失败同现 / prof 步占全部步骤 {_prof_ratio(runs):.0%}）",
                evidence=errors["evidence"][:10],
                action="查 prof 采集命令与并发点选择；prof 不进判定，但它是诊断的唯一原料",
                effect="下一轮的诊断不至于瞎猜",
            )
        )

    cv_median = (snapshot.get("noise") or {}).get("candidate_cv_median")
    if isinstance(cv_median, (int, float)) and float(cv_median) > CV_HIGH:
        out.append(
            _finding(
                TOOL,
                "measurement_noise",
                "medium",
                f"候选侧单卡 QPS 的 CV 中位数 {float(cv_median):.1%}，高于 {CV_HIGH:.0%}",
                evidence=[{"candidate_cv_median": cv_median, "baseline_cv_median": (snapshot.get("noise") or {}).get("baseline_cv_median")}],
                action="查测量链路：warmup 次数、是否同机同卡、aiperf 时长是否太短、邻卡是否被别的任务占",
                effect="噪声降下来，同样的轮次能判出更小的效应",
            )
        )
    return out


def _failure_profile(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """失败的轮廓：谁失败了几次、prof 与失败同现的有几个 run。

    证据的读侧只留了 `ok` 与错误摘要（没把 `error` 原文带出来），所以这里**不做关键词分类**：
    只报"哪个 actor 反复失败""prof 与失败是否同现"。要按错误原文分类，得先让读侧带上 error。
    """
    evidence: list[dict[str, Any]] = []
    prof_runs = 0
    for run in runs:
        for actor, count in (run.get("failure_by_actor") or {}).items():
            evidence.append({"run_id": run.get("run_id"), "actor": actor, "failures": count})
        if int(run.get("prof_steps") or 0) > 0 and int(run.get("failures") or 0) > 0:
            prof_runs += 1
    return {"prof": prof_runs, "evidence": evidence}


def _prof_ratio(runs: list[dict[str, Any]]) -> float:
    """prof 调用占全部步骤的比例（高于 20% 说明测量成本里 prof 占比可疑）。"""
    steps = sum(int(run.get("steps") or 0) for run in runs)
    prof = sum(int(run.get("prof_steps") or 0) for run in runs)
    return (prof / steps) if steps else 0.0


# ----------------------------------------------------------------------
# ③ 经验：我们总结的东西到底有没有用
# ----------------------------------------------------------------------


def _experience_rules(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """经验类规则：被引用从不采纳、引用后失败为主、库里一半没被引用、根本没有引用登记、重判差异。"""
    out: list[dict[str, Any]] = []
    experience = snapshot.get("experience") or {}
    cited = experience.get("cited") or []
    entries = int(experience.get("entries") or 0)
    totals = snapshot.get("totals") or {}

    if not cited and int(totals.get("experiments") or 0) >= MIN_EXPERIMENTS:
        out.append(
            _finding(
                EXPERIENCE,
                "no_citations",
                "high",
                f"{totals.get('experiments')} 个实验没有任何经验引用登记",
                evidence=[{"runs": [run.get("run_id") for run in snapshot.get("runs") or []]}],
                action="先修采集：SE 回执必须带 cited_experiences，引用要发 experience.cite；没有引用的经验库等于没在用",
                effect="让'经验有没有用'从此可计算",
            )
        )
        return out

    dead = [item for item in cited if int(item.get("citations") or 0) >= CITED_MIN and int(item.get("adopt") or 0) == 0]
    for item in dead[:3]:
        out.append(
            _finding(
                EXPERIENCE,
                "cited_never_adopted",
                "high",
                f"经验 {item['experience_id']} 被引用 {item['citations']} 次、采纳 0 次",
                evidence=item.get("runs") or [],
                action="收窄 applies_when / not_applies_when，或标为 refuted；别让它继续被检索到",
                effect="少一次误导，少一轮白跑",
            )
        )

    bad = [
        item
        for item in cited
        if int(item.get("citations") or 0) >= CITED_MIN
        and int(item.get("reject") or 0) / max(1, int(item.get("citations") or 1)) >= REJECT_RATIO
    ]
    for item in bad[:3]:
        out.append(
            _finding(
                EXPERIENCE,
                "reject_heavy",
                "medium",
                f"经验 {item['experience_id']} 引用 {item['citations']} 次、其中 {item['reject']} 次 REJECT",
                evidence=item.get("runs") or [],
                action="按引用它的实验复盘：是经验错，还是被用在了不适用的模型/硬件/负载上",
                effect="把'知识噪声'从库里清掉或加上边界",
            )
        )

    uncited = experience.get("uncited") or []
    if entries >= 4 and len(uncited) / entries >= UNCITED_RATIO:
        out.append(
            _finding(
                EXPERIENCE,
                "uncited_library",
                "low",
                f"{len(uncited)}/{entries} 条经验从未被引用",
                evidence=[{"uncited": uncited[:20]}],
                action="查检索：是条目没进索引、还是 SE 检索时根本不用（命中率低要补条目，命中不用要改检索面）",
                effect="库不再只增不减",
            )
        )

    rejudge_summary = ((snapshot.get("noise") or {}).get("rejudge") or {})
    loose_only = int(rejudge_summary.get("loose_pass_only") or 0)
    if loose_only > 0:
        out.append(
            _finding(
                EXPERIENCE,
                "loose_pass_drift",
                "medium",
                f"同一批样本重判：{loose_only} 次'宽松判 PASS、严格判不 PASS'",
                evidence=rejudge_summary.get("details") or [],
                action="这些 ADOPT 可能污染了 champion；把它们标出来，下一轮用同批对照哨兵复测该 champion",
                effect="冠军链不再建立在噪声上，后续所有比较才有意义",
            )
        )
    return out


__all__ = ["EXPERIENCE", "FLOW", "TOOL", "analyze"]
