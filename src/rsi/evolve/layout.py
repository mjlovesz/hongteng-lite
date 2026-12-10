"""文件职责：自进化（元层）的目录约定——所有产物都写在 `<workdir>/.rsi/evolve/`，与调优流程完全分开。

Self-evolution layout. Everything the meta layer writes lives under `<workdir>/.rsi/evolve/`.

职责范围（只管路径，不管内容）：
- 管：证据根、run 根、提案目录、报告目录、索引文件的位置。
- 不管：读写内容、任何判定。

三条硬边界（这个包不改调优流程的任何东西）：
1. 只读 `flow_runs/*/evidence/`、`compare_results/`、`experiences/`，**不写**这些目录；
2. 只写 `.rsi/evolve/`；
3. 不改 `state.json`、不发邮箱消息、不碰判定器与门槛。
"""

from __future__ import annotations

from pathlib import Path

EVOLVE_DIRNAME = "evolve"
STATE_DIRNAME = ".rsi"
FLOW_RUNS_DIRNAME = "flow_runs"
EVIDENCE_DIRNAME = "evidence"


def state_root(workdir: str | Path) -> Path:
    """工作目录里的状态根（`<workdir>/.rsi`）。"""
    return Path(workdir).resolve() / STATE_DIRNAME


def runs_root(workdir: str | Path) -> Path:
    """调优 run 的根（`<workdir>/.rsi/flow_runs`）。"""
    return state_root(workdir) / FLOW_RUNS_DIRNAME


def evolve_root(workdir: str | Path) -> Path:
    """自进化的根（`<workdir>/.rsi/evolve`）；不存在就返回路径，由写侧按需创建。"""
    return state_root(workdir) / EVOLVE_DIRNAME


def evidence_root(run_dir: str | Path) -> Path:
    """一个 run 的证据目录。"""
    return Path(run_dir) / EVIDENCE_DIRNAME


def proposals_dir(workdir: str | Path) -> Path:
    """提案目录（`evolve/proposals/`）。"""
    return evolve_root(workdir) / "proposals"


def reports_dir(workdir: str | Path) -> Path:
    """报告目录（`evolve/reports/`）。"""
    return evolve_root(workdir) / "reports"


def runs_index_path(workdir: str | Path) -> Path:
    """最近一次扫描的 run 索引（`evolve/runs.json`）。"""
    return evolve_root(workdir) / "runs.json"


def findings_path(workdir: str | Path) -> Path:
    """最近一次扫描发现的优化点（`evolve/findings.json`）。"""
    return evolve_root(workdir) / "findings.json"


__all__ = [
    "EVIDENCE_DIRNAME",
    "EVOLVE_DIRNAME",
    "FLOW_RUNS_DIRNAME",
    "STATE_DIRNAME",
    "evolve_root",
    "evidence_root",
    "findings_path",
    "proposals_dir",
    "reports_dir",
    "runs_index_path",
    "runs_root",
    "state_root",
]
