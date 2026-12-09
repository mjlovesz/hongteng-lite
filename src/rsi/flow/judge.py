"""Pure metric and verdict math for the RSI flow: no I/O, no mailbox, no run state.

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
    """Total cards of the contract's initial machine pool (legacy `devices` fallback); never below 1."""
    environment = contract.get("environment") or {}
    total = sum(
        len(machine.get("cards") or []) for machine in (environment.get("machines") or []) if isinstance(machine, dict)
    )
    if not total:
        total = len(environment.get("devices") or [])
    return max(1, total)


def qps_per_card(raw: dict[str, Any], cards: int) -> float:
    """Resolve per-card QPS from whichever field the producer supplied."""
    if raw.get("qps_per_card") is not None:
        return float(raw["qps_per_card"])
    if raw.get("qps_total") is not None:
        return float(raw["qps_total"]) / cards
    if raw.get("qps") is not None:
        value = float(raw["qps"])
        return value / cards if raw.get("is_total_qps") else value
    raise KeyError("qps_per_card")


def missing_profiles(profiles: Any) -> list[str]:
    """Reasons why a prof set is unusable; empty list means complete."""
    if not isinstance(profiles, dict):
        return ["PROFILES_MISSING"]
    return [f"PROFILE_{key.upper()}_MISSING" for key in ("single", "multi") if not profiles.get(key)]


def _invalid(reasons: list[str]) -> dict[str, Any]:
    return {"status": "INVALID", "reasons": reasons, "target_reached": False}


def summarize_runs(
    raw_runs: list[dict[str, Any]],
    contract: dict[str, Any],
    *,
    accuracy: dict[str, Any] | None = None,
    cards: int | None = None,
) -> dict[str, Any]:
    """Judge ad-hoc reported runs against the contract constraints and target.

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
    """Thresholds the comparison needs, read from the contract's own field names."""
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
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def spread(values: list[float]) -> dict[str, Any]:
    """Median / min / max / CV of per-run values; CV needs at least two runs."""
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
    """`(qps_per_card, slo_met)` of one measured run, or None when the run is unusable."""
    if not run.get("ok") or run.get("returncode") not in (None, 0):
        return None
    try:
        qps = float(run["qps_per_card"])
        ttft = metric_value(run["ttft_ms"], policy["percentile"])
        tpot = metric_value(run["tpot_ms"], policy["percentile"])
    except (KeyError, TypeError, ValueError):
        return None
    return qps, ttft <= policy["ttft_ms"] and tpot <= policy["tpot_ms"]


def record_side(view: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any] | None:
    """Per measured run, the best per-card QPS among the concurrency points that meet the SLO.

    Returns None when any run of the view is missing or was not measured.
    """
    per_run: dict[int, list[float]] = {}
    for point in view.get("points") or []:
        for index, run in enumerate(point.get("runs") or []):
            parsed = _run_slo(run, policy)
            if parsed is None:
                return None
            if parsed[1]:
                per_run.setdefault(index, []).append(parsed[0])
    run_count = int(view.get("measured_runs") or 0)
    if run_count < 1:
        return None
    values = [max(per_run.get(index, []), default=0.0) for index in range(run_count)]
    return spread(values)


def point_stats(view: dict[str, Any], policy: dict[str, Any]) -> list[dict[str, Any]]:
    """Per concurrency point: how many runs are usable, whether they all meet the SLO, QPS spread."""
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
    """Concurrency for the multi-concurrency prof.

    The highest concurrency whose usable runs all meet the SLO; when none does, the
    lowest concurrency that has usable runs. None when the view has no usable run.
    """
    usable = [item for item in point_stats(view, policy) if item["ok_runs"]]
    if not usable:
        return None
    meeting = [item["concurrency"] for item in usable if item["slo_met"]]
    return max(meeting) if meeting else min(item["concurrency"] for item in usable)


def summarize_view(view: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    """Summary of one final-test view: per-point stats, best point, and whether the target is met."""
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
    return urlparse(str(view.get("endpoint") or "")).hostname


def compare_records(candidate: dict[str, Any], baseline: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    """Judge a candidate final-test view against its baseline view.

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
    threshold = base_median * (1.0 + policy["min_improvement_ratio"])
    result["threshold_qps_per_card"] = round(threshold, 6)
    if base_median <= 0:
        result["reasons"] = ["BASELINE_NO_SLO_POINT"]
        return result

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
    result["reasons"] = reasons
    result["target_reached"] = verdict == "PASS" and lower >= policy["target_qps_per_card"]
    return result
