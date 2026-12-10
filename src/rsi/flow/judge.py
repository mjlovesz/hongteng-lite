"""文件职责：用纯函数从最终测试视图算出单卡 QPS、波动与最优并发，并按门槛给出 PASS/FAIL/INCONCLUSIVE/BLOCKED 判定。

Pure metric and verdict math for the RSI flow: no I/O, no mailbox, no run state.

职责范围（公共纯函数，谁都能调，不产生模块耦合）：
- 管：从“最终测试记录视图”里算数——每次正式测在满足约束的并发点上的最高单卡 QPS、
  波动、最优并发；按传进来的门槛给出判定（PASS / FAIL / INCONCLUSIVE / BLOCKED，对应
  ADOPT / REJECT / 无决定）；基线是否达标。
- 不管：不读写文件、不收发消息、不决定流程下一步怎么走（那是 workflow engine 的事）；
  门槛也不由这里定，由契约的持有者传进来。
"""

from __future__ import annotations

from statistics import median, stdev
from typing import Any
from urllib.parse import urlparse

from .common import SUPPORTED_PERCENTILES, metric_value, percentile  # noqa: F401  (re-exported)

__all__ = [
    "SUPPORTED_PERCENTILES",
    "best_prof_concurrency",
    "compare_records",
    "device_count",
    "metric_value",
    "missing_profiles",
    "percentile",
    "point_stats",
    "policy_from_contract",
    "qps_per_card",
    "record_side",
    "spread",
    "summarize_runs",
    "summarize_view",
]


def device_count(contract: dict[str, Any]) -> int:
    """算契约初始机器池的总卡数（兼容旧的 devices 字段），结果至少为 1。

    Total cards of the contract's initial machine pool (legacy `devices` fallback); never below 1.
    """
    environment = contract.get("environment") or {}
    total = sum(
        len(machine.get("cards") or []) for machine in (environment.get("machines") or []) if isinstance(machine, dict)
    )
    if not total:
        total = len(environment.get("devices") or [])
    return max(1, total)


def qps_per_card(raw: dict[str, Any], cards: int) -> float:
    """从生产方实际给的字段里解出单卡 QPS，三种来源都缺时抛 KeyError。

    做法：优先取 qps_per_card，其次 qps_total/卡数，最后取 qps（is_total_qps 为真时除以卡数）。

    Resolve per-card QPS from whichever field the producer supplied.
    """
    if raw.get("qps_per_card") is not None:
        return float(raw["qps_per_card"])
    if raw.get("qps_total") is not None:
        return float(raw["qps_total"]) / cards
    if raw.get("qps") is not None:
        value = float(raw["qps"])
        return value / cards if raw.get("is_total_qps") else value
    raise KeyError("qps_per_card")


def missing_profiles(profiles: Any) -> list[str]:
    """检查 prof 集合是否完整，返回缺失原因列表，空列表表示可用。

    Reasons why a prof set is unusable; empty list means complete.
    """
    if not isinstance(profiles, dict):
        return ["PROFILES_MISSING"]
    return [f"PROFILE_{key.upper()}_MISSING" for key in ("single", "multi") if not profiles.get(key)]


def _invalid(reasons: list[str]) -> dict[str, Any]:
    """构造 INVALID 结果字典（带原因列表且目标未达成）。"""
    return {"status": "INVALID", "reasons": reasons, "target_reached": False}


