---
name: rsi-alignment-knowledge
description: 立项对齐知识（知识）。3 块硬契约要问什么、每个字段什么含义、哪些能自己在边界内探测不用问人、探测边界在哪、已有目录怎么只补缺项。被立项对齐事务技能加载。
---

# 立项对齐知识（知识）

目标：把 SE 干活必须知道的东西一次对人问清，产出 `contract.yaml` 的内容（模板由任务 `inputs.contract_template` 给出，字段名以它为准）。

## 1. 目标与口径

| 字段 | 问什么 |
|---|---|
| `scenario.isl` / `osl` | 输入/输出长度；按线上真实请求分布还是固定值 |
| `scenario.average_prefix_cache` | 平均前缀缓存命中比例（0~1） |
| `scenario.dataset` | 压测数据集位置/名字（可留空由测压端默认） |
| `constraints.ttft_ms` / `tpot_ms` | TTFT / TPOT 约束（毫秒），超了即视为该并发不达标 |
| `constraints.percentile` | 约束按 `p50` 还是 `p99` 看 |
| `target.qps_per_card` | 目标**单卡** QPS（核心目标） |

## 2. 优化与精度边界

| 字段 | 问什么 |
|---|---|
| `optimization.allowed_surfaces` | 允许动哪些面：`launch`（启动参数）/ `engine`（框架代码）/ `operator`（算子）/ `topology`（并行拓扑） |
| `optimization.allow_lossy` | 是否允许有损改动：量化、降精度，**以及换用量化后的权重资产**（量化必然改权重，所以「能不能换权重」就是这一项） |
| `optimization.allow_spec_decode` | 是否允许投机解码 |
| `optimization.forbidden` | 明确禁止的手段 |
| `accuracy.enabled` / `accuracy.dataset` / `accuracy.max_drop` | 精度是否必测、用哪些数据集、允许掉多少 |
| `evaluation.min_qps_improvement_ratio` / `evaluation.max_cv` | 判定门槛：至少提升多少才算采纳、波动超过多少算噪声（默认 3% / 0.05） |

## 3. 工程与环境入口

| 字段 | 问什么 |
|---|---|
| `project.code_path` | 工程/工作目录 |
| `environment.servers` | 有哪些服务器 |
| `environment.machines` | **初始 NPU 池**：每台机器的名字与可用卡（卡名列表或卡数）；之后卡变更由用户通知，不回到契约 |
| `execution.baseline_cards` | 基线（exp0）用几张卡跑（按线上部署的并行配置定） |
| `environment.weights` | **基线的权重入口**（exp0 与每个 lineage 起点跑哪套权重）；必填只为让基线可复现，**不是不可变资产锁**——实验可以服务别的权重（量化产物/换格式副本），那件事由 `optimization.allow_lossy` 决定 |
| `environment.image` | 容器镜像 |
| `engine.name` / `engine.version` / `engine.start_cmd` / `engine.config` | 推理框架与线上启动方式（后面所有实验都在它的基础上改） |
| `execution.max_cycles` / `execution.experiments_per_round` | 最多几轮、每轮几张实验卡（默认 10 / 5） |

## 4. 对齐方式

- **机器能自己探测的不问人——但探测有边界**：边界 = `workdir` 本身 + 任务书/契约里明确给出的目标机器与路径。边界内可自己探测：卡数与显存（`npu-smi info`）、框架版本、镜像名、权重路径是否存在。先在边界内探测，再把「探测结果 + 仍缺的项」一次问人。
- **越界即禁止**：不列父目录、不按名字全局或跨目录搜索、不读兄弟项目或上一轮项目目录、不把他项目的 `PROJECT.md` / `EXPERIENCE.md` / `HANDOVER.md` / `contract.yaml` 当输入或默认值。**边界内探测不到就问人**，不要扩大搜索范围去"认出来"（例：只说"qwen5 35B"，边界内认不出哪套权重 → 问人）。
- **探测不替代人**：身份与口径类（模型是哪套、权重路径、ISL/OSL/APC、目标 QPS、卡数、阈值、允许动哪些面）必须人确认。
- **一次问清**：把缺的项分块列出来一次问完，不要来回挤牙膏。
- **已有目录**：先看 `workdir` 内的 `contract.yaml` 和目录内容，只对齐缺项或与现状不符的项，不从头重来。
- **冲突信息以人为准**：探测结果与人说法不一致时，把差异摆出来让人定。
- **来源可追溯**：写进契约的每个值都要能说出来源（人确认 / 边界内探测 / 模板默认），来源不明的不写。
- `notes` / `extra` 写人类补充的约束（比如"不要动 xx 模块"、"测试机白天占用"）。

## 5. 权重与量化：别把路径当锁

- **`environment.weights` 不是"原始权重不能变"的锁**，它只回答"基线跑的是哪套权重"。全流程没有任何地方拿实验实际用的路径去和它比对。
- **能不能换权重 = `optimization.allow_lossy`**。量化必然改权重，所以允许量化就等于允许换权重；对齐时问清"是否允许换用量化后的权重资产"，答案落在 `allow_lossy`，不要落在 `notes` 里当口头约定。
- 允许换权重之后的义务（属于流程，不是禁令）：实验卡正文写清量化产物的 `path` 与 `sha256`；**要不要验证精度由 SE 的实验卡规定**（`may_affect_accuracy`，量化卡应为 true）；量化产物属于可比性指纹的一部分，**不能直接和原始权重基线比**，要另开 baseline lineage 或在同一 lineage 内比。
