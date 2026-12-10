---
name: rsi-se-knowledge
description: SE 知识库（知识）。分析与调优的入口：基础调优 skills 怎么找、历史调优/执行经验怎么加载、测试记录与 prof 怎么读、判定规则与门槛字段、增量分析原则、第一步诊断方法、从诊断升成 Plan 的技能库、诊断案例目录（参考材料）。被立项对齐、分析与出卡、开发实验、复盘等事务技能加载。
---

# SE 知识库（知识）

## 1. 基础调优 skills（引用 CANNBot）

- **入口**：`skills/knowledge/base-tuning/README.md`（安装位置、来源与版本、怎么挑、和 experience 的分界）。
- **引用表**：`skills/knowledge/base-tuning/cannbot-map.md` —— 按方向（分析 / 引擎与运行时 / 采集 / 精度与量化 / 排障与环境）列出可用 skill 与一句话用途。
- 技能正文已装在**用户级** `~/.zcode/skills/<技能名>/`（211 个 cannbot 技能；本仓库不 vendor）。带 `Skill` 工具的 Agent 按名字加载；没有该工具的 Agent 直接读 `<技能名>/SKILL.md` 与其 `references/`。分析时按瓶颈挑相关的几个读，一次不要全读；对外汇报写明依据了哪几个 skill。

## 2. 历史经验怎么加载

**唯一通道是 `experience` 模块**。向它发 `experience.list`（payload：`workdir`、`kind`）：

- 调优类：`kind = "optimization"` —— 历史试过什么、适用条件、收益或失败原因；
- 执行类：`kind = "execution"` —— 环境、容器、命令、排障。

默认返回**项目内可见的全部**（含未评条目，已评在前）。带 `unreviewed: true` 的是 agent 自己写的、没人看过：**先验证再用，不当结论**。用完在回执里声明 `cited_experiences`（实际依据了哪几条），否则这轮不计入任何经验指标。

经验是"参考"，不是结论：同一个优化点在不同版本/拓扑上可能失效，用之前先看它的适用条件（`applies_when` / `not_applies_when`）。

**禁止**：直接去 `workdir` 之外读别的项目的 `PROJECT.md` / `EXPERIENCE.md` / `HANDOVER.md` / `contract.yaml` 当经验或当口径默认值；禁止把上一轮的数字搬进本轮。`experience.list` 之外没有第二条历史通道。

## 3. 数据怎么读

| 想看 | 从哪拿 |
|---|---|
| 某实验的最终测试（每次正式测的统计） | `workdir` 下 `eval_records/<exp_id>.json`；或发 `eval.record_get`（payload：`workdir`、`exp_id`）拿统计视图 |
| 候选与基线的判定 | `workdir` 下 `compare_results/<exp>_vs_<基线exp>.json`，或任务结果里的 `compare` |
| 口径、结论、遗留项 | `<exp_dir>/RESULT.md` |
| 压测原始输出 | `<exp_dir>/aiperf/`（调试 `c<n>/`，最终测试 `final_c<n>_run<k>/`） |
| 单并发 / 贴近约束多并发的 prof | `<exp_dir>/prof/`、`hostprof/`、`parse/`（`label` 为 `single` / `multi`） |
| 历轮分析报告 | `<workdir>/cycles/round_<N>/analysis_report.md` |

## 4. 判定规则（与 `compare` 一致）

- 每次正式测取“满足约束（`constraints.ttft_ms` / `tpot_ms` / `percentile`）的并发点里最大的单卡 QPS”；
- `PASS → 采纳`：每次正式测都不低于“基线中位数 ×（1 + `evaluation.min_qps_improvement_ratio`）”，且波动（CV）不超过 `evaluation.max_cv`、精度不越线（`accuracy.max_drop`）；
- `FAIL → 拒绝`：整体提升不够、没有并发满足约束、精度回退；
- `INCONCLUSIVE`：测量噪声过大或提升不稳定；`BLOCKED`：记录不全或缺精度。两者都无定论，要复测或修好。
- 门槛字段都在契约里（`constraints` / `target` / `evaluation` / `accuracy`），不在技能里写死。

## 5. 增量分析原则

第 2 轮及以后，对照上一轮分析报告只做**变化部分**的分析：模型结构/并行配置变了吗、prof 的主瓶颈有没有转移、上一轮结论哪些被证伪。不要每轮从头重做全量分析。

## 6. 从诊断升成 Plan：技能库

**正文**：`skills/knowledge/se-knowledge/plan-skill-library.md`（`doc_id: hongteng-plan-skill-library`，v0.1）—— 15 张技能卡（`OPT-01` ~ `OPT-15`）。输入是诊断产出的 `Signature` / `Diagnosis` 加上契约与范围，输出是 `PlanCandidate[]`（候选，不是决定）。它不是流程，也不是诊断方法：诊断只交 `Signature` / `Diagnosis`，挑哪张卡是这里的事。

| 在哪一步 | 怎么用 |
|---|---|
| `plan-round` 提优化点、排序 | 拿诊断的 `Signature` / `Diagnosis` 按卡的 `when.signals` / `when.signature` / `when.scope` 匹配，命中的就是候选 |
| `review-round` 出下一轮卡 | 同上；`history` 里已证伪的方向对应卡的 `status` / `boundary`，不再当候选 |
| `develop-experiment` 动手前 | 读这张卡的 `plan`（surface、最小改动、guards、fallback）与 `boundary` |

