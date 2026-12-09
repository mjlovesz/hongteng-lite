"""YAML contract loading, validation and safe patch helpers."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from . import simpleyaml as yaml

DEFAULTS: dict[str, Any] = {
    "schema_version": 1,
    "project": {},
    "environment": {},
    "engine": {"name": "vllm", "config": {}},
    "scenario": {"isl": 1024, "osl": 128, "average_prefix_cache": 0.0, "seed": 42},
    "constraints": {"ttft_p50_ms": 100.0, "tpot_p50_ms": 20.0},
    "target": {"qps": 100.0},
    "evaluation": {"min_qps_improvement_ratio": 0.03, "accuracy": {"max_drop_from_baseline": 0.01}},
    "execution": {"max_cycles": 20},
    "roles": {"coordinator": "mainAgent", "executor": "EXEC", "optimizer": "SE"},
    "review": {"window_seconds": 0},
}


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def normalize_contract(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    contract = deep_merge(DEFAULTS, raw or {})
    if contract["schema_version"] != 1:
        raise ValueError("only contract schema_version=1 is supported")
    for key in ("isl", "osl"):
        if int(contract["scenario"][key]) <= 0:
            raise ValueError(f"scenario.{key} must be positive")
    apc = float(contract["scenario"]["average_prefix_cache"])
    if not 0.0 <= apc <= 1.0:
        raise ValueError("scenario.average_prefix_cache must be between 0 and 1")
    for key in ("ttft_p50_ms", "tpot_p50_ms"):
        if float(contract["constraints"][key]) <= 0:
            raise ValueError(f"constraints.{key} must be positive")
    if float(contract["target"]["qps"]) <= 0:
        raise ValueError("target.qps must be positive")
    if int(contract["execution"]["max_cycles"]) < 0:
        raise ValueError("execution.max_cycles must be >= 0")
    for capability in ("coordinator", "executor", "optimizer"):
        if not isinstance(contract["roles"].get(capability), str) or not contract["roles"][capability]:
            raise ValueError(f"roles.{capability} must be a non-empty mailbox name")
    if float(contract["review"]["window_seconds"]) < 0:
        raise ValueError("review.window_seconds must be >= 0")
    return contract


def load_contract(path: str | Path) -> dict[str, Any]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("contract YAML root must be a mapping")
    return normalize_contract(raw)