def summarize_runs(
    raw_runs: list[dict[str, Any]],
    contract: dict[str, Any],
    *,
    accuracy: dict[str, Any] | None = None,
    cards: int | None = None,
) -> dict[str, Any]:
    """按契约约束与目标判定一组临时上报的实验数据，返回汇总结果。

    做法：逐 run 解析并发、单卡 QPS 与分位延迟并判 SLO，取满足 SLO 的并发点里 QPS 最高者；任一 run 数据不全则直接返回 INVALID。

    Judge ad-hoc reported runs against the contract constraints and target.

    `cards` is the number of cards the runs were measured on; it only matters when a
    run reports a total QPS instead of a per-card one. Returns a summary dict; `status`
    is VALID only when at least one concurrency meets the SLO. Never raises for bad run
    data — it reports INVALID with the reason instead.
    """
    constraints = contract["constraints"]
    pct = str(constraints.get("percentile", "p50")).lower()
    if pct not in SUPPORTED_PERCENTILES:
        return _invalid([f"UNSUPPORTED_PERCENTILE:{pct}"])
    ttft_limit = float(constraints["ttft_ms"])
    tpot_limit = float(constraints["tpot_ms"])
    cards = int(cards) if cards else device_count(contract)

    parsed: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_runs):
        try:
            concurrency = int(raw["concurrency"])
            qps = qps_per_card(raw, cards)
            ttft = metric_value(raw["ttft_ms"], pct)
            tpot = metric_value(raw["tpot_ms"], pct)
            if concurrency <= 0 or qps < 0:
                raise ValueError("concurrency must be positive and qps non-negative")
        except (KeyError, TypeError, ValueError) as error:
            return _invalid([f"BENCHMARK_INCOMPLETE:run[{index}]:{error}"])

        parsed.append(
            {
                "concurrency": concurrency,
                "qps_per_card": qps,
                "ttft_ms": ttft,
                "tpot_ms": tpot,
                "slo_met": ttft <= ttft_limit and tpot <= tpot_limit,
            }
        )

    valid = [item for item in parsed if item["slo_met"]]
    best = max(valid, key=lambda item: item["qps_per_card"], default=None)
    best_qps = float(best["qps_per_card"]) if best else 0.0

    accuracy_required = bool((contract.get("accuracy") or {}).get("enabled", False))
    if accuracy_required:
        score = accuracy.get("score") if isinstance(accuracy, dict) else None
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return _invalid(["ACCURACY_REQUIRED_BUT_MISSING"])

    reasons: list[str] = []
    if best is None:
        reasons.append("NO_CONCURRENCY_MEETS_SLO")

    target_qps = float(contract["target"]["qps_per_card"])
    return {
        "status": "VALID" if best is not None else "INVALID",
        "percentile": pct,
        "device_count": cards,
        "runs": parsed,
        "best_concurrency": best["concurrency"] if best else None,
        "best_qps_per_card": best_qps,
        "accuracy": accuracy,
        "target_reached": best is not None and best_qps >= target_qps,
        "reasons": reasons,
    }


# ----------------------------------------------------------------------
# Thresholds
# ----------------------------------------------------------------------


def policy_from_contract(contract: dict[str, Any]) -> dict[str, Any]:
    """从契约自身字段组装比较所需的门槛字典（分位、TTFT/TPOT 上限、提升/波动/精度门槛与目标 QPS）。

    Thresholds the comparison needs, read from the contract's own field names.
    """
    constraints = contract.get("constraints") or {}
    evaluation = contract.get("evaluation") or {}
    accuracy = contract.get("accuracy") or {}
    return {
        "percentile": str(constraints.get("percentile", "p50")).lower(),
        "ttft_ms": float(constraints["ttft_ms"]),
        "tpot_ms": float(constraints["tpot_ms"]),
        "min_improvement_ratio": float(evaluation.get("min_qps_improvement_ratio", 0.03)),
        "max_cv": float(evaluation.get("max_cv", 0.05)),
        "accuracy_required": bool(accuracy.get("enabled", False)),
        "accuracy_max_drop": float(accuracy.get("max_drop", 0.01)),
        "target_qps_per_card": float((contract.get("target") or {}).get("qps_per_card", 0.0)),
    }


# ----------------------------------------------------------------------
# Final-test views (the compact per-run statistics `eval` returns for a record)
# ----------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    """判断值是否为真正的数值（排除 bool）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def spread(values: list[float]) -> dict[str, Any]:
    """算一组数值的中位数、最小值、最大值与变异系数 CV（CV 需要至少两个样本，均值非正时记 0）。

    Median / min / max / CV of per-run values; CV needs at least two runs.
    """
    if not values:
        return {"values": [], "median": None, "min": None, "max": None, "cv": None}
    middle = float(median(values))
    deviation = float(stdev(values)) if len(values) >= 2 else 0.0
    return {
        "values": values,
        "median": middle,
        "min": float(min(values)),
        "max": float(max(values)),
        "cv": round(deviation / middle, 6) if middle > 0 else 0.0,
    }


