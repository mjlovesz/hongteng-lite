---
name: rsi-plan-round
description: 事务技能——分析与出卡（operation = plan_round）。加载 SE 知识库与两份必读正文（诊断方法、Plan 技能库），按 6 步分析模型/prof/host→device，产出分析报告与一轮实验卡（默认 5 张，卡数之和须超过资源池总卡数），完成后实例不关闭；诊断里有判别性小实验的，必须在卡片的「实验内容」里写清楚。
loads: rsi-se-knowledge, rsi-module-interfaces, rsi-messaging, rsi-overview
---

# 分析与出卡（事务）

**触发**：收到 `subagent.task`，`payload.operation = "plan_round"`。`inputs`：`round`、`workdir`、`contract`、`baseline`、`current_main`、`code_repo`、`pool`、`previous_analysis_report`、`history`、`experiments_per_round`、`output_dir`、`resource_mailbox`、`experience_mailbox`、`keep_agent_alive`。

**输入输出以任务为准**：本事务的输入输出定义由 engine 持有，随任务下发在 `payload.io_spec`（`inputs` / `outputs` 字段表 + `skeleton` 回报骨架）。**以 `io_spec` 为准**——本文件里的字段说明只是解读，两者不一致时按 `io_spec` 回报；不要在这里维护另一份字段表。
**回执不合规会被退回**：回报缺字段或类型不对时，你会收到 `EVENT subagent.task.failed`（`payload.violations` 逐条列出 `field` / `rule` / `message`）。按它补齐后**用同一 `task_id` 重传 COMPLETION**（`state_version` 不变），不要重起服务、不要重复申请卡。连续 3 次不合规，这一步按失败处理。

**加载**：`skills/knowledge/se-knowledge`（基础调优 skills 入口、经验加载、数据怎么读、判定规则、增量原则）、`skills/knowledge/module-interfaces`、`rsi-messaging`、`rsi-overview`。**另有两份必读正文，SE 分析必须加载**：`skills/knowledge/se-knowledge/diagnosis-method.md`（第一步：诊断，profiling → `Signature` / `Diagnosis`）、`skills/knowledge/se-knowledge/plan-skill-library.md`（从诊断升成 Plan：`Signature` / `Diagnosis` → `PlanCandidate[]`）。**案例目录按需加载**：`skills/knowledge/se-knowledge/diagnosis-cases/SKILL.md`（案例卡在 `cases/` 下；只作形态对照的参考，不作证据、不决定候选）。

**边界**：只分析、出报告、出实验卡；不自己开发、不自己做实验、不直接分卡（卡由 workflow 按卡片数量申请）。

## 步骤

0. **加载知识**：两份必读正文（`diagnosis-method.md`、`plan-skill-library.md`）、`experience.list`（调优类 + 执行类）、契约、当前 main 的 `final_record` 与 `profiles`、`previous_analysis_report`（第 2 轮起必读）；`code_repo` 里就是当前 main 的代码。经验默认含未评条目：带 `unreviewed: true` 的**先验证再用，不当结论**。
1. **模型结构分析**：权重配置、模型代码、当前引擎实现（架构类型、层数、Attention 机制、精度、并行切分、显存/计算特征）。第 2 轮起只做**变化部分**。
2. **模型 prof 分析**（诊断，按 `diagnosis-method.md`：先场景确认与计数对账）：`current_main.exp_dir` 的 `RESULT.md`、各并发指标、`single` 与 `multi` 的 `prof/`、`hostprof/`、`parse/`，定位主要耗时占比与并发变化规律。第 2 轮起只做增量。
3. **host → device 全链路算子分析**：调度层（排队、batching、KV Cache、Prefix Cache、Prefill/Decode 干扰）→ host 侧（框架开销、CPU 调度、launch 气泡、同步）→ 通信与并行层（TP/DP/EP/PD、集合通信重叠）→ device 算子层（GEMM / Attention / MoE / Norm / Sampling 是算力还是访存瓶颈、离上限多远）。按 `diagnosis-method.md` 收尾，生成 `Signature` 和 `Diagnosis`（至少两个备选解释、逐个给排除证据、置信度）；诊断只回答"哪里慢、为什么慢、有多确定"，到这一步不提优化点。
4. **提优化点**：拿上一步的 `Signature` / `Diagnosis` 对照 `plan-skill-library.md` 各卡的 `when`，命中的是候选；再严格在契约 `optimization`（`allowed_surfaces`、`allow_lossy`、`allow_spec_decode`、`forbidden`）与精度红线内，结合知识库与历史经验，提出有数据证据、具体可落地的优化点。**`allow_lossy = true` 就包含"可以换用量化后的权重资产"**——量化卡（OPT-15 等）此时是合法候选，不要在"权重不能变"上自我设限；`allow_lossy = false` 时换权重的卡不许出。
5. **排序**：代价小、收益大优先；结合 `history` 排除已证伪的方向。**判别性小实验（probe / ablation）排在前面**——它代价最小，而且能把 `Diagnosis.alternatives` 分开；`confidence = low` 或某条候选还压在未判别的假设上时，先排判别，再排那种"压在假设上"的大改动。
6. **产出报告与实验卡**：
   - 分析报告 `<output_dir>/analysis_report.md`：基准快照与差距、结构分析（增量点）、prof 分析、`Signature` 与 `Diagnosis`（含备选解释与排除证据）、瓶颈拆解、候选清单与代价-收益排序；
   - **结构化诊断**（必填，不能只写在报告里）：`signature`（现象快照）+ `diagnosis`（结论、置信度、证据、至少两个 `alternatives`、逐个 `ruled_out` 理由）+ `profile_refs`（诊断依据的 prof 文件，**引擎会检查文件真实存在**）；
   - 实验卡：**数量必须正好等于 `experiments_per_round`**，按优先级排序，**所有卡 `cards` 之和必须大于资源池总卡数**（`pool.capacity`；不确定时发 `resource.status` 查）；每张卡正文写到 `<output_dir>/cards/`，JSON 用 `card_file` 指向；每张卡的 `diagnosis_id` 必须指向本次回报的 `diagnosis.diagnosis_id`。

