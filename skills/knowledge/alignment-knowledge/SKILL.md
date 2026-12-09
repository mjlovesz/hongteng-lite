---
name: rsi-alignment-knowledge
description: 立项对齐知识（知识）。3 块硬契约要问什么、每个字段什么含义、哪些能从机器探测不该问人、已有目录怎么只补缺项。被立项对齐事务技能加载。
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
| `optimization.allow_lossy` | 是否允许有损（量化等） |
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
| `environment.weights` | 权重路径 |
| `environment.image` | 容器镜像 |
| `engine.name` / `engine.version` / `engine.start_cmd` / `engine.config` | 推理框架与线上启动方式（后面所有实验都在它的基础上改） |
| `execution.max_cycles` / `execution.experiments_per_round` | 最多几轮、每轮几张实验卡（默认 10 / 5） |

## 4. 对齐方式

- **机器能自己探测的不问人**：卡数、显存、框架版本、权重是否存在等，先探测再用探测结果确认。
- **一次问清**：把缺的项分块列出来一次问完，不要来回挤牙膏。
- **已有目录**：先看 `contract.yaml` 和目录内容，只对齐缺项或与现状不符的项，不从头重来。
- **冲突信息以人为准**：探测结果与人说法不一致时，把差异摆出来让人定。
- `notes` / `extra` 写人类补充的约束（比如“不要动 xx 模块”、“测试机白天占用”）。