def _run_slo(run: dict[str, Any], policy: dict[str, Any]) -> tuple[float, bool] | None:
    """解析单个 run 的 (单卡 QPS, 是否满足 SLO)，run 失败或数据不可用返回 None。

    `(qps_per_card, slo_met)` of one measured run, or None when the run is unusable.
    """
    if not run.get("ok") or run.get("returncode") not in (None, 0):
        return None
    try:
        qps = float(run["qps_per_card"])
        ttft = metric_value(run["ttft_ms"], policy["percentile"])
        tpot = metric_value(run["tpot_ms"], policy["percentile"])
    except (KeyError, TypeError, ValueError):
        return None
    return qps, ttft <= policy["ttft_ms"] and tpot <= policy["tpot_ms"]


def _min_usable_runs(policy: dict[str, Any], run_count: int) -> int:
    """判一份记录至少要有几个可用 run 才算完整。

    How many usable runs a view needs before it can be judged.

    默认 `run_count - 1`（3 轮里允许坏 1 轮），下限 2：aiperf 偶尔会有一整轮不出产物，
    单轮抖动不该让整张卡变成 BLOCKED；但只剩 1 轮时样本太少，仍按记录不完整处理。
    `policy["min_usable_runs"]` 可显式覆盖（例如 final_measured_runs=1 的实验就该设 1）。
    """
    explicit = policy.get("min_usable_runs")
    if isinstance(explicit, int) and explicit > 0:
        return explicit
    if run_count <= 1:
        return 1
    return max(2, run_count - 1)


def record_side(
    view: dict[str, Any],
    policy: dict[str, Any],
    *,
    require_slo: bool = True,
    concurrencies: set[int] | None = None,
) -> dict[str, Any] | None:
    """对每个 run 取满足 SLO（或 require_slo=False 时全部）的并发点里最高的单卡 QPS，返回波动统计。

    做法：遍历并发点与 run 解析指标并按 run 收集合格 QPS，任一 run 缺失或未测就返回 None，最后算 spread。

    Per measured run, the best per-card QPS among the concurrency points that meet the SLO.

    `require_slo=False` 时不管 SLO，取每个 run 所有可用并发点里最高的单卡 QPS——基线本身就
    没有任何满足 SLO 的并发点时（长 prefill / 小 batch 的典型情形），比较只能退回"原始吞吐"
    维度，否则永远 BLOCKED、一张卡都进不了 main。
    `concurrencies` 限定只看这些并发点（退回原始吞吐时用两方共同测过的点，避免拿候选的 c=4
    去比基线的 c=1）。

    Returns None when any run of the view is missing or was not measured.
    """
    per_run: dict[int, list[float]] = {}
    seen: set[int] = set()
    for point in view.get("points") or []:
        concurrency = point.get("concurrency")
        if concurrencies is not None and concurrency is not None and int(concurrency) not in concurrencies:
            continue
        for index, run in enumerate(point.get("runs") or []):
            parsed = _run_slo(run, policy)
            if parsed is None:
                # 单轮坏掉（aiperf 偶发整轮无产物）不该把整份记录判死：跳过这一轮，用剩下的轮次判，
                # 只在可用轮数低于 min_usable_runs 时才认定记录不完整。
                continue
            seen.add(index)
            if parsed[1] or not require_slo:
                per_run.setdefault(index, []).append(parsed[0])
    run_count = int(view.get("measured_runs") or 0)
    if run_count < 1:
        return None
    if len(seen) < _min_usable_runs(policy, run_count):
        return None
    values = [max(per_run.get(index, []), default=0.0) for index in range(run_count)]
    side = spread(values)
    side["runs_used"] = len(seen)
    side["runs_missing"] = run_count - len(seen)
    return side


def measured_concurrencies(view: dict[str, Any]) -> set[int]:
    """从视图的 points 里收集实际测过的并发点，无法转成整数的跳过。

    这份记录视图实际测过的并发点。
    """
    out: set[int] = set()
    for point in view.get("points") or []:
        value = point.get("concurrency")
        if value is not None:
            try:
                out.add(int(value))
            except (TypeError, ValueError):
                continue
    return out