- 字段含义见正文第 1 节；候选必须落在契约 `optimization` 允许的 `surface` 里。
- 卡上的 `conflicts` 不能叠进同一个实验，否则无法归因。
- **候选还压在未判别的备选解释上时，判别优先**：出卡时把判别性小实验（probe / ablation，单变量、代价最小、判读标准动手前写死）写进卡片的「实验内容」，`develop-experiment` 先做它再投入完整改动；判别结论只用来选路，不能当收益结论。
- `equivalence` 不是 `bit_exact` 的卡，正文逐张写明了要给什么（输出比对、反例窗口、人审），照做；`status` / `expect.evidence` 说明了这张卡是验证过还是假设，引用时如实带上。

## 7. 第一步：诊断方法

**正文**：`skills/knowledge/se-knowledge/diagnosis-method.md`（`doc_id: hongteng-diagnosis-method`，v0.3）—— 从 profiling 到 `Signature` / `Diagnosis`：场景确认 → 计数对账（先做）→ 窗口单位归一（`/units`，不拿原始 `Count` 跨窗口比）→ 全局利用与重叠（`span=Stage`，`Overlapped` 不重复加）→ 算子 roofline（按 `Total Time(us)/units`，MoE/GroupedMatmul 的 `MBU` 不作结论）→ 八类发现模式 → 生成 `Signature` → 生成 `Diagnosis`。它只回答"哪里慢、为什么慢、有多确定"，不回答"改什么"；第 6 节技能库的输入就是这里的 `Signature` / `Diagnosis`。

读正文时按本项目的口径：
- P/D 口径（P 的 forward 窗口、D 的 step marker 等）只在 PD 分离时需要；没有 PD 分离就不分析这部分，正文里"缺 P/D 口径降置信度"的规则也不适用。
- CANN 版本默认取镜像里的，除非特别指定。

**案例对照（参考材料，不是判定依据）**：`skills/knowledge/se-knowledge/diagnosis-cases/SKILL.md` —— 案例目录在该目录的 `cases/` 下，现有 `diag-case-qwen38-910c`（Qwen3.8-Flash-Next / 910C，P/D signature 快照）。用法是先按 `diagnosis-method.md` 算本次 `Signature`，再拿案例对照形态；像就作先验、不像就记 `signature_gap`，引用写进 `Diagnosis.knowledge_refs`（可选字段）。案例不进 `evidence`、不决定 plan。

## 8. 判定与计量纪律（跨来源汇入，2026-12-10 自 RSI skills package 归纳）

**判定语义（只允许四种结论，不许"没检查"当通过）**

| 结论 | 含义 | 后果 |
|---|---|---|
| `PASS` / `FAIL` | 有证据的通过 / 不通过 | PASS→ADOPT，FAIL→REJECT |
| `UNKNOWN` | 本地无法判定（远端状态、全量覆盖率、外部构建） | **阻断推进**，不许被"自主模式"豁免 |
| `NOT_APPLICABLE` | 该门禁对本实验不成立（如非 MoE 模型的 EP 检查） | 需写明理由与证据 |

- 退出码 0 只表示"没有已知 FAIL"，**不等于可以推进**；推进还要求 blocker 列表为空。
- **未验证项必须进最终报告的 `unverified` 列表**，不许省略（本 run 的 `problems` / `warmup_failures` / `prof status=raw_only` 都要如实写）。
- 幂等与归属：同一 request_id 同内容复用原结果、不同内容拒绝；**名称或 PID 相同不能证明所有权**——只释放本任务明确拥有的资源（本 run：只清自己容器、绝不碰并行 run 的容器/端口）。
- "完成"要分层报：`execution_status` / `evidence_status` / `performance_validity` / 清理状态分别写，不把请求成功写成性能有效。

**计量口径对照（务必别混用）**

| 维度 | 本 run（aiperf） | 外部 AISBench 体系 |
|---|---|---|
| 窗口 | 60 s + 10 s grace | 按 `formal_requests = k×concurrency` 的请求数（普通 4×、稳态 10×） |
| QPS | `request_throughput` | 由完成请求数 / 统计窗口推导 |
| TTFT / TPOT | `time_to_first_token` / `inter_token_latency` | 同名指标但由 AISBench 自算，**分布形状不同** |
| 前缀 | `--isl + --prefix-prompt-length` 合成固定长度请求 | AISBench `SyntheticDataset`（`type=aisbench_synthetic`） |
| 精度 | evalscope / GSM8K | AISBench accuracy（本 run 契约已关闭） |

⇒ 两套数**不能直接比较**；引用外部数字前先换算到同一口径，或明确标注来源体系。

**相关知识入口（本 run 已 vendor 的部分）**
- 起服务/环境/排障 → `skills/knowledge/ascend-deploy-knowledge/SKILL.md`
- 改 vllm / vllm-ascend 代码的纪律与验证（含死代码体检、dummy→real 两段、等价性自噪声底线） → `skills/knowledge/code-change-knowledge/SKILL.md`
- 通用调优方法（CANNBot 引用） → `skills/knowledge/base-tuning/README.md`；外部来源登记见其 §5。
