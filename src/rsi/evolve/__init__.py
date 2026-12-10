"""红藤自进化（元层）：只读调优流程留下的 L7 证据，产出优化点与提案。

Self-evolution package: read-only over the tuning flow's L7 evidence.

它和调优流程的关系（一句话）：**同一份证据，另一个流程**。

- 输入：`<workdir>/.rsi/flow_runs/*/evidence/*.jsonl`、`compare_results/*.json`、`experiences/`；
- 输出：`<workdir>/.rsi/evolve/{runs.json,findings.json,reports/,proposals/}`；
- 不碰：`state.json`、邮箱、判定器、门槛、契约、在跑的 run。

三类优化对象（对应 `findings.py` 的三个桶）：
1. **流程**：一轮的形态、判定纪律、失败处理、单轮墙钟；
2. **工具**：eval / prof / resource / compare 这些动手的模块与口径；
3. **经验**：被引用之后的结局、从没被引用的条目、宽松判与严格判的差异。

用法：`python -m rsi.evolve {scan,report,propose,status} --workdir <workdir>`。
"""

from __future__ import annotations

__all__ = ["cli", "findings", "layout", "propose", "read", "rejudge", "report", "scan"]