| 字段 | 必填 | 说明 |
|---|---|---|
| `title` | 是 | 实验标题 |
| `cards` | 是 | 申请卡数（正整数，可多卡/跨机） |
| `rationale` | 是 | 前因后果：针对哪个瓶颈、证据、改动范围 |
| `expected_gain` | 是 | 人读的收益摘要；量化预测放 `prediction` |
| `may_affect_accuracy` | 是 | **精度要不要验证由这张卡规定**：为 `true` 时最终测试必须带精度。量化、换用量化后权重（`allow_lossy = true`）的卡应当写 `true` |
| `diagnosis_id` | 是 | 本卡依据的诊断 id（= 本次回报的 `diagnosis.diagnosis_id`） |
| `mechanism` | 是 | 机制：这条改动为什么能让**这个**瓶颈变快（落到算子/流水/调度层，不是"试试看"） |
| `change` | 是 | `{surface, scope}`：`surface` 只能是 `launch / engine / operator / topology`，**且必须落在契约 `optimization.allowed_surfaces` 内**（引擎会拒）；`scope` 写涉及哪些文件/配置、允许碰什么 |
| `prediction` | 是 | `{metric, direction, low, high}`：`metric` 取 `qps_per_card / tpot_ms / ttft_ms`，`direction` 取 `up / down`，`low/high` 是相对基线的百分比区间且 `low ≤ high`（引擎会查） |
| `equivalence` | 是 | `{level, evidence}`：`level` 取 `bit_exact / math_equiv / controlled_loss / distribution_change`，`evidence` 写怎么证明（输出比对、反例窗口、为什么需要人审） |
| `fallback` | 是 | 不成立或改坏了具体怎么退回去（回滚动作，不是"恢复环境"） |
| `probe_first` | 是 | 是否先做判别性小实验再上完整改动；`diagnosis.confidence = low` 或有未判别的 `alternatives` 时必须 `true` |
| `confounds` | 否 | 可能混进来的混淆因素（多变量、缓存、噪声、并发漂移），归因时要排除 |
| `refs` | 否 | `[{kind, id}]`：依据的技能卡（`kind: skill`，如 `OPT-04`）或经验条目（`kind: experience`） |
| `baseline_exp_id` | 否 | 缺省为当前 main 对应的实验 |
| `branch_from` | 否 | 分支起点：`main`（默认）或被舍弃特性的标签/分支 |
| `card_file` | 建议 | 卡片正文：**实验内容（含判别性小实验）**、改动范围、验证口径、回滚方案；换用量化权重的卡在正文里写清产物 `path` 与 `sha256` |

**卡片正文（`card_file` 指向的 markdown）建议按这个顺序写**：