def latency_side(
    view: dict[str, Any], policy: dict[str, Any], *, concurrencies: set[int] | None = None
) -> dict[str, Any] | None:
    """按 ttft_p50+(osl-1)*tpot_p50 算每个 run 的隐含单请求延迟，取给定并发点里最小的一次。

    做法：先取 scenario.osl，再遍历并发点与 run 收集 (ttft+(osl-1)*tpot)，按 run 取最小值；任一 run 不可用或延迟非正就返回 None。

    每个 run 的"隐含单请求延迟"(ms)：`ttft_p50 + (osl-1)*tpot_p50`，取给定并发点里最小的一次。

    为什么不用 QPS：aiperf 的吞吐是"窗口内完成的请求数 / 窗口长度"，低并发时被整数量化（c=1
    只有 4~6 个请求，台阶 ~20%），窗口长度本身也带 60s+10s grace 的抖动（同配置两次能差 4%）。
    延迟与窗口无关，而且契约的 SLO 本来就是延迟口径，所以在"基线没有任何满足 SLO 的点"时用它
    比 QPS 更稳。
    """
    scenario = view.get("scenario") or {}
    try:
        osl = int(scenario.get("osl") or 0)
    except (TypeError, ValueError):
        osl = 0
    if osl < 1:
        return None
    per_run: dict[int, list[float]] = {}
    seen: set[int] = set()
    for point in view.get("points") or []:
        concurrency = point.get("concurrency")
        if concurrencies is not None and concurrency is not None and int(concurrency) not in concurrencies:
            continue
        for index, run in enumerate(point.get("runs") or []):
            if not run.get("ok") or run.get("returncode") not in (None, 0):
                continue
            try:
                ttft = metric_value(run["ttft_ms"], policy["percentile"])
                tpot = metric_value(run["tpot_ms"], policy["percentile"])
            except (KeyError, TypeError, ValueError):
                continue
            seen.add(index)
            per_run.setdefault(index, []).append(ttft + (osl - 1) * tpot)
    run_count = int(view.get("measured_runs") or 0)
    if run_count < 1:
        return None
    if len(seen) < _min_usable_runs(policy, run_count):
        return None
    usable = [min(per_run[index]) for index in range(run_count) if index in per_run and min(per_run[index]) > 0]
    if not usable:
        return None
    side = spread(usable)
    side["runs_used"] = len(usable)
    side["runs_missing"] = run_count - len(usable)
    return side


def point_stats(view: dict[str, Any], policy: dict[str, Any]) -> list[dict[str, Any]]:
    """逐并发点统计可用 run 数、是否全部满足 SLO 以及单卡 QPS 的波动。

    Per concurrency point: how many runs are usable, whether they all meet the SLO, QPS spread.
    """
    stats: list[dict[str, Any]] = []
    for point in view.get("points") or []:
        parsed = [_run_slo(run, policy) for run in point.get("runs") or []]
        usable = [item for item in parsed if item is not None]
        entry: dict[str, Any] = {
            "concurrency": point.get("concurrency"),
            "runs": len(parsed),
            "ok_runs": len(usable),
            "slo_met": bool(usable) and all(item[1] for item in usable),
            "qps_per_card": spread([item[0] for item in usable]),
        }
        stats.append(entry)
    return stats


def best_prof_concurrency(view: dict[str, Any], policy: dict[str, Any]) -> int | None:
    """为 multi 并发 prof 选并发点：取可用 run 全部满足 SLO 的最高并发，若没有则取有可用 run 的最低并发。

    Concurrency for the multi-concurrency prof.

    The highest concurrency whose usable runs all meet the SLO; when none does, the
    lowest concurrency that has usable runs. None when the view has no usable run.
    """
    usable = [item for item in point_stats(view, policy) if item["ok_runs"]]
    if not usable:
        return None
    meeting = [item["concurrency"] for item in usable if item["slo_met"]]
    return max(meeting) if meeting else min(item["concurrency"] for item in usable)


