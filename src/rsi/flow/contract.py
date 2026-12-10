"""文件职责：定义对齐契约的字段、默认值、别名兼容与校验，并负责读写 <workdir>/contract.yaml。

Aligned RSI contract: schema, validation and YAML persistence (`<workdir>/contract.yaml`).

职责范围（只管契约这份文件的结构）：
- 管：契约有哪些字段、默认值、别名兼容、必填校验，以及把它写成 YAML / 读回来。
- 不管：契约里的值由谁定（立项对齐的 subAgent 与人）、谁使用这些值
  （workflow engine、compare、resource 各取所需），本模块不做任何业务判断。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import simpleyaml as yaml
from .common import atomic_write, deep_merge

DEFAULT_CONTRACT: dict[str, Any] = {
    "schema_version": 1,
    "project": {
        "name": "",
        "code_path": "",
    },
    "environment": {
        "servers": [],
        # Initial NPU pool, handed to the resource module once. Later card changes go to
        # the resource module directly (the user notifies it), not to the contract.
        "machines": [],
        "weights": "",
        "image": "",
        "extra_assets": {},
    },
    "engine": {
        "name": "vllm",
        "version": "",
        "start_cmd": "",
        "config": {},
    },
    "scenario": {
        "isl": 1024,
        "osl": 128,
        "average_prefix_cache": 0.0,
        "dataset": "",
        "seed": 42,
    },
    "constraints": {
        "ttft_ms": 100.0,
        "tpot_ms": 20.0,
        "percentile": "p50",
    },
    "target": {
        "qps_per_card": 100.0,
    },
    "optimization": {
        "allowed_surfaces": ["launch", "engine", "operator", "topology"],
        "allow_lossy": False,
        "allow_spec_decode": False,
        "forbidden": [],
    },
    "accuracy": {
        "enabled": False,
        "dataset": "",
        "max_drop": 0.01,
    },
    # Thresholds handed to the independent `compare` module when judging a final test.
    "evaluation": {
        "min_qps_improvement_ratio": 0.03,
        "max_cv": 0.05,
    },
    "execution": {
        "max_cycles": 10,
        "experiments_per_round": 5,
        "baseline_cards": 0,  # cards the baseline (exp0) service runs on; fixed during alignment
    },
    # Outer loop (experience governance). The window is how long workflow waits for a human
    # verdict; a timeout never promotes an entry to the shared library (hard rule, §20.1).
    "review": {
        "window_seconds": 1800,
        "auto_project_accept": True,
        # Retirement thresholds: the outer loop only *suggests* retiring, a human confirms.
        "min_citations": 3,
        "misuse_retire_threshold": 0.3,
        "adoption_retire_threshold": 0.2,
        "recurrence_retire_threshold": 0.5,
    },
    "notes": "",
    "extra": {},
}


def _apply_aliases(raw: dict[str, Any]) -> dict[str, Any]:
    """把旧字段名和旧写法映射到当前契约结构（workdir、p50 别名、qps、max_drop、devices 等）。

    做法：先深拷贝输入，再逐节修正 project、constraints、target、accuracy 与 environment 的旧字段。
    """
    data = deep_merge({}, raw)
    project = data.get("project")
    if isinstance(project, dict) and "workdir" in project and not project.get("code_path"):
        project["code_path"] = project["workdir"]

    constraints = data.get("constraints")
    if isinstance(constraints, dict):
        if "ttft_p50_ms" in constraints and "ttft_ms" not in constraints:
            constraints["ttft_ms"] = constraints["ttft_p50_ms"]
        if "tpot_p50_ms" in constraints and "tpot_ms" not in constraints:
            constraints["tpot_ms"] = constraints["tpot_p50_ms"]

    target = data.get("target")
    if isinstance(target, dict) and "qps" in target and "qps_per_card" not in target:
        target["qps_per_card"] = target["qps"]

    accuracy = data.get("accuracy")
    if isinstance(accuracy, dict):
        if "max_drop_from_baseline" in accuracy and "max_drop" not in accuracy:
            accuracy["max_drop"] = accuracy["max_drop_from_baseline"]

    # Legacy contracts listed one flat `devices` list; map it to a single-machine pool.
    environment = data.get("environment")
    if isinstance(environment, dict) and not environment.get("machines") and environment.get("devices"):
        servers = environment.get("servers") or []
        server = str(servers[0]) if isinstance(servers, list) and servers else "node1"
        environment["machines"] = [{"server": server, "cards": environment["devices"]}]
    return data


def _normalize_machines(raw: Any) -> list[dict[str, Any]]:
    """校验并规范化 environment.machines：卡数展开成卡名列表，机器必须有 server。

    做法：逐个机器校验 server 与 cards 的类型，整数卡数按 card_prefix 展开成卡名，列表卡名去空去重，任一不合法即抛 ValueError。
    """
    if not isinstance(raw, list):
        raise ValueError("environment.machines must be a list")
    machines: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"environment.machines[{index}] must be an object")
        server = str(item.get("server") or item.get("name") or "").strip()
        if not server:
            raise ValueError(f"environment.machines[{index}] requires server")
        cards_raw = item.get("cards")
        if isinstance(cards_raw, bool) or not isinstance(cards_raw, (int, list)):
            raise ValueError(f"environment.machines[{index}].cards must be a count or a list of card names")
        if isinstance(cards_raw, int):
            if cards_raw <= 0:
                raise ValueError(f"environment.machines[{index}].cards must be positive")
            prefix = str(item.get("card_prefix") or "npu")
            cards = [f"{prefix}{number}" for number in range(cards_raw)]
        else:
            cards = []
            for card in cards_raw:
                text = str(card).strip()
                if text and text not in cards:
                    cards.append(text)
            if not cards:
                raise ValueError(f"environment.machines[{index}] has no cards")
        machines.append({"server": server, "cards": cards})
    return machines


def normalize_contract(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """把原始契约与默认值深合并、套用别名并逐项校验，返回规范化后的契约。

    做法：合并默认值后依次检查 schema_version、场景/约束/目标取值范围、各布尔与列表类型，最后规范化 machines 并移除旧 devices 字段。
    """
    merged = deep_merge(DEFAULT_CONTRACT, _apply_aliases(raw or {}))
    if merged["schema_version"] != 1:
        raise ValueError("only contract schema_version=1 is supported")

    for key in ("isl", "osl"):
        if int(merged["scenario"][key]) <= 0:
            raise ValueError(f"scenario.{key} must be positive")
    apc = float(merged["scenario"]["average_prefix_cache"])
    if not 0.0 <= apc <= 1.0:
        raise ValueError("scenario.average_prefix_cache must be within [0, 1]")

    for key in ("ttft_ms", "tpot_ms"):
        if float(merged["constraints"][key]) <= 0:
            raise ValueError(f"constraints.{key} must be positive")
    percentile = str(merged["constraints"].get("percentile", "p50")).lower()
    if percentile not in {"p50", "p99"}:
        raise ValueError("constraints.percentile must be p50 or p99")
    merged["constraints"]["percentile"] = percentile

    if float(merged["target"]["qps_per_card"]) <= 0:
        raise ValueError("target.qps_per_card must be positive")

    if not isinstance(merged["optimization"].get("allow_lossy"), bool):
        raise ValueError("optimization.allow_lossy must be boolean")
    if not isinstance(merged["optimization"].get("allow_spec_decode"), bool):
        raise ValueError("optimization.allow_spec_decode must be boolean")
    if not isinstance(merged["optimization"].get("forbidden"), list):
        raise ValueError("optimization.forbidden must be a list")

    if not isinstance(merged["accuracy"].get("enabled"), bool):
        raise ValueError("accuracy.enabled must be boolean")
    if float(merged["accuracy"]["max_drop"]) < 0:
        raise ValueError("accuracy.max_drop must be >= 0")

    if float(merged["evaluation"]["min_qps_improvement_ratio"]) < 0:
        raise ValueError("evaluation.min_qps_improvement_ratio must be >= 0")
    if not 0.0 < float(merged["evaluation"]["max_cv"]) < 1.0:
        raise ValueError("evaluation.max_cv must be within (0, 1)")

    if int(merged["execution"]["max_cycles"]) < 0:
        raise ValueError("execution.max_cycles must be >= 0")
    if int(merged["execution"]["experiments_per_round"]) < 1:
        raise ValueError("execution.experiments_per_round must be >= 1")
    if int(merged["execution"]["baseline_cards"]) < 0:
        raise ValueError("execution.baseline_cards must be >= 0")

    review = merged["review"]
    if int(review["window_seconds"]) < 0:
        raise ValueError("review.window_seconds must be >= 0")
    if not isinstance(review.get("auto_project_accept"), bool):
        raise ValueError("review.auto_project_accept must be boolean")
    if int(review["min_citations"]) < 1:
        raise ValueError("review.min_citations must be >= 1")
    for key in ("misuse_retire_threshold", "adoption_retire_threshold", "recurrence_retire_threshold"):
        if not 0.0 <= float(review[key]) <= 1.0:
            raise ValueError(f"review.{key} must be within [0, 1]")

    merged["environment"]["machines"] = _normalize_machines(merged["environment"].get("machines"))
    merged["environment"].pop("devices", None)

    if not isinstance(merged.get("notes"), str):
        raise ValueError("notes must be a string")
    if not isinstance(merged.get("extra"), dict):
        raise ValueError("extra must be a mapping")
    return merged


def validate_contract(raw: dict[str, Any], *, default_project_name: str = "") -> dict[str, Any]:
    """持久化前校验立项对齐必需字段是否齐全，缺字段时列出并抛错。

    做法：先规范化契约（可补默认项目名），再逐项检查 code_path、servers、machines、weights、image、allowed_surfaces 与 baseline_cards。

    Validate that required SE alignment fields are present before persisting contract.yaml.
    """
    contract = normalize_contract(raw)
    if not str(contract["project"].get("name") or "").strip() and default_project_name:
        contract["project"]["name"] = default_project_name

    missing: list[str] = []
    if not str(contract["project"].get("code_path") or "").strip():
        missing.append("project.code_path")

    env = contract["environment"]
    if not isinstance(env.get("servers"), list) or not env["servers"]:
        missing.append("environment.servers")
    if not env.get("machines"):
        missing.append("environment.machines")
    if not str(env.get("weights") or "").strip():
        missing.append("environment.weights")
    if not str(env.get("image") or "").strip():
        missing.append("environment.image")

    surfaces = contract["optimization"].get("allowed_surfaces")
    if not isinstance(surfaces, list) or not surfaces:
        missing.append("optimization.allowed_surfaces")

    if int(contract["execution"]["baseline_cards"]) < 1:
        missing.append("execution.baseline_cards")

    if missing:
        raise ValueError(f"contract missing required fields: {', '.join(missing)}")
    return contract


def load_contract(path: str | Path) -> dict[str, Any]:
    """从 YAML 文件读契约并规范化，根节点不是映射时抛错。"""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("contract YAML root must be a mapping")
    return normalize_contract(raw)


def save_contract(contract: dict[str, Any], path: str | Path) -> Path:
    """把契约按原字段顺序写成 YAML 并原子落盘，返回文件路径。"""
    target = Path(path)
    text = yaml.safe_dump(contract, allow_unicode=True, sort_keys=False)
    return atomic_write(target, text)