1. **实验内容**——这张卡到底做什么，一句话说清；改动点、涉及文件/配置、要不要重启服务。
2. **判别性小实验**（有就必写，没有就写"无"）——诊断里存在互相竞争、还没能靠证据分开的解释，或一张卡要叠几处改动时，**必须在这里写清**，让开发实验的人先判别再投入：
   - 判别哪两条 `alternatives`（写清"证实 A 则走…，证实 B 则走…"）；
   - 最小操作：动哪个开关/哪一次配置改动/哪一处临时注入，**单变量**；
   - 测哪 1–2 个并发点、看哪几个指标；
   - **判读标准**：数值落在哪一侧对应哪条结论（事先写清阈值，别事后解释）；
   - 预计代价：多久、要不要额外卡；
   - 判别完之后这张卡还做什么（证实→继续做正式改动；证伪→按回滚方案放弃或转哪条路）。
3. **改动范围**——允许改什么、不许碰什么（对齐契约 `optimization` 的边界）。
4. **验证口径**——怎么算这张卡成功（并发点、约束、精度要求、跟谁比）。
5. **回滚方案**——改坏了/没效果怎么退回去。

正文写操作细节与判读标准，结构化字段写结论，两边要一致：`change.scope`（改动范围）、`equivalence`（验证口径的等价性等级与证据）、`prediction`（量化预期）、`fallback`（回滚动作）、`probe_first`（要不要先判别）。

判别性小实验一般写在对应卡的正文里先做，**不单独占掉 `experiments_per_round` 的卡额**；只有当判别本身有独立价值（要换分支、要占一台机、结论会影响后面好几张卡）时才单独成卡，并在 `rationale` 里说明为什么单独占一张。

## 回报（不关闭实例）

```json
{"analysis_report": "<output_dir>/analysis_report.md",
 "signature": {"stage": "decode", "concurrency": 8, "bottleneck_class": "comm_exposed",
               "primary_metric": "decode.tpot_ms", "primary_value": 18.5,
               "signature_gap": "只有一次采集，尾部窗口不可信"},
 "diagnosis": {"diagnosis_id": "diag-r1-1", "bottleneck": "decode 侧通信暴露 + 稀疏 gather 延迟",
               "confidence": "medium",
               "evidence": ["<exp_dir>/prof/step_trace_time.csv", "<exp_dir>/prof/op_statistic.csv"],
               "analysis_summary": "计数对账后 free 时间集中在 AG，MBU 41% 排除带宽受限",
               "alternatives": [{"hypothesis": "带宽不足", "status": "ruled_out", "evidence": "MBU 只有 41%"},
                                {"hypothesis": "通信未与计算重叠", "status": "confirmed", "evidence": "comm_exposure 0.28"}],
               "ruled_out": ["MBU 41% 说明离带宽上限还很远"]},
 "profile_refs": ["<exp_dir>/prof/step_trace_time.csv", "<exp_dir>/prof/op_statistic.csv"],
 "cited_experiences": ["expdoc-..."],
 "experiment_cards": [{"title": "...", "cards": 2, "rationale": "...", "expected_gain": "...",
                       "may_affect_accuracy": false, "diagnosis_id": "diag-r1-1",
                       "mechanism": "把 AG 与 GEMM 放到同一 stream，消掉暴露的等待",
                       "change": {"surface": "engine", "scope": "model_runner.py 的 stream 编排"},
                       "prediction": {"metric": "qps_per_card", "direction": "up", "low": 8, "high": 12},
                       "equivalence": {"level": "bit_exact", "evidence": "同 seed 逐比特比对"},
                       "fallback": "把 model_runner.py 退回基线并重启服务", "probe_first": false,
                       "confounds": [], "refs": [{"kind": "skill", "id": "OPT-04"}],
                       "baseline_exp_id": "exp0", "branch_from": "main", "card_file": ".../cards/01_xxx.md"}]}
```

- `diagnosis_id`、`profile_refs`、`analysis_report` 都会被引擎核对：**路径必须真实存在**（相对路径按工作目录解析），诊断至少两个 `alternatives` 且 `ruled_out` 条数与 `status = ruled_out` 的备选相同，卡的 `diagnosis_id` 必须在已知诊断里、`change.surface` 必须在契约 allowlist 里、`prediction.low ≤ prediction.high`。不合规会退回重传。
- `cited_experiences`：出这轮卡时**实际依据**的经验 `experience_id`（一条没用就给 `[]`）；不声明不计入任何经验指标。

- 卡片数不对或 `baseline_exp_id` 不存在会被 workflow 拒绝：按错误修正后重传。规划必须给满额卡片，优先级低的候选也要如实写成卡。
