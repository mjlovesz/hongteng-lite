"""Deterministic P50 evaluation and baseline decisions."""

from __future__ import annotations

from statistics import median
from typing import Any

from .messages import new_id, utc_now


class EvaluationError(ValueError):
    pass


def _p50(values: list[float], field: str) -> float:
    if not values or any(isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 for value in values):
        raise EvaluationError(f"{field} must be a non-empty list of non-negative numbers")
    return float(median(values))


def evaluate(
    output: dict[str, Any],
    contract: dict[str, Any],
    *,
    baseline: dict[str, Any] | None = None,
    may_affect_accuracy: bool = False,
) -> dict[str, Any]:
    """Calculate metrics from raw samples; subagents never supply the verdict."""
    raw_runs = output.get("runs")
    if not isinstance(raw_runs, list) or not raw_runs:
        return _invalid("BENCHMARK_INCOMPLETE", "runs must be a non-empty list")
    constraints = contract["constraints"]
    runs: list[dict[str, Any]] = []
    try:
        for raw in raw_runs:
            ttft = _p50(raw["ttft_ms"], "ttft_ms")
            tpot = _p50(raw["tpot_ms"], "tpot_ms")
            qps = float(raw["qps"])
            concurrency = int(raw["concurrency"])
            if qps < 0 or concurrency <= 0:
                raise EvaluationError("qps must be >= 0 and concurrency must be positive")
            runs.append(
                {
                    "concurrency": concurrency,
                    "qps": qps,
                    "ttft_p50_ms": ttft,
                    "tpot_p50_ms": tpot,
                    "slo_met": ttft <= float(constraints["ttft_p50_ms"]) and tpot <= float(constraints["tpot_p50_ms"]),
                }
            )
    except (KeyError, TypeError, ValueError, EvaluationError) as error:
        return _invalid("BENCHMARK_INCOMPLETE", str(error))

    valid_runs = [run for run in runs if run["slo_met"]]
    best = max(valid_runs, key=lambda run: run["qps"], default=None)
    best_qps = float(best["qps"]) if best else 0.0
    accuracy = output.get("accuracy")
    accuracy_required = bool(may_affect_accuracy or contract.get("evaluation", {}).get("accuracy", {}).get("enabled_by_default", False))
    reasons: list[str] = []
    if accuracy_required and not isinstance(accuracy, dict):
        return _invalid("ACCURACY_REQUIRED_BUT_MISSING", "accuracy result is required", runs=runs, accuracy_required=True)
    accuracy_passed = True
    score = accuracy.get("score") if isinstance(accuracy, dict) else None
    if accuracy_required and (not isinstance(score, (int, float)) or isinstance(score, bool)):
        return _invalid("ACCURACY_REQUIRED_BUT_MISSING", "accuracy.score must be numeric", runs=runs, accuracy_required=True)
    if score is not None and baseline and baseline.get("evaluation", {}).get("accuracy", {}).get("score") is not None:
        previous = float(baseline["evaluation"]["accuracy"]["score"])
        max_drop = float(contract["evaluation"]["accuracy"].get("max_drop_from_baseline", 0.01))
        if float(score) < previous - max_drop:
            accuracy_passed = False
            reasons.append("ACCURACY_REGRESSION")

    target_reached = best is not None and best_qps >= float(contract["target"]["qps"]) and accuracy_passed
    if baseline is None:
        status = "EFFECTIVE"
        improvement = None
    else:
        previous_qps = float(baseline["evaluation"]["best_qps"])
        threshold = float(contract["evaluation"].get("min_qps_improvement_ratio", 0.03))
        required_qps = previous_qps * (1.0 + threshold)
        improvement = ((best_qps - previous_qps) / previous_qps) if previous_qps else (float("inf") if best_qps else 0.0)
        if best is None:
            reasons.append("NO_CONCURRENCY_MEETS_SLO")
        if best_qps < required_qps:
            reasons.append("QPS_IMPROVEMENT_TOO_SMALL")
        status = "EFFECTIVE" if best is not None and accuracy_passed and best_qps >= required_qps else "INEFFECTIVE"
        if not accuracy_passed:
            target_reached = False

    return {
        "evaluation_id": new_id("eval"),
        "created_at": utc_now(),
        "status": status,
        "runs": runs,
        "best_concurrency": best["concurrency"] if best else None,
        "best_qps": best_qps,
        "improvement_ratio": improvement,
        "accuracy_required": accuracy_required,
        "accuracy_passed": accuracy_passed,
        "accuracy": accuracy,
        "target_reached": target_reached,
        "reasons": reasons,
    }


def _invalid(
    reason: str, detail: str, runs: list[dict[str, Any]] | None = None, accuracy_required: bool = False
) -> dict[str, Any]:
    return {
        "evaluation_id": new_id("eval"),
        "created_at": utc_now(),
        "status": "INVALID",
        "runs": runs or [],
        "best_concurrency": None,
        "best_qps": 0.0,
        "improvement_ratio": None,
        "accuracy_required": accuracy_required,
        "accuracy_passed": False,
        "accuracy": None,
        "target_reached": False,
        "reasons": [reason],
        "detail": detail,
    }
