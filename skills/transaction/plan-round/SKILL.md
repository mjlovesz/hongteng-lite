---
name: rsi-plan-round
description: 事务技能——分析与出卡（operation = plan_round）。加载 SE 知识库与两份必读正文（诊断方法、Plan 技能库），按 6 步分析模型/prof/host→device，产出分析报告与一轮实验卡（默认 5 张，卡数之和须超过资源池总卡数），完成后实例不关闭。
loads: rsi-se-knowledge, rsi-module-interfaces, rsi-messaging, rsi-overview
---

# 分析与出卡（事务）

**触发**：收到 `subagent.task`，`payload.operation = "plan_round"`。`inputs`：`round`、`workdir`、`contract`、`baseline`、`current_main`、`code_repo`、`pool`、`previous_analysis_report`、`history`、`experiments_per_round`、`output_dir`、`resource_mailbox`、`experience_mailbox`、`keep_agent_alive`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/se-knowledge`（基础调优 skills 入口、经验加载、数据怎么读、判定规则、增量原则）、`skills/knowledge/module-interfaces`、`rsi-messaging`、`rsi-overview`。**另有两份必读正文，SE 分析必须加载**：`skills/knowledge/se-knowledge/diagnosis-method.md`（第一步：诊断，profiling → `Signature` / `Diagnosis`）、`skills/knowledge/se-knowledge/plan-skill-library.md`（从诊断升成 Plan：`Signature` / `Diagnosis` → `PlanCandidate[]`）。

**边界**：只分析、出报告、出实验卡；不自己开发、不自己做实验、不直接分卡（卡由 workflow 按卡片数量申请）。

## 步骤

0. **加载知识**：两份必读正文（`diagnosis-method.md`、`plan-skill-library.md`）、`experience.list`（调优类 + 执行类）、契约、当前 main 的 `final_record` 与 `profiles`、`previous_analysis_report`（第 2 轮起必读）；`code_repo` 里就是当前 main 的代码。经验默认含未评条目：带 `unreviewed: true` 的**先验证再用，不当结论**。
1. **模型结构分析**：权重配置、模型代码、当前引擎实现（架构类型、层数、Attention 机制、精度、并行切分、显存/计算特征）。第 2 轮起只做**变化部分**。
2. **模型 prof 分析**（诊断，按 `diagnosis-method.md`：先场景确认与计数对账）：`current_main.exp_dir` 的 `RESULT.md`、各并发指标、`single` 与 `multi` 的 `prof/`、`hostprof/`、`parse/`，定位主要耗时占比与并发变化规律。第 2 轮起只做增量。
3. **host → device 全链路算子分析**：调度层（排队、batching、KV Cache、Prefix Cache、Prefill/Decode 干扰）→ host 侧（框架开销、CPU 调度、launch 气泡、同步）→ 通信与并行层（TP/DP/EP/PD、集合通信重叠）→ device 算子层（GEMM / Attention / MoE / Norm / Sampling 是算力还是访存瓶颈、离上限多远）。按 `diagnosis-method.md` 收尾，生成 `Signature` 和 `Diagnosis`（至少两个备选解释、逐个给排除证据、置信度）；诊断只回答"哪里慢、为什么慢、有多确定"，到这一步不提优化点。
4. **提优化点**：拿上一步的 `Signature` / `Diagnosis` 对照 `plan-skill-library.md` 各卡的 `when`，命中的是候选；再严格在契约 `optimization`（`allowed_surfaces`、`allow_lossy`、`allow_spec_decode`、`forbidden`）与精度红线内，结合知识库与历史经验，提出有数据证据、具体可落地的优化点。**`allow_lossy = true` 就包含"可以换用量化后的权重资产"**——量化卡（OPT-15 等）此时是合法候选，不要在"权重不能变"上自我设限；`allow_lossy = false` 时换权重的卡不许出。
5. **排序**：代价小、收益大优先；结合 `history` 排除已证伪的方向。
6. **产出报告与实验卡**：
   - 分析报告 `<output_dir>/analysis_report.md`：基准快照与差距、结构分析（增量点）、prof 分析、`Signature` 与 `Diagnosis`（含备选解释与排除证据）、瓶颈拆解、候选清单与代价-收益排序；
   - 实验卡：**数量必须正好等于 `experiments_per_round`**，按优先级排序，**所有卡 `cards` 之和必须大于资源池总卡数**（`pool.capacity`；不确定时发 `resource.status` 查）；每张卡正文写到 `<output_dir>/cards/`，JSON 用 `card_file` 指向。

| 字段 | 必填 | 说明 |
|---|---|---|
| `title` | 是 | 实验标题 |
| `cards` | 是 | 申请卡数（正整数，可多卡/跨机） |
| `rationale` | 是 | 前因后果：针对哪个瓶颈、证据、改动范围 |
| `expected_gain` | 是 | 预期单卡 QPS 收益与风险 |
| `may_affect_accuracy` | 是 | **精度要不要验证由这张卡规定**：为 `true` 时最终测试必须带精度。量化、换用量化后权重（`allow_lossy = true`）的卡应当写 `true` |
| `baseline_exp_id` | 否 | 缺省为当前 main 对应的实验 |
| `branch_from` | 否 | 分支起点：`main`（默认）或被舍弃特性的标签/分支 |
| `card_file` | 建议 | 卡片正文：改动范围、验证口径、回滚方案；换用量化权重的卡在正文里写清产物 `path` 与 `sha256` |

## 回报（不关闭实例）

```json
{"analysis_report": "<output_dir>/analysis_report.md",
 "cited_experiences": ["expdoc-..."],
 "experiment_cards": [{"title": "...", "cards": 2, "rationale": "...", "expected_gain": "...",
                       "may_affect_accuracy": false, "baseline_exp_id": "exp0",
                       "branch_from": "main", "card_file": ".../cards/01_xxx.md"}]}
```

- `cited_experiences`：出这轮卡时**实际依据**的经验 `experience_id`（一条没用就给 `[]`）；不声明不计入任何经验指标。

- 卡片数不对或 `baseline_exp_id` 不存在会被 workflow 拒绝：按错误修正后重传。规划必须给满额卡片，优先级低的候选也要如实写成卡。