def summarize_view(view: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    """汇总一份最终测试视图：逐点统计、最优并发点与是否达到目标。

    做法：先算 point_stats 与 record_side，记录不完整则返回 INVALID，否则取满足 SLO 且中位 QPS 最高的点，并用最差 run 判断目标是否达成。

    Summary of one final-test view: per-point stats, best point, and whether the target is met.
    """
    points = point_stats(view, policy)
    side = record_side(view, policy)
    if side is None:
        return {
            "status": "INVALID",
            "reasons": ["RECORD_INCOMPLETE"],
            "device_count": view.get("device_count"),
            "percentile": policy["percentile"],
            "points": points,
            "per_run_qps": None,
            "best_concurrency": None,
            "best_qps_per_card": 0.0,
            "target_reached": False,
        }
    meeting = [item for item in points if item["slo_met"]]
    best = max(meeting, key=lambda item: item["qps_per_card"]["median"], default=None)
    return {
        "status": "VALID" if best else "INVALID",
        "reasons": [] if best else ["NO_CONCURRENCY_MEETS_SLO"],
        "device_count": view.get("device_count"),
        "percentile": policy["percentile"],
        "points": points,
        "per_run_qps": side,
        "best_concurrency": best["concurrency"] if best else None,
        "best_qps_per_card": best["qps_per_card"]["median"] if best else 0.0,
        # The same bar as an adopted experiment: even the worst measured run reaches the target.
        "target_reached": side["min"] >= policy["target_qps_per_card"],
    }


# ----------------------------------------------------------------------
# Verdict (practical Hongteng-style comparison, pure functions)
# ----------------------------------------------------------------------


def _host(view: dict[str, Any]) -> str | None:
    """从视图的 endpoint 里取主机名。"""
    return urlparse(str(view.get("endpoint") or "")).hostname


def compare_records(candidate: dict[str, Any], baseline: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    """把候选最终测试视图与基线视图对比，给出 PASS / FAIL / INCONCLUSIVE / BLOCKED 判定。

    做法：先取两侧每个 run 的最优单卡 QPS，校验视图完整性与精度；基线没有满足 SLO 的点时退回原始 QPS 或延迟口径，其余情况按提升门槛、测量噪声与精度回归定判定。

    Judge a candidate final-test view against its baseline view.

    Verdicts: PASS (every candidate run beats the baseline median by at least the minimum
    improvement and the guardrails hold), FAIL (no candidate run reaches the threshold, or
    accuracy regressed), INCONCLUSIVE (measurement noise is above `max_cv`, or only some
    runs reach the threshold), BLOCKED (a view is incomplete or accuracy is missing).
    PASS maps to ADOPT and FAIL to REJECT; the other two carry no decision.
    """
    base = record_side(baseline, policy)
    cand = record_side(candidate, policy)
    result: dict[str, Any] = {
        "verdict": "BLOCKED",
        "decision": None,
        "reasons": [],
        "notes": [],
        "candidate": cand,
        "baseline": base,
        "threshold_qps_per_card": None,
        "min_improvement_ratio": policy["min_improvement_ratio"],
        "max_cv": policy["max_cv"],
        "accuracy": None,
        "target_reached": False,
    }
    if base is None:
        result["reasons"] = ["BASELINE_RECORD_INCOMPLETE"]
        return result
    if cand is None:
        result["reasons"] = ["CANDIDATE_RECORD_INCOMPLETE"]
        return result
    if _host(candidate) != _host(baseline):
        result["notes"].append("DIFFERENT_HOST")

    # 记录里坏掉过轮次时如实标注：判定仍按可用轮次做，但读者要知道样本比计划少。
    partial: list[str] = []
    for label, side in (("candidate", cand), ("baseline", base)):
        missing = int(side.get("runs_missing") or 0)
        if missing > 0:
            partial.append(
                "%s %d/%d runs usable" % (label, int(side.get("runs_used") or 0), int(side.get("runs_used") or 0) + missing)
            )
    if partial:
        result["notes"].append("PARTIAL_RECORD: " + "; ".join(partial))
    result["partial_record"] = partial

    cand_score = (candidate.get("accuracy") or {}).get("score") if isinstance(candidate.get("accuracy"), dict) else None
    base_score = (baseline.get("accuracy") or {}).get("score") if isinstance(baseline.get("accuracy"), dict) else None
    result["accuracy"] = {
        "required": policy["accuracy_required"],
        "candidate_score": cand_score,
        "baseline_score": base_score,
        "passed": True,
    }
    if policy["accuracy_required"] and not _is_number(cand_score):
        result["reasons"] = ["ACCURACY_REQUIRED_BUT_MISSING"]
        return result

    base_median = float(base["median"])
    fallback_raw = False
    # 基线没有满足 SLO 的并发点（本次 qwen4 就是：c=1 就 TTFT/TPOT 双超）时，SLO 口径下永远
    # 0 分、永远 BLOCKED。退到"原始单卡 QPS"再比一次，并在 reasons 里标明这是无 SLO 的比较。
    if base_median <= 0:
        # 只在两方都测过的并发点上比（基线通常只有 c=1，别拿候选的 c=4 去比基线的 c=1）。
        common = measured_concurrencies(baseline) & measured_concurrencies(candidate)
        window = common or None
        raw_base = record_side(baseline, policy, require_slo=False, concurrencies=window)
        raw_cand = record_side(candidate, policy, require_slo=False, concurrencies=window)
        if not raw_base or not raw_cand or float(raw_base["median"]) <= 0:
            result["reasons"] = ["BASELINE_NO_SLO_POINT"]
            return result
        base, cand = raw_base, raw_cand
        base_median = float(base["median"])
        fallback_raw = True
        result["baseline"] = base
        result["candidate"] = cand
        result["notes"].append(
            "基线没有任何并发点满足 SLO（TTFT/TPOT 上界），这次比较用的是原始单卡 QPS（不看 SLO），"
            "并发点取两方共同测过的 %s" % (sorted(common) if common else "全部可用点")
        )
        # 优先用延迟口径判：QPS 在低并发下被整数量化、且随 aiperf 窗口长度漂移（同配置两次可差
        # 4%），延迟没有这两个毛病，且契约的 SLO 本来就是延迟。
        lat_base = latency_side(baseline, policy, concurrencies=window)
        lat_cand = latency_side(candidate, policy, concurrencies=window)
        if lat_base and lat_cand and float(lat_base["median"]) > 0:
            lat_threshold = float(lat_base["median"]) * (1.0 - policy["min_improvement_ratio"])
            result["baseline_latency_ms"] = lat_base
            result["candidate_latency_ms"] = lat_cand
            result["threshold_latency_ms"] = round(lat_threshold, 3)
            result["notes"].append(
                "本次按隐含单请求延迟判（ttft_p50+(osl-1)*tpot_p50，取 %s 上最小的一次）；"
                "门槛 = 基线中位 × %.3f" % (sorted(common) if common else "全部可用点", 1.0 - policy["min_improvement_ratio"])
            )
            noisy_lat = float(lat_cand["cv"]) > policy["max_cv"] or float(lat_base["cv"]) > policy["max_cv"]
            if noisy_lat:
                verdict, reasons = "INCONCLUSIVE", ["NOISY_MEASUREMENT"]
            elif float(lat_cand["median"]) <= lat_threshold:
                verdict, reasons = "PASS", []
            else:
                verdict, reasons = "FAIL", ["LATENCY_IMPROVEMENT_TOO_SMALL"]
            reasons = list(reasons) + ["BASELINE_NO_SLO_POINT_COMPARE_LATENCY"]
            if partial:
                reasons.append("PARTIAL_RUNS_USED")
            result["verdict"] = verdict
            result["decision"] = {"PASS": "ADOPT", "FAIL": "REJECT"}.get(verdict)
            result["reasons"] = reasons
            result["target_reached"] = False
            return result
    threshold = base_median * (1.0 + policy["min_improvement_ratio"])
    result["threshold_qps_per_card"] = round(threshold, 6)

    lower = float(cand["min"])
    upper = float(cand["max"])
    noisy = float(cand["cv"]) > policy["max_cv"] or float(base["cv"]) > policy["max_cv"]
    no_slo_point = all(value <= 0 for value in cand["values"])

    if _is_number(cand_score) and _is_number(base_score) and float(cand_score) < float(base_score) - policy["accuracy_max_drop"]:
        result["accuracy"]["passed"] = False
        verdict, reasons = "FAIL", ["ACCURACY_REGRESSION"]
    elif lower >= threshold:
        verdict, reasons = "PASS", []
    elif noisy:
        verdict, reasons = "INCONCLUSIVE", ["NOISY_MEASUREMENT"]
    elif no_slo_point:
        verdict, reasons = "FAIL", ["NO_CONCURRENCY_MEETS_SLO"]
    elif upper < threshold:
        verdict, reasons = "FAIL", ["QPS_IMPROVEMENT_TOO_SMALL"]
    else:
        verdict, reasons = "INCONCLUSIVE", ["IMPROVEMENT_NOT_STABLE"]

    result["verdict"] = verdict
    result["decision"] = {"PASS": "ADOPT", "FAIL": "REJECT"}.get(verdict)
    if fallback_raw:
        reasons = list(reasons) + ["BASELINE_NO_SLO_POINT_COMPARE_RAW"]
    if partial:
        reasons = list(reasons) + ["PARTIAL_RUNS_USED"]
    result["reasons"] = reasons
    result["target_reached"] = verdict == "PASS" and lower >= policy["target_qps_per_card"]
    return result
